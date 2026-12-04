from typing import Any, Literal

from django.db import transaction
from django.db.models import Q
from django.http import Http404, HttpRequest
from django.shortcuts import get_object_or_404
from ninja import Query, Router, Status
from ninja.errors import HttpError

from totem.spaces.models import Session
from totem.spaces.participants import ParticipantInsight, participant_insights
from totem.users.models import KeeperProfile, User

from .cursors import (
    InvalidCursor,
    decode_inbox_cursor,
    decode_message_cursor,
    decode_recipient_cursor,
    decode_session_participant_cursor,
    decode_sync_cursor,
    encode_inbox_cursor,
    encode_message_cursor,
    encode_recipient_cursor,
    encode_session_participant_cursor,
    encode_sync_cursor,
)
from .models import Conversation, InboxState, Message
from .policy import can_access_conversation, can_message
from .schemas import (
    BulkSessionMessageResponseSchema,
    BulkSessionMessageSchema,
    ConversationCreateSchema,
    ConversationPageSchema,
    ConversationSummarySchema,
    MessagePageSchema,
    MessageSchema,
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
    SyncResponseSchema,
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
from .workflows import (
    AudienceChanged,
    BulkRequestConflict,
    InvalidAudience,
    SessionForbidden,
    SessionNotFound,
    send_session_message,
    session_audience,
)

router = Router(tags=["messages"])
DEFAULT_INBOX_PAGE_SIZE = 20
MAX_INBOX_PAGE_SIZE = 50
DEFAULT_MESSAGE_PAGE_SIZE = 30
MAX_MESSAGE_PAGE_SIZE = 100
MAX_PEER_SEARCH_LENGTH = 100
DEFAULT_SYNC_PAGE_SIZE = 50
MAX_SYNC_PAGE_SIZE = 100
DEFAULT_RECIPIENT_PAGE_SIZE = 20
MAX_RECIPIENT_PAGE_SIZE = 50
DEFAULT_SESSION_PARTICIPANT_PAGE_SIZE = 30
MAX_SESSION_PARTICIPANT_PAGE_SIZE = 100
MAX_RECIPIENT_SEARCH_LENGTH = 100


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


def _unchanged_sync_response(state: InboxState) -> SyncResponseSchema:
    return SyncResponseSchema(
        revision=str(state.revision),
        server_revision=str(state.revision),
        changed=False,
        reset=False,
        total_unread_count=state.total_unread_count,
        conversations=[],
        next_cursor=None,
    )


def _sync_page(
    user: User,
    state: InboxState,
    *,
    mode: Literal["bootstrap", "delta"],
    base_revision: int,
    anchor_revision: int,
    reset: bool,
    limit: int,
    after_revision: int | None = None,
    after_pk: int | None = None,
    cursor_reset: bool | None = None,
) -> SyncResponseSchema:
    revision_field = (
        "keeper_revision" if KeeperProfile.objects.filter(user_id=user.pk).exists() else "participant_revision"
    )
    conversations = Conversation.objects.filter(
        Q(keeper_id=user.pk) | Q(participant_id=user.pk),
        latest_message_at__isnull=False,
        **{f"{revision_field}__gt": base_revision, f"{revision_field}__lte": anchor_revision},
    ).select_related("keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile")
    if after_revision is not None and after_pk is not None:
        conversations = conversations.filter(
            Q(**{f"{revision_field}__gt": after_revision}) | Q(**{revision_field: after_revision}, pk__gt=after_pk)
        )

    rows = list(conversations.order_by(revision_field, "pk")[: limit + 1])
    has_more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = encode_sync_cursor(
            user_id=user.pk,
            mode=mode,
            anchor_revision=anchor_revision,
            base_revision=base_revision,
            last_revision=getattr(last, revision_field),
            last_conversation_pk=last.pk,
            reset=reset if cursor_reset is None else cursor_reset,
        )

    visible_rows = [conversation for conversation in rows if can_access_conversation(user, conversation)]
    return SyncResponseSchema(
        revision=str(anchor_revision),
        server_revision=str(state.revision),
        changed=True,
        reset=reset,
        total_unread_count=state.total_unread_count,
        conversations=[_summary_schema(conversation, user) for conversation in visible_rows],
        next_cursor=next_cursor,
    )


@router.get("/sync", response=SyncResponseSchema, url_name="messages_sync")
def sync_messages(
    request: HttpRequest,
    revision: str | None = None,
    cursor: str | None = None,
    limit: int = Query(DEFAULT_SYNC_PAGE_SIZE, ge=1, le=MAX_SYNC_PAGE_SIZE),
) -> SyncResponseSchema:
    user: User = request.user  # type: ignore
    if revision is not None and cursor is not None:
        raise HttpError(400, "Provide either revision or cursor, not both.")

    if cursor is not None:
        try:
            sync_cursor = decode_sync_cursor(cursor, user_id=user.pk)
        except InvalidCursor as error:
            raise _message_cursor_error() from error
        with transaction.atomic():
            state, _created = InboxState.objects.get_or_create(user=user)
            state = InboxState.objects.select_for_update().get(pk=state.pk)
            if sync_cursor.anchor_revision > state.revision:
                raise _message_cursor_error()
            return _sync_page(
                user,
                state,
                mode=sync_cursor.mode,
                base_revision=sync_cursor.base_revision,
                anchor_revision=sync_cursor.anchor_revision,
                reset=False,
                limit=limit,
                after_revision=sync_cursor.last_revision,
                after_pk=sync_cursor.last_conversation_pk,
                cursor_reset=sync_cursor.reset,
            )

    since_revision: int | None = None
    if revision is not None:
        try:
            since_revision = int(revision)
        except ValueError as error:
            raise HttpError(400, "Revision must be a non-negative integer.") from error
        if since_revision < 0:
            raise HttpError(400, "Revision must be a non-negative integer.")

    state, _created = InboxState.objects.get_or_create(user=user)
    if since_revision is not None and since_revision > state.revision:
        raise HttpError(400, "Revision is newer than the server revision.")
    if since_revision is not None and since_revision == state.revision and state.reset_revision <= since_revision:
        return _unchanged_sync_response(state)

    with transaction.atomic():
        state = InboxState.objects.select_for_update().get(pk=state.pk)
        if since_revision is not None and since_revision > state.revision:
            raise HttpError(400, "Revision is newer than the server revision.")
        if since_revision is not None and since_revision == state.revision and state.reset_revision <= since_revision:
            return _unchanged_sync_response(state)

        reset = since_revision is None or since_revision < state.reset_revision
        mode = "bootstrap" if reset else "delta"
        base_revision = 0 if reset else since_revision or 0
        return _sync_page(
            user,
            state,
            mode=mode,
            base_revision=base_revision,
            anchor_revision=state.revision,
            reset=reset,
            limit=limit,
        )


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


def _peer_schema(user: User) -> PeerSummarySchema:
    return PeerSummarySchema(
        slug=user.slug,
        name=user.name,
        avatar_type=user.profile_avatar_type,
        avatar_seed=user.profile_avatar_seed,
        avatar_url=user.profile_image.url if user.profile_image else None,
    )


def _authorized_session(keeper: User, session_slug: str) -> Session:
    if not keeper.is_active or not KeeperProfile.objects.filter(user_id=keeper.pk).exists():
        raise Http404
    session = get_object_or_404(Session.objects.select_related("space", "room"), slug=session_slug)
    if session.space.author_id != keeper.pk:
        raise Http404
    return session


def _relevant_session(session_data: dict[str, Any]) -> RelevantSessionSchema:
    return RelevantSessionSchema(
        slug=str(session_data["slug"]),
        title=str(session_data["title"]),
        start=session_data["start"],  # type: ignore[arg-type]
        cancelled=bool(session_data["cancelled"]),
    )


def _recipient_rows(
    user: User, search: str
) -> tuple[Literal["keeper", "participant"], list[tuple[User, dict[str, Any]]]]:
    relevant_by_user: dict[int, dict[str, Any]] = {}
    if KeeperProfile.objects.filter(user_id=user.pk).exists():
        role: Literal["keeper", "participant"] = "participant"
        for relation in ("attendees", "joined"):
            rows = Session.objects.filter(space__author_id=user.pk).values(
                "slug", "title", "start", "cancelled", "room__banned_participants", f"{relation}__pk"
            )
            for row in rows:
                peer_id = row[f"{relation}__pk"]
                if peer_id is None or peer_id == user.pk or peer_id in (row["room__banned_participants"] or []):
                    continue
                existing = relevant_by_user.get(peer_id)
                if existing is None or row["start"] > existing["start"]:
                    relevant_by_user[peer_id] = row
        peers = User.objects.filter(pk__in=relevant_by_user, is_active=True, keeper_profile__isnull=True)
    else:
        role = "keeper"
        rows = (
            Session.objects.filter(Q(attendees__pk=user.pk) | Q(joined__pk=user.pk))
            .filter(space__author__is_active=True, space__author__keeper_profile__isnull=False)
            .exclude(room__banned_participants__contains=[user.slug])
            .values("space__author_id", "slug", "title", "start", "cancelled")
            .distinct()
        )
        for row in rows:
            peer_id = row["space__author_id"]
            existing = relevant_by_user.get(peer_id)
            if existing is None or row["start"] > existing["start"]:
                relevant_by_user[peer_id] = {
                    "slug": row["slug"],
                    "title": row["title"],
                    "start": row["start"],
                    "cancelled": row["cancelled"],
                }
        peers = User.objects.filter(pk__in=relevant_by_user, is_active=True, keeper_profile__isnull=False)

    if not user.is_active:
        peers = peers.none()
    if search:
        peers = peers.filter(name__icontains=search)
    return role, [(peer, relevant_by_user[peer.pk]) for peer in peers if relevant_by_user[peer.pk]["start"]]


@router.get("/recipients", response=RecipientPageSchema, url_name="messages_recipients")
def list_recipients(
    request: HttpRequest,
    limit: int = Query(DEFAULT_RECIPIENT_PAGE_SIZE, ge=1, le=MAX_RECIPIENT_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> RecipientPageSchema:
    user: User = request.user  # type: ignore
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_RECIPIENT_SEARCH_LENGTH:
        raise HttpError(422, "Recipient search is too long.")
    role, candidates = _recipient_rows(user, normalized_search)
    candidates.sort(key=lambda item: (-item[1]["start"].timestamp(), item[0].name, item[0].pk))
    total_count = len(candidates)
    if cursor:
        try:
            marker = decode_recipient_cursor(cursor, user_id=user.pk, role=role, search=normalized_search)
        except InvalidCursor as error:
            raise _message_cursor_error() from error
        marker_key = (-marker.relevant_at.timestamp(), marker.name, marker.user_pk)
        candidates = [
            item for item in candidates if (-item[1]["start"].timestamp(), item[0].name, item[0].pk) > marker_key
        ]
    page = candidates[: limit + 1]
    has_more = len(page) > limit
    page = page[:limit]
    next_cursor = None
    if has_more and page:
        peer, relevant = page[-1]
        next_cursor = encode_recipient_cursor(
            user_id=user.pk,
            role=role,
            search=normalized_search,
            relevant_at=relevant["start"],
            name=peer.name,
            user_pk=peer.pk,
        )
    return RecipientPageSchema(
        items=[
            RecipientSchema(
                **_peer_schema(peer).dict(),
                role=role,
                can_message=True,
                relevant_session=_relevant_session(relevant),
            )
            for peer, relevant in page
        ],
        next_cursor=next_cursor,
        total_count=total_count,
    )


def _participant_stats(
    insight: ParticipantInsight, registered: bool, attended_this_session: bool
) -> tuple[int, int, int, bool]:
    attended = insight.attended + int(attended_this_session)
    rsvps = max(insight.rsvps + int(registered), attended)
    attendance_percent = round(100 * attended / rsvps) if rsvps else 0
    return rsvps, attended, attendance_percent, attended == 0


def _session_participant_page(
    request: HttpRequest,
    session_slug: str,
    *,
    audience: Literal["attendees", "joined"],
    limit: int,
    search: str | None,
    cursor: str | None,
) -> tuple[list[SessionParticipantSchema], str, str | None, int]:
    keeper: User = request.user  # type: ignore
    session = _authorized_session(keeper, session_slug)
    user_ids, version = session_audience(session, audience)
    normalized_search = (search or "").strip()
    if len(normalized_search) > MAX_RECIPIENT_SEARCH_LENGTH:
        raise HttpError(422, "Participant search is too long.")
    users = User.objects.filter(pk__in=user_ids, is_active=True, keeper_profile__isnull=True)
    if normalized_search:
        users = users.filter(name__icontains=normalized_search)
    total_count = users.count()
    if cursor:
        try:
            name, user_pk = decode_session_participant_cursor(
                cursor,
                user_id=keeper.pk,
                session_slug=session.slug,
                audience=audience,
                search=normalized_search,
                version=version,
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
            version=version,
            name=last.name,
            user_pk=last.pk,
        )

    insights = {insight.pk: insight for insight in participant_insights(session, [user.pk for user in page])}
    joined_ids = set(session.joined.filter(pk__in=[user.pk for user in page]).values_list("pk", flat=True))
    registered_ids = set(session.attendees.filter(pk__in=[user.pk for user in page]).values_list("pk", flat=True))
    items = []
    for participant in page:
        insight = insights[participant.pk]
        registered = participant.pk in registered_ids
        attended_this_session = participant.pk in joined_ids
        rsvps, attended, attendance_percent, first_time = _participant_stats(insight, registered, attended_this_session)
        items.append(
            SessionParticipantSchema(
                **_peer_schema(participant).dict(),
                registered=registered,
                attended_this_session=attended_this_session,
                rsvps=rsvps,
                attended=attended,
                attendance_percent=attendance_percent,
                first_time=first_time,
                banned=insight.banned,
                can_message=participant.is_active,
            )
        )
    return items, version, next_cursor, total_count


@router.get(
    "/sessions/{session_slug}/participants",
    response=SessionParticipantsPageSchema,
    url_name="messages_session_participants",
)
def list_session_participants(
    request: HttpRequest,
    session_slug: str,
    audience: Literal["attendees", "joined"] = "attendees",
    limit: int = Query(DEFAULT_SESSION_PARTICIPANT_PAGE_SIZE, ge=1, le=MAX_SESSION_PARTICIPANT_PAGE_SIZE),
    search: str | None = None,
    cursor: str | None = None,
) -> SessionParticipantsPageSchema:
    items, version, next_cursor, total_count = _session_participant_page(
        request, session_slug, audience=audience, limit=limit, search=search, cursor=cursor
    )
    return SessionParticipantsPageSchema(
        items=items,
        next_cursor=next_cursor,
        total_eligible_participant_count=total_count,
        audience_version=version,
    )


@router.get(
    "/sessions/{session_slug}/participants/{user_slug}",
    response=SessionParticipantProfileSchema,
    url_name="messages_session_participant_profile",
)
def get_session_participant_profile(
    request: HttpRequest,
    session_slug: str,
    user_slug: str,
    audience: Literal["attendees", "joined"] = "attendees",
) -> SessionParticipantProfileSchema:
    keeper: User = request.user  # type: ignore
    session = _authorized_session(keeper, session_slug)
    user_ids, _version = session_audience(session, audience)
    participant = get_object_or_404(
        User.objects.filter(pk__in=user_ids, is_active=True, keeper_profile__isnull=True), slug=user_slug
    )
    insight = next(
        insight for insight in participant_insights(session, [participant.pk]) if insight.pk == participant.pk
    )
    registered = session.attendees.filter(pk=participant.pk).exists()
    attended_this_session = session.joined.filter(pk=participant.pk).exists()
    rsvps, attended, attendance_percent, first_time = _participant_stats(insight, registered, attended_this_session)
    return SessionParticipantProfileSchema(
        **_peer_schema(participant).dict(),
        registered=registered,
        attended_this_session=attended_this_session,
        rsvps=rsvps,
        attended=attended,
        attendance_percent=attendance_percent,
        first_time=first_time,
        banned=insight.banned,
        can_message=participant.is_active,
        email=participant.email,
    )


@router.post(
    "/sessions/{session_slug}/messages",
    response=BulkSessionMessageResponseSchema,
    url_name="messages_session_send",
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
            audience_version=payload.audience_version,
            audience=payload.audience,
            recipient_slugs=payload.recipient_slugs,
            all_recipients=payload.all_recipients,
            excluded_recipient_slugs=payload.excluded_recipient_slugs,
        )
    except (SessionNotFound, SessionForbidden) as error:
        raise Http404 from error
    except (AudienceChanged, BulkRequestConflict) as error:
        raise HttpError(409, "The audience changed or this request ID was already used differently.") from error
    except InvalidAudience as error:
        raise HttpError(422, str(error)) from error
    return BulkSessionMessageResponseSchema(sent_count=result.sent_count)
