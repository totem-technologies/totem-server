import base64
import json
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import Conversation, Message, SpaceShareConsent, UserBlock
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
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

    def test_recipient_discovery_and_keeper_session_participants_serialize_screen_fields(self):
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

    def test_recipient_metadata_uses_visible_session_and_null_cursor_is_safe(self):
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

    def test_history_uses_public_ids_and_deterministic_older_newer_boundaries(self):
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

        newest = client.get(endpoint, {"limit": 2}).json()
        older = client.get(endpoint, {"limit": 2, "before_id": str(messages[3].public_id)}).json()
        newer = client.get(endpoint, {"limit": 2, "after_id": str(messages[1].public_id)}).json()

        assert [row["id"] for row in newest["items"]] == [str(messages[4].public_id), str(messages[3].public_id)]
        assert newest["has_more_older"] is True
        assert newest["has_more_newer"] is False
        assert [row["id"] for row in older["items"]] == [str(messages[2].public_id), str(messages[1].public_id)]
        assert older["has_more_older"] is True
        assert older["has_more_newer"] is True
        assert [row["id"] for row in newer["items"]] == [str(messages[2].public_id), str(messages[3].public_id)]
        assert newer["has_more_older"] is True
        assert newer["has_more_newer"] is True

    def test_invalid_message_ids_and_blank_text_return_unprocessable(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client = Client()
        client.force_login(keeper)

        history = client.get(
            url("messages_history", conversation_id=str(conversation.public_id)), {"before_id": "missing"}
        )

        send = client.post(
            url("messages_send", conversation_id=str(conversation.public_id)),
            {"text": "   ", "client_message_id": str(uuid4())},
            content_type="application/json",
        )

        assert history.status_code == 422

        assert send.status_code == 422

    def test_session_help_uses_joined_membership_and_respects_blocks(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.joined.add(participant)
        conversation = Conversation.objects.create(keeper=participant, participant=keeper)
        Message.objects.create(
            conversation=conversation,
            sender=participant,
            text="I need help joining",
            session=session,
            purpose=Message.Purpose.JOIN_HELP,
        )
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_conversations")

        response = client.get(endpoint, {"session_slug": session.slug})
        assert [row["id"] for row in response.json()["current_session_help"]] == [str(conversation.public_id)]

        UserBlock.objects.create(blocker=keeper, blocked=participant)
        blocked_response = client.get(endpoint, {"session_slug": session.slug})
        assert blocked_response.json()["current_session_help"] == []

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

    def test_recipient_pagination_is_stable_and_rejects_invalid_cursors(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(3)]
        session = SessionFactory(space__author=keeper, title="Group")
        session.attendees.add(*participants)
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_recipients")

        first = client.get(endpoint, {"limit": 1}).json()
        second = client.get(endpoint, {"limit": 1, "cursor": first["next_cursor"]}).json()
        invalid = client.get(endpoint, {"cursor": "not-a-valid-cursor"})

        assert len(first["items"]) == len(second["items"]) == 1
        assert second["items"][0]["slug"] != first["items"][0]["slug"]
        assert invalid.status_code == 422

    def test_participant_cursor_rejects_non_integer_id(self):
        keeper = KeeperProfileFactory().user
        session = SessionFactory(space__author=keeper)
        client = Client()
        client.force_login(keeper)
        cursor = base64.urlsafe_b64encode(json.dumps(["Alice", "not-an-integer"]).encode()).decode().rstrip("=")

        response = client.get(url("messages_session_participants", session_slug=session.slug), {"cursor": cursor})

        assert response.status_code == 422
        assert response.json() == {"detail": "invalid_cursor"}

    def test_contextual_message_send_serializes_join_help(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=1))
        session.attendees.add(participant)
        client = Client()
        client.force_login(participant)
        opened = client.post(
            url("messages_conversation_create"),
            {"recipient_slug": keeper.slug, "session_slug": session.slug},
            content_type="application/json",
        )
        conversation_id = opened.json()["id"]

        response = client.post(
            url("messages_send", conversation_id=conversation_id),
            {
                "text": "I need help joining",
                "client_message_id": str(uuid4()),
                "session_slug": session.slug,
                "purpose": "join_help",
            },
            content_type="application/json",
        )

        assert response.status_code == 201, response.content
        assert response.json()["session_slug"] == session.slug
        assert response.json()["purpose"] == "join_help"
        assert response.json()["space_slug"] is None

    def test_space_share_requires_consent_and_serializes_space_context(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        space = SpaceFactory(author=keeper, published=True)
        SpaceShareConsent.objects.create(participant=participant, keeper=keeper, allow_space_updates=True)
        client = Client()
        client.force_login(keeper)

        with override_settings(MESSAGING_SPACE_SHARING_ENABLED=True):
            response = client.post(
                url("messages_send", conversation_id=str(conversation.public_id)),
                {
                    "text": "A space for you",
                    "client_message_id": str(uuid4()),
                    "purpose": "space_share",
                    "space_slug": space.slug,
                },
                content_type="application/json",
            )

        assert response.status_code == 201, response.content
        assert response.json()["purpose"] == "space_share"
        assert response.json()["space_slug"] == space.slug
        assert response.json()["session_slug"] is None

    def test_participant_count_queries_do_not_grow_with_page_size(self):
        keeper = KeeperProfileFactory().user
        first, second = UserFactory(), UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(first, second)
        client = Client()
        client.force_login(keeper)
        endpoint = url("messages_session_participants", session_slug=session.slug)

        with CaptureQueriesContext(connection) as one_user:
            one = client.get(endpoint, {"limit": 1})
        with CaptureQueriesContext(connection) as two_users:
            two = client.get(endpoint, {"limit": 2})

        assert one.status_code == two.status_code == 200
        assert len(two_users) == len(one_user), two_users[-1]["sql"]
