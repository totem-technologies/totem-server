from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.rooms.models import Room
from totem.rooms.schemas import RoomStatus
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


def url(name, **kwargs):
    return reverse(f"mobile-api:{name}", kwargs=kwargs or None)


@pytest.fixture
def messaging_thread():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    return keeper, participant, session, conversation


@pytest.mark.django_db
class TestMessagingAPI:
    def test_conversations_response_is_not_cached(self):
        client = Client()
        client.force_login(UserFactory())

        response = client.get("/api/mobile/protected/messages/conversations")

        assert response.status_code == 200
        assert "no-store" in response["Cache-Control"]

    @pytest.mark.parametrize("status", [RoomStatus.WAITING_ROOM, RoomStatus.ACTIVE])
    def test_keeper_can_publish_and_unsend_everyone_message(self, messaging_thread, status):
        keeper, _, session, _ = messaging_thread
        room = Room.objects.get_or_create_for_session(session)
        room.status = status
        room.save(update_fields=["status"])
        client = Client()
        client.force_login(keeper)
        endpoint = f"/api/mobile/protected/messages/sessions/{session.slug}/everyone"
        with patch("totem.messaging.api.publish_everyone_message") as publish:
            sent = client.post(
                endpoint, {"action": "send", "message_id": "m-1", "message": "hello"}, content_type="application/json"
            )
            unsent = client.post(endpoint, {"action": "unsend", "message_id": "m-1"}, content_type="application/json")
        assert sent.status_code == unsent.status_code == 200, (sent.content, unsent.content)
        assert publish.call_count == 2
        assert publish.call_args.args[1].action == "unsend"

    def test_everyone_message_rejects_non_keeper_and_ended_room(self, messaging_thread):
        keeper, participant, session, _ = messaging_thread
        room = Room.objects.get_or_create_for_session(session)
        endpoint = f"/api/mobile/protected/messages/sessions/{session.slug}/everyone"
        client = Client()
        client.force_login(participant)
        body = {"action": "send", "message_id": "m-1", "message": "hello"}
        with patch("totem.messaging.api.publish_everyone_message") as publish:
            forbidden = client.post(endpoint, body, content_type="application/json")
            room.status = RoomStatus.ENDED
            room.save(update_fields=["status"])
            client.force_login(keeper)
            ended = client.post(endpoint, body, content_type="application/json")

        assert forbidden.status_code == 403
        assert forbidden.json()["code"] == "not_keeper"
        assert ended.status_code == 403
        assert ended.json()["code"] == "room_not_active"
        publish.assert_not_called()

    def test_messaging_openapi_contract(self):
        from totem.api.api import mobile_api

        openapi = mobile_api.get_openapi_schema()
        assert {
            "MessagingChangedPayload",
            "MessageNotificationPayload",
            "SessionNotificationPayload",
            "EveryoneMessageSentPayload",
            "EveryoneMessageUnsentPayload",
        } <= set(openapi["webhooks"])
        everyone = openapi["paths"]["/api/mobile/protected/messages/sessions/{session_slug}/everyone"]["post"]
        assert everyone["operationId"] == "messages_everyone"

    def test_keeper_can_send_bulk_messages(self, messaging_thread):
        keeper, participant, session, _ = messaging_thread
        session.attendees.add(participant)
        session.joined.add(keeper)
        client = Client()
        client.force_login(keeper)
        response = client.post(
            f"/api/mobile/protected/messages/sessions/{session.slug}/bulk",
            {
                "text": "Hello",
                "recipients": [{"recipient_slug": participant.slug, "client_message_id": str(uuid4())}],
            },
            content_type="application/json",
        )
        assert response.status_code == 200
        assert response.json()["items"][0]["text"] == "Hello"

    def test_conversation_workflow_allows_contextual_prejoin_message_and_reply(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, start=timezone.now() + timedelta(days=1))
        session.attendees.add(participant)
        client = Client()
        client.force_login(participant)
        created = client.post(
            url("messages_conversation_create"), {"recipient_slug": keeper.slug}, content_type="application/json"
        )
        assert created.status_code == 200, created.content
        conversation_id = created.json()["id"]
        assert not session.joined.filter(pk=participant.pk).exists()

        sent = client.post(
            url("messages_send", conversation_id=conversation_id),
            {"text": "I need help joining", "client_message_id": str(uuid4()), "session_slug": session.slug},
            content_type="application/json",
        )
        assert sent.status_code == 201, sent.content
        assert sent.json()["session_slug"] == session.slug
        assert Message.objects.filter(conversation__public_id=conversation_id).count() == 1

        keeper_client = Client()
        keeper_client.force_login(keeper)
        reply = keeper_client.post(
            url("messages_send", conversation_id=conversation_id),
            {"text": "Happy to help", "client_message_id": str(uuid4())},
            content_type="application/json",
        )
        history = client.get(url("messages_history", conversation_id=conversation_id))
        assert reply.status_code == 201, reply.content
        assert [item["text"] for item in history.json()["items"]] == ["Happy to help", "I need help joining"]

    def test_participants_and_outsiders_cannot_open_or_access_each_others_conversations(self):
        keeper = KeeperProfileFactory().user
        first, second, outsider_user = UserFactory(), UserFactory(), UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(first, second)
        conversation = Conversation.objects.create(keeper=keeper, participant=first)
        second_client = Client()
        second_client.force_login(second)
        outsider = Client()
        outsider.force_login(outsider_user)

        assert (
            second_client.post(
                url("messages_conversation_create"), {"recipient_slug": first.slug}, content_type="application/json"
            ).status_code
            == 404
        )
        conversation_id = str(conversation.public_id)
        assert (
            second_client.get(url("messages_conversation_detail", conversation_id=conversation_id)).status_code == 404
        )
        assert second_client.get(url("messages_history", conversation_id=conversation_id)).status_code == 404
        assert second_client.post(url("messages_read", conversation_id=conversation_id)).status_code == 404
        assert (
            second_client.post(
                url("messages_send", conversation_id=conversation_id),
                {"text": "private", "client_message_id": str(uuid4())},
                content_type="application/json",
            ).status_code
            == 404
        )
        assert (
            outsider.get(url("messages_conversation_detail", conversation_id=str(conversation.public_id))).status_code
            == 404
        )
        assert (
            outsider.post(
                url("messages_conversation_create"), {"recipient_slug": keeper.slug}, content_type="application/json"
            ).status_code
            == 404
        )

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
        bulk = client.post(
            f"/api/mobile/protected/messages/sessions/{session.slug}/bulk",
            {"text": "x", "recipients": [{"recipient_slug": participant.slug, "client_message_id": str(uuid4())}]},
            content_type="application/json",
        )
        assert bulk.status_code == 429
        assert int(bulk["Retry-After"]) > 0

    def test_inbox_serializes_peer_with_profile_image(self, messaging_thread):
        keeper, participant, _, conversation = messaging_thread
        participant.profile_image = "profiles/peer.webp"
        participant.save(update_fields=["profile_image"])
        Message.objects.create(conversation=conversation, sender=participant, text="hello")
        client = Client()
        client.force_login(keeper)

        response = client.get(url("messages_conversations"))

        assert response.status_code == 200
        assert response.json()["items"][0]["peer"]["profile_image"] == participant.profile_image.url

    def test_create_inbox_and_read_preserve_unread_state(self, messaging_thread):
        keeper, participant, _, conversation = messaging_thread
        Message.objects.create(conversation=conversation, sender=participant, text="hello")
        client = Client()
        client.force_login(keeper)

        created = client.post(
            url("messages_conversation_create"), {"recipient_slug": participant.slug}, content_type="application/json"
        )
        inbox = client.get(url("messages_conversations")).json()
        row = inbox["items"][0]
        assert created.status_code == 200, created.content
        assert created.json()["is_unread"] is True
        assert inbox["total_unread_count"] == 1
        assert row["is_unread"] is True

        read = client.post(url("messages_read", conversation_id=str(conversation.public_id)))
        after_read = client.get(url("messages_conversations")).json()
        assert read.status_code == 200, read.content
        assert read.json()["is_unread"] is False
        assert after_read["items"][0]["is_unread"] is False

        filtered = client.get(url("messages_conversations"), {"search": participant.name}).json()
        assert filtered["count"] == 1
        assert filtered["total_unread_count"] == 0

    def test_keeper_only_participant_endpoint_paginates_and_excludes_banned_users(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory(), UserFactory()]
        banned = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants, banned)
        session.joined.add(keeper)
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

    def test_editing_and_deleting_old_message_does_not_reorder_inbox(self, messaging_thread):
        keeper, _, session, older = messaging_thread
        other = UserFactory()
        session.attendees.add(other)
        newer = Conversation.objects.create(keeper=keeper, participant=other)
        message = Message.objects.create(conversation=older, sender=keeper, text="old")
        Message.objects.create(conversation=newer, sender=keeper, text="new")
        Message.objects.filter(pk=message.pk).update(date_created=timezone.now() - timedelta(days=1))
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_conversations")
        expected = [str(newer.public_id), str(older.public_id)]

        assert [item["id"] for item in client.get(endpoint).json()["items"]] == expected
        message_url = url("messages_edit", conversation_id=str(older.public_id), message_id=str(message.public_id))
        assert client.patch(message_url, {"text": "edited"}, content_type="application/json").status_code == 200
        assert [item["id"] for item in client.get(endpoint).json()["items"]] == expected
        assert client.delete(message_url).status_code == 200
        assert [item["id"] for item in client.get(endpoint).json()["items"]] == expected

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

    def test_conversation_history_updated_at_tracks_mutations_but_not_reads(self, messaging_thread):
        keeper, participant, _, conversation = messaging_thread
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_conversations")
        fixed_now = timezone.now()
        future_timestamp = fixed_now + timedelta(days=1)
        Conversation.objects.filter(pk=conversation.pk).update(date_modified=future_timestamp)

        with patch("totem.messaging.services.timezone.now", return_value=fixed_now):
            message = client.post(
                url("messages_send", conversation_id=str(conversation.public_id)),
                data={"text": "first", "client_message_id": str(uuid4())},
                content_type="application/json",
            )
            assert message.status_code in (200, 201)
            after_create = client.get(endpoint).json()["items"][0]["history_updated_at"]
            assert datetime.fromisoformat(after_create) > future_timestamp

            client.force_login(participant)
            read = client.post(url("messages_read", conversation_id=str(conversation.public_id)))
            assert read.status_code == 200
            after_read = client.get(endpoint).json()["items"][0]["history_updated_at"]
            assert after_read == after_create
            conversation.refresh_from_db()
            assert conversation.participant_last_read_at is not None
            client.force_login(keeper)

            message_id = message.json()["id"]
            edited = client.patch(
                url("messages_edit", conversation_id=str(conversation.public_id), message_id=message_id),
                data={"text": "edited"},
                content_type="application/json",
            )
            assert edited.status_code == 200
            after_edit = client.get(endpoint).json()["items"][0]["history_updated_at"]
            assert datetime.fromisoformat(after_edit) > datetime.fromisoformat(after_create)

            deleted = client.delete(
                url("messages_delete", conversation_id=str(conversation.public_id), message_id=message_id)
            )
            assert deleted.status_code == 200
            after_delete = client.get(endpoint).json()["items"][0]["history_updated_at"]
            assert datetime.fromisoformat(after_delete) > datetime.fromisoformat(after_edit)

    def test_inbox_returns_latest_message_and_activity_time(self, messaging_thread):
        keeper, participant, _, conversation = messaging_thread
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

    def test_history_context_authorization_query_count_is_bounded_by_page(self, messaging_thread):
        keeper, _, session, conversation = messaging_thread
        participants = [UserFactory() for _ in range(3)]
        session.attendees.add(*participants)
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

    def test_history_uses_django_page_per_page_pagination_and_clamps_page_bounds(self, messaging_thread):
        keeper, _, _, conversation = messaging_thread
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

    def test_empty_history_returns_empty_page_for_any_positive_page(self, messaging_thread):
        keeper, _, _, conversation = messaging_thread
        client = Client()
        client.force_login(keeper)

        response = client.get(
            url("messages_history", conversation_id=str(conversation.public_id)),
            {"per_page": 2, "page": 99},
        )

        assert response.status_code == 200
        assert response.json() == {"count": 0, "items": []}

    def test_blank_send_and_edit_are_unprocessable(self, messaging_thread):
        _, participant, _, conversation = messaging_thread
        message = Message.objects.create(conversation=conversation, sender=participant, text="original")
        client = Client()
        client.force_login(participant)
        conversation_id = str(conversation.public_id)
        history = client.get(url("messages_history", conversation_id=conversation_id), {"per_page": 0})
        send = client.post(
            url("messages_send", conversation_id=conversation_id),
            {"text": "   ", "client_message_id": str(uuid4())},
            content_type="application/json",
        )
        edit = client.patch(
            url("messages_edit", conversation_id=conversation_id, message_id=str(message.public_id)),
            {"text": "   "},
            content_type="application/json",
        )
        assert history.status_code == send.status_code == edit.status_code == 422

    @pytest.mark.parametrize("revocation", ["cancelled", "reassigned"])
    def test_history_and_inbox_hide_context_after_session_revocation(self, revocation, messaging_thread):
        keeper, participant, session, conversation = messaging_thread
        SessionFactory(space__author=keeper).attendees.add(participant)
        message = Message.objects.create(conversation=conversation, sender=keeper, text="Context", session=session)
        client = Client()
        client.force_login(participant)
        history_url = url("messages_history", conversation_id=str(conversation.public_id))

        assert client.get(history_url).json()["items"][0]["session_slug"] == session.slug
        if revocation == "cancelled":
            session.cancelled = True
            session.save(update_fields=["cancelled"])
        else:
            session.space.author = KeeperProfileFactory().user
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

    def test_deleted_message_retry_and_all_previews_redact_content(self, messaging_thread):
        keeper, participant, _, conversation = messaging_thread
        message = Message.objects.create(conversation=conversation, sender=participant, text="secret")
        sender = Client()
        sender.force_login(participant)
        reader = Client()
        reader.force_login(keeper)
        conversation_id = str(conversation.public_id)
        message_id = str(message.public_id)

        deleted = sender.delete(url("messages_delete", conversation_id=conversation_id, message_id=message_id))
        retry = sender.post(
            url("messages_send", conversation_id=conversation_id),
            {"text": "secret", "client_message_id": str(message.client_message_id)},
            content_type="application/json",
        )
        detail = reader.get(url("messages_conversation_detail", conversation_id=conversation_id)).json()
        history = reader.get(url("messages_history", conversation_id=conversation_id)).json()
        inbox = reader.get(url("messages_conversations")).json()

        assert deleted.status_code == 200
        assert retry.status_code == 200 and retry.json()["text"] is None
        previews = [detail["last_message"], history["items"][0], inbox["items"][0]["last_message"]]
        assert all(item["text"] is None and item["deleted_at"] for item in previews)
        assert all(item["session_slug"] is None for item in previews)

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
