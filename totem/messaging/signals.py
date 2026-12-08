from collections import defaultdict

from django.db import transaction
from django.db.models import Q
from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver

from totem.users.models import KeeperProfile, User

from .models import Conversation, InboxState


@transaction.atomic
def _refresh_user_conversations(user_id: int, *, inaccessible: bool = False, reset: bool = False) -> None:
    if not User.objects.filter(pk=user_id).exists():
        return

    conversations = Conversation.objects.filter(Q(keeper_id=user_id) | Q(participant_id=user_id))
    peer_ids = set(conversations.exclude(keeper_id=user_id).values_list("keeper_id", flat=True))
    peer_ids.update(conversations.exclude(participant_id=user_id).values_list("participant_id", flat=True))
    if not peer_ids:
        return

    user_ids = {user_id, *peer_ids}
    states = {
        state.user_id: state
        for state in InboxState.objects.select_for_update().filter(user_id__in=user_ids).order_by("user_id")
    }
    locked_conversations = list(
        Conversation.objects.select_for_update(of=("self",))
        .filter(Q(keeper_id=user_id) | Q(participant_id=user_id))
        .order_by("pk")
    )

    removed_unread: dict[int, int] = defaultdict(int)
    for conversation in locked_conversations:
        if inaccessible:
            removed_unread[conversation.keeper_id] += conversation.keeper_unread_count
            removed_unread[conversation.participant_id] += conversation.participant_unread_count
            conversation.keeper_unread_count = 0
            conversation.participant_unread_count = 0
            conversation.keeper_read_through_sequence = conversation.latest_message_sequence
            conversation.participant_read_through_sequence = conversation.latest_message_sequence

        keeper_state = states.get(conversation.keeper_id)
        participant_state = states.get(conversation.participant_id)
        if keeper_state is not None:
            keeper_state.revision += 1
            conversation.keeper_revision = keeper_state.revision
        if participant_state is not None:
            participant_state.revision += 1
            conversation.participant_revision = participant_state.revision
        conversation.save(
            update_fields=[
                "keeper_unread_count",
                "participant_unread_count",
                "keeper_read_through_sequence",
                "participant_read_through_sequence",
                "keeper_revision",
                "participant_revision",
                "date_modified",
            ]
        )

    if inaccessible:
        for affected_user_id, count in removed_unread.items():
            state = states.get(affected_user_id)
            if state is None and count:
                raise RuntimeError("Messaging unread totals are missing for unread conversations.")
            if state is None:
                continue
            if count > state.total_unread_count:
                raise RuntimeError("Messaging unread totals are inconsistent with conversation counters.")
            state.total_unread_count -= count

    for state in states.values():
        if reset:
            state.reset_revision = state.revision
        state.save(update_fields=["revision", "total_unread_count", "reset_revision"])


@receiver(pre_save, sender=User)
def capture_user_active_status(
    sender: type[User],
    instance: User,
    raw: bool,
    using: str,
    update_fields: frozenset[str] | None,
    **kwargs: object,
) -> None:
    instance._messaging_previous_is_active = None
    if raw or instance.pk is None or (update_fields is not None and "is_active" not in update_fields):
        return
    instance._messaging_previous_is_active = (
        sender._base_manager.using(using).filter(pk=instance.pk).values_list("is_active", flat=True).first()
    )


@receiver(post_save, sender=User)
def refresh_after_user_active_status(sender: type[User], instance: User, raw: bool, **kwargs: object) -> None:
    previous = getattr(instance, "_messaging_previous_is_active", None)
    if not raw and previous is not None and previous != instance.is_active:
        _refresh_user_conversations(instance.pk, inaccessible=not instance.is_active, reset=True)
    instance._messaging_previous_is_active = None


@receiver(post_save, sender=KeeperProfile)
def refresh_after_keeper_profile_created(
    sender: type[KeeperProfile], instance: KeeperProfile, created: bool, **kwargs: object
) -> None:
    if created:
        _refresh_user_conversations(instance.user_id)


@receiver(pre_delete, sender=KeeperProfile)
def refresh_after_keeper_profile_removed(
    sender: type[KeeperProfile], instance: KeeperProfile, origin: object, **kwargs: object
) -> None:
    if isinstance(origin, User) and origin.pk == instance.user_id:
        return
    _refresh_user_conversations(instance.user_id)


@receiver(pre_delete, sender=User)
def repair_peer_inboxes_before_user_delete(sender: type[User], instance: User, **kwargs: object) -> None:
    """Serialize account deletion and repair peer unread totals before cascades remove conversations."""
    if not User.objects.select_for_update(no_key=True).filter(pk=instance.pk).exists():
        return

    InboxState.objects.get_or_create(user_id=instance.pk)
    conversations = Conversation.objects.filter(Q(keeper_id=instance.pk) | Q(participant_id=instance.pk))
    peer_ids = set(conversations.exclude(keeper_id=instance.pk).values_list("keeper_id", flat=True))
    peer_ids.update(conversations.exclude(participant_id=instance.pk).values_list("participant_id", flat=True))
    user_ids = {instance.pk, *peer_ids}
    states = {
        state.user_id: state
        for state in InboxState.objects.select_for_update().filter(user_id__in=user_ids).order_by("user_id")
    }
    locked_conversations = list(
        Conversation.objects.filter(Q(keeper_id=instance.pk) | Q(participant_id=instance.pk)).order_by("pk")
    )

    unread_by_peer: dict[int, int] = defaultdict(int)
    for conversation in locked_conversations:
        if conversation.keeper_id != instance.pk:
            unread_by_peer[conversation.keeper_id] += conversation.keeper_unread_count
        if conversation.participant_id != instance.pk:
            unread_by_peer[conversation.participant_id] += conversation.participant_unread_count

    for user_id, removed_unread in unread_by_peer.items():
        state = states.get(user_id)
        if state is None:
            if removed_unread:
                raise RuntimeError("Messaging unread totals are missing for unread conversations.")
            continue
        if removed_unread > state.total_unread_count:
            raise RuntimeError("Messaging unread totals are inconsistent with conversation counters.")
        state.total_unread_count -= removed_unread
        state.revision += 1
        state.reset_revision = state.revision
        state.save(update_fields=["total_unread_count", "revision", "reset_revision"])
