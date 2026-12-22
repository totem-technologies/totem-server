"""
Room API endpoints.

This is the composition root — it wires together the state machine,
LiveKit integration, and HTTP concerns. Kept as thin as possible.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from django.http import HttpRequest
from django.utils import timezone
from ninja import Router, Status

from totem.spaces.models import Session, Space
from totem.users import analytics
from totem.users.models import User

from .livekit import (
    LiveKitConfigurationError,
    create_access_token,
    disable_camera_participant,
    get_connected_participants,
    mute_all_participants,
    mute_participant,
    publish_everyone_message,
    publish_state,
    remove_participant,
)
from .models import Room
from .schemas import (
    AcceptStickEvent,
    BanParticipantEvent,
    EmptyRoomEvent,
    EndRoomEvent,
    ErrorCode,
    EventRequest,
    EveryoneMessageRequest,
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
from .state_machine import apply_event, record_join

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
}

logger = logging.getLogger(__name__)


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
    connected = get_connected_participants(session_slug) or set()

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
            remove_participant(session_slug, slug, reason=RemoveReason.BAN)

    return Status(200, state)


@router.post(
    "/{session_slug}/everyone-message",
    response={200: None, **ERROR_RESPONSES},
    summary="Send or unsend an Everyone message",
    description="Keeper-only, ephemeral Everyone message event delivered via LiveKit.",
)
def everyone_message(request: HttpRequest, session_slug: str, body: EveryoneMessageRequest):
    user: User = request.user  # type: ignore
    if getattr(request, "impersonator", None) is not None or getattr(user, "is_impersonate", False):
        return RoomErrorResponse(
            code=ErrorCode.NOT_KEEPER, message="Impersonated requests cannot send Everyone messages"
        ).as_http_response()
    room = Room.objects.for_session(session_slug).first()
    if room is None:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found").as_http_response()
    if room.status != RoomStatus.ACTIVE:
        return RoomErrorResponse(code=ErrorCode.ROOM_NOT_ACTIVE, message="Room is not active").as_http_response()
    if user.slug in room.banned_participants:
        return RoomErrorResponse(code=ErrorCode.BANNED, message="You are banned from this room").as_http_response()
    if user.slug != room.keeper and not room.session.attendees.filter(slug=user.slug).exists():
        return RoomErrorResponse(
            code=ErrorCode.NOT_IN_ROOM, message="You are not an active room attendee"
        ).as_http_response()
    if user.slug != room.keeper:
        return RoomErrorResponse(
            code=ErrorCode.NOT_KEEPER, message="Only the keeper can send Everyone messages"
        ).as_http_response()
    if body.action == "send" and (body.message is None or not body.message.strip()):
        return RoomErrorResponse(
            code=ErrorCode.INVALID_TRANSITION, message="A message is required to send"
        ).as_http_response()

    payload: dict[str, str] = {"action": body.action, "message_id": body.message_id}
    if body.action == "send":
        payload["message"] = body.message or ""
    try:
        publish_everyone_message(session_slug, payload)
    except LiveKitConfigurationError as error:
        logger.warning("Failed to publish Everyone message (%s)", type(error).__name__)
        return RoomErrorResponse(code=ErrorCode.LIVEKIT_ERROR, message="LiveKit is not configured").as_http_response()
    except Exception as error:
        logger.warning("Failed to publish Everyone message (%s)", type(error).__name__)
        return RoomErrorResponse(code=ErrorCode.LIVEKIT_ERROR, message="Could not publish message").as_http_response()
    return Status(200, None)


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

    connected = get_connected_participants(session_slug)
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
    response={200: JoinResponse, **ERROR_RESPONSES},
    summary="Join a session room",
    description="Returns a LiveKit access token. Creates the Room if needed.",
)
def join_room(
    request: HttpRequest,
    session_slug: str,
):
    user: User = request.user  # type: ignore

    session = Session.objects.select_related("space", "room").filter(slug=session_slug).first()
    if not session:
        return Status(
            404,
            RoomErrorResponse(
                code=ErrorCode.NOT_FOUND,
                message="Session not found",
            ),
        )

    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT or not session.can_join(user):
        return RoomErrorResponse(
            code=ErrorCode.NOT_JOINABLE,
            message="Session is not joinable at this time",
        ).as_http_response()

    room = Room.objects.get_or_create_for_session(session)
    if room.status == RoomStatus.ENDED:
        return RoomErrorResponse(
            code=ErrorCode.ROOM_ALREADY_ENDED,
            message="This session has ended",
        ).as_http_response()

    now = timezone.now()
    need_participants = (now > session.end() and user != session.space.author) or session.joined.count() > 0
    connected: set[str] | None = None
    if need_participants:
        try:
            connected = get_connected_participants(session_slug)
        except Exception:
            logger.exception("Failed to fetch connected participants from LiveKit")

    if now > session.end() and user != session.space.author:
        if connected is not None and len(connected) == 0:
            return RoomErrorResponse(
                code=ErrorCode.NOT_JOINABLE,
                message="This session has ended",
            ).as_http_response()

    if user.slug in room.banned_participants:
        return RoomErrorResponse(
            code=ErrorCode.BANNED,
            message="You have been banned from this session",
        ).as_http_response()

    try:
        token = create_access_token(user, session.slug)
    except LiveKitConfigurationError:
        logger.exception("LiveKit not configured")
        return RoomErrorResponse(
            code=ErrorCode.LIVEKIT_ERROR,
            message="LiveKit service is not properly configured",
        ).as_http_response()

    is_already_connected = bool(connected and user.slug in connected)

    try:
        record_join(session, user)
    except TransitionError as e:
        return RoomErrorResponse(code=e.code, message=e.message, detail=e.detail).as_http_response()

    analytics.event_joined(user, session)

    return Status(200, JoinResponse(token=token, is_already_present=is_already_connected))


def _get_room_and_require_keeper(user: User, session_slug: str) -> Room | RoomErrorResponse:
    """Helper: load the Room and verify the user is the keeper. Returns Room or ErrorResponse tuple."""
    room = Room.objects.for_session(session_slug).first()  # type: ignore
    if not room:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found")

    if room.keeper != user.slug:
        return RoomErrorResponse(code=ErrorCode.NOT_KEEPER, message="Only the keeper can perform this action")

    return room


def _keeper_livekit_action(user: User, session_slug: str, action: Callable[[], None]):
    """Helper: verify the user is the keeper, then run a LiveKit call with shared error handling."""
    result = _get_room_and_require_keeper(user, session_slug)
    if isinstance(result, RoomErrorResponse):
        return result.as_http_response()

    try:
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
    return _keeper_livekit_action(user, session_slug, lambda: mute_participant(session_slug, participant_identity))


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
        user, session_slug, lambda: disable_camera_participant(session_slug, participant_identity)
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
    response={200: RemoveParticipantPayload, **ERROR_RESPONSES},
    summary="Remove a participant",
    description="Emits a remove event to a specific participant",
)
def remove(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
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

    try:
        remove_participant(session_slug, participant_identity, reason=reason)
    except LiveKitConfigurationError:
        return RoomErrorResponse(
            code=ErrorCode.LIVEKIT_ERROR, message="LiveKit service is not properly configured"
        ).as_http_response()

    removed_user = User.objects.filter(slug=participant_identity).first()
    if removed_user:
        analytics.user_removed_from_room(removed_user, session_slug)

    return Status(200, RemoveParticipantPayload(identity=participant_identity, reason=reason))
