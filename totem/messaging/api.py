from django.db.models import Q
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError

from totem.users.models import KeeperProfile, User

from .cursors import (
    InvalidCursor,
    decode_inbox_cursor,
    decode_message_cursor,
    encode_inbox_cursor,
    encode_message_cursor,
)
from .models import Conversation, InboxState, Message
from .policy import can_access_conversation, can_message
from .schemas import (
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSummarySchema,
    MessagePageSchema,
    MessageSchema,
    PeerSummarySchema,
    ReadMessageSchema,
    ReadStateSchema,
    SendMessageSchema,
)
from .services import (
    ConversationForbidden,
    ConversationNotFound,
    InvalidMessageBody,
    InvalidReadMarker,
    MessageConflict,
    mark_read,
    send_message,
)

router = Router(tags=["messages"])
DEFAULT_INBOX_PAGE_SIZE = 20
MAX_INBOX_PAGE_SIZE = 50
DEFAULT_MESSAGE_PAGE_SIZE = 30
MAX_MESSAGE_PAGE_SIZE = 100
MAX_PEER_SEARCH_LENGTH = 100


def _authorized_conversation(user: User, conversation_id: str) -> Conversation:
    conversation = get_object_or_404(
        Conversation.objects.select_related(
            "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
        ),
        slug=conversation_id,
    )
    if not can_access_conversation(user, conversation):
        raise Http404
    return conversation


def _message_schema(message: Message) -> MessageSchema:
    return MessageSchema(
        id=message.slug,
        sender_slug=message.sender.slug,
        sequence=message.sequence,
        body=message.body,
        created_at=message.date_created,
    )


def _summary_schema(conversation: Conversation, user: User) -> ConversationSummarySchema:
    if user.pk == conversation.keeper_id:
        peer = conversation.participant
        unread_count = conversation.keeper_unread_count
    else:
        peer = conversation.keeper
        unread_count = conversation.participant_unread_count

    avatar_url = peer.profile_image.url if peer.profile_image else None
    return ConversationSummarySchema(
        id=conversation.slug,
        peer=PeerSummarySchema(
            slug=peer.slug,
            name=peer.name,
            avatar_type=peer.profile_avatar_type,
            avatar_seed=peer.profile_avatar_seed,
            avatar_url=avatar_url,
        ),
        latest_message_preview=(conversation.latest_message.body[:160] if conversation.latest_message else None),
        latest_activity_at=conversation.latest_message_at,
        unread_count=unread_count,
        latest_message_sequence=conversation.latest_message_sequence,
        can_send=can_access_conversation(user, conversation),
    )


def _message_cursor_error() -> HttpError:
    return HttpError(400, "Invalid or expired cursor.")


@router.get("/conversations", response=ConversationPageSchema, url_name="messages_conversations")
def list_conversations(
    request: HttpRequest,
    limit: int = Query(DEFAULT_INBOX_PAGE_SIZE, ge=1, le=MAX_INBOX_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> ConversationPageSchema:
    user: User = request.user  # type: ignore
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_PEER_SEARCH_LENGTH:
        raise HttpError(422, "Peer search is too long.")

    conversations = Conversation.objects.filter(
        Q(keeper_id=user.pk) | Q(participant_id=user.pk),
        latest_message_at__isnull=False,
    ).select_related("keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile")
    if normalized_search:
        conversations = conversations.filter(
            Q(keeper_id=user.pk, participant__name__icontains=normalized_search)
            | Q(participant_id=user.pk, keeper__name__icontains=normalized_search)
        )
    if cursor:
        try:
            activity_at, conversation_pk = decode_inbox_cursor(cursor, user_id=user.pk, search=normalized_search)
        except InvalidCursor as error:
            raise _message_cursor_error() from error
        conversations = conversations.filter(
            Q(latest_message_at__lt=activity_at) | Q(latest_message_at=activity_at, pk__lt=conversation_pk)
        )

    rows = list(conversations.order_by("-latest_message_at", "-pk")[: limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        assert last.latest_message_at is not None
        next_cursor = encode_inbox_cursor(
            user_id=user.pk,
            search=normalized_search,
            activity_at=last.latest_message_at,
            conversation_pk=last.pk,
        )

    inbox_state, _ = InboxState.objects.get_or_create(user=user)
    visible_rows = [conversation for conversation in rows if can_access_conversation(user, conversation)]
    return ConversationPageSchema(
        items=[_summary_schema(conversation, user) for conversation in visible_rows],
        next_cursor=next_cursor,
        total_unread_count=inbox_state.total_unread_count,
    )


@router.post("/conversations", response=ConversationSummarySchema, url_name="messages_conversation_create")
def resolve_conversation(request: HttpRequest, payload: ConversationCreateSchema) -> ConversationSummarySchema:
    user: User = request.user  # type: ignore
    recipient = User.objects.filter(slug=payload.recipient_slug).first()
    if recipient is None or not can_message(user, recipient):
        raise Http404

    if KeeperProfile.objects.filter(user_id=user.pk).exists():
        keeper, participant = user, recipient
    else:
        keeper, participant = recipient, user
    conversation, _created = Conversation.objects.get_or_create(keeper=keeper, participant=participant)
    conversation = Conversation.objects.select_related(
        "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
    ).get(pk=conversation.pk)
    return _summary_schema(conversation, user)


@router.get(
    "/conversations/{conversation_id}",
    response=ConversationSummarySchema,
    url_name="messages_conversation_detail",
)
def get_conversation(request: HttpRequest, conversation_id: str) -> ConversationSummarySchema:
    user: User = request.user  # type: ignore
    return _summary_schema(_authorized_conversation(user, conversation_id), user)


@router.get("/conversations/{conversation_id}/messages", response=MessagePageSchema, url_name="messages_history")
def get_messages(
    request: HttpRequest,
    conversation_id: str,
    limit: int = Query(DEFAULT_MESSAGE_PAGE_SIZE, ge=1, le=MAX_MESSAGE_PAGE_SIZE),
    before_cursor: str | None = None,
    after_cursor: str | None = None,
) -> MessagePageSchema:
    if before_cursor and after_cursor:
        raise HttpError(400, "Use only one message cursor at a time.")
    user: User = request.user  # type: ignore
    conversation = _authorized_conversation(user, conversation_id)
    messages = Message.objects.filter(conversation=conversation).select_related("sender")
    before_sequence = None
    after_sequence = None
    try:
        if before_cursor:
            before_sequence = decode_message_cursor(before_cursor, user_id=user.pk, conversation_id=conversation.slug)
        if after_cursor:
            after_sequence = decode_message_cursor(after_cursor, user_id=user.pk, conversation_id=conversation.slug)
    except InvalidCursor as error:
        raise _message_cursor_error() from error

    if before_sequence is not None:
        rows = list(messages.filter(sequence__lt=before_sequence).order_by("-sequence")[: limit + 1])
        has_older = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        before = (
            encode_message_cursor(user_id=user.pk, conversation_id=conversation.slug, sequence=rows[0].sequence)
            if rows and has_older
            else None
        )
        after = (
            encode_message_cursor(user_id=user.pk, conversation_id=conversation.slug, sequence=rows[-1].sequence)
            if rows and rows[-1].sequence < conversation.latest_message_sequence
            else None
        )
    elif after_sequence is not None:
        rows = list(messages.filter(sequence__gt=after_sequence).order_by("sequence")[: limit + 1])
        has_newer = len(rows) > limit
        rows = rows[:limit]
        before = (
            encode_message_cursor(user_id=user.pk, conversation_id=conversation.slug, sequence=rows[0].sequence)
            if rows and rows[0].sequence > 1
            else None
        )
        after = (
            encode_message_cursor(user_id=user.pk, conversation_id=conversation.slug, sequence=rows[-1].sequence)
            if rows and has_newer
            else None
        )
    else:
        rows = list(messages.order_by("-sequence")[: limit + 1])
        has_older = len(rows) > limit
        rows = list(reversed(rows[:limit]))
        before = (
            encode_message_cursor(user_id=user.pk, conversation_id=conversation.slug, sequence=rows[0].sequence)
            if rows and has_older
            else None
        )
        after = None

    return MessagePageSchema(
        items=[_message_schema(message) for message in rows],
        before_cursor=before,
        after_cursor=after,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response={200: MessageSchema, 201: MessageSchema},
    url_name="messages_send",
)
def post_message(
    request: HttpRequest, conversation_id: str, payload: SendMessageSchema
) -> MessageSchema | Status[MessageSchema]:
    user: User = request.user  # type: ignore
    try:
        message, created = send_message(user, conversation_id, payload.body, payload.client_message_id)
    except ConversationNotFound as error:
        raise Http404 from error
    except ConversationForbidden as error:
        raise Http404 from error
    except MessageConflict as error:
        raise HttpError(409, "client_message_id was already used for a different message.") from error
    except InvalidMessageBody as error:
        raise HttpError(422, str(error)) from error
    result = _message_schema(message)
    return Status(201 if created else 200, result)


@router.post(
    "/conversations/{conversation_id}/read",
    response=ReadStateSchema,
    url_name="messages_read",
)
def post_read_marker(request: HttpRequest, conversation_id: str, payload: ReadMessageSchema) -> ReadStateSchema:
    user: User = request.user  # type: ignore
    try:
        state = mark_read(user, conversation_id, payload.up_to_sequence)
    except ConversationNotFound as error:
        raise Http404 from error
    except ConversationForbidden as error:
        raise Http404 from error
    except InvalidReadMarker as error:
        raise HttpError(422, str(error)) from error
    return ReadStateSchema(
        read_through_sequence=state.read_through_sequence,
        unread_count=state.unread_count,
        total_unread_count=state.total_unread_count,
        revision=state.revision,
    )
