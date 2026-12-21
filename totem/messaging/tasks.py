import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import BigIntegerField, Case, F, Q, When
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.messaging.services import eligible_peer_queryset
from totem.notifications.services import send_message_notifications
from totem.users.models import User

logger = logging.getLogger(__name__)
BATCH_SIZE = 500

NOTIFICATION_INTERVAL = timedelta(minutes=1)


def notify_pending_messages() -> int:
    """Claim unread incoming messages and send at most one alert per recipient."""
    if not settings.MESSAGING_ENABLED:
        return 0

    pending = (
        Message.objects.filter(read_at__isnull=True, notification_claimed_at__isnull=True)
        .filter(
            Q(
                sender_id=F("conversation__keeper_id"),
                conversation__keeper__is_active=True,
                conversation__participant__is_active=True,
            )
            | Q(
                sender_id=F("conversation__participant_id"),
                conversation__keeper__is_active=True,
                conversation__participant__is_active=True,
            )
        )
        .annotate(
            _recipient_id=Case(
                When(sender_id=F("conversation__keeper_id"), then=F("conversation__participant_id")),
                default=F("conversation__keeper_id"),
                output_field=BigIntegerField(),
            )
        )
        .order_by("_recipient_id", "date_created", "pk")
        .values_list("pk", "_recipient_id")
        .iterator(chunk_size=BATCH_SIZE)
    )

    def process_batch(candidates: dict[int, list[int]]) -> int:
        processed = 0
        for recipient_id, message_ids in candidates.items():
            now = timezone.now()
            try:
                with transaction.atomic():
                    recipient = (
                        User.objects.select_for_update(no_key=True).filter(pk=recipient_id, is_active=True).first()
                    )
                    if recipient is None:
                        continue
                    conversations = Conversation.objects.filter(
                        Q(keeper_id=recipient_id) | Q(participant_id=recipient_id)
                    )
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
                        ).values_list("pk", "sender_id")
                    )
                    peers = {sender_id for _, sender_id in messages}
                    eligible_peers = set(
                        eligible_peer_queryset(recipient).filter(pk__in=peers).values_list("pk", flat=True)
                    )
                    eligible_ids = [message_id for message_id, sender_id in messages if sender_id in eligible_peers]
                    if not eligible_ids:
                        continue
                    claimed = Message.objects.filter(
                        pk__in=eligible_ids,
                        read_at__isnull=True,
                        notification_claimed_at__isnull=True,
                    ).update(notification_claimed_at=timezone.now())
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

    processed = 0
    candidates: dict[int, list[int]] = {}
    for message_id, recipient_id in pending:
        if recipient_id not in candidates and len(candidates) >= BATCH_SIZE:
            processed += process_batch(candidates)
            candidates = {}
        message_ids = candidates.setdefault(recipient_id, [])
        if len(message_ids) < BATCH_SIZE:
            message_ids.append(message_id)
    if candidates:
        processed += process_batch(candidates)

    return processed


tasks = [notify_pending_messages]
