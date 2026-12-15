import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import override_settings
from firebase_admin import exceptions, messaging
from firebase_admin._messaging_encoder import MessageEncoder

from totem.api.api import mobile_api
from totem.notifications.models import FCMDevice
from totem.notifications.schemas import MessageNotificationPayload
from totem.notifications.services import initialize_firebase, send_message_notifications
from totem.users.models import User
from totem.users.tests.factories import UserFactory
from totem.utils.pool import ThreadPool


def _batch_response(*, successes: int, exceptions: list[Exception | None] | None = None):
    failures = exceptions or [None] * successes
    return SimpleNamespace(responses=[SimpleNamespace(success=error is None, exception=error) for error in failures])


@pytest.mark.django_db
def test_message_notifications_use_current_active_fids_and_generic_payload():
    recipient = UserFactory()
    other = UserFactory()
    active = FCMDevice.objects.create(user=recipient, fid="active-installation")
    FCMDevice.objects.create(user=recipient, fid="inactive-installation", active=False)
    FCMDevice.objects.create(user=other, fid="other-installation")

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each",
            side_effect=lambda messages: _batch_response(successes=len(messages)),
        ) as send_each,
    ):
        send_message_notifications([(recipient.pk, "conversation-1", "message-1")])

    send_each.assert_called_once()
    firebase_message = send_each.call_args.args[0][0]
    assert firebase_message.fid == active.fid
    assert firebase_message.notification.title == "Totem"
    assert firebase_message.notification.body == "You have a new message."
    assert firebase_message.data == {
        "type": "message_received",
        "conversation_id": "conversation-1",
        "message_id": "message-1",
    }
    assert "body" not in firebase_message.data
    encoded = json.loads(json.dumps(firebase_message, cls=MessageEncoder))
    assert encoded["fid"] == active.fid


@pytest.mark.django_db
def test_bulk_message_notifications_use_each_recipients_private_payload():
    first, second = UserFactory(), UserFactory()
    FCMDevice.objects.create(user=first, fid="first-installation")
    FCMDevice.objects.create(user=second, fid="second-installation")
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each",
            side_effect=lambda messages: _batch_response(successes=len(messages)),
        ) as send_each,
    ):
        send_message_notifications(
            [(first.pk, "private-conversation-a", "message-a"), (second.pk, "private-conversation-b", "message-b")]
        )

    messages = {message.fid: message for message in send_each.call_args.args[0]}
    assert messages["first-installation"].data == {
        "type": "message_received",
        "conversation_id": "private-conversation-a",
        "message_id": "message-a",
    }
    assert messages["second-installation"].data == {
        "type": "message_received",
        "conversation_id": "private-conversation-b",
        "message_id": "message-b",
    }


@pytest.mark.django_db
def test_message_notification_delivery_uses_bounded_fid_batches():
    recipient = UserFactory()
    FCMDevice.objects.bulk_create([FCMDevice(user=recipient, fid=f"fid-{index}") for index in range(101)])
    batch_sizes = []

    def send_each(messages):
        batch_sizes.append(len(messages))
        return _batch_response(successes=len(messages))

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=send_each),
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])

    assert batch_sizes == [100, 1]


def test_firebase_is_not_initialized_without_credentials():
    with (
        override_settings(FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64=""),
        patch("totem.notifications.services.firebase_admin.get_app", side_effect=ValueError),
    ):
        assert not initialize_firebase()


@pytest.mark.django_db
def test_missing_credentials_prevent_delivery_without_deactivating_fid():
    recipient = UserFactory()
    device = FCMDevice.objects.create(user=recipient, fid="valid-installation")
    with (
        override_settings(FIREBASE_FCM_CREDENTIALS_SECRET_JSON_B64=""),
        patch("totem.notifications.services.firebase_admin.get_app", side_effect=ValueError),
        patch("totem.notifications.services.messaging.send_each") as send_each,
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])

    send_each.assert_not_called()
    device.refresh_from_db()
    assert device.active


@pytest.mark.django_db
def test_inactive_recipient_account_is_not_notified():
    recipient = UserFactory(is_active=False)
    FCMDevice.objects.create(user=recipient, fid="inactive-account-installation")
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True) as initialize,
        patch("totem.notifications.services.messaging.send_each") as send_each,
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])

    initialize.assert_not_called()
    send_each.assert_not_called()


@pytest.mark.django_db
def test_account_deactivated_before_delivery_is_rechecked():
    recipient = UserFactory()
    FCMDevice.objects.create(user=recipient, fid="deactivated-before-delivery")

    def deactivate_recipient():
        User.objects.filter(pk=recipient.pk).update(is_active=False)
        return True

    with (
        patch("totem.notifications.services.initialize_firebase", side_effect=deactivate_recipient),
        patch("totem.notifications.services.messaging.send_each") as send_each,
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])

    send_each.assert_not_called()


@pytest.mark.django_db
def test_no_active_fids_do_not_initialize_firebase():
    recipient = UserFactory()
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=False) as initialize,
        patch("totem.notifications.services.messaging.send") as send,
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])
        initialize.assert_not_called()
        FCMDevice.objects.create(user=recipient, fid="disabled", active=False)
        send_message_notifications([(recipient.pk, "conversation", "message")])

    send.assert_not_called()
    initialize.assert_not_called()


@pytest.mark.django_db
def test_invalid_argument_and_timeout_do_not_deactivate_installations():
    recipient = UserFactory()
    device = FCMDevice.objects.create(user=recipient, fid="still-valid")
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each",
            return_value=_batch_response(
                successes=0,
                exceptions=[exceptions.InvalidArgumentError("invalid payload")],
            ),
        ),
    ):
        send_message_notifications(
            [(recipient.pk, "conversation-one", "message-one"), (recipient.pk, "conversation-two", "message-two")]
        )

    device.refresh_from_db()
    assert device.active
    assert device.last_used is None


@pytest.mark.django_db
def test_unregistered_fid_is_deactivated_when_ownership_is_unchanged():
    recipient = UserFactory()
    device = FCMDevice.objects.create(user=recipient, fid="unregistered")
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each",
            return_value=_batch_response(
                successes=0,
                exceptions=[messaging.UnregisteredError("installation is unregistered")],
            ),
        ),
    ):
        send_message_notifications([(recipient.pk, "conversation", "message")])

    device.refresh_from_db()
    assert not device.active


@pytest.mark.django_db
def test_stale_unregistered_result_does_not_deactivate_reassigned_installation():
    old_owner, new_owner = UserFactory(), UserFactory()
    device = FCMDevice.objects.create(user=old_owner, fid="reassigned")

    def reassign_then_reject(messages):
        FCMDevice.objects.filter(pk=device.pk).update(user=new_owner)
        return _batch_response(successes=0, exceptions=[messaging.UnregisteredError("stale delivery result")])

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=reassign_then_reject),
    ):
        send_message_notifications([(old_owner.pk, "conversation", "message")])

    device.refresh_from_db()
    assert device.user_id == new_owner.pk
    assert device.active


@pytest.mark.django_db
def test_stale_unregistered_result_does_not_deactivate_same_user_reregistration():
    owner = UserFactory()
    device = FCMDevice.objects.create(user=owner, fid="reregistered")
    original_updated_at = device.updated_at

    def reregister_then_reject(messages):
        FCMDevice.objects.update_or_create(fid=device.fid, defaults={"user": owner, "active": True})
        return _batch_response(successes=0, exceptions=[messaging.UnregisteredError("stale delivery result")])

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=reregister_then_reject),
    ):
        send_message_notifications([(owner.pk, "conversation", "message")])

    device.refresh_from_db()
    assert device.updated_at > original_updated_at
    assert device.active


def test_message_notification_payload_is_registered_in_mobile_openapi():
    payload = MessageNotificationPayload(type="message_received", conversation_id="conversation", message_id="message")
    assert payload.model_dump(mode="json") == {
        "type": "message_received",
        "conversation_id": "conversation",
        "message_id": "message",
    }
    schema = mobile_api.get_openapi_schema()
    payload_schema = schema["components"]["schemas"]["MessageNotificationPayload"]
    assert payload_schema["required"] == ["type", "conversation_id", "message_id"]
    assert set(payload_schema["properties"]) == {"type", "conversation_id", "message_id"}
    assert payload_schema["properties"]["type"]["const"] == "message_received"

    operations = {
        operation["operationId"]
        for path_item in schema["paths"].values()
        for operation in path_item.values()
        if isinstance(operation, dict) and "operationId" in operation
    }
    assert {
        "messages_conversations",
        "messages_conversation_create",
        "messages_conversation_detail",
        "messages_history",
        "messages_send",
        "messages_read",
        "messages_recipients",
        "messages_session_participants",
        "messages_session_participant_profile",
        "messages_session_send",
    } <= operations
    assert {
        "MessageSchema",
        "ConversationSummarySchema",
        "ConversationPageSchema",
        "MessagePageSchema",
        "BulkSessionMessageSchema",
        "BulkSessionMessageResponseSchema",
    } <= schema["components"]["schemas"].keys()
    assert "before" in {
        parameter["name"]
        for parameter in schema["paths"]["/api/mobile/protected/messages/conversations/{conversation_id}/messages"][
            "get"
        ]["parameters"]
    }
    assert "after" in {
        parameter["name"]
        for parameter in schema["paths"]["/api/mobile/protected/messages/conversations/{conversation_id}/messages"][
            "get"
        ]["parameters"]
    }
    for path_item in schema["paths"].values():
        for operation in path_item.values():
            if not isinstance(operation, dict) or not operation.get("operationId", "").startswith("messages_"):
                continue
            if 429 in operation["responses"]:
                assert "Retry-After" in operation["responses"][429]["headers"]
    assert schema["components"]["schemas"]["MessagingErrorSchema"]["properties"]["detail"]


@override_settings(TOTEM_ASYNC_WORKER_QUEUE_ENABLED=True)
def test_worker_queue_submission_is_nonblocking_when_full():
    pool = ThreadPool(num_threads=0, max_queue_size=1, error_callback=None)
    assert pool.try_add_task(lambda: None)
    assert not pool.try_add_task(lambda: None)
    assert pool.queue.qsize() == 1


@override_settings(TOTEM_ASYNC_WORKER_QUEUE_ENABLED=False)
def test_try_add_task_waits_for_completion_when_queue_is_disabled():
    pool = ThreadPool(num_threads=1, error_callback=None)
    started = Event()
    resume = Event()

    def task():
        started.set()
        assert resume.wait(timeout=5)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            submitted = executor.submit(pool.try_add_task, task)
            assert started.wait(timeout=5)
            assert not submitted.done()
            resume.set()
            assert submitted.result(timeout=5)
    finally:
        resume.set()
        pool.stop()


def test_worker_closes_database_connections_and_survives_job_failure():
    errors = []
    pool = ThreadPool(num_threads=1, max_queue_size=1, error_callback=errors.append)
    with patch("totem.utils.pool.close_old_connections") as close_connections:
        pool.try_add_task(lambda: (_ for _ in ()).throw(RuntimeError("worker failure")))
        pool.wait_completion()
        pool.stop()

    assert len(errors) == 1
    assert close_connections.call_count >= 2
