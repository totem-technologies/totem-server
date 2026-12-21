from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


def url(name, **kwargs):
    return reverse(f"mobile-api:{name}", kwargs=kwargs or None)


@pytest.fixture(autouse=True)
def messaging_enabled(settings):
    settings.MESSAGING_ENABLED = True


@pytest.mark.django_db
class TestMessagingAPI:
    def test_private_conversation_send_and_history(self):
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

        sent = client.post(
            url("messages_send", conversation_id=conversation_id),
            {"text": "hello", "client_message_id": str(uuid4())},
            content_type="application/json",
        )
        assert sent.status_code == 201
        assert Message.objects.filter(conversation__public_id=conversation_id).count() == 1
        assert (
            client.get(url("messages_history", conversation_id=conversation_id)).json()["items"][0]["text"] == "hello"
        )

    def test_conversation_access_and_send_require_membership_and_eligibility(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        unrelated = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        outsider = Client()
        outsider.force_login(unrelated)
        response = outsider.get(url("messages_conversation_detail", conversation_id=str(conversation.public_id)))
        assert response.status_code == 404
        result = outsider.post(
            url("messages_conversation_create"), {"recipient_slug": keeper.slug}, content_type="application/json"
        )
        assert result.status_code == 404

    def test_recipient_metadata_uses_visible_session(self):
        keeper = KeeperProfileFactory().user
        hidden_participant = UserFactory()
        visible_participant = UserFactory()
        hidden = SessionFactory(space__author=keeper, title="Secret", cancelled=True)
        hidden.attendees.add(hidden_participant)
        visible = SessionFactory(space__author=keeper, title="Public")
        visible.attendees.add(visible_participant)

        client = Client()
        client.force_login(keeper)
        response = client.get(url("messages_recipients"), {"limit": 1})
        assert response.status_code == 200
        assert all(item["recent_session_title"] != "Secret" for item in response.json()["items"])
        assert all(item["recent_session_slug"] != hidden.slug for item in response.json()["items"])

        visible_response = client.get(url("messages_recipients"), {"search": visible_participant.name})
        visible_item = visible_response.json()["items"][0]
        assert visible_item["recent_session_slug"] == visible.slug
        assert visible_item["allowed_actions"] == ["message"]

        hidden_response = client.get(url("messages_recipients"), {"search": hidden_participant.name})
        assert hidden_response.status_code == 200
        hidden_item = hidden_response.json()["items"][0]
        assert hidden_item["slug"] == hidden_participant.slug
        assert hidden_item["recent_session_title"] is None
        assert hidden_item["recent_session_start"] is None
        assert hidden_item["recent_session_slug"] is None

    def test_sender_rate_limit_returns_retry_after(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_send", conversation_id=str(conversation.public_id))
        for _ in range(11):
            response = client.post(
                endpoint, {"text": "x", "client_message_id": str(uuid4())}, content_type="application/json"
            )
        assert response.status_code == 429
        assert int(response["Retry-After"]) > 0

    def test_inbox_exposes_unread_conversation_state(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory(), UserFactory()]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        unread_conversation = Conversation.objects.create(keeper=keeper, participant=participants[0])
        read_conversation = Conversation.objects.create(keeper=keeper, participant=participants[1])
        Message.objects.create(conversation=unread_conversation, sender=participants[0], text="unread")
        Message.objects.create(conversation=read_conversation, sender=keeper, text="outgoing")

        client = Client()
        client.force_login(keeper)
        response = client.get(url("messages_conversations"))

        assert response.status_code == 200
        assert response.json()["total_unread_count"] == 1
        unread = next(item for item in response.json()["items"] if item["id"] == str(unread_conversation.public_id))
        read = next(item for item in response.json()["items"] if item["id"] == str(read_conversation.public_id))
        assert unread["is_unread"] is True
        assert read["is_unread"] is False
        assert "unread_count" not in unread

        filtered = client.get(url("messages_conversations"), {"search": participants[1].name}).json()
        assert filtered["count"] == 1
        assert filtered["total_unread_count"] == 1
        assert filtered["items"][0]["is_unread"] is False

    def test_read_endpoint_marks_the_conversation_read_without_a_request_body(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=participant, text="hello")
        client = Client()
        client.force_login(keeper)

        response = client.post(url("messages_read", conversation_id=str(conversation.public_id)))

        assert response.status_code == 200, response.content
        assert response.json()["is_unread"] is False

    def test_keeper_only_participant_endpoint_paginates_and_excludes_banned_users(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory(), UserFactory()]
        banned = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants, banned)
        room = Room.objects.get_or_create_for_session(session)
        room.banned_participants = [banned.slug]
        room.save(update_fields=["banned_participants"])
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_session_participants", session_slug=session.slug)

        first = client.get(endpoint, {"limit": 1, "offset": 0})
        second = client.get(endpoint, {"limit": 1, "offset": 1})

        assert first.status_code == second.status_code == 200
        assert first.json()["count"] == second.json()["count"] == 2
        assert len(first.json()["items"]) == len(second.json()["items"]) == 1
        assert {first.json()["items"][0]["slug"], second.json()["items"][0]["slug"]} == {
            participant.slug for participant in participants
        }
        outsider = Client()
        outsider.force_login(participants[0])
        assert outsider.get(endpoint).status_code == 404

    def test_removed_space_sharing_and_extra_routes_are_not_exposed(self):
        from totem.api.api import mobile_api

        paths = mobile_api.get_openapi_schema().get("paths", {})

        assert "/api/mobile/protected/messages/preferences/{peer_slug}" not in paths
        assert "/api/mobile/protected/messages/sessions/{session_slug}/participants" in paths
        assert "/api/mobile/protected/messages/sessions/{session_slug}/messages" not in paths

    def test_conversation_paginator_uses_page_and_per_page(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory(), UserFactory()]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        for participant in participants:
            conversation = Conversation.objects.create(keeper=keeper, participant=participant)
            Message.objects.create(conversation=conversation, sender=participant, text="hello")
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_conversations")

        first = client.get(endpoint, {"per_page": 1, "page": 1}).json()
        second = client.get(endpoint, {"per_page": 1, "page": 2}).json()

        assert first["count"] == 2
        assert len(first["items"]) == len(second["items"]) == 1
        assert second["items"][0]["id"] != first["items"][0]["id"]

    def test_inbox_context_authorization_query_count_is_bounded_by_page(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(3)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        for participant in participants:
            conversation = Conversation.objects.create(keeper=keeper, participant=participant)
            Message.objects.create(conversation=conversation, sender=keeper, session=session, text="context")
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_conversations")

        with CaptureQueriesContext(connection) as one_conversation:
            one = client.get(endpoint, {"per_page": 1})
        with CaptureQueriesContext(connection) as three_conversations:
            three = client.get(endpoint, {"per_page": 3})

        assert one.status_code == three.status_code == 200
        assert len(three.json()["items"]) == 3
        assert len(three_conversations) == len(one_conversation)

    def test_inbox_returns_latest_message_and_activity_time(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        first = Message.objects.create(conversation=conversation, sender=keeper, text="first")
        latest = Message.objects.create(conversation=conversation, sender=keeper, text="latest")
        client = Client()
        client.force_login(keeper)

        response = client.get(url("messages_conversations"))
        row = response.json()["items"][0]

        assert row["last_message"]["id"] == str(latest.public_id)
        assert row["last_message"]["text"] == "latest"
        assert row["latest_activity_at"] == row["last_message"]["sent_at"]
        assert row["last_message"]["id"] != str(first.public_id)

    def test_history_context_authorization_query_count_is_bounded_by_page(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(3)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        conversation = Conversation.objects.create(keeper=keeper, participant=participants[0])
        for _ in participants:
            Message.objects.create(conversation=conversation, sender=keeper, session=session, text="context")
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_history", conversation_id=str(conversation.public_id))

        with CaptureQueriesContext(connection) as one_message:
            one = client.get(endpoint, {"per_page": 1, "page": 1})
        with CaptureQueriesContext(connection) as three_messages:
            three = client.get(endpoint, {"per_page": 3, "page": 1})

        assert one.status_code == three.status_code == 200
        assert len(three.json()["items"]) == 3
        assert len(three_messages) == len(one_message)

    def test_history_uses_django_page_per_page_pagination_and_clamps_page_bounds(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        messages = [
            Message.objects.create(conversation=conversation, sender=keeper, text=str(index)) for index in range(5)
        ]
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_history", conversation_id=str(conversation.public_id))

        first = client.get(endpoint, {"per_page": 2, "page": 1}).json()
        second = client.get(endpoint, {"per_page": 2, "page": 2}).json()
        out_of_range = client.get(endpoint, {"per_page": 2, "page": 99}).json()

        assert first["count"] == 5
        assert [row["id"] for row in first["items"]] == [str(messages[4].public_id), str(messages[3].public_id)]
        assert [row["id"] for row in second["items"]] == [str(messages[2].public_id), str(messages[1].public_id)]
        assert [row["id"] for row in out_of_range["items"]] == [str(messages[0].public_id)]

    def test_empty_history_returns_empty_page_for_any_positive_page(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client = Client()
        client.force_login(keeper)

        response = client.get(
            url("messages_history", conversation_id=str(conversation.public_id)),
            {"per_page": 2, "page": 99},
        )

        assert response.status_code == 200
        assert response.json() == {"count": 0, "items": []}

    def test_invalid_message_ids_and_blank_text_return_unprocessable(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client = Client()
        client.force_login(keeper)

        history = client.get(url("messages_history", conversation_id=str(conversation.public_id)), {"per_page": 0})

        send = client.post(
            url("messages_send", conversation_id=str(conversation.public_id)),
            {"text": "   ", "client_message_id": str(uuid4())},
            content_type="application/json",
        )

        assert history.status_code == 422

        assert send.status_code == 422

    def test_history_and_inbox_hide_context_after_session_cancellation(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        still_eligible = SessionFactory(space__author=keeper)
        still_eligible.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=keeper, text="Context", session=session)
        client = Client()
        client.force_login(participant)
        history_url = url("messages_history", conversation_id=str(conversation.public_id))

        assert client.get(history_url).json()["items"][0]["session_slug"] == session.slug
        session.cancelled = True
        session.save(update_fields=["cancelled"])

        inbox = client.get(url("messages_conversations"))
        history = client.get(history_url)
        assert inbox.json()["items"][0]["last_message"]["session_slug"] is None
        assert history.json()["items"][0]["session_slug"] is None
        assert history.json()["items"][0]["text"] == message.text

    def test_history_and_inbox_hide_context_after_session_reassignment(self):
        keeper = KeeperProfileFactory().user
        new_keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        still_eligible = SessionFactory(space__author=keeper)
        still_eligible.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=keeper, text="Context", session=session)
        client = Client()
        client.force_login(participant)
        history_url = url("messages_history", conversation_id=str(conversation.public_id))

        assert client.get(history_url).json()["items"][0]["session_slug"] == session.slug
        session.space.author = new_keeper
        session.space.save(update_fields=["author"])

        inbox = client.get(url("messages_conversations"))
        history = client.get(history_url)
        assert inbox.json()["items"][0]["last_message"]["session_slug"] is None
        assert history.json()["items"][0]["session_slug"] is None
        assert history.json()["items"][0]["text"] == message.text

    def test_message_edit_and_delete_are_limited_to_original_sender_and_conversation_members(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        outsider = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=participant, text="original")
        keeper_client = Client()
        keeper_client.force_login(keeper)
        participant_client = Client()
        participant_client.force_login(participant)
        outsider_client = Client()
        outsider_client.force_login(outsider)
        edit_url = url("messages_edit", conversation_id=str(conversation.public_id), message_id=str(message.public_id))
        delete_url = url(
            "messages_delete", conversation_id=str(conversation.public_id), message_id=str(message.public_id)
        )

        assert keeper_client.patch(edit_url, {"text": "changed"}, content_type="application/json").status_code == 404
        assert keeper_client.delete(delete_url).status_code == 404
        assert outsider_client.patch(edit_url, {"text": "changed"}, content_type="application/json").status_code == 404
        assert outsider_client.delete(delete_url).status_code == 404
        edited = participant_client.patch(edit_url, {"text": "changed"}, content_type="application/json")
        assert edited.status_code == 200
        assert edited.json()["text"] == "changed"
        assert edited.json()["edited_at"] is not None
        assert participant_client.delete(delete_url).status_code == 200

    def test_deleted_messages_are_redacted_in_history_and_inbox(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=participant, text="secret")
        sender_client = Client()
        sender_client.force_login(participant)
        reader_client = Client()
        reader_client.force_login(keeper)
        delete_url = url(
            "messages_delete", conversation_id=str(conversation.public_id), message_id=str(message.public_id)
        )

        deleted = sender_client.delete(delete_url)
        retry = sender_client.post(
            url("messages_send", conversation_id=str(conversation.public_id)),
            {"text": "secret", "client_message_id": str(message.client_message_id)},
            content_type="application/json",
        )
        history = reader_client.get(url("messages_history", conversation_id=str(conversation.public_id)))
        inbox = reader_client.get(url("messages_conversations"))

        assert deleted.status_code == 200
        assert retry.status_code == 200
        assert retry.json()["text"] is None
        assert history.json()["items"][0]["text"] is None
        assert inbox.json()["items"][0]["last_message"]["text"] is None
        assert history.json()["items"][0]["session_slug"] is None

    def test_relationship_revocation_hides_existing_conversation_and_history(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=participant, text="history")
        session.attendees.remove(participant)
        client = Client()
        client.force_login(participant)

        inbox = client.get(url("messages_conversations"))
        history = client.get(url("messages_history", conversation_id=str(conversation.public_id)))

        assert inbox.status_code == 200
        assert inbox.json()["items"] == []
        assert history.status_code == 404

    def test_deleted_peer_and_sender_are_serialized_as_unknown_or_null(self):
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=None, participant=participant)
        Message.objects.create(conversation=conversation, sender=None, text="retained")
        client = Client()
        client.force_login(participant)

        inbox = client.get(url("messages_conversations"))
        history = client.get(url("messages_history", conversation_id=str(conversation.public_id)))

        assert inbox.status_code == history.status_code == 200
        assert inbox.json()["items"][0]["peer"]["name"] == "Unknown User"
        assert inbox.json()["items"][0]["peer"]["slug"] is None
        assert inbox.json()["items"][0]["can_send"] is False
        assert history.json()["items"][0]["sender_id"] is None
        assert history.json()["items"][0]["text"] == "retained"

    def test_message_edit_requires_nonblank_text(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=participant, text="original")
        client = Client()
        client.force_login(participant)
        endpoint = url("messages_edit", conversation_id=str(conversation.public_id), message_id=str(message.public_id))

        response = client.patch(endpoint, {"text": "   "}, content_type="application/json")

        assert response.status_code == 422

    def test_recipient_querysets_use_ninja_limit_offset_pagination(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(3)]
        session = SessionFactory(space__author=keeper, title="Group")
        session.attendees.add(*participants)
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_recipients")

        first = client.get(endpoint, {"limit": 1, "offset": 0}).json()
        second = client.get(endpoint, {"limit": 1, "offset": 1}).json()

        assert first["count"] == 3
        assert len(first["items"]) == len(second["items"]) == 1
        assert second["items"][0]["slug"] != first["items"][0]["slug"]

    def test_contextual_message_send_serializes_session_context(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=1))
        session.attendees.add(participant)
        client = Client()
        client.force_login(participant)
        opened = client.post(
            url("messages_conversation_create"),
            {"recipient_slug": keeper.slug},
            content_type="application/json",
        )
        conversation_id = opened.json()["id"]

        response = client.post(
            url("messages_send", conversation_id=conversation_id),
            {
                "text": "I need help joining",
                "client_message_id": str(uuid4()),
                "session_slug": session.slug,
            },
            content_type="application/json",
        )

        assert response.status_code == 201, response.content
        assert response.json()["session_slug"] == session.slug
