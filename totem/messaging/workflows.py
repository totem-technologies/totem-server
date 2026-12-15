import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import IntegrityError, transaction
from django.utils import timezone

from totem.spaces.models import Session
from totem.users.models import User

from .models import BulkMessageRequest, Conversation, Message
from .policy import (
    can_manage_session_audience,
    can_send_conversation,
    conversation_pairs_for_user,
    eligible_session_participants,
)
from .services import (
    ConversationForbidden,
    _lock_messaging_users,
    _schedule_message_notifications,
    _update_conversation_message_state,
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


def _request_hash(*, session_slug: str, body: str, audience: str, recipient_slugs: list[str]) -> str:
    payload = {
        "session_slug": session_slug,
        "body": body,
        "audience": audience,
        "recipient_slugs": sorted(recipient_slugs),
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
    audience: str,
    recipient_slugs: list[str],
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
        audience=audience,
        recipient_slugs=recipient_slugs,
    )
    existing = _existing_bulk_result(keeper.pk, client_request_id, request_hash)
    if existing is not None:
        try:
            keeper = _lock_messaging_users({keeper.pk})[keeper.pk]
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

    if not recipient_slugs or len(recipient_slugs) > MAX_SESSION_MESSAGE_AUDIENCE:
        raise AudienceLimitExceeded
    if len(recipient_slugs) != len(set(recipient_slugs)):
        raise InvalidRecipientSelection
    initially_eligible_ids = list(
        eligible_session_participants(initial_session, audience)
        .filter(slug__in=recipient_slugs)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if len(initially_eligible_ids) != len(recipient_slugs):
        raise InvalidRecipientSelection
    user_ids = {keeper.pk, *initially_eligible_ids}
    try:
        locked_users = _lock_messaging_users(user_ids)
    except ConversationForbidden as error:
        if User.objects.filter(pk=keeper.pk, is_active=True).exists():
            raise AudienceChanged from error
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

    membership_through = Session.attendees.through if audience == "attendees" else Session.joined.through
    locked_membership_ids = list(
        membership_through.objects.select_for_update()
        .filter(session_id=session.pk, user_id__in=initially_eligible_ids)
        .order_by("user_id")
        .values_list("user_id", flat=True)
    )
    if set(locked_membership_ids) != set(initially_eligible_ids):
        raise AudienceChanged
    selected_ids = list(
        eligible_session_participants(session, audience)
        .filter(pk__in=initially_eligible_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if set(selected_ids) != set(initially_eligible_ids):
        raise AudienceChanged
    selected_id_set = set(selected_ids)
    recipients = [locked_users[user_id] for user_id in selected_ids]

    consume_persistent_limit(keeper.pk, "bulk_send", limit=5, window=timedelta(minutes=1))
    pair_queryset = conversation_pairs_for_user(keeper.pk, selected_ids)
    existing_conversations = list(
        pair_queryset.select_for_update(of=("self",))
        .select_related(
            "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
        )
        .order_by("pk")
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
    try:
        with transaction.atomic():
            Conversation.objects.bulk_create(new_conversations)
    except IntegrityError:
        existing_conversations = list(
            pair_queryset.select_for_update(of=("self",))
            .select_related(
                "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
            )
            .order_by("pk")
        )
        found_ids = {
            conversation.participant_id if conversation.keeper_id == keeper.pk else conversation.keeper_id
            for conversation in existing_conversations
        }
        missing_conversations = [
            conversation for conversation in new_conversations if conversation.participant_id not in found_ids
        ]
        if missing_conversations:
            with transaction.atomic():
                Conversation.objects.bulk_create(missing_conversations)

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

    messages: list[Message] = []
    for recipient in recipients:
        conversation = conversation_by_recipient[recipient.pk]
        message = Message(
            conversation=conversation,
            sender=keeper,
            sequence=conversation.latest_message_sequence + 1,
            body=body,
            client_message_id=uuid4(),
        )
        messages.append(message)

        conversation.participant_unread_count += 1

    Message.objects.bulk_create(messages)
    now = timezone.now()
    for message in messages:
        conversation = message.conversation
        _update_conversation_message_state(conversation, message)
        conversation.date_modified = now

    Conversation.objects.bulk_update(
        list(locked_conversations.values()),
        [
            "latest_message",
            "latest_message_at",
            "latest_message_sequence",
            "participant_unread_count",
            "date_modified",
        ],
    )
    request_record.sent_count = len(messages)
    request_record.save(update_fields=["sent_count"])
    _schedule_message_notifications(
        [(message.conversation.participant_id, message.conversation.slug, message.slug) for message in messages]
    )
    return BulkSendResult(len(messages), messages, True)
