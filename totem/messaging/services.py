import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.db import connection, transaction

from totem.users.models import User

from .models import Conversation, Message
from .policy import can_send_conversation, can_view_conversation, has_message_history
from .throttling import consume_persistent_limit


class ConversationNotFound(Exception):
    pass


class ConversationForbidden(Exception):
    pass


class MessageConflict(Exception):
    pass


class InvalidMessageBody(Exception):
    pass


class InvalidReadMarker(Exception):
    pass


def _update_conversation_message_state(conversation: Conversation, message: Message) -> None:
    conversation.latest_message = message
    conversation.latest_message_at = message.date_created
    conversation.latest_message_sequence = message.sequence
    if message.sender_id == conversation.keeper_id:
        conversation.participant_unread_count += 1
    else:
        conversation.keeper_unread_count += 1


logger = logging.getLogger(__name__)


def _schedule_message_notifications(recipients: list[tuple[int, str, str]]) -> None:
    if not recipients:
        return

    def dispatch() -> None:
        try:
            from totem.notifications.services import send_message_notifications
            from totem.utils.pool import global_pool

            if not global_pool.try_add_task(send_message_notifications, recipients):
                logger.warning("Dropping best-effort message notification because the worker queue is full")
        except Exception as error:
            logger.warning("Could not schedule best-effort message notification (%s)", type(error).__name__)

    transaction.on_commit(dispatch)


@dataclass(frozen=True)
class ReadState:
    read_through_sequence: int
    unread_count: int


def _lock_messaging_users(user_ids: set[int]) -> dict[int, User]:
    # Prevent deletion without blocking unrelated non-key profile updates or FK checks.
    table_name = User._meta.db_table
    assert table_name is not None
    table = connection.ops.quote_name(table_name)
    user_id_column = User._meta.pk.column
    assert user_id_column is not None
    user_id = connection.ops.quote_name(user_id_column)
    users = {
        user.pk: user
        for user in User.objects.raw(
            f"SELECT * FROM {table} WHERE {user_id} = ANY(%s) ORDER BY {user_id} FOR KEY SHARE",
            [sorted(user_ids)],
        )
    }
    if users.keys() != user_ids or any(not user.is_active for user in users.values()):
        raise ConversationForbidden
    return users


def reorient_empty_conversation(conversation: Conversation, keeper: User, participant: User) -> bool:
    if (
        has_message_history(conversation)
        or conversation.latest_message_sequence != 0
        or conversation.keeper_read_through_sequence != 0
        or conversation.participant_read_through_sequence != 0
        or conversation.keeper_unread_count != 0
        or conversation.participant_unread_count != 0
    ):
        return False

    conversation.keeper = keeper
    conversation.participant = participant
    conversation.roles_were_eligible = True
    conversation.save(update_fields=["keeper", "participant", "roles_were_eligible", "date_modified"])
    return True


def _lock_authorized_conversation(user: User, conversation_id: str, *, sending: bool = False) -> Conversation:
    try:
        initial = Conversation.objects.select_related(
            "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
        ).get(slug=conversation_id)
    except Conversation.DoesNotExist as error:
        raise ConversationNotFound from error
    if not can_view_conversation(user, initial):
        raise ConversationForbidden

    users = _lock_messaging_users({initial.keeper_id, initial.participant_id})
    user = users[user.pk]
    try:
        conversation = (
            Conversation.objects.select_for_update(of=("self",))
            .select_related(
                "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
            )
            .get(slug=conversation_id)
        )
    except Conversation.DoesNotExist as error:
        raise ConversationNotFound from error
    authorized = can_send_conversation(user, conversation) if sending else can_view_conversation(user, conversation)
    if not authorized:
        raise ConversationForbidden
    return conversation


@transaction.atomic
def send_message(
    user: User,
    conversation_id: str,
    body: str,
    client_message_id: UUID,
) -> tuple[Message, bool]:
    if not body.strip():
        raise InvalidMessageBody("Message body must not be blank.")

    conversation = _lock_authorized_conversation(user, conversation_id, sending=True)
    existing = (
        Message.objects.select_related("sender", "conversation")
        .filter(sender=user, client_message_id=client_message_id)
        .first()
    )
    if existing is not None:
        if existing.conversation_id != conversation.pk or existing.body != body:
            raise MessageConflict
        return existing, False

    consume_persistent_limit(user.pk, "direct_send", limit=30, window=timedelta(minutes=1))
    message = Message.objects.create(
        conversation=conversation,
        sender=user,
        sequence=conversation.latest_message_sequence + 1,
        body=body,
        client_message_id=client_message_id,
    )

    recipient_id = conversation.participant_id if user.pk == conversation.keeper_id else conversation.keeper_id

    _update_conversation_message_state(conversation, message)

    conversation.save(
        update_fields=[
            "latest_message",
            "latest_message_at",
            "latest_message_sequence",
            "keeper_unread_count",
            "participant_unread_count",
            "date_modified",
        ]
    )
    _schedule_message_notifications([(recipient_id, conversation.slug, message.slug)])
    return message, True


@transaction.atomic
def mark_read(user: User, conversation_id: str, up_to_sequence: int) -> ReadState:
    conversation = _lock_authorized_conversation(user, conversation_id)
    is_keeper = user.pk == conversation.keeper_id
    if is_keeper:
        previous_marker = conversation.keeper_read_through_sequence
        unread_count = conversation.keeper_unread_count
        peer_id = conversation.participant_id
    else:
        previous_marker = conversation.participant_read_through_sequence
        unread_count = conversation.participant_unread_count
        peer_id = conversation.keeper_id

    if up_to_sequence <= previous_marker:
        return ReadState(previous_marker, unread_count)
    if up_to_sequence > conversation.latest_message_sequence:
        raise InvalidReadMarker("Read marker is newer than the latest message.")
    if (
        up_to_sequence < conversation.latest_message_sequence
        and not Message.objects.filter(conversation=conversation, sequence=up_to_sequence).exists()
    ):
        raise InvalidReadMarker("Read marker does not belong to this conversation.")

    if up_to_sequence == conversation.latest_message_sequence:
        unread_count = 0
    else:
        incoming_count = Message.objects.filter(
            conversation=conversation,
            sender_id=peer_id,
            sequence__gt=previous_marker,
            sequence__lte=up_to_sequence,
        ).count()
        if incoming_count > unread_count:
            raise RuntimeError("Messaging unread counters are inconsistent with persisted messages.")
        unread_count -= incoming_count

    if is_keeper:
        conversation.keeper_read_through_sequence = up_to_sequence
        conversation.keeper_unread_count = unread_count
    else:
        conversation.participant_read_through_sequence = up_to_sequence
        conversation.participant_unread_count = unread_count

    conversation.save(
        update_fields=[
            "keeper_read_through_sequence",
            "participant_read_through_sequence",
            "keeper_unread_count",
            "participant_unread_count",
            "date_modified",
        ]
    )

    return ReadState(
        read_through_sequence=max(previous_marker, up_to_sequence),
        unread_count=unread_count,
    )
