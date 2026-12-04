"""Durable admission policy. Writes are serialized by the existing Session lock."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone

from .livekit import (
    apply_participant_permissions,
    get_connected_participants,
    get_room_participants,
    participant_has_access,
    remove_participant,
)
from .models import AdmissionEvent, Room, SessionAdmission
from .schemas import AdmissionView, ErrorCode, RemoveReason, RoomStatus, TransitionError

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from livekit import api

    from totem.spaces.models import Session
    from totem.users.models import User


@dataclass(frozen=True)
class AdmissionStatus:
    """Latest lifecycle action and authorization event for a user."""

    user: User
    action: SessionAdmission | None
    authorization: SessionAdmission | None
    requested: SessionAdmission | None

    @property
    def decision(self) -> str:
        if self.authorization is None or self.authorization.event == AdmissionEvent.ALLOWED:
            return ""
        return self.authorization.event

    @property
    def event_id(self) -> int | None:
        if self.authorization and self.authorization.event == AdmissionEvent.BLOCKED:
            return self.authorization.pk
        if self.action and self.action.event == AdmissionEvent.ADMITTED and self.requested:
            return self.requested.pk
        if self.action:
            return self.action.pk
        if self.requested:
            return self.requested.pk
        return self.authorization.pk if self.authorization else None

    @property
    def requested_at(self) -> datetime | None:
        return self.requested.date_created if self.requested else None

    @property
    def request_outcome(self) -> str:
        return (
            self.action.event
            if self.action and self.action.event in (AdmissionEvent.DECLINED, AdmissionEvent.CANCELLED)
            else ""
        )


class EligibilityReason(StrEnum):
    CANCELLED = "cancelled"
    ENDED = "ended"
    NOT_ELIGIBLE = "not_eligible"
    BANNED = "banned"
    PERMANENTLY_DECLINED = "permanently_declined"


def join_window(
    session: Session, user: User | AnonymousUser, *, is_joined: bool | None = None
) -> tuple[datetime, datetime | None]:
    from totem.spaces.models import _default_grace_period

    if is_joined is None:
        annotated_user_id = getattr(session, "_joined_by_user_id", object())
        if annotated_user_id == (user.pk if user.is_authenticated else None):
            is_joined = getattr(session, "_joined_by_user", None)
    if is_joined is None:
        is_joined = bool(
            user.is_authenticated
            and SessionAdmission.objects.filter(session=session, user_id=user.pk, event=AdmissionEvent.JOINED).exists()
        )
    wide = user.is_staff or is_joined
    opens = session.start - timedelta(minutes=60 if wide else 15)
    if is_joined and session._livekit_room_opened_in_time():
        return opens, None
    grace_after = timedelta(minutes=session.duration_minutes) if wide else _default_grace_period
    return opens, session.start + grace_after


def can_join(
    session: Session,
    user: User | AnonymousUser,
    *,
    is_joined: bool | None = None,
    attending: bool | None = None,
) -> bool:
    if session.cancelled:
        return False
    if attending is None:
        attending = user.is_authenticated and session.attendees.filter(pk=user.pk).exists()
    if not attending:
        return False
    opens, closes = join_window(session, user, is_joined=is_joined)
    now = timezone.now()
    return not session.ended() and opens < now and (closes is None or now < closes)


def append_event(session: Session, user: User, event: str, actor: str | None = None) -> SessionAdmission:
    return SessionAdmission.objects.create(session=session, user=user, event=event, actor=actor or "")


def record_joined(session: Session, user: User) -> bool:
    legacy_joined = session.joined.filter(pk=user.pk).exists()
    event_joined = SessionAdmission.objects.filter(session=session, user=user, event=AdmissionEvent.JOINED).exists()
    if not event_joined:
        append_event(session, user, AdmissionEvent.JOINED, "historical_import" if legacy_joined else user.slug)
    if not legacy_joined:
        session.joined.add(user)
    return not legacy_joined and not event_joined


def record_verified_attendance(session: Session, user: User, participant: api.ParticipantInfo) -> bool:
    if participant.identity != user.slug or not participant_has_access(participant):
        return False
    if user.slug not in admitted_slugs(session):
        return False
    from totem.rooms.state_machine import record_join

    return record_join(session, user)


def get_session(session_slug: str, *, lock: bool = False) -> Session:
    from totem.spaces.models import Session

    sessions = Session.objects.select_related("space__author", "room")
    if lock:
        sessions = sessions.select_for_update(of=("self",), no_key=True)
    session = sessions.filter(slug=session_slug).first()
    if session is None:
        raise TransitionError(ErrorCode.NOT_FOUND, "Session not found")
    if session.space.meeting_provider != session.space.MeetingProviderChoices.LIVEKIT:
        raise TransitionError(ErrorCode.NOT_JOINABLE, "Session is not joinable at this time")
    return session


def _publish_admission_invalidation(session_slug: str) -> None:
    from totem.rooms.state_machine import publish_latest_state

    publish_latest_state(session_slug)


def notify_changed(session: Session) -> None:
    transaction.on_commit(partial(_publish_admission_invalidation, session.slug))


def connected_admitted(session: Session) -> set[str]:
    if session.space.meeting_provider != session.space.MeetingProviderChoices.LIVEKIT:
        return get_connected_participants(session.slug) or set()
    admitted = admitted_slugs(session)
    return {
        slug
        for slug, participant in get_room_participants(session.slug).items()
        if slug in admitted and participant_has_access(participant)
    }


def closure_reason(session: Session) -> EligibilityReason | None:
    if session.cancelled:
        return EligibilityReason.CANCELLED
    room = getattr(session, "room", None)
    if (room and room.status == RoomStatus.ENDED) or session.ended():
        return EligibilityReason.ENDED
    return None


def keeper_identity(session: Session) -> str:
    room = getattr(session, "room", None)
    return room.keeper if room else session.space.author.slug


def is_keeper(session: Session, identity: str) -> bool:
    return keeper_identity(session) == identity


def eligibility_reason(
    session: Session,
    user: User | AnonymousUser,
    decision: str = "",
    *,
    attendees: Collection[User] | None = None,
    check_closed: bool = True,
) -> EligibilityReason | None:
    if check_closed and (reason := closure_reason(session)):
        return reason
    if not user.is_authenticated:
        return EligibilityReason.NOT_ELIGIBLE
    if not user.is_active:
        return EligibilityReason.NOT_ELIGIBLE
    if session.user_is_banned(user):  # type: ignore[arg-type]
        return EligibilityReason.BANNED
    if decision == AdmissionEvent.BLOCKED and not is_keeper(session, getattr(user, "slug", "")):
        return EligibilityReason.PERMANENTLY_DECLINED
    if user not in (session.attendees.all() if attendees is None else attendees):
        return EligibilityReason.NOT_ELIGIBLE
    return None


def require_eligible(session: Session, user: User, decision: str = "", *, check_closed: bool = True) -> None:
    reason = eligibility_reason(session, user, decision, check_closed=check_closed)
    if reason:
        code, message = {
            EligibilityReason.NOT_ELIGIBLE: (ErrorCode.NOT_JOINABLE, "An active RSVP is required"),
            EligibilityReason.BANNED: (ErrorCode.BANNED, "You have been banned from this session"),
            EligibilityReason.PERMANENTLY_DECLINED: (
                ErrorCode.PERMANENTLY_DECLINED,
                "Admission has been permanently declined",
            ),
            EligibilityReason.ENDED: (ErrorCode.NOT_JOINABLE, "The session has ended"),
            EligibilityReason.CANCELLED: (ErrorCode.NOT_JOINABLE, "The session has been cancelled"),
        }[reason]
        raise TransitionError(code, message, detail=reason.value)


def require_room_keeper(session_slug: str, user: User) -> Room:
    room = Room.objects.for_session(session_slug).first()
    if room is None:
        raise TransitionError(ErrorCode.NOT_FOUND, "Room not found")
    if not is_keeper(room.session, user.slug):
        raise TransitionError(ErrorCode.NOT_KEEPER, "Only the keeper can perform this action")
    return room


def require_keeper(session: Session, user: User, *, check_closed: bool = True) -> None:
    if not is_keeper(session, user.slug):
        raise TransitionError(ErrorCode.NOT_KEEPER, "Only the current Keeper may perform this action")
    require_eligible(session, user, check_closed=check_closed)


def admission_statuses(session: Session, user_ids: Collection[int] | None = None) -> Iterator[AdmissionStatus]:
    """Yield each user's latest action and authorization events, ordered by event PK."""
    from totem.users.models import User

    events = SessionAdmission.objects.filter(session_id=session.pk, user_id=OuterRef("pk"))
    action = events.filter(
        event__in=(
            AdmissionEvent.REQUESTED,
            AdmissionEvent.DECLINED,
            AdmissionEvent.CANCELLED,
            AdmissionEvent.REVOKED,
            AdmissionEvent.BLOCKED,
            AdmissionEvent.ADMITTED,
            AdmissionEvent.ALLOWED,
        )
    ).order_by("-pk")
    requested = events.filter(event=AdmissionEvent.REQUESTED).order_by("-pk")
    authorization = events.filter(
        event__in=(AdmissionEvent.ADMITTED, AdmissionEvent.REVOKED, AdmissionEvent.BLOCKED, AdmissionEvent.ALLOWED)
    ).order_by("-pk")
    users = User.objects.filter(Exists(events))
    if user_ids is not None:
        users = users.filter(pk__in=user_ids)
    users = users.annotate(
        latest_action_id=Subquery(action.values("pk")[:1]),
        latest_authorization_id=Subquery(authorization.values("pk")[:1]),
        latest_request_id=Subquery(requested.values("pk")[:1]),
    )
    rows = list(users)
    event_ids = {
        event_id
        for user in rows
        for event_id in (user.latest_action_id, user.latest_authorization_id, user.latest_request_id)
        if event_id is not None
    }
    event_by_id = SessionAdmission.objects.in_bulk(event_ids)
    for user in rows:
        yield AdmissionStatus(
            user,
            event_by_id.get(user.latest_action_id),
            event_by_id.get(user.latest_authorization_id),
            event_by_id.get(user.latest_request_id),
        )


def admission_for(session: Session, user: User | AnonymousUser) -> AdmissionStatus | None:
    if not user.is_authenticated:
        return None
    return next(admission_statuses(session, {int(user.pk)}), None)  # type: ignore[arg-type]


def is_admitted(session: Session, user: User | AnonymousUser, decision: str = "") -> bool:
    return user.is_authenticated and (
        is_keeper(session, getattr(user, "slug", "")) or decision == AdmissionEvent.ADMITTED
    )


def admission_state(session: Session, user: User, entry: AdmissionStatus | None) -> str:
    reason = eligibility_reason(session, user, entry.decision if entry else "")
    no_state = entry is None or entry.action is None or entry.action.event == AdmissionEvent.ALLOWED
    if no_state and reason is None and not is_keeper(session, user.slug):
        raise TransitionError(ErrorCode.NOT_JOINABLE, "No admission state exists")
    return view(session, user, entry).state


def waiting_deadline(session: Session, entry: AdmissionStatus | None, now: datetime) -> datetime | None:
    if (
        entry is None
        or entry.action is None
        or entry.action.event != AdmissionEvent.REQUESTED
        or entry.authorization
        and entry.authorization.event in (AdmissionEvent.ADMITTED, AdmissionEvent.BLOCKED)
    ):
        return None
    return max(session.start, entry.action.date_created) + timedelta(minutes=20)


def admitted_slugs(session: Session) -> set[str]:
    if closure_reason(session):
        return set()
    admitted = {entry.user.slug for entry in admission_statuses(session) if entry.decision == AdmissionEvent.ADMITTED}
    return set(
        session.active_attendees()
        .filter(is_active=True, slug__in={keeper_identity(session), *admitted})
        .values_list("slug", flat=True)
    )


def waiting_entries(session: Session, now: datetime) -> Iterator[tuple[AdmissionStatus, datetime]]:
    attendees = set(session.attendees.all())
    entries = sorted(
        admission_statuses(session),
        key=lambda entry: (
            entry.requested_at is None,
            entry.requested_at or datetime.min.replace(tzinfo=timezone.get_current_timezone()),
            entry.user.pk,
        ),
    )
    for entry in entries:
        deadline = waiting_deadline(session, entry, now)
        if (
            deadline
            and deadline > now
            and not is_keeper(session, entry.user.slug)
            and not eligibility_reason(session, entry.user, entry.decision, attendees=attendees)
        ):
            yield entry, deadline


def view(session: Session, user: User, entry: AdmissionStatus | None) -> AdmissionView:
    authorization = entry.authorization if entry else None
    action = entry.action if entry else None
    reason = eligibility_reason(session, user, entry.decision if entry else "")
    event_id = entry.event_id if entry else None

    if reason in (EligibilityReason.CANCELLED, EligibilityReason.ENDED):
        state = "closed"
    elif reason is not None:
        state = "blocked"
    elif is_keeper(session, user.slug):
        state = "admitted"
    elif authorization and authorization.event == AdmissionEvent.BLOCKED:
        state, event_id = "blocked", authorization.pk
    elif authorization and authorization.event == AdmissionEvent.ADMITTED:
        state = "admitted"
    elif action and action.event == AdmissionEvent.DECLINED:
        state, event_id = "declined", action.pk
    elif action and action.event == AdmissionEvent.CANCELLED:
        state, event_id = "cancelled", action.pk
    elif action and action.event == AdmissionEvent.REQUESTED:
        now = timezone.now()
        expires_at = waiting_deadline(session, entry, now)
        assert expires_at is not None
        state = "waiting" if expires_at > now else "expired"
        return AdmissionView(
            state=state,
            event_id=action.pk,
            expires_at=expires_at,
            reason="requires_reapproval"
            if state == "waiting" and authorization and authorization.event == AdmissionEvent.REVOKED
            else None,
        )
    elif action and action.event == AdmissionEvent.REVOKED:
        state, event_id = "removed", action.pk
    else:
        state = "not_waiting"

    return AdmissionView(state=state, event_id=event_id, reason=reason.value if reason else None)


def remove_revoked(
    session_slug: str, keeper: User, identity: str, reason: RemoveReason, event_id: int | None = None
) -> None:
    with transaction.atomic():
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper, check_closed=False)
        if event_id is not None:
            current_request(session, event_id)
        room = getattr(session, "room", None)
        if reason == RemoveReason.BAN and (room is None or identity not in room.banned_participants):
            raise TransitionError(ErrorCode.STALE_VERSION, "The ban has changed")
        if is_keeper(session, identity) or identity in admitted_slugs(session):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        from totem.users.models import User

        user = User.objects.filter(slug=identity).first()
        state = view(session, user, admission_for(session, user)).state if user else None
        remove_participant(session_slug, identity, admission_state=state)


def selected_requests(session: Session, ids: set[int], *, allow_historical: bool = False) -> list[AdmissionStatus]:
    owners = dict(
        SessionAdmission.objects.filter(
            session=session,
            pk__in=ids,
            event__in=(AdmissionEvent.REQUESTED, AdmissionEvent.BLOCKED),
        ).values_list("pk", "user_id")
    )
    if owners.keys() != ids:
        raise TransitionError(ErrorCode.STALE_REQUEST, "A selected admission event is no longer current")
    entries = list(admission_statuses(session, set(owners.values())))
    if not allow_historical:
        current_ids = {entry.event_id for entry in entries}
        if not ids <= current_ids:
            raise TransitionError(ErrorCode.STALE_REQUEST, "A selected admission event is no longer current")
    return entries


def enforce_decisions(session_slug: str, keeper: User, ids: set[int], decision: str) -> None:
    if not ids:
        return
    with transaction.atomic():
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper)
        entries = selected_requests(session, ids, allow_historical=True)
        if any(entry.decision != decision for entry in entries):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        enforce_permissions(session, entries)


def current_request(session: Session, event_id: int, user: User | None = None) -> AdmissionStatus:
    event = SessionAdmission.objects.filter(
        session=session,
        pk=event_id,
        event__in=(AdmissionEvent.REQUESTED, AdmissionEvent.BLOCKED),
    )
    if user is not None:
        event = event.filter(user=user)
    event_row = event.select_related("user").first()
    if event_row is None:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current admission event")
    entry = admission_for(session, event_row.user)
    if entry is None:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current admission event")
    if event_row.event == AdmissionEvent.BLOCKED:
        current = entry.authorization is not None and entry.authorization.pk == event_id
    else:
        current = entry.requested is not None and entry.requested.pk == event_id
    if not current:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current admission event")
    return entry


def require_waiting(session: Session, entry: AdmissionStatus) -> None:
    now = timezone.now()
    deadline = waiting_deadline(session, entry, now)
    if is_keeper(session, entry.user.slug) or deadline is None or deadline <= now:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This request is no longer waiting")
    require_eligible(session, entry.user, entry.decision)


def approve(session: Session, entries: Iterable[AdmissionStatus], *, actor: str = "") -> set[int]:
    entries = [entry for entry in entries if entry.event_id is not None]
    for entry in entries:
        if entry.decision != AdmissionEvent.ADMITTED:
            append_event(session, entry.user, AdmissionEvent.ADMITTED, actor)
    return {entry.event_id for entry in entries if entry.event_id is not None}


def enforce_permissions(session: Session, entries: Iterable[AdmissionStatus]) -> set[str]:
    attendees = set(session.attendees.all())
    permissions: dict[str, str] = {}
    for entry in entries:
        eligible = eligibility_reason(session, entry.user, entry.decision, attendees=attendees) is None
        if eligible and entry.action and entry.action.event == AdmissionEvent.ALLOWED:
            continue
        permissions[entry.user.slug] = admission_state(session, entry.user, entry) if eligible else "blocked"
    return apply_participant_permissions(session.slug, permissions)


def revoke(room: Room, user: User, *, actor: str = "") -> bool:
    status = admission_for(room.session, user)
    if status and status.authorization and status.authorization.event == AdmissionEvent.BLOCKED:
        return False
    if (
        status
        and status.authorization
        and status.authorization.event == AdmissionEvent.REVOKED
        and not (status.action and status.action.event == AdmissionEvent.REQUESTED)
    ):
        return False
    append_event(room.session, user, AdmissionEvent.REVOKED, actor)
    return True
