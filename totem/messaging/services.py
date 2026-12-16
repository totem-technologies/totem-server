from datetime import timedelta
from math import ceil
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import Count, Min, Q
from django.utils import timezone

from totem.spaces.models import Session
from totem.users.models import User

from .models import Conversation, Message
from .policy import (
    can_manage_session_audience,
    can_send_conversation,
    can_start_conversation,
    can_view_conversation,
    eligible_session_participants,
)
from .throttling import RateLimitExceeded

MESSAGE_WINDOW = timedelta(minutes=1)
SENDER_LIMIT = 30
CONVERSATION_LIMIT = 10
MAX_BULK_RECIPIENTS = 100


class MessagingError(Exception):
    pass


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
def send_message(user: User, conversation_id: str, text: str, client_message_id: UUID) -> tuple[Message, bool]:
    if not text.strip():
        raise MessagingError("invalid_message")
    conversation = Conversation.objects.select_related("keeper", "participant").filter(slug=conversation_id).first()
    if conversation is None:
        raise MessagingError("conversation_unavailable")
    sender = _lock_users({conversation.keeper_id, conversation.participant_id}).get(user.pk)
    if sender is None or not can_send_conversation(sender, conversation):
        raise MessagingError("conversation_unavailable")
    conversation = Conversation.objects.select_for_update().get(pk=conversation.pk)
    existing = Message.objects.filter(
        sender=sender, conversation=conversation, client_message_id=client_message_id
    ).first()
    if existing:
        if existing.text != text:
            raise MessagingError("idempotency_conflict")
        return existing, False
    _check_send_limit(sender, [conversation.pk], 1)
    message = Message.objects.create(
        conversation=conversation, sender=sender, text=text, client_message_id=client_message_id
    )
    Conversation.objects.filter(pk=conversation.pk).update(date_modified=message.date_created)
    return message, True


@transaction.atomic
def send_session_message(
    user: User,
    session_slug: str,
    *,
    text: str,
    client_request_id: UUID,
    recipient_slugs: list[str],
) -> int:
    if not text.strip():
        raise MessagingError("invalid_message")
    session = Session.objects.select_related("space", "room").filter(slug=session_slug).first()
    if session is None or not can_manage_session_audience(user, session):
        raise MessagingError("session_unavailable")
    if (
        not recipient_slugs
        or len(recipient_slugs) > MAX_BULK_RECIPIENTS
        or len(set(recipient_slugs)) != len(recipient_slugs)
    ):
        raise MessagingError("invalid_recipient_selection")

    old = list(
        Message.objects.filter(sender=user, client_message_id=client_request_id).select_related(
            "conversation__keeper", "conversation__participant"
        )
    )
    if old:
        recipients = {
            (m.conversation.participant if m.conversation.keeper_id == user.pk else m.conversation.keeper).slug
            for m in old
        }
        if any(m.text != text for m in old) or recipients != set(recipient_slugs):
            raise MessagingError("idempotency_conflict")
        return len(old)

    selected = list(eligible_session_participants(session).filter(slug__in=recipient_slugs).order_by("pk"))
    if {person.slug for person in selected} != set(recipient_slugs):
        raise MessagingError("invalid_recipient_selection")
    users = _lock_users({user.pk, *(person.pk for person in selected)})
    user = users[user.pk]
    session = Session.objects.select_for_update(of=("self",)).select_related("space", "room").get(pk=session.pk)
    if not can_manage_session_audience(user, session):
        raise MessagingError("session_unavailable")
    current_ids = set(
        eligible_session_participants(session).filter(pk__in=[p.pk for p in selected]).values_list("pk", flat=True)
    )
    if current_ids != {p.pk for p in selected}:
        raise MessagingError("invalid_recipient_selection")
    selected = [users[p.pk] for p in selected]
    membership = Session.attendees.through.objects.select_for_update().filter(
        session_id=session.pk, user_id__in=[p.pk for p in selected]
    )
    if set(membership.values_list("user_id", flat=True)) != {p.pk for p in selected}:
        raise MessagingError("invalid_recipient_selection")

    rows = list(Conversation.objects.filter(keeper=user, participant__in=selected).select_for_update().order_by("pk"))
    by_participant = {row.participant_id: row for row in rows}
    missing = [Conversation(keeper=user, participant=person) for person in selected if person.pk not in by_participant]
    if missing:
        try:
            with transaction.atomic():
                Conversation.objects.bulk_create(missing)
        except IntegrityError:
            rows = list(Conversation.objects.filter(keeper=user, participant__in=selected).order_by("pk"))
            by_participant.update({row.participant_id: row for row in rows})
        else:
            by_participant.update({row.participant_id: row for row in missing})
    conversations = [by_participant[p.pk] for p in selected]
    _check_send_limit(user, [c.pk for c in conversations], len(conversations))
    now = timezone.now()
    Message.objects.bulk_create(
        [Message(conversation=c, sender=user, text=text, client_message_id=client_request_id) for c in conversations]
    )
    Conversation.objects.filter(pk__in=[c.pk for c in conversations]).update(date_modified=now)
    return len(conversations)


@transaction.atomic
def mark_read(user: User, conversation_id: str, message_id: str) -> int:
    conversation = Conversation.objects.select_related("keeper", "participant").filter(slug=conversation_id).first()
    if conversation is None or not can_view_conversation(user, conversation):
        raise MessagingError("conversation_unavailable")
    boundary = Message.objects.filter(conversation=conversation, slug=message_id).first()
    if boundary is None:
        raise MessagingError("invalid_read_marker")
    incoming = Message.objects.filter(conversation=conversation, read_at__isnull=True).exclude(sender=user)
    boundary_filter = Q(date_created__lt=boundary.date_created) | Q(
        date_created=boundary.date_created, pk__lte=boundary.pk
    )
    return incoming.filter(boundary_filter).update(read_at=timezone.now())


def unread_count(user: User, conversation: Conversation) -> int:
    return conversation.messages.filter(read_at__isnull=True).exclude(sender=user).count()
