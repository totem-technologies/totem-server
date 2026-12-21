import uuid

from django.conf import settings
from django.db import models
from django.db.models.functions import Greatest, Least
from django.utils import timezone

from totem.spaces.models import Session, Space
from totem.utils.models import SluggedModel


class Conversation(SluggedModel):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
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
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    class Purpose(models.TextChoices):
        DIRECT = "direct", "Direct"
        JOIN_HELP = "join_help", "Join help"
        SPACE_SHARE = "space_share", "Space share"

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_messages")
    text = models.CharField(max_length=4000)
    client_message_id = models.UUIDField(default=uuid.uuid4)
    read_at = models.DateTimeField(null=True, blank=True)
    notification_claimed_at = models.DateTimeField(null=True, blank=True)
    session = models.ForeignKey(Session, on_delete=models.SET_NULL, null=True, blank=True, related_name="messages")
    purpose = models.CharField(max_length=20, choices=Purpose.choices, default=Purpose.DIRECT)
    shared_space = models.ForeignKey(
        Space, on_delete=models.SET_NULL, null=True, blank=True, related_name="shared_messages"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "client_message_id"], name="messaging_unique_sender_client_message"
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "-date_created", "-id"], name="msg_message_thread_page"),
            models.Index(fields=["read_at", "notification_claimed_at", "id"], name="msg_message_notify_pending"),
            models.Index(fields=["sender", "date_created"], name="msg_message_sender_created"),
        ]


class UserBlock(SluggedModel):
    blocker = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="messaging_blocks_created"
    )
    blocked = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="messaging_blocks_received"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["blocker", "blocked"], name="messaging_unique_block_pair"),
            models.CheckConstraint(condition=~models.Q(blocker=models.F("blocked")), name="messaging_no_self_block"),
        ]


class SpaceShareConsent(SluggedModel):
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="space_share_consents"
    )
    keeper = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="space_share_recipients"
    )
    allow_space_updates = models.BooleanField(default=False)
    consented_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["participant", "keeper"], name="messaging_unique_space_consent_pair"),
            models.CheckConstraint(
                condition=~models.Q(participant=models.F("keeper")), name="messaging_no_self_space_consent"
            ),
        ]

    def save(self, *args, **kwargs):
        if self.allow_space_updates and self.consented_at is None:
            self.consented_at = timezone.now()
        elif not self.allow_space_updates:
            self.consented_at = None
        super().save(*args, **kwargs)
