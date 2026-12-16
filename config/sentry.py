from __future__ import annotations

from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.types import Event, Hint, Log

MESSAGING_API_PREFIX = "/api/mobile/protected/messages"


def _messaging_request_is_active() -> bool:
    from totem.utils.middleware import is_messaging_request_active

    return is_messaging_request_active()


def _transaction_method(event: dict[str, Any]) -> str | None:
    request = event.get("request") or {}
    method = request.get("method")
    if method:
        return method.upper()
    transaction = event.get("transaction") or ""
    candidate = transaction.split(" ", 1)[0]
    return candidate if candidate in {"GET", "POST", "PUT", "PATCH", "DELETE"} else None


def _transaction_path(transaction: str) -> str:
    return transaction.split(" ", 1)[-1] if " " in transaction else transaction


def _is_messaging_event(event: dict[str, Any]) -> bool:
    request_url = (event.get("request") or {}).get("url") or ""
    path = urlsplit(request_url).path
    transaction = _transaction_path(event.get("transaction") or "")
    return (
        _messaging_request_is_active()
        or path == MESSAGING_API_PREFIX
        or path.startswith(f"{MESSAGING_API_PREFIX}/")
        or transaction == MESSAGING_API_PREFIX
        or transaction.startswith(f"{MESSAGING_API_PREFIX}/")
    )


def _safe_messaging_path(path: str) -> str:
    if path == MESSAGING_API_PREFIX:
        return path
    if not path.startswith(f"{MESSAGING_API_PREFIX}/"):
        return MESSAGING_API_PREFIX

    parts = path[len(MESSAGING_API_PREFIX) + 1 :].strip("/").split("/")
    if parts in (["sync"], ["conversations"], ["recipients"]):
        return f"{MESSAGING_API_PREFIX}/{'/'.join(parts)}"
    if len(parts) == 2 and parts[0] == "conversations":
        return f"{MESSAGING_API_PREFIX}/conversations/{{conversation_id}}"
    if len(parts) == 3 and parts[0] == "conversations" and parts[2] in {"messages", "read"}:
        return f"{MESSAGING_API_PREFIX}/conversations/{{conversation_id}}/{parts[2]}"
    if len(parts) == 3 and parts[0] == "sessions" and parts[2] in {"participants", "messages"}:
        return f"{MESSAGING_API_PREFIX}/sessions/{{session_slug}}/{parts[2]}"
    if len(parts) == 4 and parts[0] == "sessions" and parts[2] == "participants":
        return f"{MESSAGING_API_PREFIX}/sessions/{{session_slug}}/participants/{{user_slug}}"
    return MESSAGING_API_PREFIX


def _redact_stacktrace(stacktrace: dict[str, Any] | None) -> None:
    if stacktrace is None:
        return
    for frame in stacktrace.get("frames", []):
        frame.pop("vars", None)


def redact_messaging_event(event: Event, _hint: Hint) -> Event:
    """Strip message bodies and request identifiers from messaging telemetry."""
    if not _is_messaging_event(event):
        return event

    request = event.get("request")
    original_url = (request or {}).get("url") or _transaction_path(event.get("transaction") or "")
    request_url = urlsplit(original_url)
    safe_path = _safe_messaging_path(request_url.path)
    if request is not None:
        request["url"] = urlunsplit((request_url.scheme, request_url.netloc, safe_path, "", ""))
        for key in ("data", "cookies", "headers", "query_string", "env"):
            request.pop(key, None)

    method = _transaction_method(event)
    event["transaction"] = f"{method} {safe_path}" if method else safe_path
    event["message"] = "Messaging request failed"
    for key in ("user", "extra", "contexts", "tags", "spans"):
        event.pop(key, None)

    logentry = event.get("logentry")
    if logentry is not None:
        mutable_logentry = cast(dict[str, Any], logentry)
        mutable_logentry["message"] = "Messaging request log"
        mutable_logentry.pop("formatted", None)
        mutable_logentry.pop("params", None)

    for breadcrumb in (event.get("breadcrumbs") or {}).get("values", []):
        breadcrumb["message"] = "Messaging request breadcrumb"
        breadcrumb.pop("data", None)

    for exception in (event.get("exception") or {}).get("values", []):
        exception["value"] = "[redacted]"
        _redact_stacktrace(exception.get("stacktrace"))

    for thread in (event.get("threads") or {}).get("values", []):
        _redact_stacktrace(thread.get("stacktrace"))
    _redact_stacktrace(event.get("stacktrace"))

    return event


def redact_sentry_log(log: Log, _hint: Hint) -> Log:
    """Keep logs from messaging requests generic even when logs are enabled."""
    attributes = log.get("attributes") or {}
    url = attributes.get("http.url") or attributes.get("url") or ""
    transaction = attributes.get("transaction") or ""
    if _is_messaging_event({"request": {"url": url}, "transaction": transaction}):
        mutable_log = cast(dict[str, Any], log)
        mutable_log["body"] = "Messaging application log"
        for key in ("attributes", "message", "formatted"):
            mutable_log.pop(key, None)
    return log


def init_sentry(dsn: str, environment: str) -> bool:
    """Initialize Sentry with default PII disabled and messaging-specific redaction."""
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        integrations=[DjangoIntegration()],
        environment=environment,
        traces_sample_rate=0.1,
        profiles_sample_rate=0.1,
        send_default_pii=True,
        before_send=redact_messaging_event,
        before_send_transaction=redact_messaging_event,
        before_send_log=redact_sentry_log,
        profile_lifecycle="trace",
        enable_logs=True,
    )
    return True
