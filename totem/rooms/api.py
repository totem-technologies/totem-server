"""
Room API endpoints.

This is the composition root — it wires together the state machine,
LiveKit integration, and HTTP concerns. Kept as thin as possible.
"""

from __future__ import annotations

from uuid import UUID, uuid4

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status

from totem.spaces.models import Space
from totem.users import analytics
from totem.users.models import User
from totem.users.schemas import PublicUserSchema

from . import admission
from .livekit import (
    LiveKitConfigurationError,
    LiveKitPermissionError,
    create_access_token,
    disable_camera_participant,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    participant_has_access,
    publish_state,
    remove_participant,
)
from .models import AdmissionDecision, RequestOutcome, Room, SessionAdmission
from .schemas import (
    AcceptStickEvent,
    AdmissionDecisionInput,
    AdmissionEntry,
    AdmissionSnapshot,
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
from .services import (
    admission_session,
    admission_snapshot,
    admission_view,
    connected_admitted,
    disconnect_revoked,
    enforce_decisions,
    get_room_and_require_keeper,
    keeper_livekit_action,
    record_attendance,
    selected_requests,
)
from .state_machine import apply_event, prune_participant

AdmissionEntry.model_rebuild(_types_namespace={"PublicUserSchema": PublicUserSchema})
AdmissionSnapshot.model_rebuild()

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
    503: RoomErrorResponse,
    504: RoomErrorResponse,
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
        connected = connected_admitted(room.session) if room else set()
    except (LiveKitConfigurationError, LiveKitPermissionError):
        if not isinstance(body.event, BanParticipantEvent):
            raise
        # Revoking a ban must not depend on a successful presence lookup.
        connected = set()

    state = apply_event(session_slug, actor, body.event, body.last_seen_version, connected)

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
                disconnect_revoked(session_slug, user, slug, RemoveReason.BAN)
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
    result = get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    connected = connected_admitted(result.session)
    if not connected:
        return Status(200, result.to_state())

    state = apply_event(session_slug, user.slug, EmptyRoomEvent(), None, connected)

    # Side effect outside the DB transaction — best-effort.
    publish_state(session_slug, state)
    return Status(200, state)


# ---------------------------------------------------------------------------
# Join / LiveKit management
# ---------------------------------------------------------------------------


@router.post(
    "/{session_slug}/join",
    response={200: JoinResponse, **ERROR_RESPONSES},
    summary="Join a session room",
    description="Returns a LiveKit access token. Creates the Room if needed.",
)
def join_room(
    request: HttpRequest,
    session_slug: str,
):
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        room = getattr(session, "room", None)
        if room and room.status == RoomStatus.ENDED and not session.cancelled:
            raise TransitionError(ErrorCode.ROOM_ALREADY_ENDED, "This session has ended")
        entry = admission.admission_for(session, user) or SessionAdmission(session=session, user=user)
        admission.require_eligible(session, user, entry.decision)
        if not session.can_join(user):
            raise TransitionError(ErrorCode.NOT_JOINABLE, "Session is not joinable at this time")

        now = timezone.now()
        admitted = admission.is_admitted(session, user, entry.decision)
        deadline = admission.waiting_deadline(session, entry, now)
        connected = get_room_participants(session_slug)
        if now > session.end() and not admission.is_keeper(session, user.slug):
            if not any(
                slug in connected and participant_has_access(connected[slug])
                for slug in admission.admitted_slugs(session)
            ):
                raise TransitionError(ErrorCode.NOT_JOINABLE, "This session has ended")
        if admission.closure_reason(session):
            raise TransitionError(ErrorCode.NOT_JOINABLE, "This session has ended")
        if not admitted and deadline and deadline <= timezone.now():
            raise TransitionError(ErrorCode.STALE_REQUEST, "This request has expired")

        room = room or Room.objects.get_or_create_for_session(session)
        session.room = room
        if not admitted:
            if not deadline:
                entry.request_id, entry.requested_at, entry.request_outcome = uuid4(), now, ""
            if (
                not room.approval_required
                and entry.decision == AdmissionDecision.NONE
                and admission.remaining_seats(session)
            ):
                entry.decision = AdmissionDecision.ADMITTED
                admitted = True
            entry.save()

        limit = admission.connection_limit(session, user.slug, connected, admitted=admitted)
        if limit is not None:
            # Keep the waiting request even when no transport slot is available.
            message = (
                "Waiting connections are full; your request is queued"
                if limit == ErrorCode.WAITING_FULL
                else "LiveKit connection capacity is full"
            )
            return RoomErrorResponse(code=limit, message=message).as_http_response()
        token = create_access_token(user, session.slug, admitted=admitted)
        entry.last_token_issued_at = timezone.now()
        entry.save()
        response = JoinResponse(
            token=token, is_already_present=user.slug in connected, admission=admission_view(session, user, entry)
        )

    if admitted and (participant := connected.get(user.slug)) is not None and participant_has_access(participant):
        record_attendance(session, user)
    return Status(200, response)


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
    return keeper_livekit_action(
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
    return keeper_livekit_action(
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
    return keeper_livekit_action(
        user, session_slug, lambda: mute_all_participants(session_slug, except_identity=user.slug)
    )


@router.post(
    "/{session_slug}/remove/{participant_identity}",
    response={200: RemoveParticipantPayload, **ERROR_RESPONSES},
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
    result = get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    if participant_identity == user.slug:
        return RoomErrorResponse(
            code=ErrorCode.INVALID_TRANSITION,
            message="Cannot remove yourself from the room",
        ).as_http_response()

    removed_user = User.objects.filter(slug=participant_identity).first()
    if result.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT:
        with transaction.atomic():
            session = admission_session(session_slug, lock=True)
            admission.require_keeper(session, user, check_closed=False)
            room = getattr(session, "room", None)
            if room is None:
                raise TransitionError(ErrorCode.NOT_FOUND, "Room not found")
            if (
                request_id is not None
                and admission.current_request(session, request_id).user.slug != participant_identity
            ):
                raise TransitionError(ErrorCode.STALE_REQUEST, "The participant has a newer entry request")
            if removed_user is not None:
                admission.revoke(room, removed_user)
            before = room.to_state()
            if reason == RemoveReason.BAN and participant_identity not in room.banned_participants:
                room.banned_participants.append(participant_identity)
            prune_participant(room, participant_identity, actor=user.slug, state_before=before)
        disconnect_revoked(session_slug, user, participant_identity, reason, request_id)
    else:
        remove_participant(session_slug, participant_identity, reason=reason)

    if removed_user:
        analytics.user_removed_from_room(removed_user, session_slug)

    return Status(200, RemoveParticipantPayload(identity=participant_identity, reason=reason))


# ---------------------------------------------------------------------------
# Participant admission
# ---------------------------------------------------------------------------


@router.get("/{session_slug}/admission/me", response={200: AdmissionView, **ERROR_RESPONSES})
def get_my_admission(request: HttpRequest, session_slug: str) -> AdmissionView:
    user: User = request.user  # type: ignore
    session = admission_session(session_slug)
    return admission_view(session, user, admission.admission_for(session, user))


@router.get("/{session_slug}/admission", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def get_admission(request: HttpRequest, session_slug: str) -> AdmissionSnapshot:
    user: User = request.user  # type: ignore
    session = admission_session(session_slug)
    admission.require_keeper(session, user)
    return admission_snapshot(session)


@router.patch("/{session_slug}/admission/settings", response={204: None, **ERROR_RESPONSES})
def update_settings(request: HttpRequest, session_slug: str, approval_required: bool) -> Status[None]:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        room = Room.objects.get_or_create_for_session(session)
        if room.approval_required == approval_required:
            return Status(204, None)
        room.approval_required = approval_required
        room.save(update_fields=["approval_required", "date_modified"])
        selected = set()
        if not approval_required:
            selected = admission.approve(
                session,
                (
                    entry
                    for entry, _ in admission.waiting_entries(session, timezone.now())
                    if entry.decision == AdmissionDecision.NONE
                ),
            )
    enforce_decisions(session_slug, user, selected, AdmissionDecision.ADMITTED)
    return Status(204, None)


@router.post("/{session_slug}/admission/decision", response={204: None, **ERROR_RESPONSES})
def decide(request: HttpRequest, session_slug: str, body: AdmissionDecisionInput) -> Status[None]:
    user: User = request.user  # type: ignore
    action = body.decision
    ids = set(body.request_ids)
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        admission.require_keeper(session, user)
        entries = selected_requests(session, ids)
        if action == "approve":
            for entry in entries:
                if entry.decision == AdmissionDecision.ADMITTED:
                    admission.require_eligible(session, entry.user, entry.decision)
                else:
                    admission.require_waiting(session, entry)
            ids = admission.approve(session, entries)
            if len(entries) == 1 and not ids:
                raise TransitionError(ErrorCode.ADMISSION_FULL, "The session has no unreserved admission seats")
        else:
            for entry in entries:
                if action == "allow":
                    if entry.decision != AdmissionDecision.BLOCKED:
                        raise TransitionError(
                            ErrorCode.STALE_REQUEST, "The participant is no longer permanently declined"
                        )
                    entry.decision = AdmissionDecision.NONE
                elif action == "permanently_decline" and entry.decision == AdmissionDecision.BLOCKED:
                    continue
                else:
                    admission.require_waiting(session, entry)
                    if action == "permanently_decline":
                        entry.decision = AdmissionDecision.BLOCKED
                    entry.request_outcome = RequestOutcome.DECLINED
                entry.save(update_fields=["decision", "request_outcome", "date_modified"])

    if action == "approve":
        enforce_decisions(session_slug, user, ids, AdmissionDecision.ADMITTED)
    elif action == "permanently_decline":
        enforce_decisions(session_slug, user, ids, AdmissionDecision.BLOCKED)
    return Status(204, None)


@router.delete("/{session_slug}/admission/entries/{request_id}", response={204: None, **ERROR_RESPONSES})
def cancel(request: HttpRequest, session_slug: str, request_id: UUID) -> Status[None]:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        entry = admission.current_request(session, request_id, user)
        if entry.request_outcome != RequestOutcome.CANCELLED:
            admission.require_waiting(session, entry)
            entry.request_outcome = RequestOutcome.CANCELLED
            entry.save(update_fields=["request_outcome", "date_modified"])
    return Status(204, None)


@router.post("/{session_slug}/admission/sync", response={204: None, **ERROR_RESPONSES})
def sync(request: HttpRequest, session_slug: str, identity: str | None = None) -> Status[None]:
    actor: User = request.user  # type: ignore
    target = actor
    with transaction.atomic():
        session = admission_session(session_slug, lock=True)
        if identity is not None and identity != actor.slug:
            admission.require_keeper(session, actor, check_closed=False)
            participant = User.objects.filter(slug=identity).first()
            if participant is None:
                raise TransitionError(ErrorCode.NOT_FOUND, "Participant not found")
            target = participant
        entry = admission.admission_for(session, target) or SessionAdmission(session=session, user=target)
        if target == actor:
            admission.require_eligible(session, actor, entry.decision)
            if not admission.is_admitted(session, actor, entry.decision):
                raise TransitionError(ErrorCode.NOT_IN_ROOM, "No current admission to synchronize")
        if target.slug not in admission.enforce_permissions(session, [entry]):
            raise TransitionError(ErrorCode.NOT_FOUND, "Participant is not connected to LiveKit")

    if target == actor:
        present = get_room_participants(session_slug).get(actor.slug)
        if present is not None and participant_has_access(present):
            record_attendance(session, actor)
    return Status(204, None)
