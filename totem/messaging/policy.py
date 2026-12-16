from django.db.models import Q

from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation
from .queries import eligible_peer_ids


def is_messaging_keeper(user: User) -> bool:
    return user.is_active and user.is_keeper()


def can_start_conversation(user: User, peer: User) -> bool:
    return (
        user.is_active
        and peer.is_active
        and user.pk != peer.pk
        and user.is_keeper() != peer.is_keeper()
        and peer.pk in eligible_peer_ids(user, {peer.pk})
    )


def has_message_history(conversation: Conversation) -> bool:
    return conversation.messages.exists()


def conversation_pairs_for_user(user_id: int, peer_ids: list[int]):
    return Conversation.objects.filter(
        Q(keeper_id=user_id, participant_id__in=peer_ids) | Q(participant_id=user_id, keeper_id__in=peer_ids)
    )


def can_view_conversation(user: User, conversation: Conversation) -> bool:
    if (
        user.pk not in {conversation.keeper_id, conversation.participant_id}
        or not conversation.keeper.is_active
        or not conversation.participant.is_active
    ):
        return False
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    return has_message_history(conversation) or can_start_conversation(user, peer)


def can_send_conversation(
    user: User, conversation: Conversation, *, relationship_is_eligible: bool = False, has_history: bool | None = None
) -> bool:
    if (
        user.pk not in {conversation.keeper_id, conversation.participant_id}
        or not conversation.keeper.is_active
        or not conversation.participant.is_active
    ):
        return False
    if not conversation.keeper.is_keeper() or conversation.participant.is_keeper():
        return False
    if has_history if has_history is not None else has_message_history(conversation):
        return True
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    return relationship_is_eligible or can_start_conversation(user, peer)


def can_manage_session_audience(user: User, session: Session) -> bool:
    return is_messaging_keeper(user) and session.space.author_id == user.pk


def eligible_session_participants(session: Session, audience: str = "attendees"):
    users = getattr(session, audience)
    users = users.filter(is_active=True, keeper_profile__isnull=True)
    room = getattr(session, "room", None)
    if room and room.banned_participants:
        users = users.exclude(slug__in=room.banned_participants)
    return users.order_by("pk")


def session_messaging_capabilities(user: User, sessions: list[Session]) -> dict[int, tuple[bool, bool]]:
    if not user.is_active:
        return {s.pk: (False, False) for s in sessions}
    is_keeper = user.is_keeper()
    managed = {s.pk for s in sessions if is_keeper and s.space.author_id == user.pk}
    startable = set()
    if not is_keeper:
        startable = set(
            Session.objects.filter(
                pk__in=[s.pk for s in sessions],
                space__author__is_active=True,
                space__author__keeper_profile__isnull=False,
            )
            .filter(
                Q(attendees__pk=user.pk, attendees__is_active=True, attendees__keeper_profile__isnull=True)
                | Q(joined__pk=user.pk, joined__is_active=True, joined__keeper_profile__isnull=True)
            )
            .exclude(room__banned_participants__contains=[user.slug])
            .values_list("pk", flat=True)
        )
    return {s.pk: (s.pk in startable, s.pk in managed) for s in sessions}
