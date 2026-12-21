import logging
from datetime import timedelta
from math import ceil
from uuid import UUID

from django.conf import settings
from django.contrib.postgres.fields import ArrayField
from django.db import IntegrityError, models, transaction
from django.db.models import Case, Exists, F, Func, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import Coalesce, NullIf
from django.utils import timezone

from totem.notifications.services import send_message_notifications
from totem.rooms.models import Room
from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation, Message, MessageRevision

logger = logging.getLogger(__name__)


class MessagingError(Exception):
    pass


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int = 60):
        self.retry_after = max(1, retry_after)


def is_messaging_keeper(user: User) -> bool:
    return user.is_active and user.is_keeper()


def session_messaging_capabilities(user: User, sessions: list[Session]) -> dict[int, tuple[bool, bool]]:
    """Return (can_message_keeper, can_message_participants) for supplied sessions."""
    if not settings.MESSAGING_ENABLED or not user.is_authenticated or not user.is_active or not sessions:
        return {session.pk: (False, False) for session in sessions}

    session_ids = [session.pk for session in sessions]
    attendee = Session.attendees.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)
    joined = Session.joined.through.objects.filter(session_id=OuterRef("pk"), user_id=user.pk)

    rows = (
        Session.objects.filter(pk__in=session_ids)
        .select_related("space__author", "space__author__keeper_profile", "room")
        .annotate(_attends=Exists(attendee), _joined=Exists(joined))
        .values(
            "pk",
            "space__author_id",
            "space__author__is_active",
            "space__author__keeper_profile",
            "_attends",
            "_joined",
            "room__banned_participants",
        )
    )
    result = {session_id: (False, False) for session_id in session_ids}
    for row in rows:
        author_id = row["space__author_id"]
        author_is_keeper = row["space__author__keeper_profile"] is not None
        banned = user.slug in (row["room__banned_participants"] or [])
        is_participant = (row["_attends"] or row["_joined"]) and not banned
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


def authorized_message_session_contexts(messages: list[Message], user: User) -> set[int]:
    contextual = [message for message in messages if message.session_id is not None]
    if not contextual:
        return set()

    session_ids = {message.session_id for message in contextual}
    sessions = {
        row["pk"]: row
        for row in Session.objects.visible_to(user)
        .filter(pk__in=session_ids)
        .values(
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
                )
        if valid:
            authorized_message_ids.add(message.pk)
    return authorized_message_ids


def can_start_conversation(user: User, peer: User) -> bool:
    return user.is_active and peer.is_active and user.pk != peer.pk and peer.pk in eligible_peer_ids(user, {peer.pk})


def can_view_conversation(user: User, conversation: Conversation) -> bool:
    return _authorized_conversation_queryset(user).filter(pk=conversation.pk).exists()


def can_send_conversation(user: User, conversation: Conversation, *, relationship_is_eligible: bool = False) -> bool:
    if (
        user.pk not in {conversation.keeper_id, conversation.participant_id}
        or not user.is_active
        or conversation.keeper_id is None
        or conversation.participant_id is None
        or not conversation.keeper.is_active
        or not conversation.participant.is_active
    ):
        return False
    peer = conversation.participant if user.pk == conversation.keeper_id else conversation.keeper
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

    return peers.annotate(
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
    ).filter(Q(_hosted=True) | Q(_attended=True))


def _authorized_conversation_queryset(user: User) -> QuerySet[Conversation]:
    if not user.is_active:
        return Conversation.objects.none()
    eligible_peers = eligible_peer_queryset(user).values("pk")
    return Conversation.objects.filter(
        Q(keeper=user, participant_id__in=eligible_peers)
        | Q(participant=user, keeper_id__in=eligible_peers)
        | Q(keeper=user, participant__isnull=True)
        | Q(participant=user, keeper__isnull=True)
    )


def conversation_inbox_queryset(user: User) -> QuerySet[Conversation]:
    latest = Message.objects.filter(conversation_id=OuterRef("pk")).order_by("-date_created", "-pk")
    incoming = (
        Message.objects.filter(conversation_id=OuterRef("pk"))
        .exclude(sender_id=user.pk)
        .annotate(
            _last_read_at=Case(
                When(conversation__keeper_id=user.pk, then=F("conversation__keeper_last_read_at")),
                default=F("conversation__participant_last_read_at"),
            )
        )
        .filter(Q(_last_read_at__isnull=True) | Q(date_created__gt=F("_last_read_at")))
    )

    has_messages = Message.objects.filter(conversation_id=OuterRef("pk"))
    return (
        _authorized_conversation_queryset(user)
        .annotate(
            _latest_id=Subquery(latest.values("pk")[:1]),
            _is_unread=Exists(incoming),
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


def has_eligible_keeper_relationship(keeper: User, participant: User) -> bool:

    return (
        keeper.pk != participant.pk
        and keeper.is_active
        and participant.is_active
        and Session.objects.filter(space__author=keeper, space__author__keeper_profile__isnull=False)
        .filter(Q(attendees=participant) | Q(joined=participant))
        .exclude(room__banned_participants__contains=[participant.slug])
        .exists()
    )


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
    if has_eligible_keeper_relationship(user, recipient):
        keeper, participant = user, recipient
    elif has_eligible_keeper_relationship(recipient, user):
        keeper, participant = recipient, user
    else:
        raise MessagingError("conversation_unavailable")
    try:
        with transaction.atomic():
            return Conversation.objects.create(keeper=keeper, participant=participant)
    except IntegrityError:
        conversation = _conversation(user, recipient, lock=True)
        if conversation and can_view_conversation(user, conversation):
            return conversation
        raise MessagingError("conversation_unavailable") from None


def _check_send_limit(user: User, conversation_id: int) -> None:
    now = timezone.now()
    recent = Message.objects.filter(sender=user, date_created__gte=now - MESSAGE_WINDOW)
    if recent.count() >= SENDER_LIMIT:
        oldest = recent.order_by("date_created").values_list("date_created", flat=True).first()
        raise RateLimitExceeded(ceil((oldest + MESSAGE_WINDOW - now).total_seconds()) if oldest else 60)

    recent_in_conversation = recent.filter(conversation_id=conversation_id)
    if recent_in_conversation.count() >= CONVERSATION_LIMIT:
        oldest = recent_in_conversation.order_by("date_created").values_list("date_created", flat=True).first()
        raise RateLimitExceeded(ceil((oldest + MESSAGE_WINDOW - now).total_seconds()) if oldest else 60)


@transaction.atomic
def send_message(
    user: User,
    conversation_id: str,
    text: str,
    client_message_id: UUID,
    *,
    session_slug: str | None = None,
) -> tuple[Message, bool]:
    text = text.strip()
    if not text or len(text) > 4000:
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
        Conversation.objects.select_for_update(of=("self",))
        .select_related("keeper", "participant")
        .get(pk=conversation.pk)
    )
    if not can_send_conversation(sender, conversation):
        raise MessagingError("conversation_unavailable")

    session = None
    if session_slug:
        session = Session.objects.visible_to(sender).select_related("space", "room").filter(slug=session_slug).first()
        if session is None:
            raise MessagingError("invalid_message_context")
        if session.space.author_id == conversation.keeper_id:
            session_participant = conversation.participant
        elif session.space.author_id == conversation.participant_id:
            session_participant = conversation.keeper
        else:
            raise MessagingError("invalid_message_context")
        if not valid_session_pair(session.space.author, session_participant, session):
            raise MessagingError("invalid_message_context")

    existing = Message.objects.filter(sender=sender, client_message_id=client_message_id).first()
    if existing:
        original_text = existing.revisions.order_by("timestamp", "pk").values_list("old_text", flat=True).first()
        if (
            existing.conversation_id != conversation.pk
            or (original_text if original_text is not None else existing.text) != text
            or existing.session_id != (session.pk if session else None)
        ):
            raise MessagingError("idempotency_conflict")
        return existing, False
    _check_send_limit(sender, conversation.pk)
    try:
        with transaction.atomic():
            message = Message.objects.create(
                conversation=conversation,
                sender=sender,
                text=text,
                client_message_id=client_message_id,
                session=session,
            )
    except IntegrityError:
        existing = Message.objects.filter(sender=sender, client_message_id=client_message_id).first()
        if existing:
            original_text = existing.revisions.order_by("timestamp", "pk").values_list("old_text", flat=True).first()
            if (
                existing.conversation_id == conversation.pk
                and (original_text if original_text is not None else existing.text) == text
                and existing.session_id == (session.pk if session else None)
            ):
                return existing, False
        raise MessagingError("idempotency_conflict") from None
    Conversation.objects.filter(pk=conversation.pk).update(date_modified=message.date_created)
    recipient_id = conversation.participant_id if sender.pk == conversation.keeper_id else conversation.keeper_id
    transaction.on_commit(lambda: _notify_message_recipient(recipient_id))
    return message, True


def _lock_authorized_conversation(user: User, conversation_id: str) -> tuple[User, Conversation]:
    try:
        public_id = UUID(conversation_id)
    except (TypeError, ValueError):
        raise MessagingError("conversation_unavailable") from None
    initial = Conversation.objects.filter(public_id=public_id).first()
    if initial is None or user.pk not in {initial.keeper_id, initial.participant_id}:
        raise MessagingError("conversation_unavailable")
    members = list(
        User.objects.filter(pk__in={initial.keeper_id, initial.participant_id} - {None})
        .order_by("pk")
        .select_for_update(no_key=True)
    )
    locked_user = next((member for member in members if member.pk == user.pk), None)
    if locked_user is None or not locked_user.is_active:
        raise MessagingError("conversation_unavailable")
    conversation = (
        Conversation.objects.select_for_update(of=("self",))
        .select_related("keeper", "participant")
        .filter(pk=initial.pk)
        .first()
    )
    if conversation is None or not can_view_conversation(locked_user, conversation):
        raise MessagingError("conversation_unavailable")
    return locked_user, conversation


@transaction.atomic
def edit_message(user: User, conversation_id: str, message_id: str, text: str) -> tuple[Message, bool]:
    text = text.strip()
    if not text or len(text) > 4000:
        raise MessagingError("invalid_message")
    user, conversation = _lock_authorized_conversation(user, conversation_id)
    try:
        public_id = UUID(message_id)
    except (TypeError, ValueError):
        raise MessagingError("message_unavailable") from None
    message = Message.objects.select_for_update().filter(public_id=public_id, conversation=conversation).first()
    if message is None or message.sender_id != user.pk or message.deleted_at is not None:
        raise MessagingError("message_unavailable")
    if message.text == text:
        return message, False
    MessageRevision.objects.create(message=message, old_text=message.text)
    message.text = text
    message.edited_at = timezone.now()
    message.save(update_fields=["text", "edited_at", "date_modified"])
    recipient_id = conversation.participant_id if user.pk == conversation.keeper_id else conversation.keeper_id
    transaction.on_commit(lambda: _notify_message_recipient(recipient_id))
    return message, True


@transaction.atomic
def delete_message(user: User, conversation_id: str, message_id: str) -> tuple[Message, bool]:
    user, conversation = _lock_authorized_conversation(user, conversation_id)
    try:
        public_id = UUID(message_id)
    except (TypeError, ValueError):
        raise MessagingError("message_unavailable") from None
    message = Message.objects.select_for_update().filter(public_id=public_id, conversation=conversation).first()
    if message is None or message.sender_id != user.pk:
        raise MessagingError("message_unavailable")
    if message.deleted_at is not None:
        return message, False
    message.deleted_at = timezone.now()
    message.save(update_fields=["deleted_at", "date_modified"])
    recipient_id = conversation.participant_id if user.pk == conversation.keeper_id else conversation.keeper_id
    transaction.on_commit(lambda: _notify_message_recipient(recipient_id))
    return message, True


def _notify_message_recipient(user_id: int | None) -> None:
    if user_id is None:
        return
    try:
        send_message_notifications(user_id)
    except Exception as error:
        logger.warning("Could not deliver messaging notification (%s)", type(error).__name__)


@transaction.atomic
def mark_read(user: User, conversation_id: str) -> int:
    user, conversation = _lock_authorized_conversation(user, conversation_id)

    field = "keeper_last_read_at" if user.pk == conversation.keeper_id else "participant_last_read_at"
    setattr(conversation, field, timezone.now())
    conversation.save(update_fields=[field])
    return unread_count(user, conversation)


def unread_count(user: User, conversation: Conversation) -> int:
    field = "keeper_last_read_at" if user.pk == conversation.keeper_id else "participant_last_read_at"
    incoming = conversation.messages.exclude(sender=user)
    last_read_at = getattr(conversation, field)
    if last_read_at is not None:
        incoming = incoming.filter(date_created__gt=last_read_at)
    return incoming.count()
