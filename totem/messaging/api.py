import base64
import json
from datetime import datetime
from uuid import UUID

from django.conf import settings
from django.db.models import Exists, OuterRef, Q, Sum
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError

from totem.spaces.models import Session, Space
from totem.users.models import User

from .models import Conversation, Message
from .schemas import (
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
    SpaceSharePreferenceResponseSchema,
    SpaceSharePreferenceSchema,
)
from .services import (
    MessagingError,
    authorized_message_session_contexts,
    can_manage_session_audience,
    can_send_conversation,
    can_view_conversation,
    conversation_inbox_queryset,
    eligible_session_participants,
    get_message_history,
    mark_read,
    recipient_page,
    send_message,
    update_space_share_consent,
    valid_session_pair,
)
from .services import (
    resolve_conversation as get_or_create_conversation,
)

router = Router(tags=["messages"])


def _encode_cursor(*values: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(values, separators=(",", ":")).encode()).decode().rstrip("=")


def _decode_cursor(cursor: str | None, count: int) -> tuple:
    if cursor is None:
        return ()
    try:
        decoded = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        values = tuple(json.loads(decoded))
        if len(values) != count:
            raise ValueError
        return values
    except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
        raise HttpError(422, "invalid_cursor") from None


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


def _message(message: Message, *, session_context_valid: bool = False) -> MessageSchema:
    return MessageSchema(
        id=str(message.public_id),
        conversation_id=str(message.conversation.public_id),
        sender_id=message.sender.slug,
        text=message.text,
        sent_at=message.date_created,
        client_message_id=message.client_message_id,
        session_slug=(message.session.slug if message.session_id and session_context_valid else None),
        purpose=message.purpose,
        space_slug=message.shared_space.slug if message.shared_space_id else None,
    )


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
    session_context_valid: bool = False,
) -> ConversationSummarySchema:
    peer = conversation.participant if conversation.keeper_id == user.pk else conversation.keeper
    latest = getattr(conversation, "_latest", None)
    return ConversationSummarySchema(
        id=str(conversation.public_id),
        peer=_public_user(peer),
        last_message=_message(latest, session_context_valid=session_context_valid) if latest else None,
        latest_activity_at=latest.date_created if latest else None,
        unread_count=getattr(conversation, "_unread_count", 0),
        can_send=(
            eligibility_authorized
            or can_send_conversation(
                user,
                conversation,
                relationship_is_eligible=True,
                has_history=getattr(conversation, "_has_messages", latest is not None),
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
    limit: int = Query(20, ge=1, le=50),
    cursor: str | None = None,
    search: str | None = None,
    session_slug: str | None = None,
):
    user = _user(request)
    visible = conversation_inbox_queryset(user).filter(_has_messages=True)
    total_unread = visible.aggregate(total=Sum("_unread_count"))["total"] or 0
    queryset = visible
    if search:
        queryset = queryset.filter(
            Q(keeper=user, participant__name__icontains=search) | Q(participant=user, keeper__name__icontains=search)
        )
    cursor_values = _decode_cursor(cursor, 2)
    if cursor_values:
        try:
            modified = datetime.fromisoformat(cursor_values[0])
            pk = int(cursor_values[1])
        except (TypeError, ValueError):
            raise HttpError(422, "invalid_cursor") from None
        queryset = queryset.filter(Q(date_modified__lt=modified) | Q(date_modified=modified, pk__lt=pk))
    rows = list(queryset.order_by("-date_modified", "-pk")[: limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    latest = {
        message.pk: message
        for message in Message.objects.filter(pk__in=[row._latest_id for row in rows]).select_related(
            "sender", "conversation__keeper", "conversation__participant", "session", "shared_space"
        )
    }
    for row in rows:
        row._latest = latest.get(row._latest_id)
        row._has_messages = True
    help_rows = []
    if session_slug is not None:
        session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
        if session.space.author_id != user.pk or not can_manage_session_audience(user, session):
            raise Http404
        room = getattr(session, "room", None)
        banned = room.banned_participants if room is not None else []
        participants = (
            session.attendees.filter(is_active=True)
            .values("pk")
            .union(session.joined.filter(is_active=True).values("pk"))
        )
        help_messages = Message.objects.filter(
            conversation_id=OuterRef("pk"),
            session=session,
            purpose=Message.Purpose.JOIN_HELP,
            read_at__isnull=True,
        ).exclude(sender=user)
        help_rows = list(
            visible.filter(
                Q(keeper=user, participant_id__in=participants) | Q(participant=user, keeper_id__in=participants)
            )
            .exclude(participant__slug__in=banned)
            .annotate(_has_current_help=Exists(help_messages))
            .filter(_has_current_help=True)
            .order_by("-date_modified", "-pk")[:50]
        )
        help_latest = {
            message.pk: message
            for message in Message.objects.filter(pk__in=[row._latest_id for row in help_rows]).select_related(
                "sender", "conversation__keeper", "conversation__participant", "session", "shared_space"
            )
        }
        for row in help_rows:
            row._latest = help_latest.get(row._latest_id)
            row._has_messages = True
            row._unread_count = getattr(row, "_unread_count", 0)
    context_messages = list(
        {message.pk: message for message in [row._latest for row in rows + help_rows] if message}.values()
    )
    authorized_contexts = authorized_message_session_contexts(context_messages)
    return ConversationPageSchema(
        items=[
            _summary(
                row,
                user,
                eligibility_authorized=True,
                session_context_valid=bool(row._latest and row._latest.pk in authorized_contexts),
            )
            for row in rows
        ],
        total_unread_count=total_unread,
        next_cursor=_encode_cursor(rows[-1].date_modified.isoformat(), rows[-1].pk) if has_more and rows else None,
        current_session_help=[
            _summary(
                row,
                user,
                eligibility_authorized=True,
                session_context_valid=bool(row._latest and row._latest.pk in authorized_contexts),
            )
            for row in help_rows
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
    if payload.session_slug:
        session = get_object_or_404(Session.objects.select_related("space", "room"), slug=payload.session_slug)
        if not valid_session_pair(user, recipient, session):
            raise Http404
    try:
        conversation = get_or_create_conversation(user, recipient)
    except MessagingError as error:
        raise Http404 from error
    conversation = conversation_inbox_queryset(user).get(pk=conversation.pk)
    latest = (
        Message.objects.filter(conversation=conversation)
        .select_related("sender", "conversation__keeper", "conversation__participant", "session", "shared_space")
        .order_by("-date_created", "-pk")
        .first()
    )
    conversation._latest = latest
    conversation._has_messages = latest is not None
    authorized_contexts = authorized_message_session_contexts([latest]) if latest is not None else set()
    return _summary(conversation, user, session_context_valid=bool(latest and latest.pk in authorized_contexts))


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
    setattr(
        conversation, "_unread_count", conversation.messages.filter(read_at__isnull=True).exclude(sender=user).count()
    )
    setattr(
        conversation,
        "_latest",
        conversation.messages.select_related("sender", "conversation__keeper", "conversation__participant", "session")
        .order_by("-date_created", "-pk")
        .first(),
    )
    authorized_contexts = (
        authorized_message_session_contexts([conversation._latest]) if conversation._latest is not None else set()
    )
    return _summary(
        conversation,
        user,
        session_context_valid=bool(conversation._latest and conversation._latest.pk in authorized_contexts),
    )


@router.get(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessagePageSchema},
    url_name="messages_history",
    operation_id="messages_history",
)
def get_messages(
    request: HttpRequest,
    conversation_id: str,
    limit: int = Query(30, ge=1, le=50),
    before_id: str | None = None,
    after_id: str | None = None,
):
    user = _user(request)
    conversation = _conversation_by_id(conversation_id)
    try:
        page = get_message_history(user, conversation, limit=limit, before_id=before_id, after_id=after_id)
    except MessagingError as error:
        if error.args[0] == "conversation_not_found":
            raise Http404 from None
        raise HttpError(422, error.args[0]) from None
    authorized_contexts = authorized_message_session_contexts(page.items)
    return MessagePageSchema(
        items=[_message(message, session_context_valid=message.pk in authorized_contexts) for message in page.items],
        has_more_older=page.has_more_older,
        has_more_newer=page.has_more_newer,
        next_before_id=page.next_before_id,
        next_after_id=page.next_after_id,
    )


@router.post(
    "/conversations/{conversation_id}/messages",
    response={**ERROR, 200: MessageSchema, 201: MessageSchema, 429: MessagingErrorSchema},
    url_name="messages_send",
    operation_id="messages_send",
)
def post_message(request: HttpRequest, conversation_id: str, payload: SendMessageSchema):
    space = None
    if payload.space_slug is not None:
        space = Space.objects.filter(slug=payload.space_slug).first()
        if space is None:
            raise HttpError(422, "invalid_message_context")
    try:
        message, created = send_message(
            _user(request),
            conversation_id,
            payload.text,
            payload.client_message_id,
            session_slug=payload.session_slug,
            purpose=payload.purpose,
            shared_space=space,
        )
    except MessagingError as error:
        if str(error) == "idempotency_conflict":
            raise HttpError(409, str(error)) from error
        if str(error) in {"invalid_message", "invalid_message_context", "space_sharing_disabled"}:
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    message = Message.objects.select_related(
        "conversation__keeper", "conversation__participant", "sender", "session", "shared_space"
    ).get(pk=message.pk)
    authorized_contexts = authorized_message_session_contexts([message])
    return Status(201 if created else 200, _message(message, session_context_valid=message.pk in authorized_contexts))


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
        if str(error) == "invalid_read_marker":
            raise HttpError(422, str(error)) from error
        raise Http404 from error
    conversation = _conversation_by_id(conversation_id)
    count = conversation.messages.filter(read_at__isnull=True).exclude(sender=_user(request)).count()
    return ReadStateSchema(unread_count=count)


@router.get(
    "/recipients",
    response={**ERROR, 200: RecipientPageSchema},
    url_name="messages_recipients",
    operation_id="messages_recipients",
)
def list_recipients(
    request: HttpRequest, limit: int = Query(20, ge=1, le=50), cursor: str | None = None, search: str | None = None
):
    user = _user(request)
    if search and len(search) > 100:
        raise HttpError(422, "invalid_request")
    cursor_values = _decode_cursor(cursor, 3)
    recipient_cursor = None
    if cursor_values:
        try:
            if cursor_values[0] is not None and not isinstance(cursor_values[0], str):
                raise ValueError
            if not isinstance(cursor_values[1], str):
                raise ValueError
            start = datetime.fromisoformat(cursor_values[0]) if cursor_values[0] is not None else None
            name = cursor_values[1]
            pk = int(cursor_values[2])
            if pk < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise HttpError(422, "invalid_cursor") from None
        recipient_cursor = (start, name, pk)
    rows = recipient_page(user, search=(search or "").strip(), limit=limit + 1, cursor=recipient_cursor)
    page = rows[:limit]
    items = [
        RecipientSchema.model_validate(
            {
                **_public_user(row["user"]),
                "recent_session_title": row["title"],
                "recent_session_start": row["start"],
                "recent_session_slug": row["user"]._session_slug,
                "allowed_actions": ["message"],
            }
        )
        for row in page
    ]
    return RecipientPageSchema(
        items=items,
        next_cursor=(
            _encode_cursor(
                page[-1]["start"].isoformat() if page[-1]["start"] is not None else None,
                page[-1]["user"].name,
                page[-1]["user"].pk,
            )
            if len(rows) > limit and page
            else None
        ),
    )


@router.put(
    "/preferences/{peer_slug}",
    response={**ERROR, 200: SpaceSharePreferenceResponseSchema},
    url_name="messages_preference",
    operation_id="messages_preference",
)
def update_space_share_preference(request: HttpRequest, peer_slug: str, payload: SpaceSharePreferenceSchema):
    user = _user(request)
    peer = get_object_or_404(User.objects.select_related("keeper_profile"), slug=peer_slug)
    consent = update_space_share_consent(user, peer, payload.allow_space_updates)
    if consent is None:
        raise Http404
    return SpaceSharePreferenceResponseSchema(
        allow_space_updates=consent.allow_space_updates,
        consented_at=consent.consented_at,
    )


@router.get(
    "/sessions/{session_slug}/participants",
    response={**ERROR, 200: SessionParticipantsPageSchema},
    url_name="messages_session_participants",
    operation_id="messages_session_participants",
)
def list_session_participants(
    request: HttpRequest,
    session_slug: str,
    limit: int = Query(30, ge=1, le=50),
    cursor: str | None = None,
    search: str | None = None,
):
    keeper = _user(request)
    session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
    if not can_manage_session_audience(keeper, session):
        raise Http404
    users = eligible_session_participants(session)
    total = users.count()
    if search:
        users = users.filter(name__icontains=search.strip())
    matching = users.count()

    cursor_values = _decode_cursor(cursor, 2)
    if cursor_values:
        try:
            if not isinstance(cursor_values[0], str):
                raise ValueError
            name = cursor_values[0]
            pk = int(cursor_values[1])
            if pk < 1:
                raise ValueError
        except (TypeError, ValueError):
            raise HttpError(422, "invalid_cursor") from None
        users = users.filter(Q(name__gt=name) | Q(name=name, pk__gt=pk))
    page = list(users.select_related("keeper_profile").order_by("name", "pk")[: limit + 1])
    more = len(page) > limit
    page = page[:limit]
    items = [SessionParticipantSchema.model_validate(_public_user(user)) for user in page]
    return SessionParticipantsPageSchema(
        items=items,
        next_cursor=_encode_cursor(page[-1].name, page[-1].pk) if more and page else None,
        total_eligible_participant_count=total,
        total_matching_participant_count=matching,
    )
