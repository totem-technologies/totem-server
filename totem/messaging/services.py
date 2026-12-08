import logging
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from django.db import transaction

from totem.users.models import User

from .models import Conversation, InboxState, Message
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
    total_unread_count: int
    revision: int


def _lock_messaging_users(user_ids: set[int]) -> dict[int, User]:
    users = {user.pk: user for user in User.objects.select_for_update().filter(pk__in=user_ids).order_by("pk")}
    if users.keys() != user_ids or any(not user.is_active for user in users.values()):
        raise ConversationForbidden
    return users


def _ensure_inbox_states(user_ids: set[int]) -> None:
    if user_ids:
        InboxState.objects.bulk_create(
            [InboxState(user_id=user_id) for user_id in sorted(user_ids)],
            ignore_conflicts=True,
        )


def _lock_inbox_states(user_ids: set[int]) -> dict[int, InboxState]:
    return {
        state.user_id: state
        for state in InboxState.objects.select_for_update().filter(user_id__in=user_ids).order_by("user_id")
    }


def reorient_empty_conversation(conversation: Conversation, keeper: User, participant: User) -> bool:
    if (
        has_message_history(conversation)
        or conversation.latest_message_sequence != 0
        or conversation.keeper_read_through_sequence != 0
        or conversation.participant_read_through_sequence != 0
        or conversation.keeper_unread_count != 0
        or conversation.participant_unread_count != 0
        or conversation.keeper_revision != 0
        or conversation.participant_revision != 0
    ):
        return False

    conversation.keeper = keeper
    conversation.participant = participant
    conversation.roles_were_eligible = True
    conversation.save(update_fields=["keeper", "participant", "roles_were_eligible", "date_modified"])
    return True


def _lock_authorized_conversation(
    user: User, conversation_id: str, *, sending: bool = False
) -> tuple[Conversation, dict[int, InboxState]]:
    try:
        initial = Conversation.objects.select_related(
            "keeper", "participant", "latest_message", "keeper__keeper_profile", "participant__keeper_profile"
        ).get(slug=conversation_id)
    except Conversation.DoesNotExist as error:
        raise ConversationNotFound from error
    if not can_view_conversation(user, initial):
        raise ConversationForbidden

    user_ids = {initial.keeper_id, initial.participant_id}
    _ensure_inbox_states(user_ids)
    locked_users = _lock_messaging_users(user_ids)
    user = locked_users[user.pk]
    states = _lock_inbox_states(user_ids)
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
    return conversation, states


@transaction.atomic
def send_message(
    user: User,
    conversation_id: str,
    body: str,
    client_message_id: UUID,
) -> tuple[Message, bool]:
    if not body.strip():
        raise InvalidMessageBody("Message body must not be blank.")

    conversation, states = _lock_authorized_conversation(user, conversation_id, sending=True)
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
    sender_state = states[user.pk]
    recipient_state = states[recipient_id]
    sender_state.revision += 1
    recipient_state.revision += 1
    recipient_state.total_unread_count += 1
    sender_state.save(update_fields=["revision"])
    recipient_state.save(update_fields=["revision", "total_unread_count"])

    conversation.latest_message = message
    conversation.latest_message_at = message.date_created
    conversation.latest_message_sequence = message.sequence
    if user.pk == conversation.keeper_id:
        conversation.participant_unread_count += 1
        conversation.keeper_revision = sender_state.revision
        conversation.participant_revision = recipient_state.revision
    else:
        conversation.keeper_unread_count += 1
        conversation.participant_revision = sender_state.revision
        conversation.keeper_revision = recipient_state.revision
    conversation.save(
        update_fields=[
            "latest_message",
            "latest_message_at",
            "latest_message_sequence",
            "keeper_unread_count",
            "participant_unread_count",
            "keeper_revision",
            "participant_revision",
            "date_modified",
        ]
    )
    _schedule_message_notifications([(recipient_id, conversation.slug, message.slug)])
    return message, True


@transaction.atomic
def mark_read(user: User, conversation_id: str, up_to_sequence: int) -> ReadState:
    conversation, states = _lock_authorized_conversation(user, conversation_id)
    if up_to_sequence > conversation.latest_message_sequence:
        raise InvalidReadMarker("Read marker is newer than the latest message.")
    if up_to_sequence and not Message.objects.filter(conversation=conversation, sequence=up_to_sequence).exists():
        raise InvalidReadMarker("Read marker does not belong to this conversation.")

    is_keeper = user.pk == conversation.keeper_id
    if is_keeper:
        previous_marker = conversation.keeper_read_through_sequence
        unread_count = conversation.keeper_unread_count
        peer_id = conversation.participant_id
    else:
        previous_marker = conversation.participant_read_through_sequence
        unread_count = conversation.participant_unread_count
        peer_id = conversation.keeper_id

    state = states[user.pk]
    if up_to_sequence > previous_marker:
        incoming_count = Message.objects.filter(
            conversation=conversation,
            sender_id=peer_id,
            sequence__gt=previous_marker,
            sequence__lte=up_to_sequence,
        ).count()
        if incoming_count > unread_count or incoming_count > state.total_unread_count:
            raise RuntimeError("Messaging unread counters are inconsistent with persisted messages.")
        unread_count -= incoming_count
        state.total_unread_count -= incoming_count
        state.revision += 1
        state.save(update_fields=["total_unread_count", "revision"])

        if is_keeper:
            conversation.keeper_read_through_sequence = up_to_sequence
            conversation.keeper_unread_count = unread_count
            conversation.keeper_revision = state.revision
        else:
            conversation.participant_read_through_sequence = up_to_sequence
            conversation.participant_unread_count = unread_count
            conversation.participant_revision = state.revision
        conversation.save(
            update_fields=[
                "keeper_read_through_sequence",
                "participant_read_through_sequence",
                "keeper_unread_count",
                "participant_unread_count",
                "keeper_revision",
                "participant_revision",
                "date_modified",
            ]
        )

    return ReadState(
        read_through_sequence=max(previous_marker, up_to_sequence),
        unread_count=unread_count,
        total_unread_count=state.total_unread_count,
        revision=state.revision,
    )
