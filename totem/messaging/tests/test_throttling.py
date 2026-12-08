from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from django.core.cache import cache
from django.db import close_old_connections, connection
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import Conversation, MessagingRateLimit
from totem.messaging.throttling import RateLimitExceeded, consume_local_limit, consume_persistent_limit
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db
def test_persistent_limit_is_shared_across_calls_and_reports_retry_after():
    user = UserFactory()

    consume_persistent_limit(user.pk, "test", limit=1, window=timedelta(minutes=1))

    with pytest.raises(RateLimitExceeded) as error:
        consume_persistent_limit(user.pk, "test", limit=1, window=timedelta(minutes=1))

    assert error.value.retry_after > 0
    assert MessagingRateLimit.objects.get(user=user, scope="test").request_count == 1


@pytest.mark.django_db
def test_persistent_limit_resets_after_its_fixed_window():
    user = UserFactory()
    MessagingRateLimit.objects.create(
        user=user,
        scope="test",
        window_started_at=timezone.now() - timedelta(minutes=2),
        request_count=1,
    )

    consume_persistent_limit(user.pk, "test", limit=1, window=timedelta(minutes=1))

    state = MessagingRateLimit.objects.get(user=user, scope="test")
    assert state.request_count == 1
    assert state.window_started_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_send_rate_limit_has_machine_readable_error_and_retry_after(monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    from totem.messaging import services

    def reject(*_args, **_kwargs):
        raise RateLimitExceeded(42)

    monkeypatch.setattr(services, "consume_persistent_limit", reject)
    client = Client()
    client.force_login(keeper)
    response = client.post(
        reverse("mobile-api:messages_send", kwargs={"conversation_id": conversation.slug}),
        data={"body": "hello", "client_message_id": "92333fe2-eae3-4af4-83ea-72d0a15e953a"},
        content_type="application/json",
    )

    assert response.status_code == 429
    assert response.json() == {"detail": "rate_limited"}
    assert response["Retry-After"] == "42"


@pytest.mark.django_db(transaction=True)
def test_persistent_limit_is_safe_under_concurrent_requests():
    user = UserFactory()
    barrier = Barrier(2)

    def attempt() -> bool:
        close_old_connections()
        barrier.wait()
        try:
            consume_persistent_limit(user.pk, "concurrent", limit=1, window=timedelta(minutes=1))
            return True
        except RateLimitExceeded:
            return False
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        accepted = list(executor.map(lambda _index: attempt(), range(2)))

    assert accepted.count(True) == 1
    assert accepted.count(False) == 1
    assert MessagingRateLimit.objects.get(user=user, scope="concurrent").request_count == 1


def test_local_limit_rejects_excess_and_can_be_cleared():
    cache.clear()
    try:
        consume_local_limit(55, "test", limit=1, window=timedelta(minutes=1))
        with pytest.raises(RateLimitExceeded):
            consume_local_limit(55, "test", limit=1, window=timedelta(minutes=1))
    finally:
        cache.clear()
