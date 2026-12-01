from __future__ import annotations

from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from django.utils import timezone

from ..livekit import MAX_PARTICIPANTS
from ..models import AdmissionDecision, Room, SessionAdmission
from ..schemas import RoomStatus

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser

    from totem.users.models import User


def closure_reason(room: Room) -> str | None:
    if room.session.cancelled:
        return "cancelled"
    if room.status == RoomStatus.ENDED or room.session.ended(room=room):
        return "ended"
    return None


def room_closed(room: Room) -> bool:
    return closure_reason(room) is not None


def is_keeper(room: Room, identity: str) -> bool:
    return room.keeper == identity


def eligibility_reason(
    room: Room,
    user: User | AnonymousUser,
    decision: str = AdmissionDecision.NONE,
    *,
    attendees: Collection[User] | None = None,
    check_closed: bool = True,
) -> str | None:
    if check_closed and (reason := closure_reason(room)):
        return reason
    if not user.is_authenticated or not user.is_active:
        return "not_eligible"
    if user.slug in room.banned_participants:
        return "banned"
    if decision == AdmissionDecision.BLOCKED and not is_keeper(room, user.slug):
        return "permanently_declined"
    if not (
        user in attendees
        if attendees is not None
        else room.session.attendees.filter(pk=user.pk, is_active=True).exists()
    ):
        return "not_eligible"
    return None


def is_admitted(room: Room, user: User | AnonymousUser, decision: str = AdmissionDecision.NONE) -> bool:
    return (user.is_authenticated and is_keeper(room, user.slug)) or decision == AdmissionDecision.ADMITTED


def request_deadline(room: Room, requested_at: datetime) -> datetime:
    return max(room.session.start, requested_at) + timedelta(minutes=20)


def request_expired(room: Room, admission: SessionAdmission, now: datetime) -> bool:
    return admission.requested_at is not None and request_deadline(room, admission.requested_at) <= now


def waiting_deadline(room: Room, admission: SessionAdmission | None, now: datetime) -> datetime | None:
    if (
        admission is not None
        and admission.requested_at is not None
        and admission.decision in {AdmissionDecision.NONE, AdmissionDecision.REVOKED}
        and not admission.request_outcome
        and not request_expired(room, admission, now)
    ):
        return request_deadline(room, admission.requested_at)
    return None


def can_request_entry(
    room: Room, user: User, decision: str, now: datetime, *, pending_deadline: datetime | None = None
) -> bool:
    opens, closes = room.session.join_window(user, room=room, decision=decision, pending_deadline=pending_deadline)
    return opens < now and (closes is None or now < closes)


def admission_capacity(room: Room) -> int:
    return min(max(room.session.seats, 1), MAX_PARTICIPANTS)


def has_admission_capacity(room: Room, occupied: int) -> bool:
    return occupied < admission_capacity(room)


def can_auto_admit(room: Room, decision: str) -> bool:
    return not room.approval_required and decision == AdmissionDecision.NONE


AdmissionState = Literal["not_waiting", "waiting", "admitted", "blocked", "closed"]


def entry_state(room: Room, user: User, admission: SessionAdmission | None) -> tuple[AdmissionState, str | None]:
    decision = admission.decision if admission else AdmissionDecision.NONE
    if reason := eligibility_reason(room, user, decision):
        return ("closed" if reason in {"ended", "cancelled"} else "blocked"), reason
    if is_admitted(room, user, decision):
        return "admitted", None
    if admission:
        if admission.request_outcome:
            return "not_waiting", admission.request_outcome
        now = timezone.now()
        if waiting_deadline(room, admission, now) is not None:
            return "waiting", "requires_reapproval" if decision == AdmissionDecision.REVOKED else None
        if request_expired(room, admission, now):
            return "not_waiting", "expired"
        if decision == AdmissionDecision.REVOKED:
            return "not_waiting", "revoked"
    return "not_waiting", None
