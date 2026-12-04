from datetime import timedelta
from math import ceil

from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from .models import MessagingRateLimit


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = max(1, retry_after)


@transaction.atomic
def consume_persistent_limit(user_id: int, scope: str, *, limit: int, window: timedelta) -> None:
    now = timezone.now()
    state, _created = MessagingRateLimit.objects.get_or_create(
        user_id=user_id,
        scope=scope,
        defaults={"window_started_at": now, "request_count": 0},
    )
    state = MessagingRateLimit.objects.select_for_update().get(pk=state.pk)
    window_end = state.window_started_at + window
    if now >= window_end:
        state.window_started_at = now
        state.request_count = 0
        window_end = now + window
    if state.request_count >= limit:
        raise RateLimitExceeded(ceil((window_end - now).total_seconds()))
    state.request_count += 1
    state.save(update_fields=["window_started_at", "request_count"])


def consume_local_limit(user_id: int, scope: str, *, limit: int, window: timedelta) -> None:
    """Best-effort fixed-window throttle, local to the configured cache process."""
    duration = max(1, ceil(window.total_seconds()))
    now = timezone.now().timestamp()
    bucket = int(now // duration)
    retry_after = max(1, ceil((bucket + 1) * duration - now))
    key = f"messaging-rate:{user_id}:{scope}:{bucket}"
    try:
        if cache.add(key, 1, timeout=retry_after):
            count = 1
        else:
            count = cache.incr(key)
    except Exception:
        # Poll throttling must not make message retrieval unavailable when a cache
        # backend is temporarily unhealthy. Shared enforcement requires shared cache.
        return
    if count > limit:
        raise RateLimitExceeded(retry_after)
