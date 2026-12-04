from django.db.models import Q

from totem.spaces.models import Session
from totem.users.models import KeeperProfile, User

from .models import Conversation


def _has_unrestricted_relationship(keeper: User, participant: User) -> bool:
    return (
        Session.objects.filter(space__author_id=keeper.pk)
        .filter(Q(attendees__pk=participant.pk) | Q(joined__pk=participant.pk))
        .exclude(room__banned_participants__contains=[participant.slug])
        .exists()
    )


def can_message(user: User, peer: User) -> bool:
    """Whether these active accounts have a messaging relationship."""
    if user.pk == peer.pk or not user.is_active or not peer.is_active:
        return False

    user_is_keeper = KeeperProfile.objects.filter(user_id=user.pk).exists()
    peer_is_keeper = KeeperProfile.objects.filter(user_id=peer.pk).exists()
    if user_is_keeper == peer_is_keeper:
        return False

    keeper, participant = (user, peer) if user_is_keeper else (peer, user)
    return _has_unrestricted_relationship(keeper, participant)


def can_access_conversation(user: User, conversation: Conversation) -> bool:
    """Authorize a member, including a legitimate conversation with history."""
    if user.pk not in {conversation.keeper_id, conversation.participant_id}:
        return False

    keeper = conversation.keeper
    participant = conversation.participant
    if (
        not keeper.is_active
        or not participant.is_active
        or keeper.pk == participant.pk
        or not KeeperProfile.objects.filter(user_id=keeper.pk).exists()
        or KeeperProfile.objects.filter(user_id=participant.pk).exists()
    ):
        return False

    if conversation.messages.exists():
        return True
    return can_message(user, participant if user.pk == keeper.pk else keeper)
