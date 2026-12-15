from dataclasses import dataclass
from datetime import datetime
from typing import Any

from django.core import signing
from django.utils import timezone


class InvalidCursor(ValueError):
    pass


@dataclass(frozen=True)
class RecipientCursor:
    relevant_at: datetime
    name: str
    user_pk: int


def encode_inbox_cursor(*, user_id: int, search: str, activity_at: datetime, conversation_pk: int) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "search": search,
            "activity_at": activity_at.isoformat(),
            "pk": conversation_pk,
        },
        salt="totem.messaging.inbox",
    )


def decode_inbox_cursor(cursor: str, *, user_id: int, search: str) -> tuple[datetime, int]:
    data = _load(cursor, "totem.messaging.inbox")
    try:
        activity_at = datetime.fromisoformat(data["activity_at"])
        conversation_pk = int(data["pk"])
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if (
        data.get("user_id") != user_id
        or data.get("search") != search
        or not timezone.is_aware(activity_at)
        or conversation_pk < 1
    ):
        raise InvalidCursor
    return activity_at, conversation_pk


def encode_recipient_cursor(
    *, user_id: int, role: str, search: str, relevant_at: datetime, name: str, user_pk: int
) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "role": role,
            "search": search,
            "relevant_at": relevant_at.isoformat(),
            "name": name,
            "user_pk": user_pk,
        },
        salt="totem.messaging.recipients",
    )


def decode_recipient_cursor(cursor: str, *, user_id: int, role: str, search: str) -> RecipientCursor:
    data = _load(cursor, "totem.messaging.recipients")
    try:
        relevant_at = datetime.fromisoformat(data["relevant_at"])
        name = str(data["name"])
        user_pk = int(data["user_pk"])
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if (
        data.get("user_id") != user_id
        or data.get("role") != role
        or data.get("search") != search
        or not timezone.is_aware(relevant_at)
        or user_pk < 1
    ):
        raise InvalidCursor
    return RecipientCursor(relevant_at, name, user_pk)


def encode_session_participant_cursor(
    *, user_id: int, session_slug: str, audience: str, search: str, name: str, user_pk: int
) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "session_slug": session_slug,
            "audience": audience,
            "search": search,
            "name": name,
            "user_pk": user_pk,
        },
        salt="totem.messaging.session-participants",
    )


def decode_session_participant_cursor(
    cursor: str, *, user_id: int, session_slug: str, audience: str, search: str
) -> tuple[str, int]:
    data = _load(cursor, "totem.messaging.session-participants")
    try:
        name = str(data["name"])
        user_pk = int(data["user_pk"])
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if (
        data.get("user_id") != user_id
        or data.get("session_slug") != session_slug
        or data.get("audience") != audience
        or data.get("search") != search
        or user_pk < 1
    ):
        raise InvalidCursor
    return name, user_pk


def _load(cursor: str, salt: str) -> dict[str, Any]:
    try:
        data = signing.loads(cursor, salt=salt, max_age=60 * 60 * 24 * 90)
    except (signing.BadSignature, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if not isinstance(data, dict):
        raise InvalidCursor
    return data
