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


@dataclass(frozen=True)
class SyncCursor:
    anchor_revision: int
    base_revision: int
    last_revision: int
    last_conversation_pk: int


def encode_inbox_cursor(
    *, user_id: int, search: str, activity_at: datetime, conversation_pk: int, revision: int
) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "search": search,
            "activity_at": activity_at.isoformat(),
            "pk": conversation_pk,
            "revision": revision,
        },
        salt="totem.messaging.inbox",
    )


def decode_inbox_cursor(cursor: str, *, user_id: int, search: str) -> tuple[datetime, int, int]:
    data = _load(cursor, "totem.messaging.inbox")
    try:
        activity_at = datetime.fromisoformat(data["activity_at"])
        conversation_pk = int(data["pk"])
        revision = int(data["revision"])
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if (
        data.get("user_id") != user_id
        or data.get("search") != search
        or not timezone.is_aware(activity_at)
        or conversation_pk < 1
        or revision < 0
    ):
        raise InvalidCursor
    return activity_at, conversation_pk, revision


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
    *, user_id: int, session_slug: str, audience: str, search: str, version: str, name: str, user_pk: int
) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "session_slug": session_slug,
            "audience": audience,
            "search": search,
            "version": version,
            "name": name,
            "user_pk": user_pk,
        },
        salt="totem.messaging.session-participants",
    )


def decode_session_participant_cursor(
    cursor: str, *, user_id: int, session_slug: str, audience: str, search: str, version: str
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
        or data.get("version") != version
        or user_pk < 1
    ):
        raise InvalidCursor
    return name, user_pk


def encode_sync_cursor(
    *,
    user_id: int,
    anchor_revision: int,
    base_revision: int,
    last_revision: int,
    last_conversation_pk: int,
) -> str:
    return signing.dumps(
        {
            "user_id": user_id,
            "anchor_revision": anchor_revision,
            "base_revision": base_revision,
            "last_revision": last_revision,
            "last_conversation_pk": last_conversation_pk,
        },
        salt="totem.messaging.sync",
    )


def decode_sync_cursor(cursor: str, *, user_id: int) -> SyncCursor:
    data = _load(cursor, "totem.messaging.sync")
    try:
        anchor_revision = int(data["anchor_revision"])
        base_revision = int(data["base_revision"])
        last_revision = int(data["last_revision"])
        last_conversation_pk = int(data["last_conversation_pk"])
    except (KeyError, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if (
        data.get("user_id") != user_id
        or min(anchor_revision, base_revision, last_revision) < 0
        or base_revision > anchor_revision
        or not base_revision < last_revision <= anchor_revision
        or last_conversation_pk < 1
    ):
        raise InvalidCursor
    return SyncCursor(anchor_revision, base_revision, last_revision, last_conversation_pk)


def _load(cursor: str, salt: str) -> dict[str, Any]:
    try:
        data = signing.loads(cursor, salt=salt, max_age=60 * 60 * 24 * 90)
    except (signing.BadSignature, TypeError, ValueError) as error:
        raise InvalidCursor from error
    if not isinstance(data, dict):
        raise InvalidCursor
    return data
