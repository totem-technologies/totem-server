from uuid import uuid4

import pytest
from django.test import Client
from django.urls import reverse

from totem.api.auth import generate_jwt_token
from totem.messaging.models import Conversation, InboxState
from totem.messaging.services import send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def _sync_url() -> str:
    return reverse("mobile-api:messages_sync")


def _send(keeper, participant, body: str) -> Conversation:
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    send_message(keeper, conversation.slug, body, uuid4())
    return conversation


def test_sync_bootstrap_provides_anchor_and_unchanged_poll_is_cheap():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = _send(keeper, participant, "hello")
    client = Client()
    client.force_login(keeper)

    bootstrap = client.get(_sync_url())

    assert bootstrap.status_code == 200
    data = bootstrap.json()
    assert data["changed"] is True
    assert data["reset"] is True
    assert data["revision"] == data["server_revision"]
    assert data["conversations"] == []
    assert data["next_cursor"] is None

    inbox = client.get(reverse("mobile-api:messages_conversations"))
    assert [item["id"] for item in inbox.json()["items"]] == [conversation.slug]
    assert inbox.json()["sync_revision"] == data["revision"]

    unchanged = client.get(_sync_url(), {"revision": inbox.json()["sync_revision"]})
    assert unchanged.status_code == 200
    assert unchanged.json()["changed"] is False
    assert unchanged.json()["revision"] == data["revision"]
    assert unchanged.json()["total_unread_count"] == 0


def test_sync_delta_pages_are_bounded_and_cursor_scoped():
    keeper = KeeperProfileFactory().user
    conversations = [_send(keeper, UserFactory(), f"message {index}") for index in range(3)]
    client = Client()
    client.force_login(keeper)

    first = client.get(_sync_url(), {"revision": "0", "limit": 1}).json()
    second = client.get(_sync_url(), {"cursor": first["next_cursor"], "limit": 1}).json()
    third = client.get(_sync_url(), {"cursor": second["next_cursor"], "limit": 1}).json()

    returned = [item["id"] for page in (first, second, third) for item in page["conversations"]]
    assert first["changed"] is True
    assert first["next_cursor"] is not None
    assert second["next_cursor"] is not None
    assert third["next_cursor"] is None
    assert set(returned) == {conversation.slug for conversation in conversations}
    assert len(returned) == len(set(returned))
    assert first["revision"] == "0"
    assert second["revision"] == "0"
    assert third["revision"] == third["server_revision"]

    unrelated = Client()
    unrelated.force_login(UserFactory())
    invalid = unrelated.get(_sync_url(), {"cursor": first["next_cursor"]})
    assert invalid.status_code == 400


def test_empty_delta_does_not_move_revision_and_later_message_is_detected():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = _send(keeper, participant, "first")
    client = Client()
    client.force_login(keeper)

    initial = client.get(_sync_url()).json()
    inbox_anchor = client.get(reverse("mobile-api:messages_conversations")).json()["sync_revision"]
    empty = client.get(_sync_url(), {"revision": inbox_anchor}).json()
    assert empty["changed"] is False
    assert empty["revision"] == inbox_anchor

    send_message(keeper, conversation.slug, "later", uuid4())
    changed = client.get(_sync_url(), {"revision": empty["revision"]}).json()
    assert changed["changed"] is True
    assert [item["id"] for item in changed["conversations"]] == [conversation.slug]
    assert int(changed["revision"]) > int(initial["revision"])


def test_conversation_updated_during_delta_pagination_is_returned_by_next_delta():
    keeper = KeeperProfileFactory().user
    conversations = [_send(keeper, UserFactory(), f"message {index}") for index in range(3)]
    client = Client()
    client.force_login(keeper)

    first = client.get(_sync_url(), {"revision": "0", "limit": 1}).json()
    anchor = first["server_revision"]
    changed_conversation = conversations[-1]
    send_message(keeper, changed_conversation.slug, "updated during pagination", uuid4())

    pages = [first]
    while pages[-1]["next_cursor"]:
        pages.append(client.get(_sync_url(), {"cursor": pages[-1]["next_cursor"], "limit": 1}).json())

    assert all(page["revision"] == "0" for page in pages[:-1])
    completed = pages[-1]["revision"]
    assert completed == anchor
    assert int(pages[-1]["server_revision"]) > int(completed)

    follow_up = client.get(_sync_url(), {"revision": completed}).json()
    assert [item["id"] for item in follow_up["conversations"]] == [changed_conversation.slug]


def test_reset_during_delta_pagination_invalidates_the_cursor():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory(), UserFactory()]
    conversations = [_send(keeper, participant, "hello") for participant in participants]
    client = Client()
    client.force_login(keeper)

    first = client.get(_sync_url(), {"revision": "0", "limit": 1}).json()
    assert first["next_cursor"] is not None
    participants[-1].delete()

    reset = client.get(_sync_url(), {"cursor": first["next_cursor"], "limit": 1}).json()

    assert reset["reset"] is True
    assert reset["conversations"] == []
    assert reset["next_cursor"] is None
    assert int(reset["revision"]) == int(reset["server_revision"])
    assert not Conversation.objects.filter(pk=conversations[-1].pk).exists()


def test_old_sync_responses_never_claim_unrepresented_revisions():
    keeper = KeeperProfileFactory().user
    conversation = _send(keeper, UserFactory(), "first")
    client = Client()
    client.force_login(keeper)

    old_response = client.get(_sync_url(), {"revision": "0", "limit": 1}).json()
    send_message(keeper, conversation.slug, "second", uuid4())
    fresh_response = client.get(_sync_url(), {"revision": old_response["revision"]}).json()

    assert int(old_response["revision"]) < int(fresh_response["revision"])
    assert int(old_response["revision"]) <= int(old_response["server_revision"])
    assert int(fresh_response["revision"]) <= int(fresh_response["server_revision"])


def test_sync_reports_read_changes_and_resets_after_conversation_deletion():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = _send(keeper, participant, "hello")
    send_message(participant, conversation.slug, "reply", uuid4())
    client = Client()
    client.force_login(keeper)

    initial = client.get(reverse("mobile-api:messages_conversations")).json()
    old_revision = initial["sync_revision"]
    state = InboxState.objects.get(user=keeper)
    assert state.total_unread_count == 1

    second_device = Client()
    second_device.force_login(keeper)
    read = second_device.post(
        reverse("mobile-api:messages_read", kwargs={"conversation_id": conversation.slug}),
        data={"up_to_sequence": 2},
        content_type="application/json",
    )
    assert read.status_code == 200

    delta = client.get(_sync_url(), {"revision": old_revision}).json()
    assert delta["changed"] is True
    assert delta["conversations"][0]["id"] == conversation.slug

    newer_revision = delta["revision"]
    participant.delete()
    reset = client.get(_sync_url(), {"revision": newer_revision}).json()
    assert reset["changed"] is True
    assert reset["reset"] is True
    assert reset["conversations"] == []


def test_role_change_invalidates_old_conversation_using_its_recorded_member_revision():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = _send(keeper, participant, "history")
    client = Client()
    client.force_login(participant)
    anchor = client.get(reverse("mobile-api:messages_conversations")).json()["sync_revision"]

    KeeperProfileFactory(user=participant)
    delta = client.get(_sync_url(), {"revision": anchor}).json()

    assert delta["changed"] is True
    assert len(delta["conversations"]) == 1
    assert delta["conversations"][0]["id"] == conversation.slug
    assert delta["conversations"][0]["can_send"] is False


def test_initial_sync_anchor_cannot_miss_a_concurrent_change():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory() for _ in range(3)]
    conversations = [_send(keeper, participant, "initial") for participant in participants]
    client = Client()
    client.force_login(keeper)

    first = client.get(reverse("mobile-api:messages_conversations"), {"limit": 1}).json()
    changed_conversation = conversations[-1]
    send_message(keeper, changed_conversation.slug, "after anchor", uuid4())
    follow_up = client.get(_sync_url(), {"revision": first["sync_revision"], "limit": 1}).json()

    assert follow_up["changed"] is True
    assert [item["id"] for item in follow_up["conversations"]] == [changed_conversation.slug]


def test_unchanged_sync_uses_only_authentication_and_inbox_lookup(django_assert_num_queries):
    user = KeeperProfileFactory().user
    InboxState.objects.create(user=user, revision=4)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {generate_jwt_token(user)}")

    with django_assert_num_queries(2):
        response = client.get(_sync_url(), {"revision": "4"})

    assert response.status_code == 200
    assert response.json()["changed"] is False


def test_changed_sync_query_count_is_constant_as_inbox_grows(django_assert_num_queries):
    keeper = KeeperProfileFactory().user
    first_participant = UserFactory()
    _send(keeper, first_participant, "first")
    token = generate_jwt_token(keeper)
    client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")

    with django_assert_num_queries(6):
        first_page = client.get(_sync_url(), {"revision": "0", "limit": 50})
    assert first_page.status_code == 200
    base_revision = first_page.json()["revision"]
    assert base_revision == "1"

    for index in range(4):
        _send(keeper, UserFactory(), f"additional {index}")

    with django_assert_num_queries(6):
        expanded_page = client.get(_sync_url(), {"revision": base_revision, "limit": 50})
    assert expanded_page.status_code == 200
    assert len(expanded_page.json()["conversations"]) == 4


def test_sync_rejects_future_revision_and_invalid_cursor():
    user = KeeperProfileFactory().user
    client = Client()
    client.force_login(user)
    state = InboxState.objects.create(user=user, revision=2)

    future = client.get(_sync_url(), {"revision": str(state.revision + 1)})
    invalid = client.get(_sync_url(), {"cursor": "not-a-signed-cursor"})

    assert future.status_code == 400
    assert invalid.status_code == 400
