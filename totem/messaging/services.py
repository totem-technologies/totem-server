from dataclasses import dataclass
from datetime import timedelta
from math import ceil
from uuid import UUID

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import IntegrityError, models, transaction
from django.db.models import Count, Exists, F, Func, Min, OuterRef, Q, QuerySet, Subquery, Value
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone

from totem.rooms.models import Room
from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation, Message, SpaceShareConsent, UserBlock


class MessagingError(Exception):
    pass


@dataclass(frozen=True)
class MessageHistoryPage:
    items: list[Message]
    has_more_older: bool
    has_more_newer: bool
    next_before_id: str | None = None
    next_after_id: str | None = None


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int = 60):
        self.retry_after = max(1, retry_after)


def is_messaging_keeper(user: User) -> bool:
    return user.is_active and user.is_keeper()


def session_messaging_capabilities(user: User, sessions: list[Session]) -> dict[int, tuple[bool, bool]]:
    """Return (can_message_keeper, can_message_participants) for supplied sessions."""
    if not user.is_authenticated or not user.is_active or not sessions:
        return {session.pk: (False, False) for session in sessions}

    session_ids = [session.pk for session in sessions]
    attendee = Session.attendees.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
    joined = Session.joined.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
    block = UserBlock.objects.filter(
        Q(blocker_id=user.pk, blocked_id=OuterRef("space__author_id"))
        | Q(blocker_id=OuterRef("space__author_id"), blocked_id=user.pk)
    )
    rows = (
        Session.objects.filter(pk__in=session_ids)
        .select_related("space__author", "space__author__keeper_profile", "room")
        .annotate(_attends=Exists(attendee), _joined=Exists(joined), _pair_blocked=Exists(block))
        .values(
            "pk",
            "space__author_id",
            "space__author__is_active",
            "space__author__keeper_profile",
            "_attends",
            "_joined",
            "room__banned_participants",
            "_pair_blocked",
        )
    )
    result = {session_id: (False, False) for session_id in session_ids}
    for row in rows:
        author_id = row["space__author_id"]
        author_is_keeper = row["space__author__keeper_profile"] is not None
        banned = user.slug in (row["room__banned_participants"] or [])
        is_participant = (row["_attends"] or row["_joined"]) and not banned and not row["_pair_blocked"]
        result[row["pk"]] = (
            is_participant and author_id != user.pk and author_is_keeper and row["space__author__is_active"],
            author_id == user.pk and author_is_keeper and row["space__author__is_active"],
        )
    return result


def valid_session_pair(user: User, recipient: User, session: Session) -> bool:
    can_message_keeper, can_message_participants = session_messaging_capabilities(user, [session])[session.pk]
    if recipient.pk == session.space.author_id:
        return can_message_keeper
    if user.pk != session.space.author_id or not can_message_participants:
        return False
    belongs = (
        Session.attendees.through.objects.filter(session_id=session.pk, user_id=recipient.pk).exists()
        or Session.joined.through.objects.filter(session_id=session.pk, user_id=recipient.pk).exists()
    )
    room = getattr(session, "room", None)
    banned = room is not None and recipient.slug in room.banned_participants
    return belongs and recipient.is_active and not banned


def has_eligible_keeper_relationship(keeper: User, participant: User) -> bool:
    blocked = UserBlock.objects.filter(
        Q(blocker_id=keeper.pk, blocked_id=participant.pk) | Q(blocker_id=participant.pk, blocked_id=keeper.pk)
    ).exists()
    return (
        keeper.pk != participant.pk
        and keeper.is_active
        and keeper.is_keeper()
        and participant.is_active
        and not blocked
        and Session.objects.filter(space__author=keeper)
        .filter(Q(attendees=participant) | Q(joined=participant))
        .exclude(room__banned_participants__contains=[participant.slug])
        .exists()
    )


def update_space_share_consent(user: User, keeper: User, allow_space_updates: bool) -> SpaceShareConsent | None:
    if not has_eligible_keeper_relationship(keeper, user):
        return None
    consent, _ = SpaceShareConsent.objects.get_or_create(participant=user, keeper=keeper)
    consent.allow_space_updates = allow_space_updates
    consent.save()
    return consent


def authorized_message_session_contexts(messages: list[Message]) -> set[int]:
    contextual = [message for message in messages if message.session_id is not None]
    if not contextual:
        return set()

    session_ids = {message.session_id for message in contextual}
    sessions = {
        row["pk"]: row
        for row in Session.objects.filter(pk__in=session_ids).values(
            "pk",
            "space__author_id",
            "space__author__is_active",
            "space__author__keeper_profile",
            "room__banned_participants",
        )
    }
    participant_pairs = {(message.session_id, message.conversation.participant_id) for message in contextual} | {
        (message.session_id, message.conversation.keeper_id) for message in contextual
    }
    session_ids = {session_id for session_id, _ in participant_pairs}
    participant_ids = {user_id for _, user_id in participant_pairs}
    memberships = set(
        Session.attendees.through.objects.filter(session_id__in=session_ids, user_id__in=participant_ids).values_list(
            "session_id", "user_id"
        )
    )
    memberships.update(
        Session.joined.through.objects.filter(session_id__in=session_ids, user_id__in=participant_ids).values_list(
            "session_id", "user_id"
        )
    )
    pairs = {(message.conversation.keeper_id, message.conversation.participant_id) for message in contextual}
    blocked_query = Q()
    for keeper_id, participant_id in pairs:
        blocked_query |= Q(blocker_id=keeper_id, blocked_id=participant_id) | Q(
            blocker_id=participant_id, blocked_id=keeper_id
        )
    blocked = set(UserBlock.objects.filter(blocked_query).values_list("blocker_id", "blocked_id"))

    authorized_message_ids = set()
    for message in contextual:
        session = sessions.get(message.session_id)
        conversation = message.conversation
        valid = False
        if session is not None:
            author_id = session["space__author_id"]
            if author_id == conversation.keeper_id:
                participant = conversation.participant
            elif author_id == conversation.participant_id:
                participant = conversation.keeper
            else:
                participant = None
            if participant is not None:
                valid = (
                    session["space__author__is_active"]
                    and session["space__author__keeper_profile"] is not None
                    and (message.session_id, participant.pk) in memberships
                    and participant.slug not in (session["room__banned_participants"] or [])
                    and (author_id, participant.pk) not in blocked
                    and (participant.pk, author_id) not in blocked
                )
        if valid:
            authorized_message_ids.add(message.pk)
    return authorized_message_ids


def can_start_conversation(user: User, peer: User) -> bool:
    return user.is_active and peer.is_active and user.pk != peer.pk and peer.pk in eligible_peer_ids(user, {peer.pk})


def block_user(user: User, peer: User) -> UserBlock:
    if user.pk == peer.pk:
        raise MessagingError("cannot_block_self")
    block, _ = UserBlock.objects.get_or_create(blocker=user, blocked=peer)
    return block


def has_message_history(conversation: Conversation) -> bool:
    return conversation.messages.exists()


def get_message_history(
    user: User,
    conversation: Conversation,
    *,
    limit: int = 30,
    before_id: str | None = None,
    after_id: str | None = None,
) -> MessageHistoryPage:
    if not can_view_conversation(user, conversation):
        raise MessagingError("conversation_not_found")
    if not 1 <= limit <= 50:
        raise MessagingError("invalid_limit")
    if before_id is not None and after_id is not None:
        raise MessagingError("invalid_pagination")

    messages = conversation.messages.select_related(
        "sender", "conversation__keeper", "conversation__participant", "session", "shared_space"
    )
    boundary_id = before_id if before_id is not None else after_id
    boundary = None
    if boundary_id is not None:
        try:
            public_id = UUID(boundary_id)
        except (TypeError, ValueError):
            raise MessagingError("invalid_message_id") from None
        boundary = messages.filter(public_id=public_id).first()
        if boundary is None:
            raise MessagingError("invalid_message_id")

    def before(message: Message) -> Q:
        return Q(date_created__lt=message.date_created) | Q(date_created=message.date_created, pk__lt=message.pk)

    def after(message: Message) -> Q:
        return Q(date_created__gt=message.date_created) | Q(date_created=message.date_created, pk__gt=message.pk)

    if after_id is not None:
        assert boundary is not None
        rows = list(messages.filter(after(boundary)).order_by("date_created", "pk")[: limit + 1])
        page = rows[:limit]
        more_newer = len(rows) > limit
        has_older = bool(page) and messages.filter(before(page[0])).exists()
        return MessageHistoryPage(
            page, has_older, more_newer, next_after_id=str(page[-1].public_id) if more_newer and page else None
        )

    if before_id is not None:
        assert boundary is not None
        messages = messages.filter(before(boundary))
    rows = list(messages.order_by("-date_created", "-pk")[: limit + 1])
    page = rows[:limit]
    more_older = len(rows) > limit
    has_newer = bool(page) and conversation.messages.filter(after(page[0])).exists()
    return MessageHistoryPage(
        page, more_older, has_newer, next_before_id=str(page[-1].public_id) if more_older and page else None
    )


def can_view_conversation(user: User, conversation: Conversation) -> bool:
    if (
        user.pk not in {conversation.keeper_id, conversation.participant_id}
        or not conversation.keeper.is_active
        or not conversation.participant.is_active
    ):
        return False
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    return can_start_conversation(user, peer)


def can_send_conversation(
    user: User, conversation: Conversation, *, relationship_is_eligible: bool = False, has_history: bool | None = None
) -> bool:
    if (
        user.pk not in {conversation.keeper_id, conversation.participant_id}
        or not conversation.keeper.is_active
        or not conversation.participant.is_active
    ):
        return False
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
    if UserBlock.objects.filter(
        Q(blocker_id=user.pk, blocked_id=peer.pk) | Q(blocker_id=peer.pk, blocked_id=user.pk)
    ).exists():
        return False

    return relationship_is_eligible or can_start_conversation(user, peer)


def can_manage_session_audience(user: User, session: Session) -> bool:
    return is_messaging_keeper(user) and session.space.author_id == user.pk


def eligible_session_participants(session: Session, audience: str = "attendees"):
    if audience == "attendees":
        users = User.objects.filter(Q(sessions_attending=session) | Q(sessions_joined=session), is_active=True)
    else:
        users = getattr(session, audience).filter(is_active=True)
    room = getattr(session, "room", None)
    if room and room.banned_participants:
        users = users.exclude(slug__in=room.banned_participants)
    if session.space.author_id:
        blocks = UserBlock.objects.filter(
            Q(blocker_id=session.space.author_id, blocked_id=OuterRef("pk"))
            | Q(blocker_id=OuterRef("pk"), blocked_id=session.space.author_id)
        )
        users = users.annotate(_pair_blocked=Exists(blocks)).filter(_pair_blocked=False)
    return users.distinct().order_by("pk")


def _recipient_queryset(user: User, *, search: str = "") -> QuerySet[User]:
    peers = User.objects.filter(is_active=True).exclude(pk=user.pk)
    if search:
        peers = peers.filter(name__icontains=search)

    # Relationships are directional per session: the author is the Keeper and
    # an attendee or joined user is the participant, regardless of profile role.
    hosted = Session.objects.filter(space__author_id=user.pk, space__author__keeper_profile__isnull=False).filter(
        Q(attendees=OuterRef("pk")) | Q(joined=OuterRef("pk"))
    )
    hosted_ban = Room.objects.filter(
        session_id=OuterRef("pk"),
        banned_participants__contains=Func(
            OuterRef(OuterRef("slug")),
            function="ARRAY",
            template="ARRAY[%(expressions)s]",
            output_field=ArrayField(models.CharField(max_length=50)),
        ),
    )
    hosted = hosted.filter(~Exists(hosted_ban))
    hosted_metadata = hosted.visible_to(user).annotate(_title=Coalesce(NullIf("title", Value("")), "space__title"))

    attended = Session.objects.filter(
        space__author_id=OuterRef("pk"), space__author__keeper_profile__isnull=False
    ).filter(Q(attendees=user.pk) | Q(joined=user.pk))
    attended_ban = Room.objects.filter(session_id=OuterRef("pk"), banned_participants__contains=[user.slug])
    attended = attended.filter(~Exists(attended_ban))
    attended_metadata = attended.visible_to(user).annotate(_title=Coalesce(NullIf("title", Value("")), "space__title"))
    hosted_metadata = hosted_metadata.order_by("-start", "pk")
    attended_metadata = attended_metadata.order_by("-start", "pk")
    block = UserBlock.objects.filter(
        Q(blocker_id=user.pk, blocked_id=OuterRef("pk")) | Q(blocker_id=OuterRef("pk"), blocked_id=user.pk)
    )
    return (
        peers.annotate(
            _blocked=Exists(block),
            _hosted=Exists(hosted),
            _attended=Exists(attended),
            _session_slug=Coalesce(
                Subquery(hosted_metadata.values("slug")[:1]), Subquery(attended_metadata.values("slug")[:1])
            ),
            _session_title=Coalesce(
                Subquery(hosted_metadata.values("_title")[:1]), Subquery(attended_metadata.values("_title")[:1])
            ),
            _session_start=Coalesce(
                Subquery(hosted_metadata.values("start")[:1]), Subquery(attended_metadata.values("start")[:1])
            ),
        )
        .filter(Q(_hosted=True) | Q(_attended=True))
        .filter(_blocked=False)
    )


def conversation_inbox_queryset(user: User) -> QuerySet[Conversation]:
    eligible_peers = eligible_peer_queryset(user).values("pk")
    latest = Message.objects.filter(conversation_id=OuterRef("pk")).order_by("-date_created", "-pk")
    unread = (
        Message.objects.filter(conversation_id=OuterRef("pk"), read_at__isnull=True)
        .exclude(sender_id=user.pk)
        .order_by()
        .values("conversation_id")
        .annotate(count=Count("pk"))
        .values("count")[:1]
    )
    has_messages = Message.objects.filter(conversation_id=OuterRef("pk"))
    return (
        Conversation.objects.filter(
            Q(keeper=user, participant_id__in=eligible_peers) | Q(participant=user, keeper_id__in=eligible_peers),
            keeper__is_active=True,
            participant__is_active=True,
        )
        .annotate(
            _latest_id=Subquery(latest.values("pk")[:1]),
            _unread_count=Coalesce(Subquery(unread), Value(0)),
            _has_messages=Exists(has_messages),
        )
        .select_related("keeper", "participant", "keeper__keeper_profile", "participant__keeper_profile")
    )


def eligible_peer_queryset(user: User) -> QuerySet[User]:
    if not user.is_active:
        return User.objects.none()
    return _recipient_queryset(user)


def eligible_peer_ids(user: User, candidate_ids: set[int] | None = None) -> set[int]:
    peers = eligible_peer_queryset(user)
    if candidate_ids is not None:
        peers = peers.filter(pk__in=candidate_ids)
    return set(peers.values_list("pk", flat=True))


def recipient_page(user: User, *, search: str, limit: int, cursor: tuple | None = None) -> list[dict]:
    if not user.is_active:
        return []
    peers = _recipient_queryset(user, search=search)
    if cursor is not None:
        start, name, pk = cursor
        after_cursor = Q(name__gt=name) | Q(name=name, pk__gt=pk)
        if start is None:
            peers = peers.filter(_session_start__isnull=True).filter(after_cursor)
        else:
            peers = peers.filter(
                Q(_session_start__lt=start) | (Q(_session_start=start) & after_cursor) | Q(_session_start__isnull=True)
            )
    rows = list(
        peers.select_related("keeper_profile").order_by(F("_session_start").desc(nulls_last=True), "name", "pk")[:limit]
    )
    circle_counts = dict(
        User.objects.filter(pk__in=[person.pk for person in rows])
        .annotate(count=Count("sessions_joined", distinct=True))
        .values_list("pk", "count")
    )
    for person in rows:
        person._circle_count = circle_counts[person.pk]
    return [{"user": person, "title": person._session_title, "start": person._session_start} for person in rows]


MESSAGE_WINDOW = timedelta(minutes=1)
SENDER_LIMIT = 100
CONVERSATION_LIMIT = 10


def _lock_users(user_ids: set[int]) -> dict[int, User]:
    users = list(User.objects.filter(pk__in=user_ids).order_by("pk").select_for_update(no_key=True))
    if len(users) != len(user_ids) or any(not user.is_active for user in users):
        raise MessagingError("account_unavailable")
    return {user.pk: user for user in users}


def _conversation(user: User, peer: User, *, lock: bool = False) -> Conversation | None:
    queryset = Conversation.objects.filter(Q(keeper=user, participant=peer) | Q(keeper=peer, participant=user))
    if lock:
        queryset = queryset.select_for_update()
    return queryset.select_related("keeper", "participant").first()


@transaction.atomic
def resolve_conversation(user: User, recipient: User) -> Conversation:
    existing = _conversation(user, recipient)
    if existing is not None:
        if not can_view_conversation(user, existing):
            raise MessagingError("conversation_unavailable")
    elif not can_start_conversation(user, recipient):
        raise MessagingError("conversation_unavailable")
    users = _lock_users({user.pk, recipient.pk})
    user, recipient = users[user.pk], users[recipient.pk]
    conversation = _conversation(user, recipient, lock=True)
    if conversation:
        if can_view_conversation(user, conversation):
            return conversation
        raise MessagingError("conversation_unavailable")
    if not can_start_conversation(user, recipient):
        raise MessagingError("conversation_unavailable")
    keeper, participant = (user, recipient) if user.is_keeper() else (recipient, user)
    try:
        with transaction.atomic():
            return Conversation.objects.create(keeper=keeper, participant=participant)
    except IntegrityError:
        conversation = _conversation(user, recipient, lock=True)
        if conversation and can_view_conversation(user, conversation):
            return conversation
        raise MessagingError("conversation_unavailable") from None


def _check_send_limit(
    user: User, conversation_ids: list[int], amount: int, *, per_conversation_amount: int = 1
) -> None:
    now = timezone.now()
    recent = Message.objects.filter(sender=user, date_created__gte=now - MESSAGE_WINDOW)
    if recent.count() + amount > SENDER_LIMIT:
        oldest = recent.order_by("date_created").values_list("date_created", flat=True).first()
        raise RateLimitExceeded(ceil((oldest + MESSAGE_WINDOW - now).total_seconds()) if oldest else 60)
    counts = {
        row["conversation_id"]: row
        for row in recent.filter(conversation_id__in=conversation_ids)
        .values("conversation_id")
        .annotate(count=Count("pk"), oldest=Min("date_created"))
    }
    for conversation_id in conversation_ids:
        row = counts.get(conversation_id)
        if row and row["count"] + per_conversation_amount > CONVERSATION_LIMIT:
            raise RateLimitExceeded(ceil((row["oldest"] + MESSAGE_WINDOW - now).total_seconds()))


@transaction.atomic
def send_message(
    user: User,
    conversation_id: str,
    text: str,
    client_message_id: UUID,
    *,
    session_slug: str | None = None,
    purpose: str = Message.Purpose.DIRECT,
    shared_space=None,
) -> tuple[Message, bool]:
    text = text.strip()
    if not text or len(text) > 4000 or purpose not in Message.Purpose.values:
        raise MessagingError("invalid_message")
    try:
        conversation_public_id = UUID(conversation_id)
    except (TypeError, ValueError):
        raise MessagingError("conversation_unavailable") from None
    conversation = (
        Conversation.objects.select_related("keeper", "participant").filter(public_id=conversation_public_id).first()
    )
    if conversation is None or not can_send_conversation(user, conversation):
        raise MessagingError("conversation_unavailable")
    sender = _lock_users({conversation.keeper_id, conversation.participant_id}).get(user.pk)
    if sender is None:
        raise MessagingError("conversation_unavailable")
    conversation = (
        Conversation.objects.select_for_update().select_related("keeper", "participant").get(pk=conversation.pk)
    )
    if not can_send_conversation(sender, conversation):
        raise MessagingError("conversation_unavailable")

    session = None
    if session_slug:
        session = Session.objects.visible_to(sender).select_related("space", "room").filter(slug=session_slug).first()
        if session is None:
            raise MessagingError("invalid_message_context")
        if session.space.author_id == conversation.keeper_id:
            session_participant_id = conversation.participant_id
        elif session.space.author_id == conversation.participant_id:
            session_participant_id = conversation.keeper_id
        else:
            raise MessagingError("invalid_message_context")
        session_participant = (
            conversation.keeper if session_participant_id == conversation.keeper_id else conversation.participant
        )
        if not valid_session_pair(session.space.author, session_participant, session):
            raise MessagingError("invalid_message_context")
    elif purpose == Message.Purpose.JOIN_HELP:
        raise MessagingError("invalid_message_context")

    if purpose == Message.Purpose.JOIN_HELP:
        if session.space.author_id == conversation.keeper_id:
            session_participant_id = conversation.participant_id
        else:
            session_participant_id = conversation.keeper_id
        if sender.pk != session_participant_id or not session.can_join(sender):
            raise MessagingError("invalid_message_context")
    elif purpose == Message.Purpose.SPACE_SHARE:
        peer_id = conversation.participant_id if sender.pk == conversation.keeper_id else conversation.keeper_id
        if (
            not getattr(settings, "MESSAGING_SPACE_SHARING_ENABLED", False)
            or shared_space is None
            or shared_space.author_id != sender.pk
            or not shared_space.published
            or not has_eligible_keeper_relationship(
                sender, conversation.participant if peer_id == conversation.participant_id else conversation.keeper
            )
            or not SpaceShareConsent.objects.filter(
                participant_id=peer_id, keeper_id=sender.pk, allow_space_updates=True
            ).exists()
        ):
            raise MessagingError(
                "space_sharing_disabled"
                if not getattr(settings, "MESSAGING_SPACE_SHARING_ENABLED", False)
                else "invalid_message_context"
            )
    elif shared_space is not None:
        raise MessagingError("invalid_message_context")

    existing = Message.objects.filter(sender=sender, client_message_id=client_message_id).first()
    if existing:
        if (
            existing.conversation_id != conversation.pk
            or existing.text != text
            or existing.session_id != (session.pk if session else None)
            or existing.purpose != purpose
            or existing.shared_space_id != (shared_space.pk if shared_space else None)
        ):
            raise MessagingError("idempotency_conflict")
        return existing, False
    _check_send_limit(sender, [conversation.pk], 1)
    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender=sender,
                text=text,
                client_message_id=client_message_id,
                session=session,
                purpose=purpose,
                shared_space=shared_space,
            )
    except IntegrityError:
        existing = Message.objects.filter(sender=sender, client_message_id=client_message_id).first()
        if existing and (
            existing.conversation_id,
            existing.text,
            existing.session_id,
            existing.purpose,
            existing.shared_space_id,
        ) == (
            conversation.pk,
            text,
            session.pk if session else None,
            purpose,
            shared_space.pk if shared_space else None,
        ):
            return existing, False
        raise MessagingError("idempotency_conflict") from None
    Conversation.objects.filter(pk=conversation.pk).update(date_modified=message.date_created)
    return message, True


@transaction.atomic
def mark_read(user: User, conversation_id: str, message_id: str) -> int:
    try:
        conversation_public_id = UUID(conversation_id)
        message_public_id = UUID(message_id)
    except (TypeError, ValueError):
        raise MessagingError("invalid_read_marker") from None
    conversation = (
        Conversation.objects.select_related("keeper", "participant").filter(public_id=conversation_public_id).first()
    )
    if conversation is None or not can_view_conversation(user, conversation):
        raise MessagingError("conversation_unavailable")
    boundary = Message.objects.filter(conversation=conversation, public_id=message_public_id).first()
    if boundary is None or boundary.sender_id == user.pk:
        raise MessagingError("invalid_read_marker")
    incoming = Message.objects.filter(conversation=conversation, read_at__isnull=True).exclude(sender=user)
    boundary_filter = Q(date_created__lt=boundary.date_created) | Q(
        date_created=boundary.date_created, pk__lte=boundary.pk
    )
    return incoming.filter(boundary_filter).update(read_at=timezone.now())


def unread_count(user: User, conversation: Conversation) -> int:
    return conversation.messages.filter(read_at__isnull=True).exclude(sender=user).count()
