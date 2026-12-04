import hashlib
import json
from dataclasses import dataclass
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from totem.spaces.models import Session
from totem.users.models import KeeperProfile, User

from .models import BulkMessageRequest, Conversation, InboxState, Message
from .services import _lock_inbox_states

MAX_SESSION_MESSAGE_AUDIENCE = 100


class SessionNotFound(Exception):
    pass


class SessionForbidden(Exception):
    pass


class AudienceChanged(Exception):
    pass


class InvalidAudience(Exception):
    pass


class BulkRequestConflict(Exception):
    pass


@dataclass(frozen=True)
class BulkSendResult:
    sent_count: int
    messages: list[Message]
    created: bool


def session_audience(session: Session, audience: str) -> tuple[list[int], str]:
    users = session.attendees if audience == "attendees" else session.joined
    recipients = users.filter(is_active=True, keeper_profile__isnull=True)
    room = getattr(session, "room", None)
    if room and room.banned_participants:
        recipients = recipients.exclude(slug__in=room.banned_participants)
    user_ids = list(recipients.order_by("pk").values_list("pk", flat=True))
    digest = hashlib.sha256(f"{session.pk}:{audience}:{','.join(map(str, user_ids))}".encode()).hexdigest()
    return user_ids, digest


def _request_hash(
    *,
    session_slug: str,
    body: str,
    audience_version: str,
    audience: str,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> str:
    payload = {
        "session_slug": session_slug,
        "body": body,
        "audience_version": audience_version,
        "audience": audience,
        "recipient_slugs": sorted(recipient_slugs) if recipient_slugs is not None else None,
        "all_recipients": all_recipients,
        "excluded_recipient_slugs": sorted(excluded_recipient_slugs),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


@transaction.atomic
def send_session_message(
    keeper: User,
    session_slug: str,
    *,
    body: str,
    client_request_id: UUID,
    audience_version: str,
    audience: str,
    recipient_slugs: list[str] | None,
    all_recipients: bool,
    excluded_recipient_slugs: list[str],
) -> BulkSendResult:
    if not body.strip():
        raise InvalidAudience("Message body must not be blank.")
    if not KeeperProfile.objects.filter(user_id=keeper.pk).exists() or not keeper.is_active:
        raise SessionForbidden

    try:
        session = Session.objects.select_for_update(of=("self",)).select_related("space", "room").get(slug=session_slug)
    except Session.DoesNotExist as error:
        raise SessionNotFound from error
    if session.space.author_id != keeper.pk:
        raise SessionForbidden

    request_hash = _request_hash(
        session_slug=session_slug,
        body=body,
        audience_version=audience_version,
        audience=audience,
        recipient_slugs=recipient_slugs,
        all_recipients=all_recipients,
        excluded_recipient_slugs=excluded_recipient_slugs,
    )
    request_record, created = BulkMessageRequest.objects.get_or_create(
        keeper=keeper,
        client_request_id=client_request_id,
        defaults={"request_hash": request_hash},
    )
    if not created:
        if request_record.request_hash != request_hash:
            raise BulkRequestConflict
        return BulkSendResult(request_record.sent_count, [], False)

    audience_ids, current_version = session_audience(session, audience)
    if audience_version != current_version:
        raise AudienceChanged
    if len(audience_ids) > MAX_SESSION_MESSAGE_AUDIENCE:
        raise InvalidAudience("Session audience exceeds the 100-recipient limit.")

    audience_set = set(audience_ids)
    if all_recipients:
        if recipient_slugs is not None:
            raise InvalidAudience("Choose either all recipients or a selected recipient list.")
        exclusion_ids = list(User.objects.filter(slug__in=excluded_recipient_slugs).values_list("pk", flat=True))
        if (
            len(exclusion_ids) != len(excluded_recipient_slugs)
            or len(excluded_recipient_slugs) != len(set(excluded_recipient_slugs))
            or not set(exclusion_ids) <= audience_set
        ):
            raise InvalidAudience("Excluded recipients must belong to the session audience.")
        selected_ids = audience_set - set(exclusion_ids)
    else:
        if recipient_slugs is None or excluded_recipient_slugs:
            raise InvalidAudience("Provide selected recipients or choose all recipients with exclusions.")
        if len(recipient_slugs) != len(set(recipient_slugs)):
            raise InvalidAudience("Recipient list cannot contain duplicates.")
        selected = list(User.objects.filter(slug__in=recipient_slugs).values_list("pk", flat=True))
        if len(selected) != len(recipient_slugs) or not set(selected) <= audience_set:
            raise InvalidAudience("Every selected recipient must belong to the session audience.")
        selected_ids = set(selected)
    if not selected_ids:
        raise InvalidAudience("Select at least one recipient.")

    recipients = list(User.objects.filter(pk__in=selected_ids).order_by("pk"))
    states = _lock_inbox_states({keeper.pk, *selected_ids})
    Conversation.objects.bulk_create(
        [Conversation(keeper=keeper, participant=recipient) for recipient in recipients],
        ignore_conflicts=True,
    )
    conversations = list(Conversation.objects.filter(keeper=keeper, participant_id__in=selected_ids))
    conversation_ids_by_participant = {conversation.participant_id: conversation.pk for conversation in conversations}
    locked_conversations = {
        conversation.pk: conversation
        for conversation in Conversation.objects.select_for_update(of=("self",))
        .filter(pk__in=[conversation.pk for conversation in conversations])
        .order_by("pk")
    }
    keeper_state = states[keeper.pk]
    messages: list[Message] = []
    now_count = len(recipients)
    keeper_revision_start = keeper_state.revision
    for offset, recipient in enumerate(recipients, start=1):
        conversation = locked_conversations[conversation_ids_by_participant[recipient.pk]]
        message = Message(
            conversation=conversation,
            sender=keeper,
            sequence=conversation.latest_message_sequence + 1,
            body=body,
            client_message_id=uuid4(),
        )
        messages.append(message)
        recipient_state = states[recipient.pk]
        recipient_state.revision += 1
        recipient_state.total_unread_count += 1
        conversation.participant_unread_count += 1
        conversation.keeper_revision = keeper_revision_start + offset
        conversation.participant_revision = recipient_state.revision

    Message.objects.bulk_create(messages)
    now = timezone.now()
    for message in messages:
        conversation = message.conversation
        conversation.latest_message = message
        conversation.latest_message_at = message.date_created
        conversation.latest_message_sequence = message.sequence
        conversation.date_modified = now
    keeper_state.revision += now_count
    InboxState.objects.bulk_update(list(states.values()), ["revision", "total_unread_count"])
    Conversation.objects.bulk_update(
        list(locked_conversations.values()),
        [
            "latest_message",
            "latest_message_at",
            "latest_message_sequence",
            "participant_unread_count",
            "keeper_revision",
            "participant_revision",
            "date_modified",
        ],
    )
    request_record.sent_count = len(messages)
    request_record.save(update_fields=["sent_count"])
    return BulkSendResult(len(messages), messages, True)
