"""Durable admission policy. Writes are serialized by the existing Session lock."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from datetime import datetime, timedelta
from enum import StrEnum
from functools import partial
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from .livekit import (
    ACCESS_TOKEN_TTL_SECONDS,
    ENFORCED_MAX_PARTICIPANTS,
    MAX_PARTICIPANTS,
    WAITING_CONNECTION_LIMIT,
    apply_participant_permissions,
    get_connected_participants,
    get_room_participants,
    participant_has_access,
    publish_admission_change,
    remove_participant,
)
from .models import AdmissionDecision, Room, SessionAdmission
from .schemas import (
    AdmissionView,
    ErrorCode,
    RemoveReason,
    RoomStatus,
    TransitionError,
)

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from totem.spaces.models import Session
    from totem.users.models import User


class EligibilityReason(StrEnum):
    CANCELLED = "cancelled"
    ENDED = "ended"
    NOT_ELIGIBLE = "not_eligible"
    BANNED = "banned"
    PERMANENTLY_DECLINED = "permanently_declined"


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


def notify_changed(session: Session) -> None:
    transaction.on_commit(partial(publish_admission_change, session.slug))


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
    room = getattr(session, "room", None)
    if room and user.slug in room.banned_participants:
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


def admission_for(session: Session, user: User | AnonymousUser) -> SessionAdmission | None:
    if not user.is_authenticated:
        return None

    return session.admissions.filter(user=user).first()


def is_admitted(session: Session, user: User | AnonymousUser, decision: str = AdmissionDecision.NONE) -> bool:
    return user.is_authenticated and (is_keeper(session, user.slug) or decision == AdmissionDecision.ADMITTED)


def waiting_deadline(session: Session, entry: SessionAdmission | None, now: datetime) -> datetime | None:
    if (
        entry
        and entry.requested_at
        and not entry.request_outcome
        and entry.decision in {AdmissionDecision.NONE, AdmissionDecision.REVOKED}
    ):
        deadline = max(session.start, entry.requested_at) + timedelta(minutes=20)
        if deadline > now:
            return deadline
    return None


def admission_capacity(session: Session) -> int:
    return min(max(session.seats, 1), MAX_PARTICIPANTS)


def reserved_seats(session: Session) -> set[str]:
    return {keeper_identity(session)} | set(
        session.admissions.filter(decision=AdmissionDecision.ADMITTED).values_list("user__slug", flat=True)
    )


def remaining_seats(session: Session) -> int:
    return max(0, admission_capacity(session) - len(reserved_seats(session)))


def connection_limit(session: Session, slug: str, connected: Collection[str], *, admitted: bool) -> ErrorCode | None:
    # Reserve space for signed tokens that have not made it to LiveKit yet.
    recent = timezone.now() - timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)
    occupied = set(connected).union(
        session.admissions.filter(last_token_issued_at__gt=recent).values_list("user__slug", flat=True)
    )
    if slug not in occupied:
        if len(occupied | {keeper_identity(session), slug}) > ENFORCED_MAX_PARTICIPANTS:
            return ErrorCode.ROOM_FULL
        if not admitted and len(occupied - reserved_seats(session)) >= WAITING_CONNECTION_LIMIT:
            return ErrorCode.WAITING_FULL
    return None


def admitted_slugs(session: Session) -> set[str]:
    if closure_reason(session):
        return set()
    attendees = set(session.attendees.all())
    seats = reserved_seats(session)
    return {
        user.slug
        for user in attendees
        if user.slug in seats and not eligibility_reason(session, user, attendees=attendees, check_closed=False)
    }


def waiting_entries(session: Session, now: datetime) -> Iterator[tuple[SessionAdmission, datetime]]:
    attendees = set(session.attendees.all())
    for entry in (
        session.admissions.filter(
            requested_at__isnull=False,
            request_outcome="",
            decision__in=(AdmissionDecision.NONE, AdmissionDecision.REVOKED),
        )
        .select_related("user")
        .order_by("requested_at", "pk")
    ):
        deadline = waiting_deadline(session, entry, now)
        if (
            deadline
            and not is_keeper(session, entry.user.slug)
            and not eligibility_reason(session, entry.user, entry.decision, attendees=attendees)
        ):
            yield entry, deadline


def view(session: Session, user: User, entry: SessionAdmission | None) -> AdmissionView:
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


def remove_revoked(
    session_slug: str,
    keeper: User,
    identity: str,
    reason: RemoveReason,
    request_id: UUID | None = None,
) -> None:
    with transaction.atomic():
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper, check_closed=False)
        if request_id is not None:
            current_request(session, request_id)
        if reason == RemoveReason.BAN and identity not in session.room.banned_participants:
            raise TransitionError(ErrorCode.STALE_VERSION, "The ban has changed")
        if is_keeper(session, identity) or identity in admitted_slugs(session):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        remove_participant(session_slug, identity, reason=reason)


def selected_requests(session: Session, ids: set[UUID]) -> list[SessionAdmission]:
    entries = list(session.admissions.filter(request_id__in=ids).select_related("user").order_by("requested_at", "pk"))
    if len(entries) != len(ids):
        raise TransitionError(ErrorCode.STALE_REQUEST, "A selected request is no longer current")
    return entries


def enforce_decisions(session_slug: str, keeper: User, ids: set[UUID], decision: str) -> None:
    if not ids:
        return
    with transaction.atomic():
        session = get_session(session_slug, lock=True)
        require_keeper(session, keeper)
        entries = selected_requests(session, ids)
        if any(entry.decision != decision for entry in entries):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        enforce_permissions(session, entries)


def current_request(session: Session, request_id: UUID, user: User | None = None) -> SessionAdmission:
    entries = session.admissions.filter(request_id=request_id)
    if user is not None:
        entries = entries.filter(user=user)
    entry = entries.select_related("user").first()
    if entry is None:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current request")
    return entry


def require_waiting(session: Session, entry: SessionAdmission) -> None:
    if is_keeper(session, entry.user.slug) or waiting_deadline(session, entry, timezone.now()) is None:
        raise TransitionError(ErrorCode.STALE_REQUEST, "This request is no longer waiting")
    require_eligible(session, entry.user, entry.decision)


def approve(session: Session, entries: Iterable[SessionAdmission]) -> set[UUID]:
    entries = [entry for entry in entries if entry.request_id is not None]
    existing = [entry for entry in entries if entry.decision == AdmissionDecision.ADMITTED]
    pending = [entry for entry in entries if entry.decision != AdmissionDecision.ADMITTED][: remaining_seats(session)]
    if pending:
        session.admissions.filter(pk__in=[entry.pk for entry in pending]).update(
            decision=AdmissionDecision.ADMITTED, date_modified=timezone.now()
        )
    return {entry.request_id for entry in existing + pending if entry.request_id is not None}


def enforce_permissions(session: Session, entries: Iterable[SessionAdmission]) -> set[str]:
    """Apply policy from records read under the caller's Session lock."""
    attendees = set(session.attendees.all())
    permissions: dict[str, bool | None] = {}
    for entry in entries:
        eligible = eligibility_reason(session, entry.user, entry.decision, attendees=attendees) is None
        admitted = eligible and is_admitted(session, entry.user, entry.decision)
        disconnect = not eligible or (not admitted and entry.decision == AdmissionDecision.REVOKED)
        permissions[entry.user.slug] = None if disconnect else admitted
    return apply_participant_permissions(session.slug, permissions)


def revoke(room: Room, user: User) -> bool:
    entry, created = room.session.admissions.get_or_create(user=user)
    previous = (entry.decision, entry.request_id, entry.requested_at, entry.request_outcome)
    if entry.decision != AdmissionDecision.BLOCKED:
        entry.decision = AdmissionDecision.REVOKED
    entry.request_id = entry.request_id or uuid4()
    entry.requested_at = None
    entry.request_outcome = ""
    changed = created or previous != (entry.decision, entry.request_id, entry.requested_at, entry.request_outcome)
    if changed:
        entry.save(update_fields=["decision", "request_id", "requested_at", "request_outcome", "date_modified"])
    return changed
