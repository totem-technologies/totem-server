"""Durable admission policy. Writes are serialized by the existing Session lock."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import CharField, Exists, OuterRef, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from .livekit import (
    apply_participant_permissions,
    get_connected_participants,
    get_room_participants,
    participant_has_access,
    publish_state,
    remove_participant,
)
from .models import AdmissionDecision, AdmissionEvent, Room, SessionAdmission
from .schemas import (
    AdmissionView,
    ErrorCode,
    RemoveReason,
    RoomStatus,
    TransitionError,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from livekit import api

    from totem.spaces.models import Session
    from totem.users.models import User


@dataclass(frozen=True)
class AdmissionStatus:
    """In-memory projection of the latest authorization and request events."""

    user: User
    decision: str
    request_id: UUID | None
    requested_at: datetime | None
    request_event: str | None
    request_outcome: str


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
    if session.ended():
        return False
    return opens < now and (closes is None or now < closes)


def record_joined(session: Session, user: User) -> bool:
    """Record the first JOINED event while the caller holds the Session lock."""
    legacy_joined = session.joined.filter(pk=user.pk).exists()
    event_joined = SessionAdmission.objects.filter(session=session, user=user, event=AdmissionEvent.JOINED).exists()
    if not event_joined:
        append_event(session, user, AdmissionEvent.JOINED, actor="historical_import" if legacy_joined else user.slug)
    if not legacy_joined:
        session.joined.add(user)
    return not legacy_joined and not event_joined


def record_verified_attendance(session: Session, user: User, participant: api.ParticipantInfo) -> bool:
    """Record verified LiveKit attendance; the room transition rechecks authorization under lock."""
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
    room = Room.objects.for_session(session_slug).first()
    if room is not None:
        state = room.to_state().model_copy(update={"metadata_invalidation_id": uuid4()})
        publish_state(session_slug, state)


def notify_changed(session: Session) -> None:
    transaction.on_commit(partial(_publish_admission_invalidation, session.slug))


def connected_admitted(session: Session) -> set[str]:
    if session.space.meeting_provider != session.space.MeetingProviderChoices.LIVEKIT:
        return get_connected_participants(session.slug) or set()
    authorized = admitted_slugs(session)
    return {
        slug
        for slug, participant in get_room_participants(session.slug).items()
        if slug in authorized and participant_has_access(participant)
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
    decision: str = AdmissionDecision.NONE,
    *,
    attendees: Collection[User] | None = None,
    check_closed: bool = True,
) -> EligibilityReason | None:
    if check_closed and (reason := closure_reason(session)):
        return reason
    if not user.is_authenticated or not user.is_active:
        return EligibilityReason.NOT_ELIGIBLE
    if session.user_is_banned(user):  # type: ignore[arg-type]
        return EligibilityReason.BANNED
    if decision == AdmissionDecision.BLOCKED and not is_keeper(session, user.slug):
        return EligibilityReason.PERMANENTLY_DECLINED
    if user not in (session.attendees.all() if attendees is None else attendees):
        return EligibilityReason.NOT_ELIGIBLE
    return None


def require_eligible(
    session: Session, user: User, decision: str = AdmissionDecision.NONE, *, check_closed: bool = True
) -> None:
    if reason := eligibility_reason(session, user, decision, check_closed=check_closed):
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
    """Yield each user's latest authorization and latest request projection."""
    from totem.users.models import User

    latest_authorization = SessionAdmission.objects.filter(
        session_id=session.pk,
        user_id=OuterRef("pk"),
        event__in=(AdmissionEvent.ADMITTED, AdmissionEvent.REVOKED, AdmissionEvent.BLOCKED, AdmissionEvent.ALLOWED),
    ).order_by("-date_created", "-pk")
    latest_request = SessionAdmission.objects.filter(
        session_id=session.pk,
        user_id=OuterRef("pk"),
        event=AdmissionEvent.REQUESTED,
    ).order_by("-date_created", "-pk")
    latest_identifier = SessionAdmission.objects.filter(
        session_id=session.pk,
        user_id=OuterRef("pk"),
        request_id__isnull=False,
    ).order_by("-date_created", "-pk")
    latest_request_state = SessionAdmission.objects.filter(
        session_id=session.pk,
        user_id=OuterRef("pk"),
        request_id__isnull=False,
        request_id=OuterRef("request_id"),
        event__in=(
            AdmissionEvent.REQUESTED,
            AdmissionEvent.ADMITTED,
            AdmissionEvent.REVOKED,
            AdmissionEvent.BLOCKED,
            AdmissionEvent.DECLINED,
            AdmissionEvent.CANCELLED,
        ),
    ).order_by("-date_created", "-pk")
    users = User.objects.filter(Exists(SessionAdmission.objects.filter(session_id=session.pk, user_id=OuterRef("pk"))))
    if user_ids is not None:
        users = users.filter(pk__in=user_ids)
    users = users.annotate(
        authorization=Subquery(latest_authorization.values("event")[:1], output_field=CharField()),
        latest_request_id=Subquery(latest_request.values("request_id")[:1]),
        fallback_request_id=Subquery(latest_identifier.values("request_id")[:1]),
        requested_at=Subquery(latest_request.values("date_created")[:1]),
    ).annotate(request_id=Coalesce("latest_request_id", "fallback_request_id"))
    users = users.annotate(request_event=Subquery(latest_request_state.values("event")[:1], output_field=CharField()))
    for user in users:
        decision = {
            AdmissionEvent.ADMITTED: AdmissionDecision.ADMITTED,
            AdmissionEvent.REVOKED: AdmissionDecision.REVOKED,
            AdmissionEvent.BLOCKED: AdmissionDecision.BLOCKED,
            AdmissionEvent.ALLOWED: AdmissionDecision.NONE,
        }.get(user.authorization, AdmissionDecision.NONE)
        outcome = {
            AdmissionEvent.REVOKED: AdmissionEvent.REVOKED,
            AdmissionEvent.BLOCKED: AdmissionEvent.DECLINED,
            AdmissionEvent.DECLINED: AdmissionEvent.DECLINED,
            AdmissionEvent.CANCELLED: AdmissionEvent.CANCELLED,
        }.get(user.request_event, "")
        yield AdmissionStatus(user, decision, user.request_id, user.requested_at, user.request_event, outcome)


def admission_for(session: Session, user: User | AnonymousUser) -> AdmissionStatus | None:
    if not user.is_authenticated:
        return None
    return next(admission_statuses(session, {int(user.pk)}), None)


def is_admitted(session: Session, user: User | AnonymousUser, decision: str = AdmissionDecision.NONE) -> bool:
    return user.is_authenticated and (is_keeper(session, user.slug) or decision == AdmissionDecision.ADMITTED)


def admission_state(session: Session, user: User, entry: AdmissionStatus | None) -> str:
    return view(session, user, entry).state


# Admission requests and views


def waiting_deadline(session: Session, entry: AdmissionStatus | None, now: datetime) -> datetime | None:
    if (
        entry
        and entry.requested_at
        and entry.request_event == AdmissionEvent.REQUESTED
        and entry.decision in {AdmissionDecision.NONE, AdmissionDecision.REVOKED}
    ):
        deadline = max(session.start, entry.requested_at) + timedelta(minutes=20)
        if deadline > now:
            return deadline
    return None


def admitted_slugs(session: Session) -> set[str]:
    if closure_reason(session):
        return set()
    admitted = {
        status.user.slug for status in admission_statuses(session) if status.decision == AdmissionDecision.ADMITTED
    }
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
            and not is_keeper(session, entry.user.slug)
            and not eligibility_reason(session, entry.user, entry.decision, attendees=attendees)
        ):
            yield entry, deadline


def view(session: Session, user: User, entry: AdmissionStatus | None) -> AdmissionView:
    decision = entry.decision if entry else AdmissionDecision.NONE
    result = AdmissionView(state="not_waiting", request_id=entry.request_id if entry else None)
    if reason := eligibility_reason(session, user, decision):
        result.state = "closed" if reason in {EligibilityReason.CANCELLED, EligibilityReason.ENDED} else "blocked"
        result.reason = reason.value
    elif is_admitted(session, user, decision):
        result.state = "admitted"
    elif entry:
        result.expires_at = waiting_deadline(session, entry, timezone.now())
        if result.expires_at:
            result.state = "waiting"
            result.reason = "requires_reapproval" if decision == AdmissionDecision.REVOKED else None
        else:
            result.reason = entry.request_outcome or (
                "expired" if entry.requested_at else "revoked" if decision == AdmissionDecision.REVOKED else None
            )
    return result


# Decision enforcement and revocation


def remove_revoked(
    session_slug: str,
    keeper: User,
    identity: str,
    reason: RemoveReason,
    request_id: UUID | None = None,
) -> None:
    with transaction.atomic():
        # Serialize removal with re-admission so a stale removal cannot disconnect a newly admitted user.
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper, check_closed=False)
        if request_id is not None:
            current_request(session, request_id)
        if reason == RemoveReason.BAN and identity not in session.room.banned_participants:
            raise TransitionError(ErrorCode.STALE_VERSION, "The ban has changed")
        if is_keeper(session, identity) or identity in admitted_slugs(session):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        from totem.users.models import User

        user = User.objects.filter(slug=identity).first()
        if user is None:
            remove_participant(session_slug, identity, reason=reason)
        else:
            entry = admission_for(session, user)
            state = view(session, user, entry).state
            remove_participant(session_slug, identity, reason=reason, admission_state=state)


def selected_requests(session: Session, ids: set[UUID]) -> list[AdmissionStatus]:
    requested = list(
        SessionAdmission.objects.filter(session=session, request_id__in=ids, request_id__isnull=False)
        .order_by()
        .values_list("request_id", "user_id")
        .distinct()
    )
    owners = {request_id: user_id for request_id, user_id in requested}
    if owners.keys() != ids:
        raise TransitionError(ErrorCode.STALE_REQUEST, "A selected request is no longer current")
    entries = {
        status.request_id: status
        for status in admission_statuses(session, set(owners.values()))
        if status.request_id in ids
    }
    if entries.keys() != ids:
        raise TransitionError(ErrorCode.STALE_REQUEST, "A selected request is no longer current")
    return list(entries.values())


def enforce_decisions(session_slug: str, keeper: User, ids: set[UUID], decision: str) -> None:
    if not ids:
        return
    with transaction.atomic():
        # Hold the lock through LiveKit effects so a newer revocation cannot be overwritten by a stale grant.
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper)
        entries = selected_requests(session, ids)
        if any(entry.decision != decision for entry in entries):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        enforce_permissions(session, entries)


def current_request(session: Session, request_id: UUID, user: User | None = None) -> AdmissionStatus:
    request = SessionAdmission.objects.filter(session=session, request_id=request_id)
    if user is not None:
        request = request.filter(user=user)
    user_id = request.values_list("user_id", flat=True).first()
    entry = next(admission_statuses(session, {int(user_id)}), None) if user_id is not None else None
    if entry is None or entry.request_id != request_id:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current request")
    return entry


def require_waiting(session: Session, entry: AdmissionStatus) -> None:
    if is_keeper(session, entry.user.slug) or waiting_deadline(session, entry, timezone.now()) is None:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This request is no longer waiting")
    require_eligible(session, entry.user, entry.decision)


def approve(session: Session, entries: Iterable[AdmissionStatus], *, actor: str = "") -> set[UUID]:
    entries = [entry for entry in entries if entry.request_id is not None]
    for entry in entries:
        if entry.decision != AdmissionDecision.ADMITTED:
            append_event(session, entry.user, AdmissionEvent.ADMITTED, entry.request_id, actor=actor)
    return {entry.request_id for entry in entries if entry.request_id is not None}


def enforce_permissions(session: Session, entries: Iterable[AdmissionStatus]) -> set[str]:
    """Apply policy from records read under the caller's Session lock."""
    attendees = set(session.attendees.all())
    permissions: dict[str, tuple[bool | None, str]] = {}
    for entry in entries:
        eligible = eligibility_reason(session, entry.user, entry.decision, attendees=attendees) is None
        admitted = eligible and is_admitted(session, entry.user, entry.decision)
        disconnect = not eligible or (not admitted and entry.decision == AdmissionDecision.REVOKED)
        permissions[entry.user.slug] = (
            None if disconnect else admitted,
            admission_state(session, entry.user, entry),
        )
    return apply_participant_permissions(session.slug, permissions)


def append_event(
    session: Session,
    user: User,
    event: str,
    request_id: UUID | None = None,
    actor: str | None = None,
) -> SessionAdmission:
    return SessionAdmission.objects.create(
        session=session, user=user, event=event, request_id=request_id, actor=actor or ""
    )


def revoke(room: Room, user: User, *, actor: str = "") -> bool:
    status = admission_for(room.session, user)
    if status is None or (
        status.decision != AdmissionDecision.BLOCKED
        and (status.decision != AdmissionDecision.REVOKED or status.request_event == AdmissionEvent.REQUESTED)
    ):
        append_event(room.session, user, AdmissionEvent.REVOKED, status.request_id if status else None, actor=actor)
        return True
    return False
