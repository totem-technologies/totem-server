from typing import Any

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.db.models import Exists, Func, OuterRef, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, NullIf

from totem.rooms.models import Room
from totem.spaces.models import Session
from totem.users.models import User


def _recipient_queryset(user: User, *, search: str = "") -> QuerySet[User]:
    attendee = Session.attendees.through.objects.filter(session_id=OuterRef("pk"), user_id=OuterRef(OuterRef("pk")))
    joined = Session.joined.through.objects.filter(session_id=OuterRef("pk"), user_id=OuterRef(OuterRef("pk")))
    if user.is_keeper():
        sessions = Session.objects.filter(space__author_id=user.pk).filter(Exists(attendee) | Exists(joined))
        peers = User.objects.filter(is_active=True, keeper_profile__isnull=True)
        peer_slug = Func(
            OuterRef(OuterRef("slug")),
            function="ARRAY",
            template="ARRAY[%(expressions)s]",
            output_field=ArrayField(models.CharField(max_length=50)),
        )
        banned = Room.objects.filter(session_id=OuterRef("pk"), banned_participants__contains=peer_slug)
    else:
        attendee = Session.attendees.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
        joined = Session.joined.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
        sessions = Session.objects.filter(space__author_id=OuterRef("pk")).filter(Exists(attendee) | Exists(joined))
        peers = User.objects.filter(is_active=True, keeper_profile__isnull=False)
        banned = Room.objects.filter(session_id=OuterRef("pk"), banned_participants__contains=[user.slug])
    sessions = (
        sessions.annotate(_title=Coalesce(NullIf("title", Value("")), "space__title"))
        .filter(~Exists(banned))
        .order_by("-start", "pk")
    )
    peers = peers.exclude(pk=user.pk)
    if search:
        peers = peers.filter(name__icontains=search)
    return peers.annotate(
        _session_slug=Subquery(sessions.values("slug")[:1]),
        _session_title=Subquery(sessions.values("_title")[:1]),
        _session_start=Subquery(sessions.values("start")[:1]),
    ).filter(_session_slug__isnull=False)


def eligible_peer_ids(user: User, candidate_ids: set[int] | None = None) -> set[int]:
    if not user.is_active:
        return set()
    peers = _recipient_queryset(user)
    if candidate_ids is not None:
        peers = peers.filter(pk__in=candidate_ids)
    return set(peers.values_list("pk", flat=True))


def recipient_page(user: User, *, search: str, limit: int, offset: int = 0) -> list[dict[str, Any]]:
    if not user.is_active:
        return []
    rows = (
        _recipient_queryset(user, search=search)
        .select_related("keeper_profile")
        .order_by("-_session_start", "name", "pk")
    )
    rows = rows[offset : offset + limit]
    rows = rows.prefetch_related("sessions_joined")
    return [{"user": person, "title": person._session_title, "start": person._session_start} for person in rows]
