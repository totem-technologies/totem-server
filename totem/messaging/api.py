from datetime import timedelta
from typing import Any, Literal, cast

from django.db import IntegrityError, transaction
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError

from totem.spaces.models import Session
from totem.users.models import User

from .cursors import (
    InvalidCursor,
    decode_inbox_cursor,
    decode_recipient_cursor,
    decode_session_participant_cursor,
    encode_inbox_cursor,
    encode_recipient_cursor,
    encode_session_participant_cursor,
)
from .models import Conversation, Message
from .policy import (
    can_manage_session_audience,
    can_send_conversation,
    can_start_conversation,
    can_view_conversation,
    conversation_pairs_for_user,
    eligible_session_participants,
    has_message_history,
    is_messaging_keeper,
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
    PeerSummarySchema,
    ReadMessageSchema,
    ReadStateSchema,
    RecipientPageSchema,
    RecipientSchema,
    RelevantSessionSchema,
    SendMessageSchema,
    SessionParticipantProfileSchema,
    SessionParticipantSchema,
    SessionParticipantsPageSchema,
)
from .services import (
    ConversationForbidden,
    ConversationNotFound,
    InvalidMessageBody,
    InvalidReadMarker,
    MessageConflict,
    _lock_messaging_users,
    mark_read,
    reorient_empty_conversation,
    send_message,
)
from .throttling import consume_local_limit, consume_persistent_limit
from .workflows import (
    AudienceChanged,
    AudienceLimitExceeded,
    BulkRequestConflict,
    InvalidAudience,
    InvalidRecipientSelection,
    SessionForbidden,
    SessionNotFound,
    send_session_message,
)

router = Router(tags=["messages"])
ERROR_RESPONSES = {
    400: MessagingErrorSchema,
    401: MessagingErrorSchema,
    404: MessagingErrorSchema,
    409: MessagingErrorSchema,
    422: MessagingErrorSchema,
}
RATE_LIMIT_OPENAPI_EXTRA = {
    "responses": {
        429: {
            "description": "Rate limit exceeded",
            "headers": {
                "Retry-After": {
                    "description": "Seconds until this rate limit may be retried.",
                    "schema": {"type": "string"},
                }
            },
        }
    }
}
DEFAULT_INBOX_PAGE_SIZE = 20
MAX_INBOX_PAGE_SIZE = 50
DEFAULT_MESSAGE_PAGE_SIZE = 30
MAX_MESSAGE_PAGE_SIZE = 100
MAX_PEER_SEARCH_LENGTH = 100

DEFAULT_RECIPIENT_PAGE_SIZE = 20
MAX_RECIPIENT_PAGE_SIZE = 50
DEFAULT_SESSION_PARTICIPANT_PAGE_SIZE = 30
MAX_SESSION_PARTICIPANT_PAGE_SIZE = 100
MAX_RECIPIENT_SEARCH_LENGTH = 100


def _authorized_conversation(user: User, conversation_id: str) -> Conversation:
    conversation = get_object_or_404(
        Conversation.objects.select_related(
            "keeper",
            "participant",
            "latest_message__sender",
            "keeper__keeper_profile",
            "participant__keeper_profile",
        ),
        slug=conversation_id,
    )
    if not can_view_conversation(user, conversation):
        raise Http404
    return conversation


def _message_schema(message: Message) -> MessageSchema:
    return MessageSchema(
        id=message.slug,
        conversation_id=message.conversation.slug,
        sender_slug=message.sender.slug,
        client_message_id=message.client_message_id,
        sequence=message.sequence,
        body=message.body,
        created_at=message.date_created,
    )


def _summary_schema(conversation: Conversation, user: User) -> ConversationSummarySchema:
    if user.pk == conversation.keeper_id:
        peer = conversation.participant
        unread_count = conversation.keeper_unread_count
        read_through_sequence = conversation.keeper_read_through_sequence

    else:
        peer = conversation.keeper
        unread_count = conversation.participant_unread_count
        read_through_sequence = conversation.participant_read_through_sequence

    latest_message = conversation.latest_message
    return ConversationSummarySchema(
        id=conversation.slug,
        peer=_peer_schema(peer),
        latest_message_preview=latest_message.body[:160] if latest_message else None,
        latest_message_sender_slug=latest_message.sender.slug if latest_message else None,
        latest_activity_at=conversation.latest_message_at,
        unread_count=unread_count,
        latest_message_sequence=conversation.latest_message_sequence,
        read_through_sequence=read_through_sequence,
        can_send=can_send_conversation(user, conversation),
    )


def _message_cursor_error() -> HttpError:
    return HttpError(400, "invalid_cursor")


@router.get(
    "/conversations",
    response={**ERROR_RESPONSES, 200: ConversationPageSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_conversations",
    operation_id="messages_conversations",
)
def list_conversations(
    request: HttpRequest,
    limit: int = Query(DEFAULT_INBOX_PAGE_SIZE, ge=1, le=MAX_INBOX_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> ConversationPageSchema:
    user: User = request.user  # type: ignore
    consume_local_limit(user.pk, "inbox", limit=120, window=timedelta(minutes=1))
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_PEER_SEARCH_LENGTH:
        raise HttpError(422, "invalid_request")

    inbox_cursor = None
    if cursor:
        try:
            inbox_cursor = decode_inbox_cursor(cursor, user_id=user.pk, search=normalized_search)
        except InvalidCursor as error:
            raise _message_cursor_error() from error

    visible_conversations = Conversation.objects.filter(
        Q(keeper_id=user.pk) | Q(participant_id=user.pk),
        latest_message_at__isnull=False,
        roles_were_eligible=True,
        keeper__is_active=True,
        participant__is_active=True,
    )
    conversations = visible_conversations.select_related(
        "keeper",
        "participant",
        "latest_message__sender",
        "keeper__keeper_profile",
        "participant__keeper_profile",
    )
    if normalized_search:
        conversations = conversations.filter(
            Q(keeper_id=user.pk, participant__name__icontains=normalized_search)
            | Q(participant_id=user.pk, keeper__name__icontains=normalized_search)
        )
    if inbox_cursor is not None:
        activity_at, conversation_pk = inbox_cursor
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

    unread_expression = Case(
        When(keeper_id=user.pk, then=F("keeper_unread_count")),
        default=F("participant_unread_count"),
    )
    total_unread_count = visible_conversations.aggregate(total=Sum(unread_expression))["total"] or 0
    return ConversationPageSchema(
        items=[_summary_schema(conversation, user) for conversation in rows],
        next_cursor=next_cursor,
        total_unread_count=total_unread_count,
    )


@router.post(
    "/conversations",
    response={**ERROR_RESPONSES, 200: ConversationSummarySchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_conversation_create",
    operation_id="messages_conversation_create",
)
def resolve_conversation(request: HttpRequest, payload: ConversationCreateSchema) -> ConversationSummarySchema:
    user: User = request.user  # type: ignore
    with transaction.atomic():
        recipient = User.objects.filter(slug=payload.recipient_slug).first()
        if recipient is None or recipient.pk == user.pk:
            raise Http404

        existing = (
            conversation_pairs_for_user(user.pk, [recipient.pk])
            .select_related(
                "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
            )
            .first()
        )
        can_start = can_start_conversation(user, recipient)
        if existing is None:
            if not can_start:
                raise Http404
        elif not can_view_conversation(user, existing) and not (can_start and not has_message_history(existing)):
            raise Http404

        user_ids = {user.pk, recipient.pk}
        try:
            locked_users = _lock_messaging_users(user_ids)
        except ConversationForbidden as error:
            raise Http404 from error
        user = locked_users[user.pk]
        recipient = locked_users[recipient.pk]

        conversation = (
            conversation_pairs_for_user(user.pk, [recipient.pk])
            .select_for_update(of=("self",))
            .select_related(
                "keeper",
                "participant",
                "latest_message__sender",
                "keeper__keeper_profile",
                "participant__keeper_profile",
            )
            .order_by("pk")
            .first()
        )
        if conversation is not None:
            if can_view_conversation(user, conversation):
                return _summary_schema(conversation, user)
            if not can_start_conversation(user, recipient):
                raise Http404
            keeper, participant = (user, recipient) if is_messaging_keeper(user) else (recipient, user)
            if reorient_empty_conversation(conversation, keeper, participant):
                return _summary_schema(conversation, user)
            raise Http404

        if not can_start_conversation(user, recipient):
            raise Http404
        consume_persistent_limit(user.pk, "conversation_create", limit=30, window=timedelta(minutes=1))
        if is_messaging_keeper(user):
            keeper, participant = user, recipient
        else:
            keeper, participant = recipient, user
        try:
            with transaction.atomic():
                conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        except IntegrityError:
            conversation = conversation_pairs_for_user(user.pk, [recipient.pk]).select_for_update(of=("self",)).first()
            if conversation is None or not can_view_conversation(user, conversation):
                raise Http404
        conversation = Conversation.objects.select_related(
            "keeper", "participant", "latest_message__sender", "keeper__keeper_profile", "participant__keeper_profile"
        ).get(pk=conversation.pk)
        return _summary_schema(conversation, user)


@router.get(
    "/conversations/{conversation_id}",
    response={**ERROR_RESPONSES, 200: ConversationSummarySchema},
    url_name="messages_conversation_detail",
    operation_id="messages_conversation_detail",
)
def get_conversation(request: HttpRequest, conversation_id: str) -> ConversationSummarySchema:
    user: User = request.user  # type: ignore
    return _summary_schema(_authorized_conversation(user, conversation_id), user)


@router.get(
    "/conversations/{conversation_id}/messages",
    response={**ERROR_RESPONSES, 200: MessagePageSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_history",
    operation_id="messages_history",
)
def get_messages(
    request: HttpRequest,
    conversation_id: str,
    limit: int = Query(DEFAULT_MESSAGE_PAGE_SIZE, ge=1, le=MAX_MESSAGE_PAGE_SIZE),
    before: int | None = Query(None, ge=0),
    after: int | None = Query(None, ge=0),
) -> MessagePageSchema:
    if before is not None and after is not None:
        raise HttpError(400, "invalid_pagination")
    user: User = request.user  # type: ignore
    consume_local_limit(user.pk, "history", limit=120, window=timedelta(minutes=1))
    conversation = _authorized_conversation(user, conversation_id)
    messages = Message.objects.filter(conversation=conversation).select_related("sender", "conversation")

    if before is not None:
        selected = list(messages.filter(sequence__lt=before).order_by("-sequence")[: limit + 1])
        has_more_older = len(selected) > limit
        rows = list(reversed(selected[:limit]))
        newest_returned_sequence = rows[-1].sequence if rows else before
        has_more_newer = conversation.latest_message_sequence > newest_returned_sequence
        next_after_sequence = None
    elif after is not None:
        selected = list(messages.filter(sequence__gt=after).order_by("sequence")[: limit + 1])
        has_more_newer = len(selected) > limit
        rows = selected[:limit]
        has_more_older = bool(rows and rows[0].sequence > 1)
        next_after_sequence = rows[-1].sequence if rows else after
    else:
        selected = list(messages.order_by("-sequence")[: limit + 1])
        has_more_older = len(selected) > limit
        rows = list(reversed(selected[:limit]))
        has_more_newer = False
        next_after_sequence = rows[-1].sequence if rows else 0

    return MessagePageSchema(
        items=[_message_schema(message) for message in rows],
        has_more_older=has_more_older,
        has_more_newer=has_more_newer,
        next_after_sequence=next_after_sequence,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response={**ERROR_RESPONSES, 200: MessageSchema, 201: MessageSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_send",
    operation_id="messages_send",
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
        raise HttpError(409, "idempotency_conflict") from error
    except InvalidMessageBody as error:
        raise HttpError(422, "invalid_message") from error
    result = _message_schema(message)
    return Status(201 if created else 200, result)


@router.post(
    "/conversations/{conversation_id}/read",
    response={**ERROR_RESPONSES, 200: ReadStateSchema},
    url_name="messages_read",
    operation_id="messages_read",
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
        raise HttpError(422, "invalid_read_marker") from error
    return ReadStateSchema(
        read_through_sequence=state.read_through_sequence,
        unread_count=state.unread_count,
    )


def _peer_schema(user: User) -> PeerSummarySchema:
    return PeerSummarySchema(
        slug=user.slug,
        name=user.name,
        avatar_type=user.profile_avatar_type,
        avatar_seed=user.profile_avatar_seed,
        avatar_url=user.profile_image.url if user.profile_image else None,
    )


def _authorized_session(keeper: User, session_slug: str) -> Session:
    session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
    if not can_manage_session_audience(keeper, session):
        raise Http404
    return session


def _relevant_session(session_data: dict[str, Any]) -> RelevantSessionSchema:
    return RelevantSessionSchema(
        slug=str(session_data["slug"]),
        title=str(session_data["title"]),
        start=session_data["start"],
        cancelled=bool(session_data["cancelled"]),
    )


@router.get(
    "/recipients",
    response={**ERROR_RESPONSES, 200: RecipientPageSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_recipients",
    operation_id="messages_recipients",
)
def list_recipients(
    request: HttpRequest,
    limit: int = Query(DEFAULT_RECIPIENT_PAGE_SIZE, ge=1, le=MAX_RECIPIENT_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> RecipientPageSchema:
    user: User = request.user  # type: ignore
    consume_local_limit(user.pk, "recipients", limit=60, window=timedelta(minutes=1))
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_RECIPIENT_SEARCH_LENGTH:
        raise HttpError(422, "invalid_request")
    role: Literal["keeper", "participant"] = "participant" if is_messaging_keeper(user) else "keeper"
    marker = None
    if cursor:
        try:
            decoded = decode_recipient_cursor(
                cursor,
                user_id=user.pk,
                role=role,
                search=normalized_search,
            )
        except InvalidCursor as error:
            raise _message_cursor_error() from error
        marker = (decoded.relevant_at, decoded.name, decoded.user_pk)
    role, rows = recipient_page(
        user,
        search=normalized_search,
        limit=limit + 1,
        after=marker,
        role=role,
    )
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_recipient_cursor(
            user_id=user.pk,
            role=role,
            search=normalized_search,
            relevant_at=last.relevant_at,
            name=last.name,
            user_pk=last.peer_id,
        )
    peers_by_id = {
        peer.pk: peer
        for peer in User.objects.only(
            "pk", "slug", "name", "profile_avatar_type", "profile_avatar_seed", "profile_image"
        ).filter(pk__in=[row.peer_id for row in page])
    }
    items: list[RecipientSchema] = []
    for row in page:
        peer = peers_by_id.get(row.peer_id)
        if peer is None:
            continue
        items.append(
            RecipientSchema(
                **_peer_schema(peer).dict(),
                relevant_session=_relevant_session(
                    {
                        "slug": row.session_slug,
                        "title": row.session_title,
                        "start": row.relevant_at,
                        "cancelled": row.session_cancelled,
                    }
                ),
            )
        )
    return RecipientPageSchema(items=items, next_cursor=next_cursor)


def _annotated_session_participants(
    session: Session,
    audience: Literal["attendees", "joined"],
    *,
    include_email: bool = False,
) -> QuerySet[User]:
    users = eligible_session_participants(session, audience).only(
        "pk",
        "slug",
        "name",
        "profile_avatar_type",
        "profile_avatar_seed",
        "profile_image",
        "date_joined",
        *(["email"] if include_email else []),
    )
    attendee_through = cast(Any, Session._meta.get_field("attendees")).remote_field.through
    joined_through = cast(Any, Session._meta.get_field("joined")).remote_field.through
    session_count = (
        joined_through.objects.filter(user_id=OuterRef("pk"))
        .order_by()
        .values("user_id")
        .annotate(_session_count=Count("session_id"))
        .values("_session_count")[:1]
    )
    registered: Any
    attended: Any
    if audience == "attendees":
        registered = Value(True, output_field=BooleanField())
        attended = Exists(joined_through.objects.filter(session_id=session.pk, user_id=OuterRef("pk")))
    else:
        registered = Exists(attendee_through.objects.filter(session_id=session.pk, user_id=OuterRef("pk")))
        attended = Value(True, output_field=BooleanField())
    return users.annotate(
        _registered=registered,
        _attended=attended,
        _session_count=Coalesce(Subquery(session_count), 0),
    )


def _session_participant_page(
    request: HttpRequest,
    session_slug: str,
    *,
    audience: Literal["attendees", "joined"],
    limit: int,
    search: str | None,
    cursor: str | None,
) -> tuple[list[SessionParticipantSchema], str | None, int, int]:
    keeper: User = request.user  # type: ignore
    session = _authorized_session(keeper, session_slug)
    consume_local_limit(keeper.pk, "session_participants", limit=60, window=timedelta(minutes=1))
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_RECIPIENT_SEARCH_LENGTH:
        raise HttpError(422, "invalid_request")
    base_users = _annotated_session_participants(session, audience)
    total_eligible_count = base_users.count()
    users = base_users
    if normalized_search:
        users = users.filter(name__icontains=normalized_search)
    total_matching_count = users.count() if normalized_search else total_eligible_count
    if cursor:
        try:
            name, user_pk = decode_session_participant_cursor(
                cursor,
                user_id=keeper.pk,
                session_slug=session.slug,
                audience=audience,
                search=normalized_search,
            )
        except InvalidCursor as error:
            raise _message_cursor_error() from error
        users = users.filter(Q(name__gt=name) | Q(name=name, pk__gt=user_pk))
    page = list(users.order_by("name", "pk")[: limit + 1])
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        last = page[-1]
        next_cursor = encode_session_participant_cursor(
            user_id=keeper.pk,
            session_slug=session.slug,
            audience=audience,
            search=normalized_search,
            name=last.name,
            user_pk=last.pk,
        )

    items = [
        SessionParticipantSchema(
            **_peer_schema(participant).dict(),
            registered=bool(getattr(participant, "_registered")),
            attended_this_session=bool(getattr(participant, "_attended")),
            session_count=int(getattr(participant, "_session_count")),
            date_joined=participant.date_joined,
        )
        for participant in page
    ]
    return items, next_cursor, total_eligible_count, total_matching_count


@router.get(
    "/sessions/{session_slug}/participants",
    response={**ERROR_RESPONSES, 200: SessionParticipantsPageSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_session_participants",
    operation_id="messages_session_participants",
)
def list_session_participants(
    request: HttpRequest,
    session_slug: str,
    audience: Literal["attendees", "joined"] = "attendees",
    limit: int = Query(DEFAULT_SESSION_PARTICIPANT_PAGE_SIZE, ge=1, le=MAX_SESSION_PARTICIPANT_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> SessionParticipantsPageSchema:
    items, next_cursor, total_eligible_count, total_matching_count = _session_participant_page(
        request, session_slug, audience=audience, limit=limit, search=search, cursor=cursor
    )
    return SessionParticipantsPageSchema(
        items=items,
        next_cursor=next_cursor,
        total_eligible_participant_count=total_eligible_count,
        total_matching_participant_count=total_matching_count,
    )


@router.get(
    "/sessions/{session_slug}/participants/{user_slug}",
    response={**ERROR_RESPONSES, 200: SessionParticipantProfileSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_session_participant_profile",
    operation_id="messages_session_participant_profile",
)
def get_session_participant_profile(
    request: HttpRequest,
    session_slug: str,
    user_slug: str,
    audience: Literal["attendees", "joined"] = "attendees",
) -> SessionParticipantProfileSchema:
    keeper: User = request.user  # type: ignore
    session = _authorized_session(keeper, session_slug)
    consume_local_limit(keeper.pk, "session_participants", limit=60, window=timedelta(minutes=1))
    participant = get_object_or_404(
        _annotated_session_participants(session, audience, include_email=True), slug=user_slug
    )
    return SessionParticipantProfileSchema(
        **_peer_schema(participant).dict(),
        registered=bool(getattr(participant, "_registered")),
        attended_this_session=bool(getattr(participant, "_attended")),
        session_count=int(getattr(participant, "_session_count")),
        date_joined=participant.date_joined,
        email=participant.email,
    )


@router.post(
    "/sessions/{session_slug}/messages",
    response={**ERROR_RESPONSES, 200: BulkSessionMessageResponseSchema, 429: MessagingErrorSchema},
    openapi_extra=RATE_LIMIT_OPENAPI_EXTRA,
    url_name="messages_session_send",
    operation_id="messages_session_send",
)
def post_session_message(
    request: HttpRequest, session_slug: str, payload: BulkSessionMessageSchema
) -> BulkSessionMessageResponseSchema:
    keeper: User = request.user  # type: ignore
    try:
        result = send_session_message(
            keeper,
            session_slug,
            body=payload.body,
            client_request_id=payload.client_request_id,
            audience=payload.audience,
            recipient_slugs=payload.recipient_slugs,
        )
    except (SessionNotFound, SessionForbidden) as error:
        raise Http404 from error
    except AudienceChanged as error:
        raise HttpError(409, "audience_changed") from error
    except BulkRequestConflict as error:
        raise HttpError(409, "idempotency_conflict") from error
    except AudienceLimitExceeded as error:
        raise HttpError(422, "audience_limit_exceeded") from error
    except InvalidRecipientSelection as error:
        raise HttpError(422, "invalid_recipient_selection") from error
    except InvalidAudience as error:
        raise HttpError(422, "invalid_request") from error
    return BulkSessionMessageResponseSchema(sent_count=result.sent_count)
