import uuid

from django.conf import settings
from django.db import models
from django.db.models.functions import Greatest, Least

from totem.utils.models import SluggedModel


class Conversation(SluggedModel):
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="keeper_conversations")
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="participant_conversations"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Least("keeper", "participant"), Greatest("keeper", "participant"), name="messaging_unique_user_pair"
            ),
            models.CheckConstraint(
                condition=~models.Q(keeper=models.F("participant")), name="messaging_no_self_conversation"
            ),
        ]
        indexes = [
            models.Index(fields=["keeper", "-date_modified"], name="msg_conv_keeper_activity"),
            models.Index(fields=["participant", "-date_modified"], name="msg_conv_part_activity"),
        ]


class Message(SluggedModel):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_messages")
    text = models.CharField(max_length=4000)
    client_message_id = models.UUIDField(default=uuid.uuid4)
    read_at = models.DateTimeField(null=True, blank=True)
    notification_claimed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "conversation", "client_message_id"], name="messaging_unique_client_message"
            )
        ]
        indexes = [
            models.Index(fields=["conversation", "-date_created", "-id"], name="msg_message_thread_page"),
            models.Index(fields=["read_at", "notification_claimed_at", "id"], name="msg_message_notify_pending"),
        ]
