import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from auditlog.models import LogEntry
from django.db import IntegrityError, close_old_connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from livekit import api

from totem.messaging.livekit import dispatch_message_changed
from totem.messaging.models import Conversation, Message, MessageRevision
from totem.messaging.services import (
    MessagingError,
    RateLimitExceeded,
    _dispatch_message_changes,
    can_start_conversation,
    can_view_conversation,
    conversation_inbox_queryset,
    delete_message,
    edit_message,
    eligible_peer_queryset,
    mark_read,
    resolve_conversation,
    send_bulk_messages,
    send_message,
    session_messaging_capabilities,
    valid_session_pair,
)
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db
class TestSessionRelativeEligibility:
    def test_history_does_not_grant_access_after_relationship_is_removed(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        conversation.messages.create(sender=keeper, text="old message")
        session.attendees.remove(participant)

        assert not can_start_conversation(participant, keeper)
        assert not can_view_conversation(participant, conversation)
        with pytest.raises(MessagingError, match="conversation_unavailable"):
            send_message(participant, str(conversation.public_id), "new message", uuid4())
        with pytest.raises(MessagingError, match="conversation_unavailable"):
            resolve_conversation(participant, keeper)

    def test_keeper_can_be_a_participant_with_another_keeper(self):
        host = KeeperProfileFactory().user
        other_keeper = KeeperProfileFactory().user
        SessionFactory(space__author=other_keeper).attendees.add(host)

        assert eligible_peer_queryset(host).filter(pk=other_keeper.pk).exists()
        assert eligible_peer_queryset(other_keeper).filter(pk=host.pk).exists()

    def test_capabilities_are_session_relative_and_support_joined_membership(self):
        participant = KeeperProfileFactory().user
        keeper = KeeperProfileFactory().user
        session = SessionFactory(space__author=keeper)
        session.joined.add(participant)
        another_session = SessionFactory(space__author=participant)
        another_session.attendees.add(keeper)

        assert session_messaging_capabilities(participant, [session, another_session]) == {
            session.pk: (True, False),
            another_session.pk: (False, True),
        }
        assert session_messaging_capabilities(keeper, [session, another_session]) == {
            session.pk: (False, True),
            another_session.pk: (True, False),
        }

    def test_capabilities_are_false_for_banned_participant(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        room = Room.objects.get_or_create_for_session(session)
        room.banned_participants = [participant.slug]
        room.save(update_fields=["banned_participants"])

        assert session_messaging_capabilities(participant, [session])[session.pk] == (False, False)
        assert session_messaging_capabilities(keeper, [session])[session.pk] == (False, True)

    def test_ban_excludes_only_the_relationship_in_that_session(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        banned_session = SessionFactory(space__author=keeper)
        banned_session.attendees.add(participant)
        room = Room.objects.get_or_create_for_session(banned_session)
        room.banned_participants = [participant.slug]
        room.save(update_fields=["banned_participants"])

        assert not eligible_peer_queryset(keeper).filter(pk=participant.pk).exists()

        SessionFactory(space__author=keeper).attendees.add(participant)
        assert eligible_peer_queryset(keeper).filter(pk=participant.pk).exists()


@pytest.mark.django_db
class TestSendMessage:
    def test_dispatch_batches_livekit_delivery_and_firebase_fallback(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(2)]
        conversations = [
            Conversation.objects.create(keeper=keeper, participant=participant) for participant in participants
        ]
        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.dispatch_message_changed", return_value={participants[0].slug}) as dispatch,
            patch("totem.messaging.services.send_message_notifications") as notify,
        ):
            _dispatch_message_changes(
                list(zip(conversations, [participant.pk for participant in participants])),
                notify_recipients=True,
            )

        dispatch.assert_called_once_with({keeper.pk, *(participant.pk for participant in participants)}, None)
        notify.assert_called_once_with(participants[1].pk)

    def test_livekit_failure_still_sends_firebase(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.dispatch_message_changed", return_value=set()),
            patch("totem.messaging.services.send_message_notifications") as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_message(keeper, str(conversation.public_id), "hello", uuid4())
        notify.assert_called_once_with(participant.pk)

    def test_bulk_send_creates_messages_atomically_and_dispatches_once_per_batch(
        self, django_capture_on_commit_callbacks
    ):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(2)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        session.joined.add(keeper)
        client_ids = [uuid4(), uuid4()]

        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.send_message_notifications") as notify,
            patch("totem.messaging.services.dispatch_message_changed", return_value=set()) as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            results = send_bulk_messages(
                keeper,
                session.slug,
                "  hello group  ",
                [(participant.slug, client_id) for participant, client_id in zip(participants, client_ids)],
            )

        assert len(results) == 2
        assert all(created and message.text == "hello group" for message, created in results)
        assert {message.sender_id for message, _ in results} == {keeper.pk}
        assert notify.call_count == 2
        dispatch.assert_called_once()

    def test_bulk_notification_failure_does_not_skip_other_recipients(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(3)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        ordered = sorted(participants, key=lambda participant: participant.pk)

        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.dispatch_message_changed", return_value=set()),
            patch(
                "totem.messaging.services.send_message_notifications",
                side_effect=[RuntimeError("offline"), None, None],
            ) as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            results = send_bulk_messages(
                keeper,
                session.slug,
                "hello",
                [(participant.slug, uuid4()) for participant in participants],
            )

        assert all(created for _, created in results)
        assert notify.call_args_list == [((participant.pk,),) for participant in ordered]

    def test_bulk_delivery_is_queued_after_messages_commit(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)

        with (
            override_settings(TOTEM_ASYNC_WORKER_QUEUE_ENABLED=True),
            patch("totem.messaging.services.global_pool.add_task") as add_task,
            django_capture_on_commit_callbacks(execute=True),
        ):
            with transaction.atomic():
                results = send_bulk_messages(keeper, session.slug, "hello", [(participant.slug, uuid4())])
                add_task.assert_not_called()

        assert results[0][1]
        add_task.assert_called_once()
        task, changed = add_task.call_args.args
        assert task.__name__ == "_dispatch_message_changes"
        assert [(conversation.participant_id, recipient_id) for conversation, recipient_id in changed] == [
            (participant.pk, participant.pk)
        ]
        assert add_task.call_args.kwargs == {"notify_recipients": True}

    def test_bulk_send_rejects_banned_recipient_without_partial_writes(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(2)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        room = Room.objects.get_or_create_for_session(session)
        room.banned_participants = [participants[1].slug]
        room.save(update_fields=["banned_participants"])

        with pytest.raises(MessagingError):
            send_bulk_messages(
                keeper,
                session.slug,
                "hello",
                [(participant.slug, uuid4()) for participant in participants],
            )

        assert Message.objects.filter(sender=keeper).count() == 0

    def test_bulk_send_rejects_inconsistent_uuids_for_duplicate_recipients(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        first_id, later_id = uuid4(), uuid4()

        with pytest.raises(MessagingError, match="invalid_recipients"):
            send_bulk_messages(
                keeper,
                session.slug,
                "hello",
                [(participant.slug, first_id), (participant.slug, later_id)],
            )
        assert not Message.objects.exists()

    def test_bulk_send_rolls_back_when_later_recipient_has_idempotency_conflict(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(2)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        later_id = uuid4()
        later_conversation = Conversation.objects.create(keeper=keeper, participant=participants[1])
        existing, _ = send_message(keeper, str(later_conversation.public_id), "different", later_id)

        with pytest.raises(MessagingError, match="idempotency_conflict"):
            send_bulk_messages(
                keeper,
                session.slug,
                "hello",
                [(participants[0].slug, uuid4()), (participants[1].slug, later_id)],
            )

        assert Message.objects.filter(sender=keeper).count() == 1
        assert Message.objects.get(pk=existing.pk).text == "different"
        assert not Conversation.objects.filter(keeper=keeper, participant=participants[0]).exists()

    def test_bulk_send_obeys_global_sender_rate_limit(self):
        keeper = KeeperProfileFactory().user
        participants = [UserFactory() for _ in range(10)]
        session = SessionFactory(space__author=keeper)
        session.attendees.add(*participants)
        for participant in participants:
            conversation = Conversation.objects.create(keeper=keeper, participant=participant)
            for _ in range(10):
                Message.objects.create(conversation=conversation, sender=keeper, text="old")

        with pytest.raises(RateLimitExceeded):
            send_bulk_messages(keeper, session.slug, "hello", [(participants[0].slug, uuid4())])

        assert Message.objects.filter(sender=keeper).count() == 100

    def test_bulk_send_all_retries_do_not_dispatch(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        recipient = (participant.slug, uuid4())
        send_bulk_messages(keeper, session.slug, "hello", [recipient])

        with (
            patch("totem.messaging.services.dispatch_message_changed") as dispatch,
            patch("totem.messaging.services.send_message_notifications") as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            retry = send_bulk_messages(keeper, session.slug, "hello", [recipient])

        assert retry[0][1] is False
        dispatch.assert_not_called()
        notify.assert_not_called()

    def test_bulk_send_retries_by_recipient_client_uuid(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        recipient = (participant.slug, uuid4())

        first = send_bulk_messages(keeper, session.slug, "hello", [recipient])
        retry = send_bulk_messages(keeper, session.slug, "hello", [recipient])

        assert first[0][0].pk == retry[0][0].pk
        assert first[0][1] is True
        assert retry[0][1] is False

    def test_send_trims_text_and_exact_retry_returns_original_message(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()

        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.send_message_notifications") as notify,
            patch("totem.messaging.services.dispatch_message_changed", return_value=set()) as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            first, created = send_message(keeper, str(conversation.public_id), "  hello  ", client_id)
            retry, created_again = send_message(keeper, str(conversation.public_id), "hello", client_id)

        assert first.pk == retry.pk
        assert first.text == "hello"
        assert created is True
        assert created_again is False
        conversation.refresh_from_db()
        assert conversation.keeper_last_read_at is None
        notify.assert_called_once_with(participant.pk)
        dispatch.assert_called_once()

    def test_livekit_delivery_suppresses_duplicate_push(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with (
            patch("totem.messaging.services.send_message_notifications") as notify,
            patch("totem.messaging.services.dispatch_message_changed", return_value={participant.slug}) as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            send_message(keeper, str(conversation.public_id), "hello", uuid4())

        dispatch.assert_called_once()
        notify.assert_not_called()

    def test_notification_failure_does_not_fail_send(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with (
            patch("totem.messaging.services.global_pool.add_task", side_effect=lambda task, *a, **kw: task(*a, **kw)),
            patch("totem.messaging.services.send_message_notifications", side_effect=RuntimeError("offline")) as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            message, created = send_message(keeper, str(conversation.public_id), "hello", uuid4())

        assert created
        assert message.pk is not None
        notify.assert_called_once_with(participant.pk)

    def test_message_dispatch_runs_after_commit_and_failure_does_not_fail_send(
        self, django_capture_on_commit_callbacks
    ):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with (
            patch(
                "totem.messaging.services._dispatch_message_changes", side_effect=RuntimeError("dispatch failed")
            ) as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            with transaction.atomic():
                message, created = send_message(keeper, str(conversation.public_id), "hello", uuid4())
                assert message.pk is not None and created
                dispatch.assert_not_called()

        dispatch.assert_called_once()

    def test_notification_is_not_sent_when_message_transaction_rolls_back(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with patch("totem.messaging.services.send_message_notifications") as notify:
            with django_capture_on_commit_callbacks(execute=True):
                try:
                    with transaction.atomic():
                        send_message(keeper, str(conversation.public_id), "hello", uuid4())
                        raise RuntimeError("rollback")
                except RuntimeError:
                    pass

        notify.assert_not_called()

    def test_retry_uuid_conflicting_context_is_rejected(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        first_session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=5))
        second_session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=5))
        first_session.attendees.add(participant)
        second_session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()

        send_message(participant, str(conversation.public_id), "help", client_id, session_slug=first_session.slug)

        with pytest.raises(MessagingError, match="idempotency_conflict"):
            send_message(
                participant,
                str(conversation.public_id),
                "help",
                client_id,
                session_slug=second_session.slug,
            )

    def test_attendee_can_message_keeper_with_session_context_before_joining(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, start=timezone.now() + timedelta(days=1))
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        assert not session.joined.filter(pk=participant.pk).exists()
        assert not session.can_join(participant)
        message, _ = send_message(
            participant, str(conversation.public_id), "Before the session", uuid4(), session_slug=session.slug
        )

        assert message.session_id == session.pk

    def test_session_context_must_be_visible_to_actor(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, listed=False)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with pytest.raises(MessagingError, match="invalid_message_context"):
            send_message(keeper, str(conversation.public_id), "hello", uuid4(), session_slug=session.slug)

    def test_mark_read_dispatches_only_for_reader_and_only_when_unread(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, text="incoming")

        with (
            patch("totem.messaging.services._dispatch_message_changes") as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            mark_read(participant, str(conversation.public_id))
            mark_read(participant, str(conversation.public_id))

        dispatch.assert_called_once()
        assert dispatch.call_args.args == ([(conversation, participant.pk)],)
        assert dispatch.call_args.kwargs == {"only_user_id": participant.pk}

    def test_mark_read_updates_member_timestamp_and_inbox_unread_state(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, text="incoming to participant")
        Message.objects.create(conversation=conversation, sender=participant, text="incoming to keeper")

        assert conversation_inbox_queryset(participant).get(pk=conversation.pk)._is_unread is True
        assert conversation_inbox_queryset(keeper).get(pk=conversation.pk)._is_unread is True
        Message.objects.filter(conversation=conversation, sender=keeper).update(deleted_at=timezone.now())
        assert conversation_inbox_queryset(participant).get(pk=conversation.pk)._is_unread is False
        mark_read(participant, str(conversation.public_id))
        conversation.refresh_from_db()
        assert conversation.participant_last_read_at is not None
        assert conversation_inbox_queryset(participant).get(pk=conversation.pk)._is_unread is False
        assert conversation_inbox_queryset(keeper).get(pk=conversation.pk)._is_unread is True

        send_message(keeper, str(conversation.public_id), "newer", uuid4())
        conversation.refresh_from_db()
        assert conversation_inbox_queryset(participant).get(pk=conversation.pk)._is_unread is True


@pytest.mark.django_db
def test_valid_session_pair_accepts_session_member_and_keeper():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)

    assert valid_session_pair(keeper, participant, session)
    assert valid_session_pair(participant, keeper, session)
    assert not valid_session_pair(keeper, UserFactory(), session)


@pytest.mark.django_db
def test_message_context_requires_session_author_to_be_keeper():
    invalid_keeper = UserFactory()
    participant = UserFactory()
    peer_keeper = KeeperProfileFactory().user
    session = SessionFactory(space__author=invalid_keeper)
    session.attendees.add(participant)
    SessionFactory(space__author=peer_keeper).attendees.add(invalid_keeper)
    conversation = Conversation.objects.create(keeper=invalid_keeper, participant=participant)

    with pytest.raises(MessagingError, match="conversation_unavailable"):
        send_message(invalid_keeper, str(conversation.public_id), "hello", uuid4(), session_slug=session.slug)


@pytest.mark.django_db
def test_conversation_orientation_uses_session_relationship_not_global_keeper_role():
    host = KeeperProfileFactory().user
    participant_keeper = KeeperProfileFactory().user
    SessionFactory(space__author=host).attendees.add(participant_keeper)

    conversation = resolve_conversation(participant_keeper, host)

    assert conversation.keeper_id == host.pk
    assert conversation.participant_id == participant_keeper.pk


@pytest.mark.django_db
class TestMessageChanges:
    def test_original_sender_can_edit_and_retry_preserves_revisions(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message, _ = send_message(keeper, str(conversation.public_id), "original", uuid4())
        client_id = message.client_message_id

        with (
            patch("totem.messaging.services.send_message_notifications") as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            edited, changed = edit_message(keeper, str(conversation.public_id), str(message.public_id), "edited")
            edited_again, changed_again = edit_message(
                keeper, str(conversation.public_id), str(message.public_id), "second edit"
            )
            retried, created = send_message(keeper, str(conversation.public_id), "original", client_id)

        assert changed and changed_again and not created
        assert edited.edited_at is not None
        assert edited_again.edited_at >= edited.edited_at
        assert list(edited.revisions.values_list("old_text", flat=True)) == ["original", "edited"]
        assert retried.pk == edited.pk
        assert retried.text == "second edit"
        notify.assert_not_called()

    def test_original_sender_can_delete_without_leaking_content(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()
        message, _ = send_message(keeper, str(conversation.public_id), "secret text", client_id)

        with (
            patch("totem.messaging.services.send_message_notifications") as notify,
            django_capture_on_commit_callbacks(execute=True),
        ):
            deleted, changed = delete_message(keeper, str(conversation.public_id), str(message.public_id))
            retried, created = send_message(keeper, str(conversation.public_id), "secret text", client_id)

        assert changed and not created
        assert deleted.pk == retried.pk
        assert deleted.text == "secret text"
        assert deleted.deleted_at is not None
        assert deleted.revisions.count() == 0
        notify.assert_not_called()

    def test_inactive_user_does_not_see_archived_conversation(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        participant.delete()
        keeper.is_active = False
        keeper.save(update_fields=["is_active"])

        assert not conversation_inbox_queryset(keeper).filter(pk=conversation.pk).exists()

    def test_archived_conversation_is_readable_but_not_sendable(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=participant, text="history")
        participant.delete()

        conversation.refresh_from_db()
        assert can_view_conversation(keeper, conversation)
        assert conversation_inbox_queryset(keeper).filter(pk=conversation.pk).exists()
        mark_read(keeper, str(conversation.public_id))
        with pytest.raises(MessagingError, match="conversation_unavailable"):
            send_message(keeper, str(conversation.public_id), "new", uuid4())
        message.refresh_from_db()
        assert message.sender_id is None


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("same_client_id", [True, False], ids=["identical-uuid", "distinct-uuids"])
def test_concurrent_same_sender_client_uuid_retry_returns_one_message(same_client_id):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    client_ids = [uuid4(), uuid4()]
    if same_client_id:
        client_ids[1] = client_ids[0]
    barrier = Barrier(2)

    def send(index):
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            client_id = client_ids[index]
            message, created = send_message(sender, str(conversation.public_id), "same message", client_id)
            return message.pk, created
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(send, range(2)))

    if same_client_id:
        assert len({message_id for message_id, _ in results}) == 1
        assert sorted(created for _, created in results) == [False, True]
        assert Message.objects.filter(sender=keeper, client_message_id=client_ids[0]).count() == 1
    else:
        assert len({message_id for message_id, _ in results}) == 2
        assert all(created for _, created in results)
        assert Message.objects.filter(sender=keeper, client_message_id__in=client_ids).count() == 2


class TestMessagingConcurrency:
    @pytest.mark.django_db(transaction=True)
    def test_concurrent_conversation_creation_returns_one_pair(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        barrier = Barrier(2)

        def resolve():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return resolve_conversation(User.objects.get(pk=participant.pk), User.objects.get(pk=keeper.pk)).pk
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: resolve(), range(2)))
        assert ids[0] == ids[1]
        assert Conversation.objects.filter(keeper=keeper, participant=participant).count() == 1

    @pytest.mark.django_db(transaction=True)
    def test_account_deletion_racing_with_send_preserves_history_and_valid_state(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        historical = Message.objects.create(conversation=conversation, sender=keeper, text="history")
        barrier = Barrier(2)

        def send():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                try:
                    send_message(User.objects.get(pk=keeper.pk), str(conversation.public_id), "hello", uuid4())
                except MessagingError:
                    pass
            finally:
                close_old_connections()

        def delete():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                User.objects.filter(pk=participant.pk).delete()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda fn: fn(), (send, delete)))
        assert not User.objects.filter(pk=participant.pk).exists()
        conversation.refresh_from_db()
        assert conversation.participant_id is None
        historical.refresh_from_db()
        assert historical.text == "history"
        assert Message.objects.filter(conversation=conversation).count() in (1, 2)


@pytest.mark.django_db
class TestMessagingModels:
    def test_conversation_is_unique_unordered_pair_and_not_self(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        Conversation.objects.create(keeper=keeper, participant=participant)
        with pytest.raises(IntegrityError), transaction.atomic():
            Conversation.objects.create(keeper=participant, participant=keeper)
        with pytest.raises(IntegrityError), transaction.atomic():
            Conversation.objects.create(keeper=keeper, participant=keeper)

    def test_deleted_user_archives_conversation_and_sender_identity(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=participant, text="private history")

        participant.delete()

        conversation.refresh_from_db()
        message.refresh_from_db()
        assert conversation.participant_id is None
        assert message.sender_id is None
        assert message.text == "private history"

    def test_message_retry_key_is_unique_per_sender_across_conversations(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        other = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant, other)
        first = Conversation.objects.create(keeper=keeper, participant=participant)
        second = Conversation.objects.create(keeper=keeper, participant=other)
        key = "3fb7a6e2-981e-43b9-b335-0c81ce8c8780"
        Message.objects.create(conversation=first, sender=keeper, text="Hi", client_message_id=key)
        with pytest.raises(IntegrityError), transaction.atomic():
            Message.objects.create(conversation=first, sender=keeper, text="again", client_message_id=key)
        with pytest.raises(IntegrityError), transaction.atomic():
            Message.objects.create(conversation=second, sender=keeper, text="Hi", client_message_id=key)
        Message.objects.create(conversation=second, sender=other, text="Hi", client_message_id=key)


@pytest.mark.parametrize("deleted_member_sent_message", [True, False], ids=["sender", "recipient"])
@pytest.mark.django_db
def test_account_deletion_archives_message_and_revision(deleted_member_sent_message):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    sender = participant if deleted_member_sent_message else keeper
    message, _ = send_message(sender, str(conversation.public_id), "Original", uuid4())
    edited, _ = edit_message(sender, str(conversation.public_id), str(message.public_id), "Edited")

    participant.delete()

    conversation.refresh_from_db()
    edited.refresh_from_db()
    assert conversation.messages.filter(pk=message.pk).exists()
    assert edited.text == "Edited"
    assert edited.sender_id == (None if deleted_member_sent_message else keeper.pk)
    assert list(edited.revisions.values_list("old_text", flat=True)) == ["Original"]


@pytest.mark.django_db
def test_deleting_multiple_participants_preserves_each_conversation_for_shared_keeper():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory(), UserFactory()]
    session = SessionFactory(space__author=keeper)
    session.attendees.add(*participants)
    conversations = [Conversation.objects.create(keeper=keeper, participant=user) for user in participants]
    messages = [
        Message.objects.create(conversation=conversation, sender=keeper, text=f"private-{index}")
        for index, conversation in enumerate(conversations)
    ]

    for participant in participants:
        participant.delete()

    for conversation, message in zip(conversations, messages, strict=True):
        conversation.refresh_from_db()
        message.refresh_from_db()
        assert conversation.messages.filter(pk=message.pk).exists()
        assert message.text.startswith("private-")


@pytest.mark.django_db
def test_same_email_re_registration_cannot_access_old_conversation_endpoints():
    keeper = KeeperProfileFactory().user
    participant = UserFactory(email="same@example.com")
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message = Message.objects.create(conversation=conversation, sender=keeper, text="private history")
    email = participant.email

    participant.delete()
    replacement = UserFactory(email=email)
    SessionFactory(space__author=keeper).attendees.add(replacement)
    client = Client()
    client.force_login(replacement)
    conversation_id = str(conversation.public_id)

    assert replacement.pk != participant.pk
    assert (
        client.get(reverse("mobile-api:messages_history", kwargs={"conversation_id": conversation_id})).status_code
        == 404
    )
    assert (
        client.post(reverse("mobile-api:messages_read", kwargs={"conversation_id": conversation_id})).status_code == 404
    )
    assert (
        client.patch(
            reverse(
                "mobile-api:messages_edit",
                kwargs={"conversation_id": conversation_id, "message_id": str(message.public_id)},
            ),
            {"text": "tampered"},
            content_type="application/json",
        ).status_code
        == 404
    )
    assert (
        client.delete(
            reverse(
                "mobile-api:messages_delete",
                kwargs={"conversation_id": conversation_id, "message_id": str(message.public_id)},
            )
        ).status_code
        == 404
    )
    assert Message.objects.filter(pk=message.pk, text="private history").exists()


@pytest.mark.django_db
def test_reassigned_keeper_cannot_access_conversation_as_new_session_author():
    former_keeper = KeeperProfileFactory().user
    new_keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=former_keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=former_keeper, participant=participant)
    Message.objects.create(conversation=conversation, sender=former_keeper, text="private history")

    session.space.author = new_keeper
    session.space.save(update_fields=["author"])
    client = Client()
    client.force_login(new_keeper)
    conversation_id = str(conversation.public_id)

    assert (
        client.get(
            reverse("mobile-api:messages_conversation_detail", kwargs={"conversation_id": conversation_id})
        ).status_code
        == 404
    )
    assert (
        client.get(reverse("mobile-api:messages_history", kwargs={"conversation_id": conversation_id})).status_code
        == 404
    )
    assert (
        client.post(reverse("mobile-api:messages_read", kwargs={"conversation_id": conversation_id})).status_code == 404
    )


@pytest.mark.django_db
def test_message_mutation_cannot_cross_conversation_or_member_boundaries():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    other = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant, other)
    first = Conversation.objects.create(keeper=keeper, participant=participant)
    second = Conversation.objects.create(keeper=keeper, participant=other)
    message = Message.objects.create(conversation=first, sender=keeper, text="private")

    with pytest.raises(MessagingError):
        edit_message(keeper, str(second.public_id), str(message.public_id), "leaked")
    with pytest.raises(MessagingError):
        delete_message(keeper, str(second.public_id), str(message.public_id))
    with pytest.raises(MessagingError):
        edit_message(other, str(second.public_id), str(message.public_id), "leaked")

    message.refresh_from_db()
    assert message.text == "private"
    assert Message.objects.filter(pk=message.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_message_mutation_rollback_does_not_notify():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message = Message.objects.create(conversation=conversation, sender=keeper, text="before")

    with patch("totem.messaging.services.send_message_notifications") as notify:
        with pytest.raises(RuntimeError, match="rollback"):
            with transaction.atomic():
                edit_message(keeper, str(conversation.public_id), str(message.public_id), "after")
                raise RuntimeError("rollback")

    message.refresh_from_db()
    assert message.text == "before"
    notify.assert_not_called()


@pytest.mark.django_db
def test_message_lifecycle_does_not_audit_private_content():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    private_text = "private-audit-content-9f6b1d"
    message, _ = send_message(keeper, str(conversation.public_id), private_text, uuid4())

    edited_text = "edited-private-audit-content-9f6b1d"
    message, _ = edit_message(keeper, str(conversation.public_id), str(message.public_id), edited_text)
    delete_message(keeper, str(conversation.public_id), str(message.public_id))

    revision = MessageRevision.objects.get(message=message)
    assert revision.old_text == private_text
    assert Message.objects.filter(pk=message.pk, text=edited_text, deleted_at__isnull=False).exists()

    audit_changes = LogEntry.objects.values_list("changes", flat=True)
    assert not any(
        private_text in json.dumps(changes) or edited_text in json.dumps(changes) for changes in audit_changes
    )


@pytest.mark.django_db
def test_dispatch_targets_only_connected_members_with_reliable_payload(settings):
    settings.LIVEKIT_API_KEY = "key"
    settings.LIVEKIT_API_SECRET = "secret"
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    outsider = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant, outsider)
    session.joined.add(keeper)
    Room.objects.create(session=session, keeper=keeper.slug)

    active = MagicMock(identity=participant.slug, state=api.ParticipantInfo.State.ACTIVE)
    connected_keeper = MagicMock(identity=keeper.slug, state=api.ParticipantInfo.State.ACTIVE)
    connected_outsider = MagicMock(identity=outsider.slug, state=api.ParticipantInfo.State.ACTIVE)
    client = MagicMock()
    client.room.list_rooms = AsyncMock(return_value=MagicMock(rooms=[SimpleNamespace(name=session.slug)]))
    client.room.list_participants = AsyncMock(
        return_value=MagicMock(participants=[active, connected_keeper, connected_outsider])
    )
    client.room.send_data = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    with patch("totem.messaging.livekit._get_api", return_value=client):
        delivered = dispatch_message_changed({keeper.pk, participant.pk})

    assert delivered == {participant.slug, keeper.slug}
    request = client.room.send_data.await_args.args[0]
    assert request.topic == "totem.messaging.changed"
    assert request.data == b'{"type":"messaging_changed"}'
    assert set(request.destination_identities) == {participant.slug, keeper.slug}
    assert request.kind == api.DataPacket.Kind.RELIABLE


@pytest.mark.django_db
@pytest.mark.parametrize("fail_keeper_room", [False, True])
def test_dispatch_targets_members_in_different_sessions_and_continues_after_room_failure(settings, fail_keeper_room):
    settings.LIVEKIT_API_KEY = "key"
    settings.LIVEKIT_API_SECRET = "secret"
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    unrelated = UserFactory()
    keeper_session = SessionFactory(space__author=UserFactory())
    keeper_session.attendees.add(keeper)
    participant_session = SessionFactory(space__author=UserFactory())
    participant_session.attendees.add(participant, unrelated)
    Room.objects.create(session=keeper_session, keeper=keeper.slug)
    Room.objects.create(session=participant_session, keeper=participant.slug)

    client = MagicMock()
    client.room.list_rooms = AsyncMock(
        return_value=MagicMock(
            rooms=[SimpleNamespace(name=keeper_session.slug), SimpleNamespace(name=participant_session.slug)]
        )
    )

    async def participants_for_room(request):
        identity = keeper.slug if request.room == keeper_session.slug else participant.slug
        return MagicMock(participants=[SimpleNamespace(identity=identity, state=api.ParticipantInfo.State.ACTIVE)])

    async def send_to_room(request):
        if fail_keeper_room and request.room == keeper_session.slug:
            raise RuntimeError("first room unavailable")

    client.room.list_participants = AsyncMock(side_effect=participants_for_room)
    client.room.send_data = AsyncMock(side_effect=send_to_room)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    with (
        patch("totem.messaging.livekit._get_api", return_value=client),
        patch("totem.messaging.livekit.send_message_notifications", create=True) as send_notification,
    ):
        delivered = dispatch_message_changed({keeper.pk, participant.pk})

    send_notification.assert_not_called()
    assert delivered == ({participant.slug} if fail_keeper_room else {keeper.slug, participant.slug})
    assert client.room.send_data.await_count == 2
    successful_request = next(
        call.args[0] for call in client.room.send_data.await_args_list if call.args[0].room == participant_session.slug
    )
    assert successful_request.destination_identities == [participant.slug]


@pytest.mark.django_db
def test_outside_seeker_dispatches_to_connected_session_keeper(settings):
    settings.LIVEKIT_API_KEY = "key"
    settings.LIVEKIT_API_SECRET = "secret"
    keeper = KeeperProfileFactory().user
    seeker = UserFactory()
    session = SessionFactory(space__author=keeper)
    Room.objects.create(session=session, keeper=keeper.slug)
    client = MagicMock()
    client.room.list_rooms = AsyncMock(return_value=MagicMock(rooms=[SimpleNamespace(name=session.slug)]))
    client.room.list_participants = AsyncMock(
        return_value=MagicMock(
            participants=[SimpleNamespace(identity=keeper.slug, state=api.ParticipantInfo.State.ACTIVE)]
        )
    )
    client.room.send_data = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)

    with patch("totem.messaging.livekit._get_api", return_value=client):
        delivered = dispatch_message_changed({keeper.pk, seeker.pk})

    assert delivered == {keeper.slug}
    assert client.room.send_data.await_args.args[0].destination_identities == [keeper.slug]
