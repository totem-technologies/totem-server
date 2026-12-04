from collections import defaultdict

from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver

from totem.users.models import User

from .models import Conversation, InboxState


@receiver(pre_delete, sender=User)
def repair_peer_inboxes_before_user_delete(sender: type[User], instance: User, **kwargs: object) -> None:
    """Remove unread contributions and force remaining clients to resync."""
    affected = list(Conversation.objects.filter(keeper_id=instance.pk).values_list("participant_id", flat=True)) + list(
        Conversation.objects.filter(participant_id=instance.pk).values_list("keeper_id", flat=True)
    )
    user_ids = sorted({instance.pk, *affected})
    states = {
        state.user_id: state
        for state in InboxState.objects.select_for_update().filter(user_id__in=user_ids).order_by("user_id")
    }

    conversations = list(
        Conversation.objects.select_for_update()
        .filter(Q(keeper_id=instance.pk) | Q(participant_id=instance.pk))
        .order_by("pk")
    )
    unread_by_peer: dict[int, int] = defaultdict(int)
    for conversation in conversations:
        if conversation.keeper_id != instance.pk:
            unread_by_peer[conversation.keeper_id] += conversation.keeper_unread_count
        if conversation.participant_id != instance.pk:
            unread_by_peer[conversation.participant_id] += conversation.participant_unread_count

    for user_id, removed_unread in unread_by_peer.items():
        state = states.get(user_id)
        if state is None:
            continue
        state.total_unread_count = max(0, state.total_unread_count - removed_unread)
        state.revision += 1
        state.reset_revision = state.revision
        state.save(update_fields=["total_unread_count", "revision", "reset_revision"])
