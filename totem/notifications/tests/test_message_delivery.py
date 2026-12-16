from types import SimpleNamespace
from unittest.mock import patch

import pytest
from firebase_admin import messaging

from totem.notifications.models import FCMDevice
from totem.notifications.schemas import MessageNotificationPayload
from totem.notifications.services import send_message_notifications
from totem.users.tests.factories import UserFactory


def _response(count: int, error: Exception | None = None):
    return SimpleNamespace(responses=[SimpleNamespace(success=error is None, exception=error) for _ in range(count)])


@pytest.mark.django_db
def test_message_notification_is_generic_and_uses_only_recipient_active_devices():
    recipient = UserFactory()
    active = FCMDevice.objects.create(user=recipient, fid="active-installation")
    second_active = FCMDevice.objects.create(user=recipient, fid="second-active-installation")
    FCMDevice.objects.create(user=recipient, fid="inactive-installation", active=False)
    FCMDevice.objects.create(user=UserFactory(), fid="other-installation")

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch(
            "totem.notifications.services.messaging.send_each", side_effect=lambda messages: _response(len(messages))
        ) as send_each,
    ):
        send_message_notifications(recipient.pk)

    sent = send_each.call_args.args[0]
    assert {message.fid for message in sent} == {active.fid, second_active.fid}
    assert all(message.notification.title == "Totem" for message in sent)
    assert all(message.notification.body == "You have new messages." for message in sent)
    assert all(message.data == {"type": "message_received"} for message in sent)


@pytest.mark.django_db
def test_message_notifications_use_bounded_fid_batches():
    recipient = UserFactory()
    FCMDevice.objects.bulk_create([FCMDevice(user=recipient, fid=f"fid-{index}") for index in range(101)])
    batch_sizes = []

    def send_each(messages):
        batch_sizes.append(len(messages))
        return _response(len(messages))

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=send_each),
    ):
        send_message_notifications(recipient.pk)

    assert batch_sizes == [100, 1]


@pytest.mark.django_db
def test_unregistered_result_does_not_deactivate_reassigned_installation():
    old_owner, new_owner = UserFactory(), UserFactory()
    device = FCMDevice.objects.create(user=old_owner, fid="reassigned-installation")

    def reassign_then_reject(messages):
        FCMDevice.objects.filter(pk=device.pk).update(user=new_owner)
        return _response(len(messages), messaging.UnregisteredError("stale delivery result"))

    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=reassign_then_reject),
    ):
        send_message_notifications(old_owner.pk)

    device.refresh_from_db()
    assert device.user_id == new_owner.pk
    assert device.active


@pytest.mark.django_db
def test_inactive_recipient_is_not_notified():
    recipient = UserFactory(is_active=False)
    FCMDevice.objects.create(user=recipient, fid="inactive-account-installation")
    with (
        patch("totem.notifications.services.initialize_firebase") as initialize,
        patch("totem.notifications.services.messaging.send_each") as send_each,
    ):
        send_message_notifications(recipient.pk)

    initialize.assert_not_called()
    send_each.assert_not_called()


def test_payload_contains_only_message_received_type():
    assert MessageNotificationPayload(type="message_received").model_dump(mode="json") == {"type": "message_received"}
