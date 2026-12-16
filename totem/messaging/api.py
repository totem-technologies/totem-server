from django.db.models import Count, Exists, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest, JsonResponse
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError

from totem.spaces.models import Session
from totem.users.models import User
from totem.users.schemas import PublicUserSchema

from .models import Conversation, Message
from .policy import (
    can_manage_session_audience,
    can_send_conversation,
    can_view_conversation,
    eligible_session_participants,
)
from .queries import recipient_page
from .schemas import (
    BulkSessionMessageResponseSchema,
    BulkSessionMessageSchema,
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSummarySchema,
    MessagePageSchema,
    MessageSchema,
    MessagingErrorSchema,
    ReadMessageSchema,
    ReadStateSchema,
    RecipientPageSchema,
    RecipientSchema,
    SendMessageSchema,
    SessionParticipantSchema,
    SessionParticipantsPageSchema,
)
from .services import (
    MessagingError,
    RateLimitExceeded,
    mark_read,
    send_message,
    send_session_message,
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
    if getattr(request, "impersonator", None) is not None or getattr(user, "is_impersonate", False):
        raise Http404
    return user


def _message(message: Message) -> MessageSchema:
    return MessageSchema(
        id=message.slug,
        conversation_id=message.conversation.slug,
        sender_id=message.sender.slug,
        text=message.text,
        sent_at=message.date_created,
        client_message_id=message.client_message_id,
        read_at=message.read_at,
    )


def _summary(conversation: Conversation, user: User) -> ConversationSummarySchema:
    peer = conversation.participant if conversation.keeper_id == user.pk else conversation.keeper
    latest = getattr(conversation, "_latest", None)
    return ConversationSummarySchema(
        id=conversation.slug,
        peer=PublicUserSchema.model_validate(peer),
        last_message=_message(latest) if latest else None,
        latest_activity_at=latest.date_created if latest else None,
        unread_count=getattr(conversation, "_unread_count", 0),
        can_send=can_send_conversation(
            user, conversation, has_history=getattr(conversation, "_has_messages", latest is not None)
        ),
    )


def _conversation_queryset(user: User):
    latest = Message.objects.filter(conversation_id=OuterRef("pk")).order_by("-date_created", "-pk")
    unread = (
        Message.objects.filter(conversation_id=OuterRef("pk"), read_at__isnull=True)
        .exclude(sender_id=user.pk)
        .order_by()
        .values("conversation_id")
        .annotate(count=Count("pk"))
        .values("count")[:1]
    )
    has_messages = Message.objects.filter(conversation_id=OuterRef("pk"))
    return (
        Conversation.objects.filter(
            Q(keeper=user) | Q(participant=user), keeper__is_active=True, participant__is_active=True
        )
        .annotate(
            _latest_id=Subquery(latest.values("pk")[:1]),
            _unread_count=Coalesce(Subquery(unread), Value(0)),
            _has_messages=Exists(has_messages),
        )
        .select_related("keeper", "participant")
        .prefetch_related("keeper__sessions_joined", "participant__sessions_joined")
    )


@router.get(
    "/conversations",
    response={**ERROR, 200: ConversationPageSchema},
    url_name="messages_conversations",
    operation_id="messages_conversations",
)
def list_conversations(
    request: HttpRequest, limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0), search: str | None = None
):
    user = _user(request)
    visible = _conversation_queryset(user).filter(_has_messages=True)
    total_unread = visible.aggregate(total=Sum("_unread_count"))["total"] or 0
    queryset = visible
    if search:
        queryset = queryset.filter(
            Q(keeper=user, participant__name__icontains=search) | Q(participant=user, keeper__name__icontains=search)
        )
    rows = list(queryset.order_by("-date_modified", "-pk")[offset : offset + limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    latest = {
        m.conversation_id: m
        for m in Message.objects.filter(pk__in=[r._latest_id for r in rows]).select_related("sender", "conversation")
    }
    for row in rows:
        row._latest = latest.get(row._latest_id)
        row._has_messages = True
    return ConversationPageSchema(
        items=[_summary(row, user) for row in rows],
        total_unread_count=total_unread,
        next_offset=offset + limit if has_more else None,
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
    conversation = _conversation_queryset(user).get(pk=conversation.pk)
    latest = (
        Message.objects.filter(conversation=conversation)
        .select_related("sender", "conversation")
        .order_by("-date_created", "-pk")
        .first()
    )
    conversation._latest = latest
    conversation._has_messages = latest is not None
    return _summary(conversation, user)


@router.get(
    "/conversations/{conversation_id}",
    response={**ERROR, 200: ConversationSummarySchema},
    url_name="messages_conversation_detail",
    operation_id="messages_conversation_detail",
)
def get_conversation(request: HttpRequest, conversation_id: str):
    user = _user(request)
    conversation = get_object_or_404(Conversation.objects.select_related("keeper", "participant"), slug=conversation_id)
    if not can_view_conversation(user, conversation):
        raise Http404
    setattr(
        conversation, "_unread_count", conversation.messages.filter(read_at__isnull=True).exclude(sender=user).count()
    )
    setattr(
        conversation,
        "_latest",
        conversation.messages.select_related("sender", "conversation").order_by("-date_created", "-pk").first(),
    )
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
    limit: int = Query(30, ge=1, le=100),
    before_id: int | None = None,
    after_id: int | None = None,
):
    user = _user(request)
    conversation = get_object_or_404(Conversation.objects.select_related("keeper", "participant"), slug=conversation_id)
    if not can_view_conversation(user, conversation):
        raise Http404
    if before_id is not None and after_id is not None:
        raise HttpError(400, "invalid_pagination")
    messages = Message.objects.filter(conversation=conversation).select_related("sender", "conversation")
    if after_id is not None:
        rows = list(messages.filter(pk__gt=after_id).order_by("pk")[: limit + 1])
        more = len(rows) > limit
        page = rows[:limit]
        has_older = bool(page) and messages.filter(pk__lt=page[0].pk).exists()
        return MessagePageSchema(items=[_message(m) for m in page], has_more_older=has_older, has_more_newer=more)
    if before_id is not None:
        messages = messages.filter(pk__lt=before_id)
    rows = list(messages.order_by("-pk")[: limit + 1])
    more_older = len(rows) > limit
    page = list(reversed(rows[:limit]))
    has_newer = bool(page) and messages.filter(pk__gt=page[-1].pk).exists()
    return MessagePageSchema(items=[_message(m) for m in page], has_more_older=more_older, has_more_newer=has_newer)


@router.post(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessageSchema, 201: MessageSchema, 429: MessagingErrorSchema},
    url_name="messages_send",
    operation_id="messages_send",
)
def post_message(request: HttpRequest, conversation_id: str, payload: SendMessageSchema):
    try:
        message, created = send_message(_user(request), conversation_id, payload.text, payload.client_message_id)
    except RateLimitExceeded as error:
        response = JsonResponse({"detail": "rate_limited"}, status=429)
        response["Retry-After"] = str(error.retry_after)
        return response
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        raise Http404 from error
    return Status(201 if created else 200, _message(message))


@router.post(
    "/conversations/{conversation_id}/read",
    response={**ERROR, 200: ReadStateSchema},
    url_name="messages_read",
    operation_id="messages_read",
)
def post_read(request: HttpRequest, conversation_id: str, payload: ReadMessageSchema):
    try:
        mark_read(_user(request), conversation_id, payload.message_id)
    except MessagingError as error:
        raise Http404 from error
    conversation = get_object_or_404(Conversation, slug=conversation_id)
    count = conversation.messages.filter(read_at__isnull=True).exclude(sender=_user(request)).count()
    return ReadStateSchema(unread_count=count)


@router.get(
    "/recipients",
    response={**ERROR, 200: RecipientPageSchema},
    url_name="messages_recipients",
    operation_id="messages_recipients",
)
def list_recipients(
    request: HttpRequest, limit: int = Query(20, ge=1, le=50), offset: int = Query(0, ge=0), search: str | None = None
):
    user = _user(request)
    if search and len(search) > 100:
        raise HttpError(422, "invalid_request")
    rows = recipient_page(user, search=(search or "").strip(), limit=limit + 1, offset=offset)
    page = rows[:limit]
    items = [
        RecipientSchema.model_validate(
            {
                **PublicUserSchema.model_validate(row["user"]).model_dump(),
                "recent_session_title": row["title"],
                "recent_session_start": row["start"],
            }
        )
        for row in page
    ]
    return RecipientPageSchema(items=items, next_offset=offset + limit if len(rows) > limit else None)


@router.get(
    "/sessions/{session_slug}/participants",
    response={**ERROR, 200: SessionParticipantsPageSchema},
    url_name="messages_session_participants",
    operation_id="messages_session_participants",
)
def list_session_participants(
    request: HttpRequest,
    session_slug: str,
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    search: str | None = None,
):
    keeper = _user(request)
    session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
    if not can_manage_session_audience(keeper, session):
        raise Http404
    users = eligible_session_participants(session)
    total = users.count()
    if search:
        users = users.filter(name__icontains=search)
    matching = users.count()
    joined = Session.joined.through.objects.filter(session_id=session.pk, user_id=OuterRef("pk"))
    users = users.annotate(
        _attended=Exists(joined),
        _session_count=Count("sessions_joined", distinct=True),
        _review_count=Count("session_feedback", distinct=True),
    )
    page = list(users.order_by("name", "pk")[offset : offset + limit + 1].prefetch_related("sessions_joined"))
    more = len(page) > limit
    page = page[:limit]
    items = [
        SessionParticipantSchema.model_validate(
            {
                **PublicUserSchema.model_validate(u).model_dump(),
                "email": u.email,
                "date_joined": u.date_joined,
                "attended_this_session": u._attended,
                "session_count": u._session_count,
                "review_count": u._review_count,
            }
        )
        for u in page
    ]
    return SessionParticipantsPageSchema(
        items=items,
        next_offset=offset + limit if more else None,
        total_eligible_participant_count=total,
        total_matching_participant_count=matching,
    )


@router.post(
    "/sessions/{session_slug}/messages",
    response={**ERROR, 200: BulkSessionMessageResponseSchema, 429: MessagingErrorSchema},
    url_name="messages_session_send",
    operation_id="messages_session_send",
)
def post_session_message(request: HttpRequest, session_slug: str, payload: BulkSessionMessageSchema):
    try:
        count = send_session_message(
            _user(request),
            session_slug,
            text=payload.text,
            client_request_id=payload.client_request_id,
            recipient_slugs=payload.recipient_slugs,
        )
    except RateLimitExceeded as error:
        response = JsonResponse({"detail": "rate_limited"}, status=429)
        response["Retry-After"] = str(error.retry_after)
        return response
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        if str(error) == "invalid_recipient_selection":
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    return BulkSessionMessageResponseSchema(sent_count=count)
