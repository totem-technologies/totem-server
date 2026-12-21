import json
from unittest.mock import patch

import pytest
from firebase_admin import exceptions, messaging
from firebase_admin._messaging_encoder import MessageEncoder

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import NotificationType, SessionNotificationPayload
from totem.notifications.services import send_message_notifications, send_notification_to_user
from totem.users.tests.factories import UserFactory


@pytest.fixture
def mock_firebase_initialized():
    with patch("totem.notifications.services.initialize_firebase", return_value=True) as mock_init:
        yield mock_init


@pytest.mark.django_db
class TestNotificationServices:
    @patch("totem.notifications.services.messaging.send")
    def test_payload_serialized_to_fid_message(self, mock_send, mock_firebase_initialized):
        payload = SessionNotificationPayload(
            type=NotificationType.SESSION_STARTING, space_slug="space", session_slug="session"
        )
        device = FCMDevice.objects.create(user=UserFactory(), fid="fid")
        assert send_notification_to_user(device.user, "title", "body", payload)
        message = mock_send.call_args.args[0]
        assert message.fid == "fid" and message.token is None
        encoded = json.loads(json.dumps(message, cls=MessageEncoder))
        assert encoded["fid"] == "fid"
        assert encoded["data"] == message.data
        assert message.data == {"type": "session_starting", "space_slug": "space", "session_slug": "session"}

    @patch("totem.notifications.services.messaging.send")
    def test_delivery_isolates_failures_and_only_updates_targeted_devices(
        self, mock_send, mock_firebase_initialized, caplog
    ):
        user = UserFactory()
        invalid = FCMDevice.objects.create(user=user, fid="private-invalid")
        success = FCMDevice.objects.create(user=user, fid="private-success")
        inactive = FCMDevice.objects.create(user=user, fid="private-inactive", active=False)
        other = FCMDevice.objects.create(user=UserFactory(), fid="private-other")

        def send(message):
            if message.fid == invalid.fid:
                raise messaging.UnregisteredError("private-invalid")
            return "message-id"

        mock_send.side_effect = send
        caplog.set_level("INFO", logger="totem.notifications.services")
        assert send_notification_to_user(user, "title", "body")
        assert {call.args[0].fid for call in mock_send.call_args_list} == {invalid.fid, success.fid}
        for device in (invalid, success, inactive, other):
            device.refresh_from_db()
        assert not invalid.active and invalid.last_used is None
        assert success.active and success.last_used is not None
        assert not inactive.active and inactive.last_used is None
        assert other.active and other.last_used is None
        assert "private-invalid" not in caplog.text and "private-success" not in caplog.text

    @patch("totem.notifications.services.messaging.send", side_effect=messaging.UnregisteredError("rejected"))
    def test_unregistered_device_is_deactivated(self, mock_send, mock_firebase_initialized):
        device = FCMDevice.objects.create(user=UserFactory(), fid="rejected")
        assert not send_notification_to_user(device.user, "title", "body")
        device.refresh_from_db()
        assert not device.active and device.last_used is None

    @patch(
        "totem.notifications.services.messaging.send", side_effect=exceptions.InvalidArgumentError("invalid payload")
    )
    def test_invalid_argument_does_not_deactivate_device(self, mock_send, mock_firebase_initialized):
        device = FCMDevice.objects.create(user=UserFactory(), fid="still-valid")
        assert not send_notification_to_user(device.user, "title", "body")
        device.refresh_from_db()
        assert device.active and device.last_used is None

    @pytest.mark.parametrize(
        "error",
        [messaging.SenderIdMismatchError, messaging.ThirdPartyAuthError, messaging.QuotaExceededError, Exception],
    )
    @patch("totem.notifications.services.messaging.send")
    def test_non_device_failures_remain_active_and_do_not_log_secrets(
        self, mock_send, error, mock_firebase_initialized, caplog
    ):
        device = FCMDevice.objects.create(user=UserFactory(), fid="private-identifier")
        mock_send.side_effect = error("private-identifier private-payload")
        assert not send_notification_to_user(device.user, "title", "private-payload")
        device.refresh_from_db()
        assert device.active and device.last_used is None
        assert "private-identifier" not in caplog.text and "private-payload" not in caplog.text

    @patch("totem.notifications.services.messaging.send")
    def test_user_without_active_devices_is_not_sent(self, mock_send, mock_firebase_initialized):
        user = UserFactory()
        FCMDevice.objects.create(user=user, fid="inactive", active=False)
        assert not send_notification_to_user(user, "title", "body")
        mock_send.assert_not_called()


@pytest.mark.django_db
class TestMessageNotifications:
    def test_sends_generic_payload_to_recipient_active_devices(self):
        recipient = UserFactory()
        active = FCMDevice.objects.create(user=recipient, fid="active-installation")
        second = FCMDevice.objects.create(user=recipient, fid="second-active-installation")
        FCMDevice.objects.create(user=recipient, fid="inactive-installation", active=False)
        FCMDevice.objects.create(user=UserFactory(), fid="other-installation")

        with (
            patch("totem.notifications.services.initialize_firebase", return_value=True),
            patch("totem.notifications.services.messaging.send", return_value="message-id") as send,
        ):
            assert send_message_notifications(recipient.pk)

        sent = [call.args[0] for call in send.call_args_list]
        assert {message.fid for message in sent} == {active.fid, second.fid}
        assert all(message.notification.title == "Totem" for message in sent)
        assert all(message.notification.body == "You have new messages." for message in sent)
        assert all(message.data == {"type": "message_received"} for message in sent)

    def test_unregistered_fid_is_disabled_only_if_still_owned_by_recipient(self):
        old_owner, new_owner = UserFactory(), UserFactory()
        device = FCMDevice.objects.create(user=old_owner, fid="reassigned-installation")

        def reassign_and_reject(_message):
            FCMDevice.objects.filter(pk=device.pk).update(user=new_owner)
            raise messaging.UnregisteredError("stale delivery result")

        with (
            patch("totem.notifications.services.initialize_firebase", return_value=True),
            patch("totem.notifications.services.messaging.send", side_effect=reassign_and_reject),
        ):
            assert not send_message_notifications(old_owner.pk)

        device.refresh_from_db()
        assert device.user.pk == new_owner.pk
        assert device.active

    def test_inactive_recipient_is_not_notified(self):
        recipient = UserFactory(is_active=False)
        FCMDevice.objects.create(user=recipient, fid="inactive-account-installation")
        with (
            patch("totem.notifications.services.initialize_firebase") as initialize,
            patch("totem.notifications.services.messaging.send") as send,
        ):
            assert not send_message_notifications(recipient.pk)

        initialize.assert_not_called()
        send.assert_not_called()
