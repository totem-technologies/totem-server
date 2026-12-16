from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.messaging.services import send_message
from totem.messaging.tasks import notify_pending_messages
from totem.notifications.models import FCMDevice
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.fixture
def messaging_pair():
    keeper = KeeperProfileFactory().user
    recipient = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(recipient)
    conversation = Conversation.objects.create(keeper=keeper, participant=recipient)
    return keeper, recipient, conversation


@pytest.mark.django_db
def test_sending_does_not_dispatch_and_task_coalesces_messages(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    second_keeper = KeeperProfileFactory().user
    SessionFactory(space__author=second_keeper).attendees.add(recipient)
    second_conversation = Conversation.objects.create(keeper=second_keeper, participant=recipient)
    with patch("totem.notifications.services.send_message_notifications") as dispatch:
        send_message(keeper, conversation.slug, "first", uuid4())
        send_message(second_keeper, second_conversation.slug, "second", uuid4())
        assert Message.objects.count() == 2
        dispatch.assert_not_called()

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()

    notify.assert_called_once_with(recipient.pk)
    assert Message.objects.filter(notification_claimed_at__isnull=True).count() == 0


@pytest.mark.django_db
def test_unread_messages_to_different_recipients_are_notified_separately(messaging_pair):
    keeper, first_recipient, first_conversation = messaging_pair
    second_recipient = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(second_recipient)
    second_conversation = Conversation.objects.create(keeper=keeper, participant=second_recipient)
    send_message(keeper, first_conversation.slug, "one", uuid4())
    send_message(keeper, second_conversation.slug, "two", uuid4())

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()

    assert {call.args[0] for call in notify.call_args_list} == {first_recipient.pk, second_recipient.pk}


@pytest.mark.django_db
def test_read_messages_are_not_claimed_and_repeat_run_does_not_resend(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    message, _ = send_message(keeper, conversation.slug, "read", uuid4())
    Message.objects.filter(pk=message.pk).update(read_at=message.date_created)
    send_message(keeper, conversation.slug, "unread", uuid4())

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()
        notify_pending_messages()

    notify.assert_called_once_with(recipient.pk)
    message.refresh_from_db()
    assert message.notification_claimed_at is None


@pytest.mark.django_db
def test_messages_committed_after_recipient_batch_selection_wait_for_next_run(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    send_message(keeper, conversation.slug, "first", uuid4())
    send_later = True

    def deliver(_recipient_id):
        nonlocal send_later
        if send_later:
            send_later = False
            send_message(keeper, conversation.slug, "arrived during delivery", uuid4())

    with patch("totem.messaging.tasks.send_message_notifications", side_effect=deliver) as notify:
        notify_pending_messages()
        assert Message.objects.filter(notification_claimed_at__isnull=True).count() == 1
        Message.objects.filter(notification_claimed_at__isnull=False).update(
            notification_claimed_at=timezone.now() - timedelta(minutes=2)
        )
        notify_pending_messages()

    assert notify.call_count == 2


@pytest.mark.django_db
def test_new_unread_message_does_not_bypass_one_minute_recipient_limit(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    send_message(keeper, conversation.slug, "first", uuid4())
    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()
        send_message(keeper, conversation.slug, "later", uuid4())
        notify_pending_messages()

    notify.assert_called_once_with(recipient.pk)
    assert Message.objects.filter(notification_claimed_at__isnull=True).count() == 1


@pytest.mark.django_db
def test_inactive_recipient_is_skipped(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    send_message(keeper, conversation.slug, "message", uuid4())
    recipient.is_active = False
    recipient.save(update_fields=["is_active"])

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()

    notify.assert_not_called()


@pytest.mark.django_db
def test_firebase_failure_does_not_affect_persisted_message(messaging_pair):
    keeper, recipient, conversation = messaging_pair
    device = FCMDevice.objects.create(user=recipient, fid="message-task-device")
    message, _ = send_message(keeper, conversation.slug, "persisted", uuid4())
    with (
        patch("totem.notifications.services.initialize_firebase", return_value=True),
        patch("totem.notifications.services.messaging.send_each", side_effect=RuntimeError("Firebase unavailable")),
    ):
        notify_pending_messages()

    assert Message.objects.filter(pk=message.pk).exists()
    message.refresh_from_db()
    assert message.notification_claimed_at is not None
    device.refresh_from_db()
    assert device.active


@pytest.mark.django_db(transaction=True)
def test_overlapping_tasks_do_not_send_twice(messaging_pair):
    keeper, _recipient, conversation = messaging_pair
    send_message(keeper, conversation.slug, "once", uuid4())
    entered = Event()
    release = Event()
    calls = []

    def slow_delivery(recipient_id):
        calls.append(recipient_id)
        entered.set()
        assert release.wait(timeout=5)

    def run():
        close_old_connections()
        try:
            notify_pending_messages()
        finally:
            close_old_connections()

    with patch("totem.messaging.tasks.send_message_notifications", side_effect=slow_delivery):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(run)
            assert entered.wait(timeout=5)
            second = pool.submit(run)
            second.result(timeout=5)
            release.set()
            first.result(timeout=5)

    assert len(calls) == 1
