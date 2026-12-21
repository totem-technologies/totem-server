from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections

from totem.messaging.models import Conversation, Message
from totem.messaging.services import send_message
from totem.messaging.tasks import notify_pending_messages
from totem.notifications.services import send_message_notifications
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.fixture(autouse=True)
def messaging_enabled(settings):
    settings.MESSAGING_ENABLED = True


@pytest.fixture
def messaging_pair():
    keeper = KeeperProfileFactory().user
    recipient = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(recipient)
    conversation = Conversation.objects.create(keeper=keeper, participant=recipient)
    return keeper, recipient, conversation


class TestMessagingTasks:
    @pytest.mark.django_db
    def test_disabled_rollout_does_not_claim_or_notify_messages(self, messaging_pair, settings):
        keeper, recipient, conversation = messaging_pair
        message, _ = send_message(keeper, str(conversation.public_id), "held during rollout", uuid4())
        settings.MESSAGING_ENABLED = False

        with patch("totem.messaging.tasks.send_message_notifications") as notify:
            assert notify_pending_messages() == 0

        notify.assert_not_called()
        message.refresh_from_db()
        assert message.notification_claimed_at is None

    @pytest.mark.django_db
    def test_sending_does_not_dispatch_and_task_coalesces_messages(self, messaging_pair):
        keeper, recipient, conversation = messaging_pair
        second_keeper = KeeperProfileFactory().user
        SessionFactory(space__author=second_keeper).attendees.add(recipient)
        second_conversation = Conversation.objects.create(keeper=second_keeper, participant=recipient)
        with patch("totem.notifications.services.send_message_notifications") as dispatch:
            send_message(keeper, str(conversation.public_id), "first", uuid4())
            send_message(second_keeper, str(second_conversation.public_id), "second", uuid4())
            assert Message.objects.count() == 2
            dispatch.assert_not_called()

        with patch("totem.messaging.tasks.send_message_notifications") as notify:
            notify_pending_messages()

        notify.assert_called_once_with(recipient.pk)
        assert Message.objects.filter(notification_claimed_at__isnull=True).count() == 0

    @pytest.mark.django_db
    def test_unread_messages_to_different_recipients_are_notified_separately(self, messaging_pair):
        keeper, first_recipient, first_conversation = messaging_pair
        second_recipient = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(second_recipient)
        second_conversation = Conversation.objects.create(keeper=keeper, participant=second_recipient)
        send_message(keeper, str(first_conversation.public_id), "one", uuid4())
        send_message(keeper, str(second_conversation.public_id), "two", uuid4())

        with patch("totem.messaging.tasks.send_message_notifications") as notify:
            notify_pending_messages()

        assert {call.args[0] for call in notify.call_args_list} == {first_recipient.pk, second_recipient.pk}

    @pytest.mark.django_db
    def test_read_messages_are_not_claimed_and_repeat_run_does_not_resend(self, messaging_pair):
        keeper, recipient, conversation = messaging_pair
        message, _ = send_message(keeper, str(conversation.public_id), "read", uuid4())
        Message.objects.filter(pk=message.pk).update(read_at=message.date_created)
        send_message(keeper, str(conversation.public_id), "unread", uuid4())

        with patch("totem.messaging.tasks.send_message_notifications") as notify:
            notify_pending_messages()
            notify_pending_messages()

        notify.assert_called_once_with(recipient.pk)
        message.refresh_from_db()
        assert message.notification_claimed_at is None

    @pytest.mark.django_db
    def test_inactive_recipient_is_skipped(self, messaging_pair):
        keeper, recipient, conversation = messaging_pair
        send_message(keeper, str(conversation.public_id), "message", uuid4())
        recipient.is_active = False
        recipient.save(update_fields=["is_active"])

        with patch("totem.messaging.tasks.send_message_notifications") as notify:
            notify_pending_messages()

        notify.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_overlapping_tasks_do_not_send_twice(self, messaging_pair):
        keeper, _recipient, conversation = messaging_pair
        send_message(keeper, str(conversation.public_id), "once", uuid4())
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


@pytest.mark.django_db
def test_old_message_does_not_wake_recipient_after_relationship_is_revoked():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message, _ = send_message(keeper, str(conversation.public_id), "private text", uuid4())

    session.attendees.remove(participant)

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()

    notify.assert_not_called()
    message.refresh_from_db()
    assert message.notification_claimed_at is None


@pytest.mark.django_db
def test_message_wakeup_claims_only_unread_incoming_messages():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    incoming, _ = send_message(keeper, str(conversation.public_id), "private text", uuid4())
    outgoing, _ = send_message(participant, str(conversation.public_id), "reply", uuid4())
    Message.objects.filter(pk=outgoing.pk).update(read_at=outgoing.date_created)

    with patch("totem.messaging.tasks.send_message_notifications") as notify:
        notify_pending_messages()

    notify.assert_called_once_with(participant.pk)
    incoming.refresh_from_db()
    outgoing.refresh_from_db()
    assert incoming.notification_claimed_at is not None
    assert outgoing.notification_claimed_at is None


def test_message_notification_payload_contains_no_conversation_or_message_details():
    with patch("totem.notifications.services.send_notification_to_devices") as send:
        send_message_notifications(123)

    _devices, title, body, payload = send.call_args.args
    assert title == "Totem"
    assert body == "You have new messages."
    assert payload.model_dump(mode="json") == {"type": "message_received"}
