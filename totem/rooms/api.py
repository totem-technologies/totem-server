"""
Room API endpoints.

This is the composition root — it wires together the state machine,
LiveKit integration, and HTTP concerns. Kept as thin as possible.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status

from totem.spaces.models import Session, Space
from totem.users import analytics
from totem.users.models import User

from . import admission
from .livekit import (
    ACCESS_TOKEN_TTL_SECONDS,
    ENFORCED_MAX_PARTICIPANTS,
    WAITING_CONNECTION_LIMIT,
    LiveKitConfigurationError,
    LiveKitPermissionError,
    create_access_token,
    disable_camera_participant,
    get_connected_participants,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    participant_has_access,
    publish_state,
    remove_participant,
    update_participant_permissions,
    update_participants_permissions,
)
from .models import AdmissionDecision, RequestOutcome, Room, SessionAdmission
from .schemas import (
    AcceptStickEvent,
    AdmissionDecisionInput,
    AdmissionEntry,
    AdmissionErrorResponse,
    AdmissionRequestInput,
    AdmissionSelection,
    AdmissionSettings,
    AdmissionSnapshot,
    AdmissionSyncInput,
    AdmissionSyncResult,
    AdmissionUser,
    AdmissionView,
    BanParticipantEvent,
    EmptyRoomEvent,
    EndRoomEvent,
    ErrorCode,
    EventRequest,
    ForcePassStickEvent,
    JoinResponse,
    RemoveParticipantPayload,
    RemoveReason,
    RoomErrorResponse,
    RoomState,
    RoomStatus,
    StartRoomEvent,
    TransitionError,
)
from .state_machine import apply_event, prune_participant, record_join

router = Router(tags=["rooms"])

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

ERROR_RESPONSES = {
    400: RoomErrorResponse,
    403: RoomErrorResponse,
    404: RoomErrorResponse,
    409: RoomErrorResponse,
    500: RoomErrorResponse,
    503: AdmissionErrorResponse,
    504: AdmissionErrorResponse,
}

logger = logging.getLogger(__name__)


def _connected_admitted(session: Session) -> set[str]:
    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
        return get_connected_participants(session.slug) or set()
    authorized = admission.admitted_slugs(session)
    return {
        slug
        for slug, participant in get_room_participants(session.slug).items()
        if slug in authorized and participant_has_access(participant)
    }


@router.post(
    "/{session_slug}/event",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Submit a state transition event",
    description=(
        "All state mutations go through this endpoint. "
        "The server validates the transition, persists it, "
        "and broadcasts the new state to LiveKit."
    ),
)
def post_event(
    request: HttpRequest,
    session_slug: str,
    body: EventRequest,
):
    user: User = request.user  # type: ignore
    actor = user.slug
    room = Room.objects.for_session(session_slug).first()
    try:
        connected = _connected_admitted(room.session) if room else set()
    except LiveKitPermissionError:
        if not isinstance(body.event, BanParticipantEvent):
            raise
        # Revoking a ban must not depend on a successful presence lookup.
        connected = set()

    try:
        state = apply_event(
            session_slug=session_slug,
            actor=actor,
            event=body.event,
            last_seen_version=body.last_seen_version,
            connected=connected,
        )
    except TransitionError as e:
        return RoomErrorResponse(
            code=e.code,
            message=e.message,
            detail=e.detail,
        ).as_http_response()

    # Side effects outside the DB transaction — best-effort.
    # If these fail, clients will catch up via polling.
    publish_state(session_slug, state)

    match body.event:
        case StartRoomEvent() | ForcePassStickEvent():
            mute_all_participants(session_slug, except_identity=state.current_speaker)
        case AcceptStickEvent():
            mute_all_participants(session_slug, except_identity=actor)
        case EndRoomEvent():
            mute_all_participants(session_slug)
        case BanParticipantEvent(participant_slug=slug):
            banned_user = User.objects.filter(slug=slug).first()
            if banned_user is not None:
                analytics.user_banned_from_room(banned_user, session_slug)
            if room and room.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT:
                with transaction.atomic():
                    session = _admission_session(session_slug, lock=True)
                    admission.require_keeper(session, user, check_closed=False)
                    if slug not in session.room.banned_participants:
                        return RoomErrorResponse(
                            code=ErrorCode.STALE_VERSION, message="The ban has changed"
                        ).as_http_response()
                    remove_participant(session_slug, slug, reason=RemoveReason.BAN)
            else:
                remove_participant(session_slug, slug, reason=RemoveReason.BAN)

    return Status(200, state)


@router.get(
    "/{session_slug}/state",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Get current room state",
    description=(
        "Returns the current state snapshot. Used by clients on reconnect "
        "or as a fallback poll when LiveKit data messages may have been missed. "
    ),
)
def get_state(request: HttpRequest, session_slug: str):
    user: User = request.user  # type: ignore
    room = Room.objects.for_session(session_slug).first()  # type: ignore

    if not room:
        return Status(
            404,
            RoomErrorResponse(
                code=ErrorCode.NOT_FOUND,
                message="Room not found",
            ),
        )

    if not room.session.attendees.filter(slug=user.slug).exists():
        return Status(
            403,
            RoomErrorResponse(
                code=ErrorCode.NOT_IN_ROOM,
                message="You are not an attendee of this session",
            ),
        )

    return Status(200, room.to_state())


@router.post(
    "/{session_slug}/state/reconcile",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Reconcile room state",
    description=(
        "Keeper-only command that reconciles room state with connected "
        "LiveKit participants and broadcasts the resulting state."
    ),
)
def reconcile_room(request: HttpRequest, session_slug: str):
    user: User = request.user  # type: ignore
    result = _get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    connected = _connected_admitted(result.session)
    if not connected:
        return Status(200, result.to_state())

    try:
        state = apply_event(
            session_slug=session_slug,
            actor=user.slug,
            event=EmptyRoomEvent(),
            last_seen_version=None,
            connected=connected,
        )
    except TransitionError as e:
        return RoomErrorResponse(
            code=e.code,
            message=e.message,
            detail=e.detail,
        ).as_http_response()

    # Side effect outside the DB transaction — best-effort.
    publish_state(session_slug, state)
    return Status(200, state)


# ---------------------------------------------------------------------------
# Join / LiveKit management
# ---------------------------------------------------------------------------


@router.post(
    "/{session_slug}/join",
    response={
        200: JoinResponse,
        **ERROR_RESPONSES,
        403: RoomErrorResponse | AdmissionErrorResponse,
        409: AdmissionErrorResponse,
    },
    summary="Join a session room",
    description="Returns a LiveKit access token. Creates the Room if needed.",
)
def join_room(
    request: HttpRequest,
    session_slug: str,
    restart_after: UUID | None = None,
):
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = (
            Session.objects.select_related("space", "room")
            .select_for_update(of=("self",), no_key=True)
            .filter(slug=session_slug)
            .first()
        )
        if not session:
            return Status(404, RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Session not found"))
        if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
            return RoomErrorResponse(
                code=ErrorCode.NOT_JOINABLE, message="Session is not joinable at this time"
            ).as_http_response()

        entry = admission.admission_for(session, user) or SessionAdmission(session=session, user=user)
        reason = admission.eligibility_reason(session, user, entry.decision)
        if reason == "banned":
            return RoomErrorResponse(
                code=ErrorCode.BANNED, message="You have been banned from this session"
            ).as_http_response()
        if reason == "ended" and getattr(session, "room", None) and session.room.status == RoomStatus.ENDED:
            return RoomErrorResponse(
                code=ErrorCode.ROOM_ALREADY_ENDED, message="This session has ended"
            ).as_http_response()
        if reason == "permanently_declined":
            admission.require_eligible(session, user, entry.decision)
        if reason or not session.can_join(user):
            return RoomErrorResponse(
                code=ErrorCode.NOT_JOINABLE, message="Session is not joinable at this time", detail=reason
            ).as_http_response()

        now = timezone.now()
        admitted = admission.is_admitted(session, user, entry.decision)
        deadline = admission.waiting_deadline(session, entry, now)
        stale = restart_after is not None if deadline else entry.request_id != restart_after
        if not admitted and stale:
            raise admission.AdmissionError(
                "stale_request", "Read your current admission before starting another request"
            )

        try:
            connected = get_room_participants(session_slug)
            if now > session.end() and not admission.is_keeper(session, user.slug):
                authorized = admission.admitted_slugs(session)
                if not any(slug in authorized and participant_has_access(info) for slug, info in connected.items()):
                    return RoomErrorResponse(
                        code=ErrorCode.NOT_JOINABLE, message="This session has ended"
                    ).as_http_response()
            if admission.closure_reason(session):
                return RoomErrorResponse(
                    code=ErrorCode.NOT_JOINABLE, message="This session has ended"
                ).as_http_response()
            if not admitted and deadline is not None and deadline <= timezone.now():
                raise admission.AdmissionError("stale_request", "This request has expired")
            room = Room.objects.get_or_create_for_session(session)
            session.room = room
            if not admitted:
                if deadline is None:
                    entry.request_id, entry.requested_at, entry.request_outcome = uuid4(), now, ""
                if admission.can_auto_admit(room, entry) and admission.has_admission_capacity(session):
                    entry.decision = AdmissionDecision.ADMITTED
                    admitted = True
                entry.save()
            # Include tokens issued but not yet used in the physical connection budget.
            issued = session.admissions.filter(
                last_token_issued_at__gt=now - timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)
            ).values_list("user__slug", flat=True)
            occupied = set(connected).union(issued)
            error = None
            if len(occupied | {room.keeper, user.slug}) > ENFORCED_MAX_PARTICIPANTS and user.slug not in occupied:
                error = admission.AdmissionError("room_full", "LiveKit connection capacity is full")
            elif (
                not admitted
                and user.slug not in occupied
                and len(occupied - admission.reserved_seats(session)) >= WAITING_CONNECTION_LIMIT
            ):
                error = admission.AdmissionError("waiting_full", "Waiting connections are full; your request is queued")
            if error is None:
                token = create_access_token(user, session.slug, admitted=admitted)
                entry.last_token_issued_at = timezone.now()
                entry.save()
                response = JoinResponse(
                    token=token,
                    is_already_present=user.slug in connected,
                    admission=_admission_view(session, user, entry),
                )
        except LiveKitConfigurationError:
            logger.exception("LiveKit not configured")
            transaction.set_rollback(True)
            return RoomErrorResponse(
                code=ErrorCode.LIVEKIT_ERROR, message="LiveKit service is not properly configured"
            ).as_http_response()

    if error is not None:
        raise error
    if admitted and (participant := connected.get(user.slug)) is not None and participant_has_access(participant):
        try:
            _record_attendance(session, user)
        except TransitionError as e:
            return RoomErrorResponse(code=e.code, message=e.message, detail=e.detail).as_http_response()
    return Status(200, response)


def _get_room_and_require_keeper(user: User, session_slug: str) -> Room | RoomErrorResponse:
    """Helper: load the Room and verify the user is the keeper. Returns Room or ErrorResponse tuple."""
    room = Room.objects.for_session(session_slug).first()  # type: ignore
    if not room:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found")

    if room.keeper != user.slug:
        return RoomErrorResponse(code=ErrorCode.NOT_KEEPER, message="Only the keeper can perform this action")

    return room


def _keeper_livekit_action(user: User, session_slug: str, action: Callable[[], None], *, identity: str | None = None):
    """Helper: verify the user is the keeper, then run a LiveKit call with shared error handling."""
    result = _get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    try:
        if (
            identity is not None
            and result.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT
            and identity not in _connected_admitted(result.session)
        ):
            return RoomErrorResponse(
                code=ErrorCode.NOT_IN_ROOM, message="Participant is not admitted and connected"
            ).as_http_response()
        action()
    except LiveKitConfigurationError:
        return RoomErrorResponse(
            code=ErrorCode.LIVEKIT_ERROR, message="LiveKit service is not properly configured"
        ).as_http_response()

    return Status(200, None)


@router.post(
    "/{session_slug}/mute/{participant_identity}",
    response={200: None, **ERROR_RESPONSES},
    summary="Mute a participant",
    description="Keeper mutes a specific participant's audio.",
)
def mute(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
):
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        user, session_slug, lambda: mute_participant(session_slug, participant_identity), identity=participant_identity
    )


@router.post(
    "/{session_slug}/disable-camera/{participant_identity}",
    response={200: None, **ERROR_RESPONSES},
    summary="Disable a participant's camera",
    description="Keeper disables a specific participant's camera.",
)
def disable_camera(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
):
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        user,
        session_slug,
        lambda: disable_camera_participant(session_slug, participant_identity),
        identity=participant_identity,
    )


@router.post(
    "/{session_slug}/mute-all",
    response={200: None, **ERROR_RESPONSES},
    summary="Mute all participants",
    description="Keeper mutes everyone except themselves.",
)
def mute_all(
    request: HttpRequest,
    session_slug: str,
):
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        user, session_slug, lambda: mute_all_participants(session_slug, except_identity=user.slug)
    )


@router.post(
    "/{session_slug}/remove/{participant_identity}",
    response={200: RemoveParticipantPayload, **ERROR_RESPONSES, 409: AdmissionErrorResponse},
    summary="Remove a participant",
    description="Emits a remove event to a specific participant",
)
def remove(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
    request_id: UUID | None = None,
):
    user: User = request.user  # type: ignore
    result = _get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    if participant_identity == user.slug:
        return RoomErrorResponse(
            code=ErrorCode.INVALID_TRANSITION,
            message="Cannot remove yourself from the room",
        ).as_http_response()

    removed_user = User.objects.filter(slug=participant_identity).first()
    try:
        if result.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT:
            with transaction.atomic():
                session = _admission_session(session_slug, lock=True)
                admission.require_keeper(session, user, check_closed=False)
                room = session.room
                if not room:
                    return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found").as_http_response()
                if request_id is not None:
                    entry = admission.current_request(session, request_id)
                    if entry.user.slug != participant_identity:
                        raise admission.AdmissionError("stale_request", "The participant has a newer entry request")
                if removed_user is not None:
                    admission.revoke(room, removed_user)
                before = room.to_state()
                if reason == RemoveReason.BAN and participant_identity not in room.banned_participants:
                    room.banned_participants.append(participant_identity)
                prune_participant(room, participant_identity, actor=user.slug, state_before=before)
            with transaction.atomic():
                session = _admission_session(session_slug, lock=True)
                admission.require_keeper(session, user, check_closed=False)
                if request_id is not None:
                    admission.current_request(session, request_id)
                if admission.is_keeper(
                    session, participant_identity
                ) or participant_identity in admission.admitted_slugs(session):
                    raise admission.AdmissionError("decision_changed", "The admission decision has changed")
                remove_participant(session_slug, participant_identity, reason=reason)
        else:
            remove_participant(session_slug, participant_identity, reason=reason)
    except LiveKitConfigurationError:
        return RoomErrorResponse(
            code=ErrorCode.LIVEKIT_ERROR, message="LiveKit service is not properly configured"
        ).as_http_response()

    if removed_user:
        analytics.user_removed_from_room(removed_user, session_slug)

    return Status(200, RemoveParticipantPayload(identity=participant_identity, reason=reason))


# ---------------------------------------------------------------------------
# Participant admission
# ---------------------------------------------------------------------------

ADMISSION_ERRORS = {**dict.fromkeys((403, 404, 409, 503, 504), AdmissionErrorResponse), 500: RoomErrorResponse}


def _admission_session(session_slug: str, *, lock: bool = False) -> Session:
    sessions = Session.objects.select_related("space__author", "room")
    if lock:
        sessions = sessions.select_for_update(of=("self",), no_key=True)
    session = sessions.filter(slug=session_slug).first()
    if session is None:
        raise admission.AdmissionError("not_found", "Session not found", 404)
    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
        raise admission.AdmissionError("not_joinable", "This session does not use LiveKit", 403)
    return session


def _record_attendance(session: Session, user: User) -> None:
    if record_join(session, user):
        transaction.on_commit(lambda: analytics.event_joined(user, session))


def _admission_view(session: Session, user: User, entry: SessionAdmission | None) -> AdmissionView:
    decision = entry.decision if entry else AdmissionDecision.NONE
    view = AdmissionView(state="not_waiting", request_id=entry.request_id if entry else None)
    if reason := admission.eligibility_reason(session, user, decision):
        view.state = "closed" if reason in {"cancelled", "ended"} else "blocked"
        view.reason = reason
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


def _admission_snapshot(session: Session) -> AdmissionSnapshot:
    return AdmissionSnapshot(
        approval_required=session.room.approval_required if getattr(session, "room", None) else True,
        capacity=admission.admission_capacity(session),
        admitted=sorted(admission.reserved_seats(session)),
        waiting=[
            AdmissionEntry(
                user=AdmissionUser.model_validate(entry.user),
                request_id=entry.request_id,
                requested_at=entry.requested_at,
                expires_at=deadline,
                reason="requires_reapproval" if entry.decision == AdmissionDecision.REVOKED else None,
            )
            for entry, deadline in admission.waiting_entries(session, timezone.now())
            if entry.request_id is not None
        ],
        permanently_declined=[
            AdmissionEntry(user=AdmissionUser.model_validate(entry.user), request_id=entry.request_id)
            for entry in session.admissions.filter(decision=AdmissionDecision.BLOCKED).select_related("user")
            if entry.request_id is not None and not admission.is_keeper(session, entry.user.slug)
        ],
    )


@router.get("/{session_slug}/admission/me", response={200: AdmissionView, **ADMISSION_ERRORS})
def get_my_admission(request: HttpRequest, session_slug: str) -> AdmissionView:
    user: User = request.user  # type: ignore
    session = _admission_session(session_slug)
    return _admission_view(session, user, admission.admission_for(session, user))


@router.get("/{session_slug}/admission", response={200: AdmissionSnapshot, **ADMISSION_ERRORS})
def get_admission(request: HttpRequest, session_slug: str) -> AdmissionSnapshot:
    user: User = request.user  # type: ignore
    session = _admission_session(session_slug)
    admission.require_keeper(session, user)
    return _admission_snapshot(session)


def _sync_selected(session_slug: str, keeper: User, selection: set[UUID]) -> AdmissionSnapshot:
    # A timed-out batch may have committed; only reapply current grants for the same IDs.
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, keeper)
        if selection:
            authorized = admission.admitted_slugs(session)
            identities = session.admissions.filter(
                request_id__in=selection, decision=AdmissionDecision.ADMITTED, user__slug__in=authorized
            ).values_list("user__slug", flat=True)
            update_participants_permissions(session_slug, list(identities))
        return _admission_snapshot(session)


@router.patch("/{session_slug}/admission/settings", response={200: AdmissionSnapshot, **ADMISSION_ERRORS})
def update_settings(request: HttpRequest, session_slug: str, body: AdmissionSettings) -> AdmissionSnapshot:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        room = Room.objects.get_or_create_for_session(session)
        session.room = room
        turning_off = room.approval_required and not body.approval_required
        if room.approval_required != body.approval_required:
            room.approval_required = body.approval_required
            room.save(update_fields=["approval_required", "date_modified"])
        selected = admission.admit_waiting(session) if turning_off else set()
        if not selected:
            return _admission_snapshot(session)
    return _sync_selected(session_slug, user, selected)


@router.post("/{session_slug}/admission/admit-all", response={200: AdmissionSnapshot, **ADMISSION_ERRORS})
def admit_all(request: HttpRequest, session_slug: str, body: AdmissionSelection) -> AdmissionSnapshot:
    user: User = request.user  # type: ignore
    selected = set(body.request_ids)
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        admission.admit_waiting(session, selected)
    return _sync_selected(session_slug, user, selected)


@router.post(
    "/{session_slug}/admission/entries/{request_id}/decision", response={200: AdmissionView, **ADMISSION_ERRORS}
)
def decide(request: HttpRequest, session_slug: str, request_id: UUID, body: AdmissionDecisionInput) -> AdmissionView:
    user: User = request.user  # type: ignore
    approving = body.decision == "approve"
    permanent = body.decision == "permanently_decline"
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        entry = admission.current_request(session, request_id)
        if not (
            approving
            and entry.decision == AdmissionDecision.ADMITTED
            or permanent
            and entry.decision == AdmissionDecision.BLOCKED
        ):
            admission.require_waiting(session, entry)
            if approving:
                if not admission.has_admission_capacity(session):
                    raise admission.AdmissionError("admission_full", "The session has no unreserved admission seats")
                entry.decision = AdmissionDecision.ADMITTED
            else:
                if permanent:
                    entry.decision = AdmissionDecision.BLOCKED
                entry.request_outcome = RequestOutcome.DECLINED
            entry.save(update_fields=["decision", "request_outcome", "date_modified"])
        if not approving and not permanent:
            return _admission_view(session, entry.user, entry)

    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        entry = admission.current_request(session, request_id)
        if approving and entry.decision == AdmissionDecision.ADMITTED:
            admission.require_eligible(session, entry.user, entry.decision)
            update_participant_permissions(session_slug, entry.user.slug, admitted=True)
        elif (
            permanent
            and entry.decision == AdmissionDecision.BLOCKED
            and not admission.is_keeper(session, entry.user.slug)
        ):
            remove_participant(session_slug, entry.user.slug)
        else:
            raise admission.AdmissionError("decision_changed", "The admission decision changed; reload before retrying")
        return _admission_view(session, entry.user, entry)


@router.delete("/{session_slug}/admission/entries/{request_id}", response={200: AdmissionView, **ADMISSION_ERRORS})
def cancel(request: HttpRequest, session_slug: str, request_id: UUID) -> AdmissionView:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        entry = admission.current_request(session, request_id, user)
        if entry.request_outcome != RequestOutcome.CANCELLED:
            admission.require_waiting(session, entry)
            entry.request_outcome = RequestOutcome.CANCELLED
            entry.save(update_fields=["request_outcome", "date_modified"])
        return _admission_view(session, user, entry)


@router.post("/{session_slug}/admission/{identity}/allow", response={200: AdmissionView, **ADMISSION_ERRORS})
def allow(request: HttpRequest, session_slug: str, identity: str, body: AdmissionRequestInput) -> AdmissionView:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        entry = admission.current_request(session, body.request_id)
        if entry.user.slug != identity or entry.decision != AdmissionDecision.BLOCKED:
            raise admission.AdmissionError("stale_request", "This participant is no longer permanently declined")
        entry.decision = AdmissionDecision.NONE
        entry.save(update_fields=["decision", "date_modified"])
        return _admission_view(session, entry.user, entry)


@router.post("/{session_slug}/admission/sync", response={200: AdmissionSyncResult, **ADMISSION_ERRORS})
def sync(request: HttpRequest, session_slug: str, body: AdmissionSyncInput | None = None) -> AdmissionSyncResult:
    actor: User = request.user  # type: ignore
    target = User.objects.filter(slug=body.identity).first() if body and body.identity else actor
    if target is None:
        raise admission.AdmissionError("not_found", "Participant not found", 404)
    with transaction.atomic():
        session = _admission_session(session_slug, lock=True)
        if target != actor:
            admission.require_keeper(session, actor, check_closed=False)
        entry = admission.admission_for(session, target)
        decision = entry.decision if entry else AdmissionDecision.NONE
        reason = admission.eligibility_reason(session, target, decision)
        admitted = not reason and admission.is_admitted(session, target, decision)
        if target == actor and not admitted:
            raise admission.AdmissionError(reason or "not_admitted", "No current admission to synchronize", 403)
        if reason or (decision == AdmissionDecision.REVOKED and not admitted):
            remove_participant(session_slug, target.slug)
            return AdmissionSyncResult(enforcement="applied")
        applied = update_participant_permissions(session_slug, target.slug, admitted=admitted)
    if applied and admitted and target == actor:
        present = get_room_participants(session_slug).get(actor.slug)
        if present is not None and participant_has_access(present):
            try:
                _record_attendance(session, actor)
            except TransitionError as exc:
                raise admission.AdmissionError("decision_changed", str(exc)) from exc
    return AdmissionSyncResult(enforcement="applied" if applied else "not_connected")
