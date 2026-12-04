from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.test import Client
from django.urls import reverse

from totem.api.auth import generate_jwt_token
from totem.messaging.models import Conversation, InboxState, Message
from totem.messaging.services import mark_read, send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db(transaction=True)
def test_simultaneous_conversation_resolution_returns_one_canonical_conversation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    token = generate_jwt_token(participant)
    barrier = Barrier(2)
    url = reverse("mobile-api:messages_conversations")

    def resolve() -> dict:
        close_old_connections()
        try:
            client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
            barrier.wait(timeout=5)
            response = client.post(
                url,
                data={"recipient_slug": keeper.slug},
                content_type="application/json",
            )
            assert response.status_code == 200
            return response.json()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [future.result(timeout=10) for future in [executor.submit(resolve), executor.submit(resolve)]]

    assert first["id"] == second["id"]
    assert Conversation.objects.filter(keeper=keeper, participant=participant).count() == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_sends_advance_sequences_without_lost_unread_updates():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    barrier = Barrier(2)

    def send(body: str) -> Message:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            return send_message(keeper, conversation.slug, body, uuid4())[0]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(send, "one"), executor.submit(send, "two")]
        messages = [future.result(timeout=10) for future in futures]

    conversation.refresh_from_db()
    participant_state = InboxState.objects.get(user=participant)
    assert sorted(message.sequence for message in messages) == [1, 2]
    assert conversation.latest_message_sequence == 2
    assert conversation.participant_unread_count == 2
    assert participant_state.total_unread_count == 2


@pytest.mark.django_db(transaction=True)
def test_read_send_race_preserves_unread_for_the_newer_message():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    first_message, _ = send_message(keeper, conversation.slug, "one", uuid4())
    barrier = Barrier(2)

    def read() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            mark_read(participant, conversation.slug, first_message.sequence)
        finally:
            close_old_connections()

    def send() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            send_message(keeper, conversation.slug, "two", uuid4())
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(read), executor.submit(send)]
        for future in futures:
            future.result(timeout=10)

    conversation.refresh_from_db()
    participant_state = InboxState.objects.get(user=participant)
    assert conversation.participant_read_through_sequence == 1
    assert conversation.participant_unread_count == 1
    assert participant_state.total_unread_count == 1
