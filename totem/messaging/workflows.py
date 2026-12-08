import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from totem.spaces.models import Session
from totem.users.models import User

from .models import BulkMessageRequest, Conversation, InboxState, Message
from .policy import (
    can_manage_session_audience,
    can_send_conversation,
    conversation_pairs_for_user,
    eligible_session_participants,
)
from .services import (
    ConversationForbidden,
    _ensure_inbox_states,
    _get_messaging_users,
    _lock_inbox_states,
    _schedule_message_notifications,
    reorient_empty_conversation,
)
from .throttling import consume_persistent_limit

MAX_SESSION_MESSAGE_AUDIENCE = 100


class SessionNotFound(Exception):
    pass


class SessionForbidden(Exception):
    pass


class AudienceChanged(Exception):
    pass


class InvalidAudience(Exception):
    pass


class InvalidRecipientSelection(InvalidAudience):
    pass


class AudienceLimitExceeded(InvalidAudience):
    pass


class BulkRequestConflict(Exception):
    pass


@dataclass(frozen=True)
class BulkSendResult:
    sent_count: int
    messages: list[Message]
    created: bool


def session_audience(session: Session, audience: str) -> tuple[list[tuple[int, str]], str]:
    members = list(eligible_session_participants(session, audience).values_list("pk", "slug"))
    digest = hashlib.sha256(f"{session.pk}:{audience}:".encode())
    for user_id, _slug in members:
        digest.update(f"{user_id},".encode())
    return members, digest.hexdigest()


def _selected_recipient_ids(
    audience: list[tuple[int, str]],
    *,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> tuple[list[int], bool, int]:
    if all_recipients:
        if recipient_slugs is not None or len(excluded_recipient_slugs) != len(set(excluded_recipient_slugs)):
            return [], False, 0
        exclusions = set(excluded_recipient_slugs)
        found_exclusions: set[str] = set()
        selected_ids: list[int] = []
        selected_count = 0
        for user_id, slug in audience:
            if slug in exclusions:
                found_exclusions.add(slug)
                continue
            selected_count += 1
            if selected_count <= MAX_SESSION_MESSAGE_AUDIENCE + 1:
                selected_ids.append(user_id)
        return selected_ids, found_exclusions == exclusions, selected_count

    if recipient_slugs is None or excluded_recipient_slugs or len(recipient_slugs) != len(set(recipient_slugs)):
        return [], False, 0
    requested = set(recipient_slugs)
    found: set[str] = set()
    selected_ids: list[int] = []
    for user_id, slug in audience:
        if slug in requested:
            selected_ids.append(user_id)
            found.add(slug)
    return selected_ids, found == requested, len(selected_ids)


def _request_hash(
    *,
    session_slug: str,
    body: str,
    audience_version: str,
    audience: str,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> str:
    payload = {
        "session_slug": session_slug,
        "body": body,
        "audience_version": audience_version,
        "audience": audience,
        "recipient_slugs": sorted(recipient_slugs) if recipient_slugs is not None else None,
        "all_recipients": all_recipients,
        "excluded_recipient_slugs": sorted(excluded_recipient_slugs),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _existing_bulk_result(keeper_id: int, client_request_id: UUID, request_hash: str) -> BulkSendResult | None:
    record = BulkMessageRequest.objects.filter(keeper_id=keeper_id, client_request_id=client_request_id).first()
    if record is None:
        return None
    if record.request_hash != request_hash:
        raise BulkRequestConflict
    return BulkSendResult(record.sent_count, [], False)


@transaction.atomic
def send_session_message(
    keeper: User,
    session_slug: str,
    *,
    body: str,
    client_request_id: UUID,
    audience_version: str,
    audience: str,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> BulkSendResult:
    if not body.strip():
        raise InvalidAudience("Message body must not be blank.")
    try:
        initial_session = Session.objects.select_related("space", "room").get(slug=session_slug)
    except Session.DoesNotExist as error:
        raise SessionNotFound from error
    if not can_manage_session_audience(keeper, initial_session):
        raise SessionForbidden

    request_hash = _request_hash(
        session_slug=session_slug,
        body=body,
        audience_version=audience_version,
        audience=audience,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    existing = _existing_bulk_result(keeper.pk, client_request_id, request_hash)
    if existing is not None:
        _ensure_inbox_states({keeper.pk})
        _lock_inbox_states({keeper.pk})
        try:
            keeper = _get_messaging_users({keeper.pk})[keeper.pk]
        except ConversationForbidden as error:
            raise SessionForbidden from error
        try:
            session = (
                Session.objects.select_for_update(of=("self", "space"))
                .select_related("space", "room")
                .get(pk=initial_session.pk)
            )
        except Session.DoesNotExist as error:
            raise SessionNotFound from error
        if not can_manage_session_audience(keeper, session):
            raise SessionForbidden
        return _existing_bulk_result(keeper.pk, client_request_id, request_hash) or existing

    initial_audience, initial_version = session_audience(initial_session, audience)
    initial_ids, _valid, initial_count = _selected_recipient_ids(
        initial_audience,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    lock_ids = initial_ids if _valid and initial_count <= MAX_SESSION_MESSAGE_AUDIENCE else []
    user_ids = {keeper.pk, *lock_ids}
    _ensure_inbox_states(user_ids)
    states = _lock_inbox_states(user_ids)
    try:
        locked_users = _get_messaging_users(user_ids)
    except ConversationForbidden as error:
        raise SessionForbidden from error
    keeper = locked_users[keeper.pk]
    try:
        session = (
            Session.objects.select_for_update(of=("self", "space"))
            .select_related("space", "room")
            .get(pk=initial_session.pk)
        )
    except Session.DoesNotExist as error:
        raise SessionNotFound from error
    if not can_manage_session_audience(keeper, session):
        raise SessionForbidden

    existing = _existing_bulk_result(keeper.pk, client_request_id, request_hash)
    if existing is not None:
        return existing

    current_audience, current_version = session_audience(session, audience)
    if current_version != initial_version or audience_version != current_version:
        raise AudienceChanged
    selected_ids, valid_selection, selected_count = _selected_recipient_ids(
        current_audience,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    if not valid_selection or not selected_count:
        raise InvalidRecipientSelection
    if selected_count > MAX_SESSION_MESSAGE_AUDIENCE:
        raise AudienceLimitExceeded
    selected_id_set = set(selected_ids)
    if not selected_id_set.issubset(locked_users):
        raise AudienceChanged

    consume_persistent_limit(keeper.pk, "bulk_send", limit=5, window=timedelta(minutes=1))
    recipients = [locked_users[user_id] for user_id in selected_ids]
    pair_queryset = conversation_pairs_for_user(keeper.pk, selected_ids)
    existing_conversations = list(
        pair_queryset.select_for_update(of=("self",)).select_related(
            "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
        )
    )
    conversations_by_recipient: dict[int, Conversation] = {}
    for conversation in existing_conversations:
        recipient_id = conversation.participant_id if conversation.keeper_id == keeper.pk else conversation.keeper_id
        if recipient_id in conversations_by_recipient:
            raise InvalidRecipientSelection
        recipient = locked_users[recipient_id]
        if not can_send_conversation(
            keeper, conversation, relationship_is_eligible=recipient_id in selected_id_set
        ) and not reorient_empty_conversation(conversation, keeper, recipient):
            raise InvalidRecipientSelection
        conversations_by_recipient[recipient_id] = conversation

    new_conversations = [
        Conversation(
            keeper=keeper,
            participant=recipient,
            roles_were_eligible=True,
        )
        for recipient in recipients
        if recipient.pk not in conversations_by_recipient
    ]
    Conversation.objects.bulk_create(new_conversations)
    locked_conversations = {
        conversation.pk: conversation
        for conversation in conversation_pairs_for_user(keeper.pk, selected_ids)
        .select_for_update(of=("self",))
        .order_by("pk")
    }
    conversation_by_recipient = {
        conversation.participant_id if conversation.keeper_id == keeper.pk else conversation.keeper_id: conversation
        for conversation in locked_conversations.values()
    }

    request_record, created = BulkMessageRequest.objects.get_or_create(
        keeper=keeper,
        client_request_id=client_request_id,
        defaults={"request_hash": request_hash},
    )
    if not created:
        if request_record.request_hash != request_hash:
            raise BulkRequestConflict
        return BulkSendResult(request_record.sent_count, [], False)

    keeper_state = states[keeper.pk]
    messages: list[Message] = []
    keeper_revision_start = keeper_state.revision
    for offset, recipient in enumerate(recipients, start=1):
        conversation = conversation_by_recipient[recipient.pk]
        message = Message(
            conversation=conversation,
            sender=keeper,
            sequence=conversation.latest_message_sequence + 1,
            body=body,
            client_message_id=uuid4(),
        )
        messages.append(message)
        recipient_state = states[recipient.pk]
        recipient_state.revision += 1
        recipient_state.total_unread_count += 1
        conversation.participant_unread_count += 1
        conversation.keeper_revision = keeper_revision_start + offset
        conversation.participant_revision = recipient_state.revision

    Message.objects.bulk_create(messages)
    now = timezone.now()
    for message in messages:
        conversation = message.conversation
        conversation.latest_message = message
        conversation.latest_message_at = message.date_created
        conversation.latest_message_sequence = message.sequence
        conversation.date_modified = now
    keeper_state.revision += len(messages)
    InboxState.objects.bulk_update(list(states.values()), ["revision", "total_unread_count"])
    Conversation.objects.bulk_update(
        list(locked_conversations.values()),
        [
            "latest_message",
            "latest_message_at",
            "latest_message_sequence",
            "participant_unread_count",
            "keeper_revision",
            "participant_revision",
            "date_modified",
        ],
    )
    request_record.sent_count = len(messages)
    request_record.save(update_fields=["sent_count"])
    _schedule_message_notifications(
        [(message.conversation.participant_id, message.conversation.slug, message.slug) for message in messages]
    )
    return BulkSendResult(len(messages), messages, True)
