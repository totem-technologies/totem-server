"""Durable admission policy. Writes are serialized by the existing Session lock."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from django.utils import timezone

from .livekit import MAX_PARTICIPANTS
from .models import AdmissionDecision, Room, SessionAdmission
from .schemas import RoomStatus

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from totem.spaces.models import Session
    from totem.users.models import User


class AdmissionError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


def closure_reason(session: Session) -> str | None:
    if session.cancelled:
        return "cancelled"
    room = getattr(session, "room", None)
    if (room and room.status == RoomStatus.ENDED) or session.ended():
        return "ended"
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
) -> str | None:
    if check_closed and (reason := closure_reason(session)):
        return reason
    if not user.is_authenticated or not user.is_active:
        return "not_eligible"
    room = getattr(session, "room", None)
    if room and user.slug in room.banned_participants:
        return "banned"
    if decision == AdmissionDecision.BLOCKED and not is_keeper(session, user.slug):
        return "permanently_declined"
    if user not in (session.attendees.all() if attendees is None else attendees):
        return "not_eligible"
    return None


def require_eligible(
    session: Session, user: User, decision: str = AdmissionDecision.NONE, *, check_closed: bool = True
) -> None:
    if reason := eligibility_reason(session, user, decision, check_closed=check_closed):
        messages = {
            "not_eligible": "An active RSVP is required",
            "banned": "You have been banned from this session",
            "permanently_declined": "Admission has been permanently declined",
            "ended": "The session has ended",
            "cancelled": "The session has been cancelled",
        }
        raise AdmissionError(reason, messages[reason], 403)


def require_keeper(session: Session, user: User, *, check_closed: bool = True) -> None:
    if not is_keeper(session, user.slug):
        raise AdmissionError("not_keeper", "Only the current Keeper may perform this action", 403)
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
        and entry.decision
        in (
            AdmissionDecision.NONE,
            AdmissionDecision.REVOKED,
        )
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


def has_admission_capacity(session: Session) -> bool:
    return len(reserved_seats(session)) < admission_capacity(session)


def can_auto_admit(room: Room, entry: SessionAdmission) -> bool:
    return not room.approval_required and entry.decision == AdmissionDecision.NONE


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
        raise AdmissionError("stale_request", "This is no longer the current request")
    return entry


def require_waiting(session: Session, entry: SessionAdmission) -> None:
    if is_keeper(session, entry.user.slug) or waiting_deadline(session, entry, timezone.now()) is None:
        raise AdmissionError("stale_request", "This request is no longer waiting")
    require_eligible(session, entry.user, entry.decision)


def admit_waiting(session: Session, selected: set[UUID] | None = None) -> set[UUID]:
    """Admit FIFO. Only an explicit selection can override a revocation."""
    remaining = admission_capacity(session) - len(reserved_seats(session))
    approved = set()
    for entry, _ in waiting_entries(session, timezone.now()):
        if remaining <= 0:
            break
        if entry.request_id is None or (
            entry.request_id not in selected if selected is not None else entry.decision == AdmissionDecision.REVOKED
        ):
            continue
        entry.decision = AdmissionDecision.ADMITTED
        entry.save(update_fields=["decision", "date_modified"])
        approved.add(entry.request_id)
        remaining -= 1
    return approved


def revoke(room: Room, user: User) -> None:
    entry, _ = room.session.admissions.get_or_create(user=user)
    if entry.decision != AdmissionDecision.BLOCKED:
        entry.decision = AdmissionDecision.REVOKED
    entry.request_id = entry.request_id or uuid4()
    entry.requested_at = None
    entry.request_outcome = ""
    entry.save(update_fields=["decision", "request_id", "requested_at", "request_outcome", "date_modified"])
