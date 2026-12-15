import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from firebase_admin import exceptions, messaging
from firebase_admin._messaging_encoder import MessageEncoder

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import NotificationType, SessionNotificationPayload
from totem.notifications.services import send_notification_to_user
from totem.users.tests.factories import UserFactory


def _batch_response(errors: list[Exception | None]):
    return SimpleNamespace(responses=[SimpleNamespace(success=error is None, exception=error) for error in errors])


@pytest.fixture
def mock_firebase_initialized():
    with patch("totem.notifications.services.initialize_firebase", return_value=True) as mock_init:
        yield mock_init


@pytest.mark.django_db
class TestNotificationServices:
    @patch("totem.notifications.services.messaging.send_each")
    def test_payload_serialized_to_fid_message(self, mock_send_each, mock_firebase_initialized):
        payload = SessionNotificationPayload(
            type=NotificationType.SESSION_STARTING, space_slug="space", session_slug="session"
        )
        device = FCMDevice.objects.create(user=UserFactory(), fid="fid")
        mock_send_each.return_value = _batch_response([None])
        assert send_notification_to_user(device.user, "title", "body", payload)
        message = mock_send_each.call_args.args[0][0]
        assert message.fid == "fid" and message.token is None
        encoded = json.loads(json.dumps(message, cls=MessageEncoder))
        assert encoded["fid"] == "fid"
        assert encoded["data"] == message.data
        assert message.data == {"type": "session_starting", "space_slug": "space", "session_slug": "session"}

    @patch("totem.notifications.services.messaging.send_each")
    def test_delivery_isolates_failures_and_only_updates_targeted_devices(
        self, mock_send_each, mock_firebase_initialized, caplog
    ):
        user = UserFactory()
        invalid = FCMDevice.objects.create(user=user, fid="private-invalid")
        success = FCMDevice.objects.create(user=user, fid="private-success")
        inactive = FCMDevice.objects.create(user=user, fid="private-inactive", active=False)
        other = FCMDevice.objects.create(user=UserFactory(), fid="private-other")

        def send(messages):
            return _batch_response(
                [
                    messaging.UnregisteredError("private-invalid") if message.fid == invalid.fid else None
                    for message in messages
                ]
            )

        mock_send_each.side_effect = send
        caplog.set_level("INFO", logger="totem.notifications.services")
        assert send_notification_to_user(user, "title", "body")
        assert {message.fid for message in mock_send_each.call_args.args[0]} == {invalid.fid, success.fid}
        for device in (invalid, success, inactive, other):
            device.refresh_from_db()
        assert not invalid.active and invalid.last_used is None
        assert success.active and success.last_used is not None
        assert not inactive.active and inactive.last_used is None
        assert other.active and other.last_used is None
        assert "private-invalid" not in caplog.text and "private-success" not in caplog.text

    @patch("totem.notifications.services.messaging.send_each")
    def test_unregistered_device_is_deactivated(self, mock_send_each, mock_firebase_initialized):
        device = FCMDevice.objects.create(user=UserFactory(), fid="rejected")
        mock_send_each.return_value = _batch_response([messaging.UnregisteredError("rejected")])
        assert not send_notification_to_user(device.user, "title", "body")
        device.refresh_from_db()
        assert not device.active and device.last_used is None

    @patch("totem.notifications.services.messaging.send_each")
    def test_invalid_argument_does_not_deactivate_device(self, mock_send_each, mock_firebase_initialized):
        device = FCMDevice.objects.create(user=UserFactory(), fid="still-valid")
        mock_send_each.return_value = _batch_response([exceptions.InvalidArgumentError("invalid payload")])
        assert not send_notification_to_user(device.user, "title", "body")
        device.refresh_from_db()
        assert device.active and device.last_used is None

    @pytest.mark.parametrize(
        "error",
        [messaging.SenderIdMismatchError, messaging.ThirdPartyAuthError, messaging.QuotaExceededError, Exception],
    )
    @patch("totem.notifications.services.messaging.send_each")
    def test_non_device_failures_remain_active_and_do_not_log_secrets(
        self, mock_send_each, error, mock_firebase_initialized, caplog
    ):
        device = FCMDevice.objects.create(user=UserFactory(), fid="private-identifier")
        mock_send_each.return_value = _batch_response([error("private-identifier private-payload")])
        assert not send_notification_to_user(device.user, "title", "private-payload")
        device.refresh_from_db()
        assert device.active and device.last_used is None
        assert "private-identifier" not in caplog.text and "private-payload" not in caplog.text

    @patch("totem.notifications.services.messaging.send_each")
    def test_user_without_active_devices_is_not_sent(self, mock_send_each, mock_firebase_initialized):
        user = UserFactory()
        FCMDevice.objects.create(user=user, fid="inactive", active=False)
        assert not send_notification_to_user(user, "title", "body")
        mock_send_each.assert_not_called()
