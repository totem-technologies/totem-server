import hashlib
import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from totem.spaces.models import Session
from totem.users.models import User

from .models import BulkMessageRequest, Conversation, InboxState, Message
from .policy import can_manage_session_audience, eligible_session_participants
from .services import (
    ConversationForbidden,
    _ensure_inbox_states,
    _lock_inbox_states,
    _lock_messaging_users,
    _schedule_message_notifications,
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


def session_audience(session: Session, audience: str) -> tuple[QuerySet[User], str]:
    users = eligible_session_participants(session, audience)
    digest = hashlib.sha256(f"{session.pk}:{audience}:".encode())
    for user_id in users.values_list("pk", flat=True).iterator(chunk_size=1000):
        digest.update(f"{user_id},".encode())
    return users, digest.hexdigest()


def _selected_recipient_ids(
    audience: QuerySet[User],
    *,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> list[int]:
    if all_recipients:
        if recipient_slugs is not None:
            raise InvalidRecipientSelection("Choose all recipients or a selected recipient list.")
        if len(excluded_recipient_slugs) != len(set(excluded_recipient_slugs)):
            raise InvalidRecipientSelection("Excluded recipients cannot contain duplicates.")
        exclusions = audience.filter(slug__in=excluded_recipient_slugs)
        if exclusions.count() != len(excluded_recipient_slugs):
            raise InvalidRecipientSelection("Every exclusion must belong to the session audience.")
        selected = audience.exclude(slug__in=excluded_recipient_slugs)
    else:
        if recipient_slugs is None or excluded_recipient_slugs:
            raise InvalidRecipientSelection("Provide recipients or choose all recipients with exclusions.")
        if len(recipient_slugs) != len(set(recipient_slugs)):
            raise InvalidRecipientSelection("Recipient list cannot contain duplicates.")
        selected = audience.filter(slug__in=recipient_slugs)
        if selected.count() != len(recipient_slugs):
            raise InvalidRecipientSelection("Every selected recipient must belong to the session audience.")

    selected_count = selected.count()
    if not selected_count:
        raise InvalidRecipientSelection("Select at least one recipient.")
    if selected_count > MAX_SESSION_MESSAGE_AUDIENCE:
        raise AudienceLimitExceeded
    return list(selected.order_by("pk").values_list("pk", flat=True))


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
        preliminary_session = Session.objects.select_related("space", "room").get(slug=session_slug)
    except Session.DoesNotExist as error:
        raise SessionNotFound from error
    initial_audience, _initial_version = session_audience(preliminary_session, audience)
    initial_selected_ids = _selected_recipient_ids(
        initial_audience,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    _ensure_inbox_states({keeper.pk, *initial_selected_ids})
    try:
        locked_users = _lock_messaging_users({keeper.pk, *initial_selected_ids})
    except ConversationForbidden as error:
        raise SessionForbidden from error
    keeper = locked_users[keeper.pk]

    try:
        session = Session.objects.select_for_update(of=("self",)).select_related("space", "room").get(slug=session_slug)
    except Session.DoesNotExist as error:
        raise SessionNotFound from error
    if not can_manage_session_audience(keeper, session):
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
    request_record, created = BulkMessageRequest.objects.get_or_create(
        keeper=keeper,
        client_request_id=client_request_id,
        defaults={"request_hash": request_hash},
    )
    if not created:
        if request_record.request_hash != request_hash:
            raise BulkRequestConflict
        return BulkSendResult(request_record.sent_count, [], False)

    audience_queryset, current_version = session_audience(session, audience)
    if audience_version != current_version:
        raise AudienceChanged
    selected_ids = _selected_recipient_ids(
        audience_queryset,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    if selected_ids != initial_selected_ids:
        raise AudienceChanged

    consume_persistent_limit(keeper.pk, "bulk_send", limit=5, window=timedelta(minutes=1))
    recipients = [locked_users[user_id] for user_id in selected_ids]
    states = _lock_inbox_states({keeper.pk, *selected_ids})
    existing_participants = set(
        Conversation.objects.filter(keeper=keeper, participant_id__in=selected_ids).values_list(
            "participant_id", flat=True
        )
    )
    Conversation.objects.bulk_create(
        [
            Conversation(
                keeper=keeper,
                participant=recipient,
                keeper_was_keeper=True,
                participant_was_keeper=False,
            )
            for recipient in recipients
            if recipient.pk not in existing_participants
        ]
    )
    conversations = list(Conversation.objects.filter(keeper=keeper, participant_id__in=selected_ids))
    conversation_ids_by_participant = {conversation.participant_id: conversation.pk for conversation in conversations}
    locked_conversations = {
        conversation.pk: conversation
        for conversation in Conversation.objects.select_for_update(of=("self",))
        .filter(pk__in=[conversation.pk for conversation in conversations])
        .order_by("pk")
    }
    keeper_state = states[keeper.pk]
    messages: list[Message] = []
    now_count = len(recipients)
    keeper_revision_start = keeper_state.revision
    for offset, recipient in enumerate(recipients, start=1):
        conversation = locked_conversations[conversation_ids_by_participant[recipient.pk]]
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
    keeper_state.revision += now_count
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
