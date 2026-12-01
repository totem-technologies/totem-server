"""Durable admission policy. Writes are serialized by the existing Session lock."""

from __future__ import annotations

from collections.abc import Collection, Iterable, Iterator
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.utils import timezone

from .livekit import (
    ACCESS_TOKEN_TTL_SECONDS,
    ENFORCED_MAX_PARTICIPANTS,
    MAX_PARTICIPANTS,
    WAITING_CONNECTION_LIMIT,
    apply_participant_permissions,
)
from .models import AdmissionDecision, Room, SessionAdmission
from .schemas import ErrorCode, RoomStatus, TransitionError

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


def require_keeper(session: Session, user: User, *, check_closed: bool = True) -> None:
    if not is_keeper(session, user.slug):
        raise TransitionError(ErrorCode.NOT_KEEPER, "Only the current Keeper may perform this action")
    require_eligible(session, user, check_closed=check_closed)


def admission_for(session: Session, user: User | AnonymousUser) -> SessionAdmission | None:
    if not user.is_authenticated:
        return None
    prefetched: list[SessionAdmission] | None = getattr(session, "join_admissions", None)
    if prefetched is not None:
        return next((entry for entry in prefetched if entry.user_id == user.pk), None)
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


def revoke(room: Room, user: User) -> None:
    entry, _ = room.session.admissions.get_or_create(user=user)
    if entry.decision != AdmissionDecision.BLOCKED:
        entry.decision = AdmissionDecision.REVOKED
    entry.request_id = entry.request_id or uuid4()
    entry.requested_at = None
    entry.request_outcome = ""
    entry.save(update_fields=["decision", "request_id", "requested_at", "request_outcome", "date_modified"])
