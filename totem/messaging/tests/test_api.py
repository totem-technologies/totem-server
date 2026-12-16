from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse

from totem.messaging.models import Conversation, Message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def url(name, **kwargs):
    return reverse(f"mobile-api:{name}", kwargs=kwargs or None)


def test_private_conversation_send_retry_history_and_read_boundary():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(participant)
    created = client.post(
        url("messages_conversation_create"), {"recipient_slug": keeper.slug}, content_type="application/json"
    )
    assert created.status_code == 200, created.content
    conversation_id = created.json()["id"]

    request_id = str(uuid4())
    data = {"text": "hello", "client_message_id": request_id}
    sent = client.post(url("messages_send", conversation_id=conversation_id), data, content_type="application/json")
    retried = client.post(url("messages_send", conversation_id=conversation_id), data, content_type="application/json")
    assert sent.status_code == 201
    assert retried.status_code == 200
    assert Message.objects.filter(conversation__slug=conversation_id).count() == 1
    assert client.get(url("messages_history", conversation_id=conversation_id)).json()["items"][0]["text"] == "hello"

    reply_client = Client()
    reply_client.force_login(keeper)
    reply = reply_client.post(
        url("messages_send", conversation_id=conversation_id),
        {"text": "new", "client_message_id": str(uuid4())},
        content_type="application/json",
    )
    assert reply.status_code == 201
    marked = client.post(
        url("messages_read", conversation_id=conversation_id),
        {"message_id": sent.json()["id"]},
        content_type="application/json",
    )
    assert marked.status_code == 200
    assert marked.json()["unread_count"] == 1


def test_conversation_access_and_send_require_membership_and_eligibility():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    unrelated = UserFactory()
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    outsider = Client()
    outsider.force_login(unrelated)
    response = outsider.get(url("messages_conversation_detail", conversation_id=conversation.slug))
    assert response.status_code == 404
    result = outsider.post(
        url("messages_conversation_create"), {"recipient_slug": keeper.slug}, content_type="application/json"
    )
    assert result.status_code == 404


def test_bulk_send_fans_out_private_messages_and_retry_validates_selection():
    keeper = KeeperProfileFactory().user
    first, second = UserFactory(), UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(first, second)
    client = Client()
    client.force_login(keeper)
    payload = {"text": "announcement", "client_request_id": str(uuid4()), "recipient_slugs": [first.slug, second.slug]}
    endpoint = url("messages_session_send", session_slug=session.slug)
    response = client.post(endpoint, payload, content_type="application/json")
    retry = client.post(endpoint, payload, content_type="application/json")
    assert response.status_code == 200 and response.json()["sent_count"] == 2
    assert retry.json()["sent_count"] == 2
    assert Message.objects.filter(sender=keeper, text="announcement").count() == 2
    changed = {**payload, "recipient_slugs": [first.slug]}
    assert client.post(endpoint, changed, content_type="application/json").status_code == 409


def test_bulk_selection_must_be_in_keeper_session():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    client = Client()
    client.force_login(keeper)
    response = client.post(
        url("messages_session_send", session_slug=session.slug),
        {
            "text": "private",
            "client_request_id": str(uuid4()),
            "recipient_slugs": [participant.slug],
        },
        content_type="application/json",
    )
    assert response.status_code == 422
    assert not Message.objects.exists()


def test_recipient_discovery_and_keeper_session_participants_serialize_screen_fields():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper, title="Weekly support")
    session.attendees.add(participant)

    participant_client = Client()
    participant_client.force_login(participant)
    recipients = participant_client.get(url("messages_recipients"))
    assert recipients.status_code == 200
    assert recipients.json()["items"][0]["slug"] == keeper.slug
    assert recipients.json()["items"][0]["recent_session_title"] == "Weekly support"

    keeper_client = Client()
    keeper_client.force_login(keeper)
    response = keeper_client.get(url("messages_session_participants", session_slug=session.slug))
    assert response.status_code == 200
    row = response.json()["items"][0]
    assert row["slug"] == participant.slug
    assert row["email"] == participant.email
    assert row["attended_this_session"] is False
    assert row["session_count"] == 0
    assert row["review_count"] == 0


def test_sender_rate_limit_returns_retry_after():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    client = Client()
    client.force_login(keeper)
    endpoint = url("messages_send", conversation_id=conversation.slug)
    for _ in range(11):
        response = client.post(
            endpoint, {"text": "x", "client_message_id": str(uuid4())}, content_type="application/json"
        )
    assert response.status_code == 429
    assert int(response["Retry-After"]) > 0
