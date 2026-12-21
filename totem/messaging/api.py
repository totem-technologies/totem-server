from uuid import UUID

from django.conf import settings
from django.core.paginator import Paginator
from django.db.models import F, Q
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError
from ninja.pagination import paginate

from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation, Message
from .schemas import (
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSummarySchema,
    MessagePageSchema,
    MessageSchema,
    MessagingErrorSchema,
    ReadStateSchema,
    RecipientSchema,
    SendMessageSchema,
    SessionParticipantSchema,
)
from .services import (
    MessagingError,
    _recipient_queryset,
    authorized_message_session_contexts,
    can_manage_session_audience,
    can_send_conversation,
    can_view_conversation,
    conversation_inbox_queryset,
    eligible_session_participants,
    mark_read,
    send_message,
)
from .services import (
    resolve_conversation as get_or_create_conversation,
)

router = Router(tags=["messages"])


ERROR = {
    400: MessagingErrorSchema,
    401: MessagingErrorSchema,
    404: MessagingErrorSchema,
    409: MessagingErrorSchema,
    422: MessagingErrorSchema,
}


def _user(request: HttpRequest) -> User:
    user: User = request.user  # type: ignore
    if (
        not settings.MESSAGING_ENABLED
        or getattr(request, "impersonator", None) is not None
        or getattr(user, "is_impersonate", False)
    ):
        raise Http404
    return user


def _conversation_by_id(conversation_id: str) -> Conversation:
    try:
        public_id = UUID(conversation_id)
    except (TypeError, ValueError):
        raise Http404 from None
    return get_object_or_404(
        Conversation.objects.select_related("keeper", "participant"),
        public_id=public_id,
    )


def _message(message: Message, *, session_context_valid: bool = False) -> dict[str, object]:
    return {
        "id": str(message.public_id),
        "conversation_id": str(message.conversation.public_id),
        "sender_id": message.sender.slug,
        "text": message.text,
        "sent_at": message.date_created,
        "client_message_id": message.client_message_id,
        "session_slug": message.session.slug if message.session_id and session_context_valid else None,
    }


def _public_user(user: User):
    return {
        "name": user.name,
        "slug": user.slug,
        "profile_avatar_seed": user.profile_avatar_seed,
        "profile_image": user.profile_image.url if user.profile_image else None,
    }


def _summary(
    conversation: Conversation,
    user: User,
    *,
    eligibility_authorized: bool = False,
) -> ConversationSummarySchema:
    peer = conversation.participant if conversation.keeper_id == user.pk else conversation.keeper
    latest = getattr(conversation, "_latest", None)
    return ConversationSummarySchema(
        id=str(conversation.public_id),
        peer=_public_user(peer),
        last_message=_message(latest, session_context_valid=getattr(conversation, "_session_context_valid", False))
        if latest
        else None,
        latest_activity_at=latest.date_created if latest else None,
        is_unread=getattr(conversation, "_is_unread", False),
        can_send=(
            eligibility_authorized
            or can_send_conversation(
                user,
                conversation,
                relationship_is_eligible=True,
            )
        ),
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
    latest = {
        message.pk: message
        for message in Message.objects.filter(pk__in=[row._latest_id for row in rows]).select_related(
            "sender", "conversation__keeper", "conversation__participant", "session"
        )
    }
    messages = [message for message in latest.values()]
    authorized_contexts = authorized_message_session_contexts(messages)
    for row in rows:
        row._latest = latest.get(row._latest_id)
        row._has_messages = True
        row._session_context_valid = row._latest_id in authorized_contexts
    return ConversationPageSchema(
        count=paginator.count,
        total_unread_count=total_unread_count,
        items=[
            _summary(
                row,
                user,
                eligibility_authorized=True,
            )
            for row in rows
        ],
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
    latest = (
        Message.objects.filter(conversation=conversation)
        .select_related("sender", "conversation__keeper", "conversation__participant", "session")
        .order_by("-date_created", "-pk")
        .first()
    )
    conversation._latest = latest
    conversation._has_messages = latest is not None
    conversation._session_context_valid = bool(latest and latest.pk in authorized_message_session_contexts([latest]))
    return _summary(conversation, user)


@router.get(
    "/conversations/{conversation_id}",
    response={**ERROR, 200: ConversationSummarySchema},
    url_name="messages_conversation_detail",
    operation_id="messages_conversation_detail",
)
def get_conversation(request: HttpRequest, conversation_id: str):
    user = _user(request)
    conversation = _conversation_by_id(conversation_id)
    if not can_view_conversation(user, conversation):
        raise Http404
    conversation = conversation_inbox_queryset(user).get(pk=conversation.pk)
    latest = (
        conversation.messages.select_related("sender", "conversation__keeper", "conversation__participant", "session")
        .order_by("-date_created", "-pk")
        .first()
    )
    conversation._latest = latest
    conversation._session_context_valid = bool(latest and latest.pk in authorized_message_session_contexts([latest]))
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
    conversation = _conversation_by_id(conversation_id)
    if not can_view_conversation(user, conversation):
        raise Http404
    messages = conversation.messages.select_related(
        "sender", "conversation__keeper", "conversation__participant", "session"
    ).order_by("-date_created", "-pk")
    paginator = Paginator(messages, per_page)
    page_messages = list(paginator.get_page(page).object_list)
    count = paginator.count
    authorized_contexts = authorized_message_session_contexts(page_messages)
    return MessagePageSchema(
        count=count,
        items=[_message(message, session_context_valid=message.pk in authorized_contexts) for message in page_messages],
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessageSchema, 201: MessageSchema, 429: MessagingErrorSchema},
    url_name="messages_send",
    operation_id="messages_send",
)
def post_message(request: HttpRequest, conversation_id: str, payload: SendMessageSchema):
    try:
        message, created = send_message(
            _user(request),
            conversation_id,
            payload.text,
            payload.client_message_id,
            session_slug=payload.session_slug,
        )
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        if str(error) in {"invalid_message", "invalid_message_context"}:
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    message = Message.objects.select_related(
        "conversation__keeper", "conversation__participant", "sender", "session"
    ).get(pk=message.pk)
    authorized = message.pk in authorized_message_session_contexts([message])
    return Status(201 if created else 200, _message(message, session_context_valid=authorized))


@router.post(
    "/conversations/{conversation_id}/read",
    response={**ERROR, 200: ReadStateSchema},
    url_name="messages_read",
    operation_id="messages_read",
)
def post_read(request: HttpRequest, conversation_id: str):
    user = _user(request)
    conversation = _conversation_by_id(conversation_id)
    if not can_view_conversation(user, conversation):
        raise Http404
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
