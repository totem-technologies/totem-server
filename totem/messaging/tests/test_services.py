from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from totem.messaging.models import Conversation, Message, SpaceShareConsent
from totem.messaging.services import (
    MessagingError,
    block_user,
    can_send_conversation,
    can_start_conversation,
    can_view_conversation,
    eligible_peer_ids,
    mark_read,
    resolve_conversation,
    send_message,
    session_messaging_capabilities,
    update_space_share_consent,
    valid_session_pair,
)
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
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
        assert not can_send_conversation(participant, conversation)
        with pytest.raises(Exception, match="conversation_unavailable"):
            resolve_conversation(participant, keeper)

    def test_keeper_can_be_a_participant_with_another_keeper(self):
        host = KeeperProfileFactory().user
        other_keeper = KeeperProfileFactory().user
        SessionFactory(space__author=other_keeper).attendees.add(host)

        assert other_keeper.pk in eligible_peer_ids(host)
        assert host.pk in eligible_peer_ids(other_keeper)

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

    def test_capabilities_are_false_for_banned_participants(self):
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

        assert participant.pk not in eligible_peer_ids(keeper)

        SessionFactory(space__author=keeper).attendees.add(participant)
        assert participant.pk in eligible_peer_ids(keeper)


@pytest.mark.django_db
class TestSendMessage:
    def test_send_trims_text_and_exact_retry_returns_original_message(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()

        first, created = send_message(keeper, str(conversation.public_id), "  hello  ", client_id)
        retry, created_again = send_message(keeper, str(conversation.public_id), "hello", client_id)

        assert first.pk == retry.pk
        assert first.text == "hello"
        assert created is True
        assert created_again is False

    def test_retry_uuid_conflicting_context_is_rejected(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        first_session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=5))
        second_session = SessionFactory(space__author=keeper, start=timezone.now() - timedelta(minutes=5))
        first_session.attendees.add(participant)
        second_session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        client_id = uuid4()

        send_message(
            participant,
            str(conversation.public_id),
            "help",
            client_id,
            session_slug=first_session.slug,
            purpose="join_help",
        )

        with pytest.raises(MessagingError, match="idempotency_conflict"):
            send_message(
                participant,
                str(conversation.public_id),
                "help",
                client_id,
                session_slug=second_session.slug,
                purpose="join_help",
            )

    def test_session_context_must_be_visible_to_actor(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper, listed=False)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        with pytest.raises(MessagingError, match="invalid_message_context"):
            send_message(keeper, str(conversation.public_id), "hello", uuid4(), session_slug=session.slug)

    def test_space_share_uses_space_author_as_keeper_not_conversation_orientation(self):
        participant = UserFactory()
        keeper = KeeperProfileFactory().user
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=participant, participant=keeper)
        space = SpaceFactory(author=keeper, published=True)
        consent = SpaceShareConsent.objects.create(participant=participant, keeper=keeper, allow_space_updates=True)

        with override_settings(MESSAGING_SPACE_SHARING_ENABLED=True):
            message, _ = send_message(
                keeper, str(conversation.public_id), "Join my Space", uuid4(), purpose="space_share", shared_space=space
            )

        assert message.shared_space_id == space.pk
        assert consent.allow_space_updates

    def test_read_marker_must_be_an_incoming_message(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        outgoing = Message.objects.create(conversation=conversation, sender=keeper, text="outgoing")

        from totem.messaging.services import mark_read

        with pytest.raises(MessagingError, match="invalid_read_marker"):
            mark_read(keeper, str(conversation.public_id), str(outgoing.public_id))

    def test_space_share_is_disabled_by_default_and_requires_consent(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        space = SpaceFactory(author=keeper, published=True)
        consent = SpaceShareConsent.objects.create(participant=participant, keeper=keeper, allow_space_updates=True)

        with pytest.raises(MessagingError, match="space_sharing_disabled"):
            send_message(
                keeper, str(conversation.public_id), "Join my Space", uuid4(), purpose="space_share", shared_space=space
            )

        with override_settings(MESSAGING_SPACE_SHARING_ENABLED=True):
            message, _ = send_message(
                keeper, str(conversation.public_id), "Join my Space", uuid4(), purpose="space_share", shared_space=space
            )

        assert message.shared_space_id == space.pk
        assert consent.allow_space_updates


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
def test_space_share_consent_update_requires_eligible_relationship():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.joined.add(participant)

    consent = update_space_share_consent(participant, keeper, True)

    assert consent is not None
    assert consent.allow_space_updates
    assert update_space_share_consent(UserFactory(), keeper, True) is None


@pytest.mark.django_db
def test_message_context_requires_session_author_to_be_keeper():
    invalid_keeper = UserFactory()
    participant = UserFactory()
    peer_keeper = KeeperProfileFactory().user
    session = SessionFactory(space__author=invalid_keeper)
    session.attendees.add(participant)
    # This unrelated relationship grants a generic conversation, but not keeper privileges.
    SessionFactory(space__author=peer_keeper).attendees.add(invalid_keeper)
    conversation = Conversation.objects.create(keeper=invalid_keeper, participant=participant)

    with pytest.raises(MessagingError, match="conversation_unavailable"):
        send_message(invalid_keeper, str(conversation.public_id), "hello", uuid4(), session_slug=session.slug)


@pytest.mark.django_db
def test_space_share_requires_sender_to_be_keeper_of_peer_relationship():
    sender = KeeperProfileFactory().user
    peer_keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=peer_keeper)
    session.attendees.add(sender)
    SessionFactory(space__author=sender).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=peer_keeper, participant=sender)
    space = SpaceFactory(author=sender, published=True)
    SpaceShareConsent.objects.create(participant=peer_keeper, keeper=sender, allow_space_updates=True)

    with (
        override_settings(MESSAGING_SPACE_SHARING_ENABLED=True),
        pytest.raises(MessagingError, match="invalid_message_context"),
    ):
        send_message(
            sender,
            str(conversation.public_id),
            "Join my Space",
            uuid4(),
            purpose=Message.Purpose.SPACE_SHARE,
            shared_space=space,
        )


@pytest.mark.django_db
def test_space_share_consent_requires_keeper_of_participant_relationship():
    sender = KeeperProfileFactory().user
    peer_keeper = KeeperProfileFactory().user
    SessionFactory(space__author=peer_keeper).attendees.add(sender)

    assert update_space_share_consent(peer_keeper, sender, True) is None
    assert not SpaceShareConsent.objects.exists()


@pytest.mark.django_db
class TestPairBlocking:
    def test_block_prevents_messaging_in_both_directions(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        block_user(keeper, participant)

        assert participant.pk not in eligible_peer_ids(keeper)
        assert keeper.pk not in eligible_peer_ids(participant)
        assert not can_send_conversation(keeper, conversation)
        assert not can_send_conversation(participant, conversation)


@pytest.mark.django_db(transaction=True)
def test_concurrent_same_sender_client_uuid_retry_returns_one_message():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    client_id = uuid4()
    barrier = Barrier(2)

    def send():
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            message, created = send_message(sender, str(conversation.public_id), "same message", client_id)
            return message.pk, created
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: send(), range(2)))

    assert len({message_id for message_id, _ in results}) == 1
    assert sorted(created for _, created in results) == [False, True]
    assert Message.objects.filter(sender=keeper, client_message_id=client_id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_read_acknowledgement_does_not_mark_newer_incoming_message_read():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    boundary, _ = send_message(keeper, str(conversation.public_id), "first", uuid4())
    barrier = Barrier(2)

    def acknowledge():
        close_old_connections()
        try:
            user = User.objects.get(pk=participant.pk)
            barrier.wait(timeout=5)
            return mark_read(user, str(conversation.public_id), str(boundary.public_id))
        finally:
            close_old_connections()

    def send_newer():
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            return send_message(sender, str(conversation.public_id), "newer", uuid4())[0].pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        acknowledgement = pool.submit(acknowledge)
        newer_id = pool.submit(send_newer)
        acknowledgement.result()
        newer_id = newer_id.result()

    assert Message.objects.get(pk=boundary.pk).read_at is not None
    assert Message.objects.get(pk=newer_id).read_at is None


@pytest.mark.django_db(transaction=True)
def test_incremental_message_pages_remain_stable_when_new_messages_arrive(settings):
    settings.MESSAGING_ENABLED = True
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    first, _ = send_message(keeper, str(conversation.public_id), "first", uuid4())
    second, _ = send_message(keeper, str(conversation.public_id), "second", uuid4())
    client = Client()
    client.force_login(keeper)
    endpoint = reverse("mobile-api:messages_history", kwargs={"conversation_id": str(conversation.public_id)})

    initial = client.get(endpoint, {"after_id": str(first.public_id), "limit": 1}).json()
    assert [item["id"] for item in initial["items"]] == [str(second.public_id)]
    assert initial["has_more_newer"] is False

    newer, _ = send_message(participant, str(conversation.public_id), "reply", uuid4())
    incremental = client.get(endpoint, {"after_id": str(second.public_id), "limit": 1}).json()
    assert [item["id"] for item in incremental["items"]] == [str(newer.public_id)]
    assert incremental["has_more_newer"] is False


class TestMessagingConcurrency:
    @pytest.mark.django_db(transaction=True)
    def test_concurrent_sends_persist_both_messages(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        barrier = Barrier(2)

        def send():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                return send_message(User.objects.get(pk=keeper.pk), str(conversation.public_id), "hello", uuid4())[0].pk
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(lambda _: send(), range(2)))
        assert Message.objects.filter(pk__in=ids).count() == 2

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
    def test_account_deletion_racing_with_send_does_not_leave_broken_conversation(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        SessionFactory(space__author=keeper).attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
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
        assert not Conversation.objects.filter(pk=conversation.pk).exists()
        assert not Message.objects.filter(conversation=conversation).exists()
