"""Room endpoint support logic that is shared across API operations."""

from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.utils import timezone
from ninja import Status

from totem.spaces.models import Session, Space
from totem.users import analytics
from totem.users.models import User
from totem.users.schemas import PublicUserSchema

from . import admission
from .livekit import (
    get_connected_participants,
    get_room_participants,
    participant_has_access,
    remove_participant,
)
from .models import AdmissionDecision, Room, SessionAdmission
from .schemas import (
    AdmissionEntry,
    AdmissionSnapshot,
    AdmissionView,
    ErrorCode,
    RemoveReason,
    RoomErrorResponse,
    TransitionError,
)
from .state_machine import record_join


def connected_admitted(session: Session) -> set[str]:
    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
        return get_connected_participants(session.slug) or set()
    authorized = admission.admitted_slugs(session)
    return {
        slug
        for slug, participant in get_room_participants(session.slug).items()
        if slug in authorized and participant_has_access(participant)
    }


def get_room_and_require_keeper(user: User, session_slug: str) -> Room | RoomErrorResponse:
    """Load the Room and verify the user is the keeper."""
    room = Room.objects.for_session(session_slug).first()  # type: ignore
    if not room:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found")

    if room.keeper != user.slug:
        return RoomErrorResponse(code=ErrorCode.NOT_KEEPER, message="Only the keeper can perform this action")

    return room


def keeper_livekit_action(user: User, session_slug: str, action: Callable[[], None], *, identity: str | None = None):
    """Verify the user is the keeper, then run a LiveKit call with shared error handling."""
    result = get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    if (
        identity is not None
        and result.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT
        and identity not in connected_admitted(result.session)
    ):
        raise TransitionError(ErrorCode.NOT_IN_ROOM, "Participant is not admitted and connected")
    action()
    return Status(200, None)


def admission_session(session_slug: str, *, lock: bool = False) -> Session:
    sessions = Session.objects.select_related("space__author", "room")
    if lock:
        sessions = sessions.select_for_update(of=("self",), no_key=True)
    session = sessions.filter(slug=session_slug).first()
    if session is None:
        raise TransitionError(ErrorCode.NOT_FOUND, "Session not found")
    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
        raise TransitionError(ErrorCode.NOT_JOINABLE, "Session is not joinable at this time")
    return session


def record_attendance(session: Session, user: User) -> None:
    if record_join(session, user):
        transaction.on_commit(lambda: analytics.event_joined(user, session))


def admission_view(session: Session, user: User, entry: SessionAdmission | None) -> AdmissionView:
    decision = entry.decision if entry else AdmissionDecision.NONE
    view = AdmissionView(state="not_waiting", request_id=entry.request_id if entry else None)
    if reason := admission.eligibility_reason(session, user, decision):
        view.state = (
            "closed"
            if reason in {admission.EligibilityReason.CANCELLED, admission.EligibilityReason.ENDED}
            else "blocked"
        )
        view.reason = reason.value
    elif admission.is_admitted(session, user, decision):
        view.state = "admitted"
    elif entry:
        view.expires_at = admission.waiting_deadline(session, entry, timezone.now())
        if view.expires_at:
            view.state = "waiting"
            view.reason = "requires_reapproval" if decision == AdmissionDecision.REVOKED else None
        else:
            view.reason = entry.request_outcome or (
                "expired" if entry.requested_at else "revoked" if decision == AdmissionDecision.REVOKED else None
            )
    return view


def admission_snapshot(session: Session) -> AdmissionSnapshot:
    waiting = list(admission.waiting_entries(session, timezone.now()))
    blocked = list(
        session.admissions.filter(decision=AdmissionDecision.BLOCKED, request_id__isnull=False)
        .exclude(user__slug=admission.keeper_identity(session))
        .select_related("user")
    )
    prefetch_related_objects(
        [entry.user for entry, _ in waiting] + [entry.user for entry in blocked],
        Prefetch("sessions_joined", queryset=Session.objects.only("id")),
    )
    return AdmissionSnapshot(
        approval_required=session.room.approval_required if getattr(session, "room", None) else True,
        capacity=admission.admission_capacity(session),
        admitted=sorted(admission.reserved_seats(session)),
        waiting=[
            AdmissionEntry(
                user=PublicUserSchema.model_validate(entry.user),
                request_id=entry.request_id,
                requested_at=entry.requested_at,
                expires_at=deadline,
                reason="requires_reapproval" if entry.decision == AdmissionDecision.REVOKED else None,
            )
            for entry, deadline in waiting
            if entry.request_id is not None
        ],
        permanently_declined=[
            AdmissionEntry(user=PublicUserSchema.model_validate(entry.user), request_id=entry.request_id)
            for entry in blocked
            if entry.request_id is not None
        ],
    )


def selected_requests(session: Session, ids: set[UUID]) -> list[SessionAdmission]:
    entries = list(session.admissions.filter(request_id__in=ids).select_related("user").order_by("requested_at", "pk"))
    if len(entries) != len(ids):
        raise TransitionError(ErrorCode.STALE_REQUEST, "A selected request is no longer current")
    return entries


def enforce_decisions(session_slug: str, keeper: User, ids: set[UUID], decision: AdmissionDecision) -> None:
    if not ids:
        return
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        admission.require_keeper(session, keeper)
        entries = selected_requests(session, ids)
        if any(entry.decision != decision for entry in entries):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        admission.enforce_permissions(session, entries)


def disconnect_revoked(
    session_slug: str,
    keeper: User,
    identity: str,
    reason: RemoveReason,
    request_id: UUID | None = None,
) -> None:
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        admission.require_keeper(session, keeper, check_closed=False)
        if request_id is not None:
            admission.current_request(session, request_id)
        if reason == RemoveReason.BAN and identity not in session.room.banned_participants:
            raise TransitionError(ErrorCode.STALE_VERSION, "The ban has changed")
        if admission.is_keeper(session, identity) or identity in admission.admitted_slugs(session):
            raise TransitionError(ErrorCode.STALE_REQUEST, "The admission decision has changed")
        remove_participant(session_slug, identity, reason=reason)
