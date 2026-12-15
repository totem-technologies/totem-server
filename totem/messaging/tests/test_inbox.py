from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse

from totem.messaging.models import Conversation
from totem.messaging.services import send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_inbox_unread_total_aggregates_visible_conversation_counters():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory(), UserFactory()]
    for index, participant in enumerate(participants, start=1):
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        send_message(participant, conversation.slug, f"message {index}", uuid4())

    client = Client()
    client.force_login(keeper)
    response = client.get(reverse("mobile-api:messages_conversations"))

    assert response.status_code == 200
    data = response.json()
    assert len(data["items"]) == 2
    assert data["total_unread_count"] == 2
    assert all(item["unread_count"] == 1 for item in data["items"])


def test_deactivation_hides_unread_without_marking_messages_read():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message, _ = send_message(participant, conversation.slug, "unread", uuid4())

    participant.is_active = False
    participant.save(update_fields=["is_active"])

    client = Client()
    client.force_login(keeper)
    hidden = client.get(reverse("mobile-api:messages_conversations")).json()
    conversation.refresh_from_db()
    assert hidden["items"] == []
    assert hidden["total_unread_count"] == 0
    assert conversation.keeper_unread_count == 1
    assert conversation.keeper_read_through_sequence == 0

    participant.is_active = True
    participant.save(update_fields=["is_active"])
    visible = client.get(reverse("mobile-api:messages_conversations")).json()
    assert visible["total_unread_count"] == 1
    assert visible["items"][0]["unread_count"] == 1
    assert conversation.latest_message_sequence == message.sequence
