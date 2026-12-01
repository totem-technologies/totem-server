"""Wire the room state machine, admission decisions and LiveKit to HTTP."""

from typing import Literal, cast
from uuid import UUID

from django.http import HttpRequest
from ninja import Router, Status
from pydantic import ValidationError

from totem.users import analytics
from totem.users.models import User

from .admission import services
from .admission.api import ERROR_RESPONSES as ADMISSION_ERRORS
from .admission.api import router as admission_router
from .admission.policy import eligibility_reason
from .admission.schemas import AdmissionError, AdmissionJoinRequest, JoinResponse, RemovalResponse
from .livekit import (
    LiveKitPermissionError,
    disable_camera_participant,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    publish_state,
)
from .models import Room
from .room_participants import participant_projection
from .schemas import (
    AcceptStickEvent,
    BanParticipantEvent,
    EmptyRoomEvent,
    EndRoomEvent,
    ErrorCode,
    EventRequest,
    ForcePassStickEvent,
    RemoveReason,
    RoomErrorResponse,
    RoomState,
    StartRoomEvent,
    TransitionError,
    UnbanParticipantEvent,
)
from .state_machine import apply_event_with_presence

router = Router(tags=["rooms"])
router.add_router("", admission_router)
ERROR_RESPONSES = {
    400: RoomErrorResponse,
    403: RoomErrorResponse,
    404: RoomErrorResponse,
    409: RoomErrorResponse,
    503: ADMISSION_ERRORS[503],
    504: ADMISSION_ERRORS[504],
}


@router.post("/{session_slug}/event", response={200: RoomState, **ERROR_RESPONSES})
def post_event(request: HttpRequest, session_slug: str, body: EventRequest) -> Status:
    user = cast(User, request.user)
    event = body.event
    try:
        presence = get_room_participants(session_slug)
    except LiveKitPermissionError:
        if not isinstance(event, EndRoomEvent | BanParticipantEvent | UnbanParticipantEvent):
            raise
        presence = None

    try:
        result = apply_event_with_presence(session_slug, user.slug, event, body.last_seen_version, presence)
    except TransitionError as exc:
        return RoomErrorResponse(code=exc.code, message=exc.message, detail=exc.detail).as_http_response()
    state = result.state
    publish_state(session_slug, state)

    if presence is not None and isinstance(event, StartRoomEvent | ForcePassStickEvent | AcceptStickEvent):
        skip = user.slug if isinstance(event, AcceptStickEvent) else state.current_speaker
        mute_all_participants(
            session_slug,
            except_identity=skip,
            participants={slug: presence[slug] for slug in result.participants.connected},
        )
    if isinstance(event, EndRoomEvent):
        services.disconnect_ended_room(session_slug)
    if isinstance(event, BanParticipantEvent):
        participant = User.objects.get(slug=event.participant_slug)
        services.apply_current_permissions(
            session_slug, participant, expected_admitted=False, removal_reason=RemoveReason.BAN
        )
        analytics.user_banned_from_room(participant, session_slug)
    return Status(200, state)


@router.get("/{session_slug}/state", response={200: RoomState, **ERROR_RESPONSES})
def get_state(request: HttpRequest, session_slug: str) -> Status:
    user = cast(User, request.user)
    room = Room.objects.for_session(session_slug).first()
    if room is None:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found").as_http_response()
    if eligibility_reason(room, user, check_closed=False):
        return RoomErrorResponse(
            code=ErrorCode.NOT_IN_ROOM, message="You are not an eligible attendee"
        ).as_http_response()
    return Status(200, room.to_state())


@router.post("/{session_slug}/state/reconcile", response={200: RoomState, **ERROR_RESPONSES})
def reconcile_room(request: HttpRequest, session_slug: str) -> Status:
    user = cast(User, request.user)
    room = Room.objects.for_session(session_slug).first()
    if room is None:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found").as_http_response()
    services.require_keeper(room, user)
    presence = get_room_participants(session_slug)
    try:
        result = apply_event_with_presence(session_slug, user.slug, EmptyRoomEvent(), None, presence)
    except TransitionError as exc:
        return RoomErrorResponse(code=exc.code, message=exc.message, detail=exc.detail).as_http_response()
    publish_state(session_slug, result.state)
    return Status(200, result.state)


@router.post(
    "/{session_slug}/join",
    response={200: JoinResponse, **ADMISSION_ERRORS},
    url_name="join_room",
    openapi_extra={
        "requestBody": {
            "required": False,
            "content": {
                "application/json": {"schema": AdmissionJoinRequest.model_json_schema()},
            },
        }
    },
)
def join_room(request: HttpRequest, session_slug: str) -> JoinResponse:
    restart_after = None
    if request.content_type == "application/json" and request.body:
        try:
            restart_after = AdmissionJoinRequest.model_validate_json(request.body).restart_after
        except ValidationError as exc:
            raise AdmissionError("invalid_request", "Invalid join request", 400) from exc
    return services.join_session(session_slug, cast(User, request.user), restart_after=restart_after)


def _mute(
    request: HttpRequest, session_slug: str, action: Literal["mute", "camera", "all"], identity: str | None = None
) -> None:
    actor = cast(User, request.user)
    with services.locked_room(session_slug) as room:
        services.require_keeper(room, actor)
        if room._state.adding:
            raise AdmissionError("not_found", "Room not found", 404)
        presence = get_room_participants(session_slug)
        connected = participant_projection(room, presence).connected
        if action == "all":
            mute_all_participants(
                session_slug, except_identity=actor.slug, participants={slug: presence[slug] for slug in connected}
            )
        elif identity is None or identity not in connected:
            raise AdmissionError("not_in_room", "Participant is not admitted and connected", 403)
        elif action == "mute":
            mute_participant(session_slug, identity)
        else:
            disable_camera_participant(session_slug, identity)


@router.post("/{session_slug}/mute/{participant_identity}", response={200: None, **ADMISSION_ERRORS})
def mute(request: HttpRequest, session_slug: str, participant_identity: str) -> None:
    _mute(request, session_slug, "mute", participant_identity)


@router.post("/{session_slug}/disable-camera/{participant_identity}", response={200: None, **ADMISSION_ERRORS})
def disable_camera(request: HttpRequest, session_slug: str, participant_identity: str) -> None:
    _mute(request, session_slug, "camera", participant_identity)


@router.post("/{session_slug}/mute-all", response={200: None, **ADMISSION_ERRORS})
def mute_all(request: HttpRequest, session_slug: str) -> None:
    _mute(request, session_slug, "all")


@router.post("/{session_slug}/remove/{participant_identity}", response={200: RemovalResponse, **ADMISSION_ERRORS})
def remove(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
    request_id: UUID | None = None,
) -> RemovalResponse:
    result = services.remove_member(session_slug, cast(User, request.user), participant_identity, reason, request_id)
    analytics.user_removed_from_room(User.objects.get(slug=participant_identity), session_slug)
    return RemovalResponse(identity=participant_identity, reason=reason, enforcement=result.enforcement)
