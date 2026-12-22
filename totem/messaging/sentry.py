from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit

from sentry_sdk.types import Event, Hint, Log

from .middleware import is_messaging_request_active

MESSAGING_API_PREFIX = "/api/mobile/protected/messages"


def _is_messaging_event(event: Mapping[str, Any]) -> bool:
    if is_messaging_request_active():
        return True
    attributes = event.get("attributes") or {}
    request_url = (event.get("request") or {}).get("url") or attributes.get("http.url") or attributes.get("url", "")
    path = urlsplit(request_url).path
    transaction = (event.get("transaction") or "").rsplit(" ", 1)[-1]
    return any(
        value == MESSAGING_API_PREFIX or value.startswith(f"{MESSAGING_API_PREFIX}/") for value in (path, transaction)
    )


def redact_messaging_event(event: Event, _hint: Hint) -> Event:
    if not _is_messaging_event(event):
        return event

    mutable_event = cast(dict[str, Any], event)
    safe = {
        key: mutable_event[key]
        for key in (
            "event_id",
            "timestamp",
            "platform",
            "level",
            "exception",
            "stacktrace",
            "sdk",
            "release",
            "environment",
        )
        if key in mutable_event
    }
    safe["transaction"] = "messaging"
    safe["message"] = "Messaging request failed"
    for exception in (safe.get("exception") or {}).get("values", []):
        exception["value"] = "[redacted]"
        if exception.get("mechanism"):
            exception["mechanism"].pop("data", None)
        for frame in (exception.get("stacktrace") or {}).get("frames", []):
            frame.pop("vars", None)
    for frame in (safe.get("stacktrace") or {}).get("frames", []):
        frame.pop("vars", None)
    return cast(Event, safe)


def filter_messaging_transaction(event: Event, _hint: Hint) -> Event | None:
    return None if _is_messaging_event(event) else event


def filter_messaging_log(log: Log, _hint: Hint) -> Log | None:
    return None if _is_messaging_event(log) else log
