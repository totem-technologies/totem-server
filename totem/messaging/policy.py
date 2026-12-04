from django.db.models import Q, QuerySet

from totem.spaces.models import Session
from totem.users.models import KeeperProfile, User

from .models import Conversation


def is_messaging_keeper(user: User) -> bool:
    if not user.is_active:
        return False
    cached = getattr(user, "_messaging_keeper_cache", None)
    if cached is not None:
        return cached
    profile_cache = user._state.fields_cache
    if "keeper_profile" in profile_cache:
        result = profile_cache["keeper_profile"] is not None
    else:
        result = KeeperProfile.objects.filter(user_id=user.pk).exists()
    setattr(user, "_messaging_keeper_cache", result)
    return result


def eligible_peer_ids(user: User, candidate_ids: set[int] | None = None) -> set[int]:
    """Return users with whom the caller may start a new private conversation."""
    from .queries import eligible_peer_ids as query_eligible_peer_ids

    return query_eligible_peer_ids(user, candidate_ids)


def can_start_conversation(user: User, peer: User) -> bool:
    """Whether the caller may establish a new Keeper–participant conversation."""
    if user.pk == peer.pk or not peer.is_active:
        return False
    if is_messaging_keeper(user) == is_messaging_keeper(peer):
        return False
    return peer.pk in eligible_peer_ids(user, {peer.pk})


def _has_history(conversation: Conversation) -> bool:
    return conversation.latest_message_id is not None or conversation.messages.exists()


def can_view_conversation(user: User, conversation: Conversation) -> bool:
    """Members may retain active-account access to established history after relationships change."""
    if user.pk not in {conversation.keeper_id, conversation.participant_id}:
        return False
    if not conversation.keeper.is_active or not conversation.participant.is_active:
        return False
    if _has_history(conversation):
        return conversation.keeper_was_keeper and not conversation.participant_was_keeper
    if not is_messaging_keeper(conversation.keeper) or is_messaging_keeper(conversation.participant):
        return False
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    return can_start_conversation(user, peer)


def can_send_conversation(user: User, conversation: Conversation) -> bool:
    """Send only while the original Keeper/participant roles remain valid."""
    if user.pk not in {conversation.keeper_id, conversation.participant_id}:
        return False
    if not conversation.keeper.is_active or not conversation.participant.is_active:
        return False
    if (
        not conversation.keeper_was_keeper
        or conversation.participant_was_keeper
        or not is_messaging_keeper(conversation.keeper)
        or is_messaging_keeper(conversation.participant)
    ):
        return False
    if _has_history(conversation):
        return True
    return can_start_conversation(
        user, conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    )


def can_access_conversation(user: User, conversation: Conversation) -> bool:
    """Backward-compatible name for view authorization."""
    return can_view_conversation(user, conversation)


def can_message(user: User, peer: User) -> bool:
    """Backward-compatible name for new-conversation eligibility."""
    return can_start_conversation(user, peer)


def can_manage_session_audience(user: User, session: Session) -> bool:
    """Session audience management belongs to its active Space author, not Room.keeper."""
    return user.is_active and session.space.author_id == user.pk and is_messaging_keeper(user)


def eligible_session_participants(session: Session, audience: str) -> QuerySet[User]:
    users = session.attendees if audience == "attendees" else session.joined
    recipients = users.filter(is_active=True, keeper_profile__isnull=True)
    room = getattr(session, "room", None)
    if room and room.banned_participants:
        recipients = recipients.exclude(slug__in=room.banned_participants)
    return recipients.order_by("pk")


def session_messaging_capabilities(user: User, sessions: list[Session]) -> dict[int, tuple[bool, bool, bool]]:
    if not user.is_active:
        return {session.pk: (False, False, False) for session in sessions}

    is_keeper = is_messaging_keeper(user)
    managed_ids = {session.pk for session in sessions if session.space.author_id == user.pk} if is_keeper else set()
    startable_ids: set[int] = set()
    if not is_keeper:
        startable_ids = set(
            Session.objects.filter(
                pk__in=[session.pk for session in sessions],
                space__author__is_active=True,
                space__author__keeper_profile__isnull=False,
            )
            .filter(
                Q(
                    attendees__pk=user.pk,
                    attendees__is_active=True,
                    attendees__keeper_profile__isnull=True,
                )
                | Q(joined__pk=user.pk, joined__is_active=True, joined__keeper_profile__isnull=True)
            )
            .exclude(room__banned_participants__contains=[user.slug])
            .values_list("pk", flat=True)
        )

    return {
        session.pk: (session.pk in startable_ids, session.pk in managed_ids, session.pk in managed_ids)
        for session in sessions
    }
