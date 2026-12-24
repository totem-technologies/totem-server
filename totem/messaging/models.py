import uuid

from django.conf import settings
from django.db import models
from django.db.models.functions import Greatest, Least

from totem.spaces.models import Session
from totem.utils.models import SluggedModel


class Conversation(SluggedModel):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    keeper = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="keeper_conversations",
    )
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="participant_conversations",
    )
    keeper_last_read_at = models.DateTimeField(null=True, blank=True)
    participant_last_read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                Least("keeper", "participant"),
                Greatest("keeper", "participant"),
                condition=models.Q(keeper__isnull=False, participant__isnull=False),
                name="messaging_unique_user_pair",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(keeper__isnull=True)
                    | models.Q(participant__isnull=True)
                    | ~models.Q(keeper=models.F("participant"))
                ),
                name="messaging_no_self_conversation",
            ),
        ]
        indexes = [
            models.Index(fields=["keeper", "-date_modified"], name="msg_conv_keeper_activity"),
            models.Index(fields=["participant", "-date_modified"], name="msg_conv_part_activity"),
        ]


class Message(SluggedModel):
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="sent_messages"
    )
    text = models.CharField(max_length=4000)
    client_message_id = models.UUIDField(default=uuid.uuid4)
    deleted_at = models.DateTimeField(null=True, blank=True)
    edited_at = models.DateTimeField(null=True, blank=True)
    session = models.ForeignKey(Session, on_delete=models.SET_NULL, null=True, blank=True, related_name="messages")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "client_message_id"],
                condition=models.Q(sender__isnull=False),
                name="messaging_unique_sender_client_message",
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "-date_created", "-id"], name="msg_message_thread_page"),
            models.Index(fields=["sender", "date_created"], name="msg_message_sender_created"),
        ]


class MessageRevision(models.Model):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="revisions")
    timestamp = models.DateTimeField(auto_now_add=True)
    old_text = models.CharField(max_length=4000)
