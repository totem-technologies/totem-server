from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import close_old_connections, transaction
from django.utils import timezone

from totem.messaging.models import Conversation, Message
from totem.messaging.services import (
    MessagingError,
    can_start_conversation,
    can_view_conversation,
    conversation_inbox_queryset,
    delete_message,
    edit_message,
    eligible_peer_queryset,
    mark_read,
    resolve_conversation,
    send_message,
    session_messaging_capabilities,
    valid_session_pair,
)
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.fixture(autouse=True)
def messaging_enabled(settings):
    settings.MESSAGING_ENABLED = True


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

    @pytest.mark.parametrize(
        ("disabled", "banned", "keeper_capabilities"),
        [(True, False, (False, False)), (False, True, (False, True))],
        ids=["messaging-disabled", "participant-banned"],
    )
    def test_capabilities_are_false_for_disabled_or_banned_participant(
        self, settings, disabled, banned, keeper_capabilities
    ):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        settings.MESSAGING_ENABLED = not disabled
        if banned:
            room = Room.objects.get_or_create_for_session(session)
            room.banned_participants = [participant.slug]
            room.save(update_fields=["banned_participants"])

        assert session_messaging_capabilities(participant, [session])[session.pk] == (False, False)
        assert session_messaging_capabilities(keeper, [session])[session.pk] == keeper_capabilities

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
    def test_send_trims_text_and_exact_retry_returns_original_message(self, django_capture_on_commit_callbacks):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()

        with (
            patch("totem.messaging.services.send_message_notifications") as notify,
            patch("totem.messaging.livekit.dispatch_message_changed", return_value=set()) as dispatch,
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
            patch("totem.messaging.livekit.dispatch_message_changed", return_value={participant.slug}) as dispatch,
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
                "totem.messaging.services._dispatch_message_change", side_effect=RuntimeError("dispatch failed")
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
            patch("totem.messaging.services._dispatch_message_change") as dispatch,
            django_capture_on_commit_callbacks(execute=True),
        ):
            mark_read(participant, str(conversation.public_id))
            mark_read(participant, str(conversation.public_id))

        dispatch.assert_called_once()
        assert dispatch.call_args.args == (conversation, participant.pk)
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
