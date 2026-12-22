import logging
from uuid import UUID

from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import Http404, HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError
from ninja.pagination import paginate

from totem.notifications.schemas import MessageNotificationPayload
from totem.rooms.livekit import LiveKitConfigurationError
from totem.rooms.models import Room
from totem.rooms.schemas import ErrorCode, RoomErrorResponse, RoomStatus
from totem.spaces.models import Session
from totem.users.models import User

from .livekit import publish_everyone_message
from .models import Conversation, Message
from .schemas import (
    BulkMessageResponseSchema,
    BulkSendMessageSchema,
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSummarySchema,
    EditMessageSchema,
    EveryoneMessagePayload,
    EveryoneMessageRequest,
    EveryoneMessageSentPayload,
    EveryoneMessageUnsentPayload,
    MessagePageSchema,
    MessageSchema,
    MessagingChangedPayload,
    MessagingErrorSchema,
    ReadStateSchema,
    RecipientSchema,
    SendMessageSchema,
    SessionParticipantSchema,
)
from .services import (
    MessagingError,
    RateLimitExceeded,
    _recipient_queryset,
    authorized_conversation_queryset,
    authorized_message_session_contexts,
    can_manage_room,
    can_manage_session_audience,
    conversation_inbox_queryset,
    delete_message,
    edit_message,
    eligible_session_participants,
    mark_read,
    send_bulk_messages,
    send_message,
)
from .services import (
    resolve_conversation as get_or_create_conversation,
)

logger = logging.getLogger(__name__)
router = Router(tags=["messages"])
router.webhook(MessageNotificationPayload)
router.webhook(MessagingChangedPayload)
router.webhook(EveryoneMessageSentPayload)
router.webhook(EveryoneMessageUnsentPayload)


ERROR = {
    400: MessagingErrorSchema,
    401: MessagingErrorSchema,
    404: MessagingErrorSchema,
    409: MessagingErrorSchema,
    422: MessagingErrorSchema,
}


def _rate_limit_response(error: RateLimitExceeded) -> JsonResponse:
    response = JsonResponse({"detail": "rate_limited"}, status=429)
    response["Retry-After"] = str(error.retry_after)
    return response


def _user(request: HttpRequest) -> User:
    user: User = request.user  # type: ignore
    if getattr(request, "impersonator", None) is not None or getattr(user, "is_impersonate", False):
        raise Http404
    return user


def _authorized_conversation(user: User, conversation_id: str) -> Conversation:
    try:
        public_id = UUID(conversation_id)
    except (TypeError, ValueError):
        raise Http404 from None
    return get_object_or_404(authorized_conversation_queryset(user), public_id=public_id)


def _serialize_messages(messages: list[Message], user: User) -> list[MessageSchema]:
    authorized_contexts = authorized_message_session_contexts(messages, user)
    return [
        MessageSchema(
            id=str(message.public_id),
            conversation_id=str(message.conversation.public_id),
            sender_id=message.sender.slug if message.sender else None,
            text=None if message.deleted_at else message.text,
            sent_at=message.date_created,
            edited_at=message.edited_at,
            deleted_at=message.deleted_at,
            client_message_id=message.client_message_id,
            session_slug=(
                message.session.slug
                if not message.deleted_at and message.session_id and message.pk in authorized_contexts
                else None
            ),
        )
        for message in messages
    ]


def _attach_latest_messages(conversations: list[Conversation], user: User) -> None:
    if not conversations:
        return

    latest = {
        message.conversation_id: message
        for message in Message.objects.filter(
            pk__in=[conversation._latest_id for conversation in conversations if conversation._latest_id]
        ).select_related("sender", "conversation__keeper", "conversation__participant", "session")
    }
    latest_messages = list(latest.values())
    serialized = {
        message.id: result for message, result in zip(latest_messages, _serialize_messages(latest_messages, user))
    }
    for conversation in conversations:
        message = latest.get(conversation.pk)
        conversation._latest = message
        conversation._latest_schema = serialized.get(message.pk) if message else None


def _public_user(user: User | None):
    if user is None:
        return {"name": "Unknown User", "slug": None, "profile_avatar_seed": None, "profile_image": None}
    return {
        "name": user.name,
        "slug": user.slug,
        "profile_avatar_seed": user.profile_avatar_seed,
        "profile_image": user.profile_image.url if user.profile_image else None,
    }


def _summary(
    conversation: Conversation,
    user: User,
) -> ConversationSummarySchema:
    peer = conversation.participant if conversation.keeper_id == user.pk else conversation.keeper
    latest = getattr(conversation, "_latest", None)
    return ConversationSummarySchema(
        id=str(conversation.public_id),
        peer=_public_user(peer),
        last_message=getattr(conversation, "_latest_schema", None),
        latest_activity_at=latest.date_created if latest else None,
        is_unread=getattr(conversation, "_is_unread", False),
        can_send=conversation.keeper_id is not None and conversation.participant_id is not None,
    )


@router.get(
    "/conversations",
    response={**ERROR, 200: ConversationPageSchema},
    url_name="messages_conversations",
    operation_id="messages_conversations",
)
def list_conversations(
    request: HttpRequest,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=50),
    search: str | None = None,
):
    user = _user(request)
    visible = conversation_inbox_queryset(user).filter(_has_messages=True)
    total_unread_count = visible.filter(_is_unread=True).count()
    conversations = visible
    if search:
        conversations = conversations.filter(
            Q(keeper=user, participant__name__icontains=search) | Q(participant=user, keeper__name__icontains=search)
        )
    paginator = Paginator(conversations.order_by("-date_modified", "-pk"), per_page)
    rows = list(paginator.get_page(page).object_list)
    _attach_latest_messages(rows, user)
    return ConversationPageSchema(
        count=paginator.count,
        total_unread_count=total_unread_count,
        items=[_summary(row, user) for row in rows],
    )


@router.post(
    "/conversations",
    response={**ERROR, 200: ConversationSummarySchema},
    url_name="messages_conversation_create",
    operation_id="messages_conversation_create",
)
def create_conversation(request: HttpRequest, payload: ConversationCreateSchema):
    user = _user(request)
    recipient = get_object_or_404(User, slug=payload.recipient_slug)
    try:
        conversation = get_or_create_conversation(user, recipient)
    except MessagingError as error:
        raise Http404 from error
    conversation = conversation_inbox_queryset(user).get(pk=conversation.pk)
    _attach_latest_messages([conversation], user)
    return _summary(conversation, user)


@router.get(
    "/conversations/{conversation_id}",
    response={**ERROR, 200: ConversationSummarySchema},
    url_name="messages_conversation_detail",
    operation_id="messages_conversation_detail",
)
def get_conversation(request: HttpRequest, conversation_id: str):
    user = _user(request)
    try:
        public_id = UUID(conversation_id)
    except (TypeError, ValueError):
        raise Http404 from None
    conversation = get_object_or_404(conversation_inbox_queryset(user), public_id=public_id)
    _attach_latest_messages([conversation], user)
    return _summary(conversation, user)


@router.get(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessagePageSchema},
    url_name="messages_history",
    operation_id="messages_history",
)
def get_messages(
    request: HttpRequest,
    conversation_id: str,
    page: int = Query(1, ge=1),
    per_page: int = Query(20, ge=1, le=50),
):
    user = _user(request)
    conversation = _authorized_conversation(user, conversation_id)
    messages = conversation.messages.select_related(
        "sender", "conversation__keeper", "conversation__participant", "session"
    ).order_by("-date_created", "-pk")
    paginator = Paginator(messages, per_page)
    page_messages = list(paginator.get_page(page).object_list)
    return MessagePageSchema(count=paginator.count, items=_serialize_messages(page_messages, user))


@router.post(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessageSchema, 201: MessageSchema, 429: MessagingErrorSchema},
    url_name="messages_send",
    operation_id="messages_send",
)
def post_message(request: HttpRequest, conversation_id: str, payload: SendMessageSchema):
    user = _user(request)
    try:
        message, created = send_message(
            user,
            conversation_id,
            payload.text,
            payload.client_message_id,
            session_slug=payload.session_slug,
        )
    except RateLimitExceeded as error:
        return _rate_limit_response(error)
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        if str(error) in {"invalid_message", "invalid_message_context"}:
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    message = Message.objects.select_related(
        "conversation__keeper", "conversation__participant", "sender", "session"
    ).get(pk=message.pk)
    return Status(201 if created else 200, _serialize_messages([message], user)[0])


@router.patch(
    "/conversations/{conversation_id}/messages/{message_id}",
    response={**ERROR, 200: MessageSchema},
    url_name="messages_edit",
    operation_id="messages_edit",
)
def patch_message(request: HttpRequest, conversation_id: str, message_id: str, payload: EditMessageSchema):
    user = _user(request)
    try:
        message, _ = edit_message(user, conversation_id, message_id, payload.text)
    except MessagingError as error:
        if str(error) in {"invalid_message", "invalid_message_text"}:
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    message = Message.objects.select_related(
        "conversation__keeper", "conversation__participant", "sender", "session"
    ).get(pk=message.pk)
    return _serialize_messages([message], user)[0]


@router.delete(
    "/conversations/{conversation_id}/messages/{message_id}",
    response={**ERROR, 200: MessageSchema},
    url_name="messages_delete",
    operation_id="messages_delete",
)
def remove_message(request: HttpRequest, conversation_id: str, message_id: str):
    user = _user(request)
    try:
        message, _ = delete_message(user, conversation_id, message_id)
    except MessagingError as error:
        raise Http404 from error
    message = Message.objects.select_related(
        "conversation__keeper", "conversation__participant", "sender", "session"
    ).get(pk=message.pk)
    return _serialize_messages([message], user)[0]


@router.post(
    "/conversations/{conversation_id}/read",
    response={**ERROR, 200: ReadStateSchema},
    url_name="messages_read",
    operation_id="messages_read",
)
def post_read(request: HttpRequest, conversation_id: str):
    user = _user(request)
    try:
        mark_read(user, conversation_id)
    except MessagingError:
        raise Http404 from None
    return ReadStateSchema(is_unread=False)


@router.get(
    "/recipients",
    response={**ERROR, 200: list[RecipientSchema]},
    url_name="messages_recipients",
    operation_id="messages_recipients",
)
@paginate
def list_recipients(request: HttpRequest, search: str | None = None):
    user = _user(request)
    if search and len(search) > 100:
        raise HttpError(422, "invalid_request")
    return _recipient_queryset(user, search=(search or "").strip()).order_by(
        F("_session_start").desc(nulls_last=True), "name", "pk"
    )


@router.post(
    "/sessions/{session_slug}/bulk",
    response={**ERROR, 200: BulkMessageResponseSchema, 429: MessagingErrorSchema},
    url_name="messages_bulk",
    operation_id="messages_bulk",
)
def post_bulk_messages(request: HttpRequest, session_slug: str, payload: BulkSendMessageSchema):
    user = _user(request)
    try:
        results = send_bulk_messages(
            user,
            session_slug,
            payload.text,
            [(recipient.recipient_slug, recipient.client_message_id) for recipient in payload.recipients],
        )
    except RateLimitExceeded as error:
        return _rate_limit_response(error)
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        if str(error) in {"invalid_message", "invalid_recipients", "recipient_unavailable"}:
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    messages_by_id = {
        message.pk: message
        for message in Message.objects.filter(pk__in=[message.pk for message, _ in results]).select_related(
            "conversation__keeper", "conversation__participant", "sender", "session"
        )
    }
    return BulkMessageResponseSchema(
        items=_serialize_messages([messages_by_id[message.pk] for message, _ in results], user)
    )


@router.get(
    "/sessions/{session_slug}/participants",
    response={**ERROR, 200: list[SessionParticipantSchema]},
    url_name="messages_session_participants",
    operation_id="messages_session_participants",
)
@paginate
def list_session_participants(request: HttpRequest, session_slug: str, search: str | None = None):
    keeper = _user(request)
    session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
    if not can_manage_session_audience(keeper, session):
        raise Http404
    participants = eligible_session_participants(session)
    if search:
        if len(search) > 100:
            raise HttpError(422, "invalid_request")
        participants = participants.filter(name__icontains=search.strip())
    return participants.select_related("keeper_profile").order_by("name", "pk")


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
    url_name="messages_everyone",
    operation_id="messages_everyone",
)
def everyone_message(request: HttpRequest, session_slug: str, body: EveryoneMessageRequest):
    user = _user(request)
    room = Room.objects.for_session(session_slug).first()
    if room is None:
        return RoomErrorResponse(code=ErrorCode.NOT_FOUND, message="Room not found").as_http_response()
    if not can_manage_room(user, room):
        return RoomErrorResponse(
            code=ErrorCode.NOT_KEEPER, message="Only the keeper can perform this action"
        ).as_http_response()
    if room.status != RoomStatus.ACTIVE:
        return RoomErrorResponse(code=ErrorCode.ROOM_NOT_ACTIVE, message="Room is not active").as_http_response()
    if user.slug in room.banned_participants:
        return RoomErrorResponse(code=ErrorCode.BANNED, message="You are banned from this room").as_http_response()
    if body.action == "send" and (body.message is None or not body.message.strip()):
        return RoomErrorResponse(
            code=ErrorCode.INVALID_TRANSITION, message="A message is required to send"
        ).as_http_response()

    payload: EveryoneMessagePayload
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
