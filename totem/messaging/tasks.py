import logging
from collections import defaultdict
from datetime import timedelta

from django.db import transaction
from django.db.models import BigIntegerField, Case, F, Q, When
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.messaging.policy import can_view_conversation
from totem.notifications.services import send_message_notifications
from totem.users.models import User

logger = logging.getLogger(__name__)
BATCH_SIZE = 500

NOTIFICATION_INTERVAL = timedelta(minutes=1)


def notify_pending_messages() -> int:
    """Claim unread incoming messages and send at most one alert per recipient."""
    pending = (
        Message.objects.filter(read_at__isnull=True, notification_claimed_at__isnull=True)
        .annotate(
            _recipient_id=Case(
                When(sender_id=F("conversation__keeper_id"), then=F("conversation__participant_id")),
                default=F("conversation__keeper_id"),
                output_field=BigIntegerField(),
            )
        )
        .order_by("date_created", "pk")
        .values_list("pk", "_recipient_id")[:BATCH_SIZE]
    )
    candidate_ids: dict[int, list[int]] = defaultdict(list)
    for message_id, recipient_id in pending:
        candidate_ids[recipient_id].append(message_id)

    processed = 0
    for recipient_id, message_ids in candidate_ids.items():
        now = timezone.now()
        try:
            with transaction.atomic():
                recipient = User.objects.select_for_update(no_key=True).filter(pk=recipient_id, is_active=True).first()
                if recipient is None:
                    continue
                conversations = Conversation.objects.filter(Q(keeper_id=recipient_id) | Q(participant_id=recipient_id))
                if (
                    Message.objects.filter(
                        conversation__in=conversations,
                        notification_claimed_at__gte=now - NOTIFICATION_INTERVAL,
                    )
                    .exclude(sender_id=recipient_id)
                    .exists()
                ):
                    continue

                messages = list(
                    Message.objects.filter(
                        pk__in=message_ids,
                        read_at__isnull=True,
                        notification_claimed_at__isnull=True,
                    ).select_related(
                        "conversation__keeper__keeper_profile",
                        "conversation__participant__keeper_profile",
                    )
                )
                eligible_ids = [
                    message.pk
                    for message in messages
                    if message.sender_id != recipient_id
                    and recipient_id in {message.conversation.keeper_id, message.conversation.participant_id}
                    and can_view_conversation(recipient, message.conversation)
                ]
                if not eligible_ids:
                    continue
                claimed_at = timezone.now()
                claimed = Message.objects.filter(
                    pk__in=eligible_ids,
                    read_at__isnull=True,
                    notification_claimed_at__isnull=True,
                ).update(notification_claimed_at=claimed_at)
        except Exception as error:
            logger.warning("Could not claim pending messaging notifications (%s)", type(error).__name__)
            continue

        if not claimed:
            continue
        try:
            send_message_notifications(recipient_id)
        except Exception as error:
            logger.warning("Could not deliver messaging notification (%s)", type(error).__name__)
        processed += 1

    return processed


tasks = [notify_pending_messages]
