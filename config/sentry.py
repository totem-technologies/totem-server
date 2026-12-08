from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.types import Event, Hint, Log

MESSAGING_API_PREFIX = "/api/mobile/protected/messages"


def _messaging_request_is_active() -> bool:
    from totem.utils.middleware import is_messaging_request_active

    return is_messaging_request_active()


def _is_messaging_event(event: dict[str, Any]) -> bool:
    request_url = (event.get("request") or {}).get("url") or ""
    path = urlsplit(request_url).path
    transaction = event.get("transaction") or ""
    return (
        _messaging_request_is_active()
        or path == MESSAGING_API_PREFIX
        or path.startswith(f"{MESSAGING_API_PREFIX}/")
        or transaction.startswith(MESSAGING_API_PREFIX)
    )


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
    if request is not None:
        request_url = urlsplit(request.get("url", ""))
        request["url"] = urlunsplit((request_url.scheme, request_url.netloc, MESSAGING_API_PREFIX, "", ""))
        for key in ("data", "cookies", "headers", "query_string", "env"):
            request.pop(key, None)

    event["transaction"] = "mobile.messages"
    event["message"] = "Messaging request failed"
    for key in ("user", "extra", "contexts", "tags", "spans"):
        event.pop(key, None)

    logentry = event.get("logentry")
    if logentry is not None:
        logentry["message"] = "Messaging request log"
        logentry.pop("params", None)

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
        log["body"] = "Messaging application log"
        log.pop("attributes", None)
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
        send_default_pii=False,
        before_send=redact_messaging_event,
        before_send_transaction=redact_messaging_event,
        before_send_log=redact_sentry_log,
        profile_lifecycle="trace",
        enable_logs=True,
    )
    return True
