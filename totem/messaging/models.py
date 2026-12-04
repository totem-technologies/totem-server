import uuid

from django.conf import settings
from django.db import models

from totem.utils.models import SluggedModel


class Conversation(SluggedModel):
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="keeper_conversations")
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="participant_conversations"
    )
    latest_message = models.ForeignKey(
        "Message", null=True, blank=True, on_delete=models.SET_NULL, related_name="latest_in_conversations"
    )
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


class Message(SluggedModel):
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
        indexes = [models.Index(fields=["conversation", "sequence"], name="messaging_history_idx")]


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
