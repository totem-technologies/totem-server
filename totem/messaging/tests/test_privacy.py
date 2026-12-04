import json

import pytest
from auditlog.registry import auditlog
from django.contrib import admin
from django.test import Client
from django.urls import reverse

from config.sentry import redact_messaging_event, redact_sentry_log
from totem.messaging.models import Message
from totem.users.tests.factories import KeeperProfileFactory


def test_sentry_redacts_messaging_content_but_preserves_other_events():
    message_body = "private message body"
    event = {
        "message": message_body,
        "transaction": "/api/mobile/protected/messages/conversations/private-id/messages",
        "request": {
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
        "breadcrumbs": {"values": [{"message": message_body, "data": {"body": message_body}}]},
        "extra": {"body": message_body},
        "contexts": {"custom": {"message": message_body}},
        "tags": {"message": message_body},
    }

    redacted = redact_messaging_event(event, {})

    serialized = json.dumps(redacted)
    assert message_body not in serialized
    assert "private-id" not in serialized
    assert "authorization" not in serialized
    assert redacted["exception"]["values"][0]["stacktrace"]["frames"][0].get("vars") is None
    assert redacted["request"]["url"] == "https://example.test/api/mobile/protected/messages"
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


@pytest.mark.django_db
def test_messaging_validation_response_is_redacted_and_never_cached():
    client = Client()
    client.force_login(KeeperProfileFactory().user)
    response = client.post(
        reverse("mobile-api:messages_send", kwargs={"conversation_id": "private-conversation"}),
        data={"body": "private message body"},
        content_type="application/json",
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_request"}
    assert b"private message body" not in response.content
    assert "no-store" in response["Cache-Control"]
    assert "private" in response["Cache-Control"]


def test_message_model_is_not_audited_or_registered_in_admin():
    assert not auditlog.contains(Message)
    assert not admin.site.is_registered(Message)
