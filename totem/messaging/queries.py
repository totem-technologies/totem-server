from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Exists, F, Func, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, NullIf

from totem.rooms.models import Room
from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation, Message


@dataclass(frozen=True)
class RecipientRow:
    peer_id: int
    name: str
    relevant_at: datetime
    session_slug: str
    session_title: str
    session_cancelled: bool


def _recipient_queryset(
    user: User,
    *,
    search: str = "",
    candidate_ids: set[int] | None = None,
    role: Literal["keeper", "participant"],
) -> QuerySet[User]:
    attendee_through: Any = Session.attendees.through
    joined_through: Any = Session.joined.through
    if role == "participant":
        attendee_membership = attendee_through.objects.filter(
            session_id=OuterRef("pk"), user_id=OuterRef(OuterRef("pk"))
        )
        joined_membership = joined_through.objects.filter(session_id=OuterRef("pk"), user_id=OuterRef(OuterRef("pk")))
        sessions = Session.objects.filter(space__author_id=user.pk).filter(
            Exists(attendee_membership) | Exists(joined_membership)
        )
        peer_slug_array = Func(
            OuterRef(OuterRef("slug")),
            function="ARRAY",
            template="ARRAY[%(expressions)s]",
            output_field=ArrayField(models.CharField(max_length=50)),
        )
        banned_rooms = Room.objects.filter(
            session_id=OuterRef("pk"),
            banned_participants__contains=peer_slug_array,
        )
        sessions = sessions.filter(~Exists(banned_rooms))
        peers = User.objects.filter(is_active=True, keeper_profile__isnull=True)
        wrong_orientation = Q(keeper_id=OuterRef("pk"), participant_id=user.pk)
    else:
        attendee_membership = attendee_through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
        joined_membership = joined_through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
        sessions = Session.objects.filter(space__author_id=OuterRef("pk")).filter(
            Exists(attendee_membership) | Exists(joined_membership)
        )
        banned_rooms = Room.objects.filter(
            session_id=OuterRef("pk"),
            banned_participants__contains=[user.slug],
        )
        sessions = sessions.filter(~Exists(banned_rooms))
        peers = User.objects.filter(is_active=True, keeper_profile__isnull=False)
        wrong_orientation = Q(keeper_id=user.pk, participant_id=OuterRef("pk"))

    sessions = sessions.annotate(_session_title=Coalesce(NullIf("title", Value("")), "space__title")).order_by(
        "-start", "pk"
    )
    peers = peers.filter(~Q(pk=user.pk))
    if candidate_ids is not None:
        if not candidate_ids:
            return peers.none()
        peers = peers.filter(pk__in=candidate_ids)
    if search:
        peers = peers.filter(name__icontains=search)

    bad_history = (
        Conversation.objects.filter(
            Q(keeper_id=OuterRef("pk"), participant_id=user.pk) | Q(participant_id=OuterRef("pk"), keeper_id=user.pk)
        )
        .annotate(_has_message=Exists(Message.objects.filter(conversation_id=OuterRef("pk"))))
        .filter(Q(latest_message_id__isnull=False) | Q(_has_message=True))
        .filter(Q(roles_were_eligible=False) | wrong_orientation)
    )
    return (
        peers.annotate(
            _relevant_at=Subquery(sessions.values("start")[:1]),
            _session_slug=Subquery(sessions.values("slug")[:1]),
            _session_title=Subquery(sessions.values("_session_title")[:1]),
            _session_cancelled=Subquery(sessions.values("cancelled")[:1]),
        )
        .filter(_session_slug__isnull=False)
        .filter(~Exists(bad_history))
    )


def eligible_peer_ids(user: User, candidate_ids: set[int] | None = None) -> set[int]:
    if not user.is_active:
        return set()
    from .policy import is_messaging_keeper

    role: Literal["keeper", "participant"] = "participant" if is_messaging_keeper(user) else "keeper"
    return set(_recipient_queryset(user, candidate_ids=candidate_ids, role=role).values_list("pk", flat=True))


def recipient_page(
    user: User,
    *,
    search: str,
    limit: int,
    after: tuple[datetime, str, int] | None,
    role: Literal["keeper", "participant"] | None = None,
) -> tuple[Literal["keeper", "participant"], list[RecipientRow]]:
    if role is None:
        from .policy import is_messaging_keeper

        role = "participant" if is_messaging_keeper(user) else "keeper"
    if not user.is_active:
        return role, []

    peers = _recipient_queryset(user, search=search, role=role)
    if after is not None:
        relevant_at, name, peer_id = after
        peers = peers.filter(
            Q(**{"_relevant_at__lt": relevant_at})
            | Q(**{"_relevant_at": relevant_at, "name__gt": name})
            | Q(**{"_relevant_at": relevant_at, "name": name, "pk__gt": peer_id})
        )
    result = peers.order_by(F("_relevant_at").desc(), "name", "pk").values_list(
        "pk", "name", "_relevant_at", "_session_slug", "_session_title", "_session_cancelled"
    )[:limit]
    return role, [RecipientRow(*row) for row in result]
