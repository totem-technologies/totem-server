from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from django.db import connection

from totem.rooms.models import Room
from totem.spaces.models import Session, Space
from totem.users.models import KeeperProfile, User


@dataclass(frozen=True)
class RecipientRow:
    peer_id: int
    name: str
    relevant_at: datetime
    session_slug: str
    session_title: str
    session_cancelled: bool


def _quoted_model_table(model: Any) -> str:
    return connection.ops.quote_name(model._meta.db_table)


def _quoted_column(model: Any, field_name: str) -> str:
    return connection.ops.quote_name(model._meta.get_field(field_name).column)


def _recipient_relations_sql(
    user: User,
    *,
    candidate_ids: set[int] | None = None,
    role: Literal["keeper", "participant"] | None = None,
) -> tuple[str, list[Any], Literal["keeper", "participant"]]:
    if role is None:
        is_keeper = KeeperProfile.objects.filter(user_id=user.pk).exists()
        role = "participant" if is_keeper else "keeper"
    else:
        is_keeper = role == "participant"
    q = connection.ops.quote_name
    session_table = _quoted_model_table(Session)
    space_table = _quoted_model_table(Space)
    user_table = _quoted_model_table(User)
    profile_table = _quoted_model_table(KeeperProfile)
    room_table = _quoted_model_table(Room)
    session_id = _quoted_column(Session, "id")
    space_id = _quoted_column(Session, "space")
    space_pk = _quoted_column(Space, "id")
    author_id = _quoted_column(Space, "author")
    room_session_id = _quoted_column(Room, "session")
    banned_slugs = _quoted_column(Room, "banned_participants")
    keeper_user_id = _quoted_column(KeeperProfile, "user")
    peer_id = _quoted_column(User, "id")

    branches: list[str] = []
    params: list[Any] = []
    for relationship in (Session.attendees.through, Session.joined.through):
        relation_table = _quoted_model_table(relationship)
        relation_session_id = _quoted_column(relationship, "session")
        relation_user_id = _quoted_column(relationship, "user")
        if is_keeper:
            peer_join = f"peer.{peer_id} = relation.{relation_user_id}"
            eligibility = (
                f"space.{author_id} = %s AND peer.{q('is_active')} "
                f"AND NOT EXISTS (SELECT 1 FROM {profile_table} profile "
                f"WHERE profile.{keeper_user_id} = peer.{peer_id}) "
                f"AND (room.{room_session_id} IS NULL OR "
                f"NOT (peer.{q('slug')} = ANY(room.{banned_slugs})))"
            )
            branch_params: list[Any] = [user.pk]
        else:
            peer_join = f"peer.{peer_id} = space.{author_id}"
            eligibility = (
                f"relation.{relation_user_id} = %s AND peer.{q('is_active')} "
                f"AND EXISTS (SELECT 1 FROM {profile_table} profile "
                f"WHERE profile.{keeper_user_id} = peer.{peer_id}) "
                f"AND (room.{room_session_id} IS NULL OR NOT (%s = ANY(room.{banned_slugs})))"
            )
            branch_params = [user.pk, user.slug]
        if candidate_ids is not None:
            eligibility += f" AND peer.{peer_id} = ANY(%s)"
            branch_params.append(list(candidate_ids))
        branches.append(
            f"""
            SELECT peer.{peer_id} AS peer_id,
                   session.{session_id} AS session_id,
                   session.{_quoted_column(Session, "slug")} AS session_slug,
                   COALESCE(NULLIF(session.{_quoted_column(Session, "title")}, ''), space.{_quoted_column(Space, "title")}) AS session_title,
                   session.{_quoted_column(Session, "start")} AS relevant_at,
                   session.{_quoted_column(Session, "cancelled")} AS session_cancelled
            FROM {relation_table} relation
            JOIN {session_table} session ON session.{session_id} = relation.{relation_session_id}
            JOIN {space_table} space ON space.{space_pk} = session.{space_id}
            JOIN {user_table} peer ON {peer_join}
            LEFT JOIN {room_table} room ON room.{room_session_id} = session.{session_id}
            WHERE {eligibility}
            """
        )
        params.extend(branch_params)
    cte = "WITH relationships AS MATERIALIZED (" + " UNION ALL ".join(branches) + ")"
    return cte, params, role


def eligible_peer_ids(user: User, candidate_ids: set[int] | None = None) -> set[int]:
    if not user.is_active or candidate_ids == set():
        return set()
    cte, params, _role = _recipient_relations_sql(user, candidate_ids=candidate_ids)
    with connection.cursor() as cursor:
        cursor.execute(f"{cte} SELECT DISTINCT peer_id FROM relationships", params)
        return {row[0] for row in cursor.fetchall()}


def recipient_page(
    user: User,
    *,
    search: str,
    limit: int,
    after: tuple[datetime, str, int] | None,
    role: Literal["keeper", "participant"] | None = None,
) -> tuple[Literal["keeper", "participant"], list[RecipientRow], int]:
    if not user.is_active:
        return role or "keeper", [], 0
    cte, params, role = _recipient_relations_sql(user, role=role)
    q = connection.ops.quote_name
    user_table = _quoted_model_table(User)
    user_id = _quoted_column(User, "id")
    keeper_profile_table = _quoted_model_table(KeeperProfile)
    keeper_user_id = _quoted_column(KeeperProfile, "user")
    latest = f"""
        latest AS MATERIALIZED (
            SELECT DISTINCT ON (peer_id) peer_id, session_id, session_slug, session_title,
                   relevant_at, session_cancelled
            FROM relationships
            ORDER BY peer_id, relevant_at DESC, session_id
        ),
        matched AS MATERIALIZED (
            SELECT latest.*, peer.{q("name")} AS peer_name
            FROM latest
            JOIN {user_table} peer ON peer.{user_id} = latest.peer_id
            WHERE peer.{q("is_active")}
              AND ((%s = 'participant' AND NOT EXISTS (
                    SELECT 1 FROM {keeper_profile_table} profile
                    WHERE profile.{keeper_user_id} = peer.{user_id}
              )) OR (%s = 'keeper' AND EXISTS (
                    SELECT 1 FROM {keeper_profile_table} profile
                    WHERE profile.{keeper_user_id} = peer.{user_id}
              )))
    """
    params.extend([role, role])
    if search:
        latest += f" AND peer.{q('name')} ILIKE %s"
        params.append(f"%{connection.ops.prep_for_like_query(search)}%")
    latest += ")"

    cursor_filter = "TRUE"
    if after is not None:
        relevant_at, name, peer_id = after
        cursor_filter = """(
            matched.relevant_at < %s
            OR (matched.relevant_at = %s AND matched.peer_name > %s)
            OR (matched.relevant_at = %s AND matched.peer_name = %s AND matched.peer_id > %s)
        )"""
        params.extend([relevant_at, relevant_at, name, relevant_at, name, peer_id])
    params.append(limit)
    sql = f"""
        {cte}, {latest}
        SELECT counts.total_count, page.peer_id, page.peer_name, page.session_slug,
               page.session_title, page.relevant_at, page.session_cancelled
        FROM (SELECT COUNT(*) AS total_count FROM matched) counts
        LEFT JOIN LATERAL (
            SELECT matched.*
            FROM matched
            WHERE {cursor_filter}
            ORDER BY matched.relevant_at DESC, matched.peer_name, matched.peer_id
            LIMIT %s
        ) page ON TRUE
        ORDER BY page.relevant_at DESC NULLS LAST, page.peer_name, page.peer_id
    """
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        result = cursor.fetchall()

    total_count = int(result[0][0]) if result else 0
    items = [
        RecipientRow(
            peer_id=peer_id,
            name=name,
            session_slug=session_slug,
            session_title=session_title,
            relevant_at=relevant_at,
            session_cancelled=session_cancelled,
        )
        for _total, peer_id, name, session_slug, session_title, relevant_at, session_cancelled in result
        if peer_id is not None
    ]
    return role, items, total_count
