import uuid
from typing import Any

from django.conf import settings
from django.db import models

from totem.utils.models import SluggedModel


def make_messaging_slug() -> str:
    return uuid.uuid4().hex


class Conversation(SluggedModel):
    slug = models.SlugField(default=make_messaging_slug, db_index=True, unique=True, editable=False, blank=True)
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="keeper_conversations")
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="participant_conversations"
    )
    latest_message = models.ForeignKey(
        "Message", null=True, blank=True, on_delete=models.SET_NULL, related_name="latest_in_conversations"
    )
    keeper_was_keeper = models.BooleanField(default=False)
    participant_was_keeper = models.BooleanField(default=False)
    latest_message_at = models.DateTimeField(null=True, blank=True)
    latest_message_sequence = models.PositiveBigIntegerField(default=0)
    keeper_read_through_sequence = models.PositiveBigIntegerField(default=0)
    participant_read_through_sequence = models.PositiveBigIntegerField(default=0)
    keeper_unread_count = models.PositiveIntegerField(default=0)
    participant_unread_count = models.PositiveIntegerField(default=0)
    keeper_revision = models.PositiveBigIntegerField(default=0)
    participant_revision = models.PositiveBigIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["keeper", "participant"], name="messaging_unique_keeper_participant"),
            models.CheckConstraint(
                condition=~models.Q(keeper=models.F("participant")), name="messaging_no_self_conversation"
            ),
        ]
        indexes = [
            models.Index(fields=["keeper", "-latest_message_at", "-id"], name="msg_conv_keeper_activity"),
            models.Index(fields=["participant", "-latest_message_at", "-id"], name="msg_conv_part_activity"),
            models.Index(fields=["keeper", "keeper_revision", "id"], name="msg_keeper_sync_rev"),
            models.Index(fields=["participant", "participant_revision", "id"], name="msg_part_sync_rev"),
        ]

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding:
            from totem.users.models import KeeperProfile

            keeper_ids = set(
                KeeperProfile.objects.filter(user_id__in=[self.keeper_id, self.participant_id]).values_list(
                    "user_id", flat=True
                )
            )
            self.keeper_was_keeper = self.keeper_id in keeper_ids
            self.participant_was_keeper = self.participant_id in keeper_ids
        return super().save(*args, **kwargs)


class Message(SluggedModel):
    slug = models.SlugField(default=make_messaging_slug, db_index=True, unique=True, editable=False, blank=True)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_messages")
    sequence = models.PositiveBigIntegerField()
    body = models.CharField(max_length=4000)
    client_message_id = models.UUIDField(default=uuid.uuid4)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["conversation", "sequence"], name="messaging_unique_sequence"),
            models.UniqueConstraint(fields=["sender", "client_message_id"], name="messaging_unique_client_message"),
        ]


class BulkMessageRequest(models.Model):
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="bulk_message_requests")
    client_request_id = models.UUIDField()
    request_hash = models.CharField(max_length=64)
    sent_count = models.PositiveIntegerField(default=0)
    date_created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["keeper", "client_request_id"], name="messaging_unique_bulk_request")
        ]


class InboxState(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="messaging_inbox_state"
    )
    revision = models.PositiveBigIntegerField(default=0)
    total_unread_count = models.PositiveBigIntegerField(default=0)
    reset_revision = models.PositiveBigIntegerField(default=0)


class MessagingRateLimit(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="messaging_rate_limits")
    scope = models.CharField(max_length=32)
    window_started_at = models.DateTimeField()
    request_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "scope"], name="messaging_unique_rate_limit_scope")]
