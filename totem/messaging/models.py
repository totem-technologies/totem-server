import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django.db.models.functions import Greatest, Least
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from totem.spaces.models import Session
from totem.utils.models import SluggedModel


class Conversation(SluggedModel):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    keeper = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="keeper_conversations")
    participant = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="participant_conversations"
    )
    keeper_last_read_at = models.DateTimeField(null=True, blank=True)
    participant_last_read_at = models.DateTimeField(null=True, blank=True)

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
    public_id = models.UUIDField(default=uuid.uuid4, editable=False, unique=True)

    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_messages")
    text = models.CharField(max_length=4000)
    client_message_id = models.UUIDField(default=uuid.uuid4)
    session = models.ForeignKey(Session, on_delete=models.SET_NULL, null=True, blank=True, related_name="messages")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["sender", "client_message_id"], name="messaging_unique_sender_client_message"
            ),
        ]
        indexes = [
            models.Index(fields=["conversation", "-date_created", "-id"], name="msg_message_thread_page"),
            models.Index(fields=["sender", "date_created"], name="msg_message_sender_created"),
        ]


# Django collects cascades before pre_delete signals; serialize and refresh this cascade
# so concurrent sends cannot leave a message outside the collector's original snapshot.
@receiver(pre_delete, sender=Conversation)
def _delete_conversation_messages(sender, instance: Conversation, using: str, **kwargs) -> None:
    user_model = get_user_model()
    list(
        user_model.objects.using(using)
        .filter(pk__in={instance.keeper_id, instance.participant_id})
        .order_by("pk")
        .select_for_update(no_key=True)
    )
    Conversation.objects.using(using).select_for_update().get(pk=instance.pk)
    Message.objects.using(using).filter(conversation_id=instance.pk).delete()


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
