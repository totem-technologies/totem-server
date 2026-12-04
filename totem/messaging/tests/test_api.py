from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse

from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def _url(name: str, **kwargs: object) -> str:
    return reverse(f"mobile-api:{name}", kwargs=kwargs or None)


def test_conversation_resolution_requires_eligibility_and_hides_empty_conversations():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    other = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(participant)

    response = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": keeper.slug},
        content_type="application/json",
    )

    assert response.status_code == 200
    conversation = response.json()
    assert conversation["peer"]["slug"] == keeper.slug
    assert conversation["latest_message_preview"] is None
    assert client.get(_url("messages_conversations")).json()["items"] == []

    denied = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": other.slug},
        content_type="application/json",
    )
    assert denied.status_code == 404


def test_send_is_idempotent_and_read_state_is_per_recipient():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(keeper)
    conversation_response = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": participant.slug},
        content_type="application/json",
    )
    conversation = conversation_response.json()
    url = _url("messages_send", conversation_id=conversation["id"])
    message_id = str(uuid4())
    payload = {"body": "  hello\nthere  ", "client_message_id": message_id}

    first = client.post(url, data=payload, content_type="application/json")
    retry = client.post(url, data=payload, content_type="application/json")

    assert first.status_code == 201
    assert retry.status_code == 200
    assert retry.json()["id"] == first.json()["id"]
    assert first.json()["body"] == payload["body"]
    assert first.json()["sequence"] == 1
    assert client.get(_url("messages_conversations")).json()["total_unread_count"] == 0

    conflict = client.post(
        url,
        data={"body": "different", "client_message_id": message_id},
        content_type="application/json",
    )
    assert conflict.status_code == 409

    other_participant = UserFactory()
    other_session = SessionFactory(space__author=keeper)
    other_session.attendees.add(other_participant)
    other_conversation = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": other_participant.slug},
        content_type="application/json",
    ).json()
    reused_in_other_conversation = client.post(
        _url("messages_send", conversation_id=other_conversation["id"]),
        data=payload,
        content_type="application/json",
    )
    assert reused_in_other_conversation.status_code == 409

    recipient_client = Client()
    recipient_client.force_login(participant)
    inbox = recipient_client.get(_url("messages_conversations")).json()
    assert inbox["items"][0]["unread_count"] == 1
    assert inbox["total_unread_count"] == 1

    read = recipient_client.post(
        _url("messages_read", conversation_id=conversation["id"]),
        data={"up_to_sequence": 1},
        content_type="application/json",
    )
    assert read.status_code == 200
    assert read.json()["unread_count"] == 0
    assert read.json()["total_unread_count"] == 0

    reply = recipient_client.post(
        url,
        data={"body": "Thanks", "client_message_id": str(uuid4())},
        content_type="application/json",
    )
    assert reply.status_code == 201
    assert reply.json()["sequence"] == 2
    assert client.get(_url("messages_conversations")).json()["items"][0]["unread_count"] == 1

    backwards = recipient_client.post(
        _url("messages_read", conversation_id=conversation["id"]),
        data={"up_to_sequence": 0},
        content_type="application/json",
    )
    assert backwards.json()["read_through_sequence"] == 1
    future = recipient_client.post(
        _url("messages_read", conversation_id=conversation["id"]),
        data={"up_to_sequence": 3},
        content_type="application/json",
    )
    assert future.status_code == 422


def test_history_keyset_pages_do_not_skip_messages_and_after_is_oldest_first():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(keeper)
    conversation = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": participant.slug},
        content_type="application/json",
    ).json()

    for sequence in range(1, 6):
        response = client.post(
            _url("messages_send", conversation_id=conversation["id"]),
            data={"body": f"message {sequence}", "client_message_id": str(uuid4())},
            content_type="application/json",
        )
        assert response.status_code == 201

    history_url = _url("messages_history", conversation_id=conversation["id"])
    newest = client.get(history_url, {"limit": 2}).json()
    assert [message["sequence"] for message in newest["items"]] == [4, 5]

    middle = client.get(history_url, {"limit": 2, "before_cursor": newest["before_cursor"]}).json()
    assert [message["sequence"] for message in middle["items"]] == [2, 3]

    oldest = client.get(history_url, {"limit": 2, "before_cursor": middle["before_cursor"]}).json()
    assert [message["sequence"] for message in oldest["items"]] == [1]

    newer = client.get(history_url, {"limit": 2, "after_cursor": oldest["after_cursor"]}).json()
    assert [message["sequence"] for message in newer["items"]] == [2, 3]


def test_inbox_cursor_paginates_deterministically_and_is_search_scoped():
    keeper = KeeperProfileFactory().user
    client = Client()
    client.force_login(keeper)

    for name in ["Alex North", "Blair South", "Casey West"]:
        participant = UserFactory(name=name)
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = client.post(
            _url("messages_conversations"),
            data={"recipient_slug": participant.slug},
            content_type="application/json",
        ).json()
        client.post(
            _url("messages_send", conversation_id=conversation["id"]),
            data={"body": "hello", "client_message_id": str(uuid4())},
            content_type="application/json",
        )

    inbox_url = _url("messages_conversations")
    first_page = client.get(inbox_url, {"limit": 2}).json()
    second_page = client.get(inbox_url, {"limit": 2, "cursor": first_page["next_cursor"]}).json()
    assert len(first_page["items"]) == 2
    assert len(second_page["items"]) == 1
    assert {item["id"] for item in first_page["items"]}.isdisjoint(item["id"] for item in second_page["items"])

    search_page = client.get(inbox_url, {"search": "Alex"}).json()
    assert [item["peer"]["name"] for item in search_page["items"]] == ["Alex North"]
    stale_search_cursor = client.get(inbox_url, {"search": "Blair", "cursor": first_page["next_cursor"]})
    assert stale_search_cursor.status_code == 400


def test_message_validation_and_conversation_membership():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    client = Client()
    client.force_login(keeper)
    conversation = client.post(
        _url("messages_conversations"),
        data={"recipient_slug": participant.slug},
        content_type="application/json",
    ).json()
    send_url = _url("messages_send", conversation_id=conversation["id"])

    blank = client.post(
        send_url,
        data={"body": " \n ", "client_message_id": str(uuid4())},
        content_type="application/json",
    )
    assert blank.status_code == 422

    too_long = client.post(
        send_url,
        data={"body": "x" * 4001, "client_message_id": str(uuid4())},
        content_type="application/json",
    )
    assert too_long.status_code == 422

    unrelated = Client()
    unrelated.force_login(UserFactory())
    history = unrelated.get(_url("messages_history", conversation_id=conversation["id"]))
    assert history.status_code == 404


def test_conversation_endpoints_require_authentication():
    response = Client().get(_url("messages_conversations"))

    assert response.status_code == 401
