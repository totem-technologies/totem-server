import json
from uuid import uuid4

import pytest
from django.http import HttpResponse
from django.test import Client, RequestFactory
from django.urls import reverse

from config.sentry import init_sentry, redact_messaging_event, redact_sentry_log
from totem.messaging.models import Conversation, Message, MessagingRateLimit
from totem.messaging.services import send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory
from totem.utils.middleware import MessagingPrivacyMiddleware, is_messaging_request_active

pytestmark = pytest.mark.django_db


def _url(name: str, **kwargs: object) -> str:
    return reverse(f"mobile-api:{name}", kwargs=kwargs or None)


class TestConversationAuthorization:
    def test_role_changed_history_is_readable_but_cannot_be_sent_to(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")
        KeeperProfileFactory(user=participant)
        client = Client()
        client.force_login(participant)

        history = client.get(_url("messages_history", conversation_id=conversation.slug))
        summary = client.get(_url("messages_conversation_detail", conversation_id=conversation.slug))
        sending = client.post(
            _url("messages_send", conversation_id=conversation.slug),
            data={"body": "Reply", "client_message_id": str(uuid4())},
            content_type="application/json",
        )

        assert history.status_code == 200
        assert summary.json()["can_send"] is False
        assert sending.status_code == 404

    def test_existing_history_resolves_even_after_starting_relationship_ends(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")
        session.attendees.remove(participant)
        client = Client()
        client.force_login(participant)

        response = client.post(
            _url("messages_conversations"),
            data={"recipient_slug": keeper.slug},
            content_type="application/json",
        )

        assert response.status_code == 200
        assert response.json()["id"] == conversation.slug

    def test_conversation_resolution_requires_eligibility_and_hides_empty_conversations(self, monkeypatch):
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

        from totem.messaging import api

        def unexpected_user_lock(_user_ids):
            pytest.fail("Unauthorized conversation requests must not lock recipient accounts")

        monkeypatch.setattr(api, "_lock_messaging_users", unexpected_user_lock)
        denied = client.post(
            _url("messages_conversations"),
            data={"recipient_slug": other.slug},
            content_type="application/json",
        )
        assert denied.status_code == 404


class TestMessageSendingAndReadState:
    def test_send_is_idempotent_and_read_state_is_per_recipient(self):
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
        assert conversation["latest_message_sender_slug"] is None

        assert conversation["read_through_sequence"] == 0
        url = _url("messages_send", conversation_id=conversation["id"])
        message_id = str(uuid4())
        payload = {"body": "  hello\nthere  ", "client_message_id": message_id}

        first = client.post(url, data=payload, content_type="application/json")
        retry = client.post(url, data=payload, content_type="application/json")

        assert first.status_code == 201
        assert retry.status_code == 200
        assert retry.json()["id"] == first.json()["id"]
        assert MessagingRateLimit.objects.get(user=keeper, scope="direct_send").request_count == 1
        assert first.json()["body"] == payload["body"]
        assert first.json()["sequence"] == 1
        assert first.json()["conversation_id"] == conversation["id"]
        assert first.json()["client_message_id"] == message_id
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

        reply = recipient_client.post(
            url,
            data={"body": "Thanks", "client_message_id": str(uuid4())},
            content_type="application/json",
        )
        assert reply.status_code == 201
        assert reply.json()["sequence"] == 2
        summary = recipient_client.get(_url("messages_conversation_detail", conversation_id=conversation["id"])).json()
        assert summary["latest_message_sender_slug"] == participant.slug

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


class TestMessageHistoryPagination:
    def test_history_keyset_pages_do_not_skip_messages_and_after_is_oldest_first(self):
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
        assert newest["items"] == sorted(newest["items"], key=lambda item: item["sequence"])
        assert newest["has_more_older"] is True
        assert newest["has_more_newer"] is False
        assert newest["next_after_sequence"] == 5

        middle = client.get(history_url, {"limit": 2, "before": 4}).json()
        assert [message["sequence"] for message in middle["items"]] == [2, 3]
        assert middle["has_more_older"] is True
        assert middle["has_more_newer"] is True
        assert middle["next_after_sequence"] is None

        oldest = client.get(history_url, {"limit": 2, "before": 2}).json()
        assert [message["sequence"] for message in oldest["items"]] == [1]
        assert oldest["has_more_older"] is False
        assert oldest["has_more_newer"] is True

        newer = client.get(history_url, {"limit": 2, "after": 1}).json()
        assert [message["sequence"] for message in newer["items"]] == [2, 3]
        assert newer["has_more_newer"] is True
        assert newer["next_after_sequence"] == 3

        final_delta = client.get(history_url, {"limit": 2, "after": 5}).json()
        assert final_delta["items"] == []
        assert final_delta["next_after_sequence"] == 5
        assert final_delta["has_more_newer"] is False

        message_id = str(uuid4())
        client.post(
            _url("messages_send", conversation_id=conversation["id"]),
            data={"body": "message 6", "client_message_id": message_id},
            content_type="application/json",
        )
        next_delta = client.get(history_url, {"limit": 2, "after": final_delta["next_after_sequence"]}).json()
        assert [message["sequence"] for message in next_delta["items"]] == [6]
        assert next_delta["items"][0]["client_message_id"] == message_id

        invalid = client.get(history_url, {"before": -1})
        invalid_text = client.get(history_url, {"after": "not-a-sequence"})
        both = client.get(history_url, {"before": 1, "after": 0})
        assert invalid.status_code == 422
        assert invalid_text.status_code == 422
        assert both.status_code == 400

    def test_empty_history_can_poll_from_zero_and_reconcile_optimistic_messages(self):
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
        history_url = _url("messages_history", conversation_id=conversation["id"])

        empty = client.get(history_url).json()
        assert empty["items"] == []
        assert empty["next_after_sequence"] == 0

        message_id = str(uuid4())
        sent = client.post(
            _url("messages_send", conversation_id=conversation["id"]),
            data={"body": "first", "client_message_id": message_id},
            content_type="application/json",
        ).json()
        delta = client.get(history_url, {"after": empty["next_after_sequence"]}).json()

        assert delta["items"][0]["id"] == sent["id"]
        assert delta["items"][0]["client_message_id"] == message_id
        assert delta["items"][0]["conversation_id"] == conversation["id"]
        assert delta["next_after_sequence"] == 1


class TestInboxPagination:
    def test_inbox_cursor_paginates_deterministically_and_is_search_scoped(self):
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


class TestMessagingApiValidation:
    def test_message_validation_and_conversation_membership(self):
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

    def test_inbox_filters_inaccessible_rows_before_pagination(self):
        keeper = KeeperProfileFactory().user
        visible_peer = UserFactory()
        hidden_peer = UserFactory()
        visible_session = SessionFactory(space__author=keeper)
        hidden_session = SessionFactory(space__author=keeper)
        visible_session.attendees.add(visible_peer)
        hidden_session.attendees.add(hidden_peer)
        visible = Conversation.objects.create(keeper=keeper, participant=visible_peer)
        hidden = Conversation.objects.create(keeper=keeper, participant=hidden_peer, roles_were_eligible=False)
        send_message(keeper, visible.slug, "visible", uuid4())
        send_message(keeper, hidden.slug, "hidden", uuid4())
        Conversation.objects.filter(pk=hidden.pk).update(roles_were_eligible=False)
        client = Client()
        client.force_login(keeper)

        inbox = client.get(_url("messages_conversations"), {"limit": 1}).json()

        assert [item["id"] for item in inbox["items"]] == [visible.slug]

    def test_conversation_endpoints_require_authentication(self):
        response = Client().get(_url("messages_conversations"))

        assert response.status_code == 401


class TestMessagingPrivacy:
    def test_sentry_redacts_messaging_content_but_preserves_other_events(self):
        message_body = "private message body"
        event = {
            "message": message_body,
            "transaction": "/api/mobile/protected/messages/conversations/private-id/messages",
            "request": {
                "method": "POST",
                "url": "https://example.test/api/mobile/protected/messages/conversations/private-id/messages?q=private",
                "data": {"body": message_body},
                "query_string": "q=private",
                "headers": {"authorization": "secret"},
            },
            "exception": {
                "values": [
                    {
                        "value": message_body,
                        "stacktrace": {"frames": [{"vars": {"body": message_body}}]},
                    }
                ]
            },
            "stacktrace": {"frames": [{"vars": {"body": message_body}}]},
            "breadcrumbs": {"values": [{"message": message_body, "data": {"body": message_body}}]},
            "extra": {"body": message_body},
            "contexts": {"custom": {"message": message_body}},
            "tags": {"message": message_body},
        }

        event["logentry"] = {"message": message_body, "formatted": message_body, "params": [message_body]}

        redacted = redact_messaging_event(event, {})

        serialized = json.dumps(redacted)
        assert message_body not in serialized
        assert "private-id" not in serialized
        assert "formatted" not in redacted["logentry"]
        assert "authorization" not in serialized
        assert redacted["exception"]["values"][0]["stacktrace"]["frames"][0].get("vars") is None
        assert redacted["stacktrace"]["frames"][0].get("vars") is None
        safe_thread_path = "/api/mobile/protected/messages/conversations/{conversation_id}/messages"
        assert redacted["request"]["url"] == f"https://example.test{safe_thread_path}"
        assert redacted["transaction"] == f"POST {safe_thread_path}"

        history_event = {
            "request": {
                "method": "GET",
                "url": "https://example.test/api/mobile/protected/messages/conversations/another-id/messages",
            }
        }
        redact_messaging_event(history_event, {})
        assert history_event["transaction"] == f"GET {safe_thread_path}"
        assert history_event["transaction"] != redacted["transaction"]
        assert "extra" not in redacted
        assert "contexts" not in redacted
        assert "tags" not in redacted
        redacted_log = redact_sentry_log(
            {"body": message_body, "attributes": {"http.url": "https://example.test/api/mobile/protected/messages"}}, {}
        )
        assert message_body not in json.dumps(redacted_log)

        other_event = {"message": "unrelated diagnostic", "request": {"url": "https://example.test/other"}}
        assert redact_messaging_event(other_event, {}) is other_event
        assert other_event["message"] == "unrelated diagnostic"

    def test_sentry_global_default_pii_setting_is_preserved(self, monkeypatch):
        options = {}
        monkeypatch.setattr("config.sentry.sentry_sdk.init", lambda **kwargs: options.update(kwargs))

        assert init_sentry("dsn", "production")
        assert options["send_default_pii"] is True

    def test_request_scoped_sentry_redaction_covers_logs_without_url_metadata(self):
        message_body = "private message body"
        reports = []

        def handler(_request):
            reports.append(redact_sentry_log({"body": message_body, "attributes": {"message.body": message_body}}, {}))
            reports.append(redact_messaging_event({"message": message_body}, {}))
            return HttpResponse()

        middleware = MessagingPrivacyMiddleware(handler)
        response = middleware(RequestFactory().post("/api/mobile/protected/messages/conversations"))

        assert response.status_code == 200
        assert all(message_body not in json.dumps(report) for report in reports)
        assert not is_messaging_request_active()

    def test_messaging_requests_are_denied_during_administrator_impersonation(self):
        from django.http import HttpResponse
        from django.test import RequestFactory

        from totem.utils.middleware import MessagingPrivacyMiddleware

        called = False

        def handler(_request):
            nonlocal called
            called = True
            return HttpResponse()

        request = RequestFactory().get("/api/mobile/protected/messages/conversations")
        request.impersonator = KeeperProfileFactory().user
        response = MessagingPrivacyMiddleware(handler)(request)

        assert response.status_code == 404
        assert "no-store" in response["Cache-Control"]
        assert called is False

    def test_messaging_validation_response_is_redacted_and_never_cached(self):
        client = Client()
        client.force_login(KeeperProfileFactory().user)
        response = client.post(
            reverse("mobile-api:messages_send", kwargs={"conversation_id": "private-conversation"}),
            data={"body": "private message body"},
            content_type="application/json",
        )

        assert response.status_code == 422
        errors = response.json()["detail"]
        assert errors
        assert any("client_message_id" in error["loc"] for error in errors)
        assert all(set(error) <= {"loc", "msg", "type"} for error in errors)
        assert b"private message body" not in response.content
        assert "no-store" in response["Cache-Control"]
        assert "private" in response["Cache-Control"]
