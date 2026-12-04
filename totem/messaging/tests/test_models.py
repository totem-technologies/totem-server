from uuid import uuid4

import pytest
from django.db import IntegrityError, transaction

from totem.messaging.models import Conversation, InboxState, Message
from totem.messaging.policy import can_access_conversation, can_message
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_conversation_is_unique_per_keeper_and_participant():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    Conversation.objects.create(keeper=keeper, participant=participant)

    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(keeper=keeper, participant=participant)


def test_conversation_rejects_self_messaging():
    user = KeeperProfileFactory().user

    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(keeper=user, participant=user)


def test_message_sequence_and_idempotency_key_are_unique():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    client_message_id = uuid4()
    Message.objects.create(
        conversation=conversation,
        sender=keeper,
        sequence=1,
        body="Hello",
        client_message_id=client_message_id,
    )

    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Again")

    with pytest.raises(IntegrityError), transaction.atomic():
        Message.objects.create(
            conversation=conversation,
            sender=keeper,
            sequence=2,
            body="Different conversation, same retry key",
            client_message_id=client_message_id,
        )


def test_only_space_keeper_can_message_registered_or_previous_participants():
    space = SpaceFactory()
    keeper = KeeperProfileFactory(user=space.author).user
    participant = UserFactory()
    session = SessionFactory(space=space)
    session.attendees.add(participant)

    replacement_keeper = UserFactory()
    room = Room.objects.get_or_create_for_session(session)
    room.keeper = replacement_keeper.slug
    room.save()

    assert can_message(participant, keeper)
    assert can_message(keeper, participant)
    assert not can_message(participant, replacement_keeper)
    assert not can_message(keeper, keeper)


def test_previous_attendance_is_a_messaging_relationship():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.joined.add(participant)

    assert can_message(participant, keeper)


def test_staff_without_keeper_profile_cannot_act_as_keeper():
    staff = UserFactory(is_staff=True)
    participant = UserFactory()
    session = SessionFactory(space__author=staff)
    session.attendees.add(participant)

    assert not can_message(participant, staff)
    assert not can_message(staff, participant)


def test_participant_cannot_message_keeper_after_session_ban():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    room = Room.objects.get_or_create_for_session(session)
    room.banned_participants = [participant.slug]
    room.save()

    assert not can_message(participant, keeper)


def test_empty_conversation_does_not_grant_messaging_eligibility():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)

    assert not can_access_conversation(participant, conversation)


def test_existing_conversation_with_history_survives_space_reassignment():
    space = SpaceFactory()
    keeper = KeeperProfileFactory(user=space.author).user
    participant = UserFactory()
    session = SessionFactory(space=space)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")

    space.author = UserFactory()
    space.save()

    assert can_access_conversation(participant, conversation)


def test_keeper_cannot_access_a_keeper_to_keeper_conversation():
    first_keeper = KeeperProfileFactory().user
    second_keeper = KeeperProfileFactory().user
    conversation = Conversation.objects.create(keeper=first_keeper, participant=second_keeper)
    Message.objects.create(conversation=conversation, sender=first_keeper, sequence=1, body="Hello")

    assert not can_access_conversation(first_keeper, conversation)


def test_inactive_account_cannot_access_existing_conversation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory(is_active=False)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")

    assert not can_access_conversation(participant, conversation)


def test_participant_deletion_repairs_peer_unread_state():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = Conversation.objects.create(
        keeper=keeper,
        participant=participant,
        keeper_unread_count=2,
    )
    keeper_state = InboxState.objects.create(user=keeper, total_unread_count=2)
    InboxState.objects.create(user=participant)

    participant.delete()

    keeper_state.refresh_from_db()
    assert keeper_state.total_unread_count == 0
    assert keeper_state.reset_revision > 0
    assert not Conversation.objects.filter(pk=conversation.pk).exists()
