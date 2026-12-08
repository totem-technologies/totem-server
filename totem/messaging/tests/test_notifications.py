from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import transaction
from django.test import Client
from django.urls import reverse

from totem.messaging.models import Conversation, Message
from totem.messaging.services import send_message
from totem.messaging.workflows import send_session_message, session_audience
from totem.notifications.services import send_message_notifications
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def _create_conversation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    return keeper, participant, session, conversation


class TestMessageNotifications:
    def test_direct_message_dispatches_after_commit_and_retry_does_not_dispatch_twice(
        self, django_capture_on_commit_callbacks
    ):
        keeper, participant, _session, conversation = _create_conversation()
        client_message_id = uuid4()
        with patch("totem.utils.pool.global_pool.try_add_task", return_value=True) as submit:
            with django_capture_on_commit_callbacks(execute=True):
                message, created = send_message(keeper, conversation.slug, "private body", client_message_id)
            assert created
            with django_capture_on_commit_callbacks(execute=True):
                retry, created = send_message(keeper, conversation.slug, "private body", client_message_id)

        assert not created
        assert retry.pk == message.pk
        submit.assert_called_once_with(
            send_message_notifications,
            [(participant.pk, conversation.slug, message.slug)],
        )
        assert "private body" not in repr(submit.call_args)

    def test_direct_message_rollback_does_not_dispatch(self, django_capture_on_commit_callbacks):
        keeper, _participant, _session, conversation = _create_conversation()
        with patch("totem.utils.pool.global_pool.try_add_task", return_value=True) as submit:
            with django_capture_on_commit_callbacks(execute=True):
                with pytest.raises(RuntimeError):
                    with transaction.atomic():
                        send_message(keeper, conversation.slug, "private body", uuid4())
                        raise RuntimeError("rollback")

        submit.assert_not_called()
        assert not Message.objects.filter(conversation=conversation).exists()

    def test_bulk_rollback_does_not_dispatch(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        _audience, version = session_audience(session, "attendees")
        request = {
            "body": "rolled back",
            "client_request_id": uuid4(),
            "audience_version": version,
            "audience": "attendees",
            "recipient_slugs": None,
            "all_recipients": True,
            "excluded_recipient_slugs": [],
        }

        with patch("totem.utils.pool.global_pool.try_add_task", return_value=True) as submit:
            with django_capture_on_commit_callbacks(execute=True):
                with pytest.raises(RuntimeError):
                    with transaction.atomic():
                        send_session_message(keeper, session.slug, **request)
                        raise RuntimeError("rollback")

        submit.assert_not_called()
        assert not Message.objects.exists()

    def test_queue_saturation_does_not_fail_a_committed_message(self, django_capture_on_commit_callbacks):
        keeper, _participant, _session, conversation = _create_conversation()
        with patch("totem.utils.pool.global_pool.try_add_task", return_value=False) as submit:
            with django_capture_on_commit_callbacks(execute=True):
                message, created = send_message(
                    keeper, conversation.slug, "persisted despite queue saturation", uuid4()
                )

        assert created
        assert message.pk is not None
        submit.assert_called_once()

    def test_opening_empty_conversation_does_not_dispatch(self):
        keeper, participant, _session, _conversation = _create_conversation()
        client = Client()
        client.force_login(keeper)
        with patch("totem.utils.pool.global_pool.try_add_task", return_value=True) as submit:
            response = client.post(
                reverse("mobile-api:messages_conversations"),
                data={"recipient_slug": participant.slug},
                content_type="application/json",
            )

        assert response.status_code == 200
        submit.assert_not_called()

    def test_bulk_message_dispatches_each_private_message_once(self, django_capture_on_commit_callbacks):
        keeper, participant, session, _conversation = _create_conversation()
        second = UserFactory()
        session.attendees.add(second)
        audience, version = session_audience(session, "attendees")
        assert {user_id for user_id, _slug in audience} == {participant.pk, second.pk}
        kwargs = {
            "body": "private bulk body",
            "client_request_id": uuid4(),
            "audience_version": version,
            "audience": "attendees",
            "recipient_slugs": None,
            "all_recipients": True,
            "excluded_recipient_slugs": [],
        }

        with patch("totem.utils.pool.global_pool.try_add_task", return_value=True) as submit:
            with django_capture_on_commit_callbacks(execute=True):
                result = send_session_message(keeper, session.slug, **kwargs)
            with django_capture_on_commit_callbacks(execute=True):
                retry = send_session_message(keeper, session.slug, **kwargs)

        assert result.sent_count == retry.sent_count == 2
        assert result.created is True and retry.created is False
        submit.assert_called_once()
        assert submit.call_args.args[0] is send_message_notifications
        scheduled = submit.call_args.args[1]
        assert {row[0] for row in scheduled} == {participant.pk, second.pk}
        assert len({(row[0], row[1]) for row in scheduled}) == 2
        assert "private bulk body" not in repr(submit.call_args)
