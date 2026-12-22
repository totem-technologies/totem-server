import logging
from typing import Literal

from django.conf import settings
from django.http import Http404, HttpRequest
from ninja import Field, Router, Schema, Status

from totem.messaging.livekit import publish_everyone_message
from totem.rooms.api import _get_room_and_require_keeper
from totem.rooms.livekit import LiveKitConfigurationError
from totem.rooms.schemas import MAX_PROMPT_LENGTH, ErrorCode, RoomErrorResponse, RoomStatus
from totem.users.models import User

logger = logging.getLogger(__name__)
router = Router(tags=["messages"])


class EveryoneMessageRequest(Schema):
    action: Literal["send", "unsend"]
    message_id: str = Field(min_length=1, max_length=100)
    message: str | None = Field(None, max_length=MAX_PROMPT_LENGTH)


class EveryoneMessageSentPayload(Schema):
    action: Literal["send"]
    message_id: str
    message: str


class EveryoneMessageUnsentPayload(Schema):
    action: Literal["unsend"]
    message_id: str


EveryoneMessagePayload = EveryoneMessageSentPayload | EveryoneMessageUnsentPayload


@router.post(
    "/sessions/{session_slug}/everyone",
    response={
        200: None,
        400: RoomErrorResponse,
        403: RoomErrorResponse,
        404: RoomErrorResponse,
        500: RoomErrorResponse,
    },
    summary="Send or unsend an Everyone message",
    description="Keeper-only, ephemeral Everyone message event delivered via LiveKit.",
)
def everyone_message(request: HttpRequest, session_slug: str, body: EveryoneMessageRequest):
    user: User = request.user  # type: ignore
    if (
        not settings.MESSAGING_ENABLED
        or getattr(request, "impersonator", None) is not None
        or getattr(user, "is_impersonate", False)
    ):
        raise Http404

    room = _get_room_and_require_keeper(user, session_slug)
    if isinstance(room, RoomErrorResponse):
        return room.as_http_response()
    if room.status != RoomStatus.ACTIVE:
        return RoomErrorResponse(code=ErrorCode.ROOM_NOT_ACTIVE, message="Room is not active").as_http_response()
    if user.slug in room.banned_participants:
        return RoomErrorResponse(code=ErrorCode.BANNED, message="You are banned from this room").as_http_response()

    if body.action == "send" and (body.message is None or not body.message.strip()):
        return RoomErrorResponse(
            code=ErrorCode.INVALID_TRANSITION, message="A message is required to send"
        ).as_http_response()

    if body.action == "send":
        payload = EveryoneMessageSentPayload(action="send", message_id=body.message_id, message=body.message or "")
    else:
        payload = EveryoneMessageUnsentPayload(action="unsend", message_id=body.message_id)
    try:
        publish_everyone_message(session_slug, payload)
    except LiveKitConfigurationError as error:
        logger.warning("Failed to publish Everyone message (%s)", type(error).__name__)
        return RoomErrorResponse(code=ErrorCode.LIVEKIT_ERROR, message="LiveKit is not configured").as_http_response()
    except Exception as error:
        logger.warning("Failed to publish Everyone message (%s)", type(error).__name__)
        return RoomErrorResponse(code=ErrorCode.LIVEKIT_ERROR, message="Could not publish message").as_http_response()
    return Status(200, None)
