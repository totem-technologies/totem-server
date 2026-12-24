from __future__ import annotations

import sentry_sdk
from sentry_sdk.integrations.django import DjangoIntegration

from totem.messaging.sentry import filter_messaging_log, filter_messaging_transaction, redact_messaging_event


def init_sentry(dsn: str, environment: str) -> bool:
    """Initialize Sentry, or leave it disabled when no DSN is configured."""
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
        before_send_transaction=filter_messaging_transaction,
        before_send_log=filter_messaging_log,
        profile_lifecycle="trace",
        enable_logs=True,
    )
    return True
