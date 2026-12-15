from uuid import UUID, uuid4

import pytest
from auditlog.registry import auditlog
from django.contrib import admin
from django.db import IntegrityError, transaction

from totem.messaging.models import BulkMessageRequest, Conversation, Message, MessagingRateLimit
from totem.messaging.policy import can_send_conversation, can_start_conversation, can_view_conversation
from totem.rooms.models import Room
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


class TestMessagingModels:
    def test_new_messaging_public_ids_are_uuid_based(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        message = Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")

        assert UUID(hex=conversation.slug).version == 4
        assert UUID(hex=message.slug).version == 4

    def test_conversation_is_unique_per_keeper_and_participant(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        Conversation.objects.create(keeper=keeper, participant=participant)

        with pytest.raises(IntegrityError), transaction.atomic():
            Conversation.objects.create(keeper=keeper, participant=participant)

    def test_conversation_is_unique_for_unordered_user_pairs(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        Conversation.objects.create(keeper=keeper, participant=participant)

        with pytest.raises(IntegrityError), transaction.atomic():
            Conversation.objects.create(keeper=participant, participant=keeper)

    def test_conversation_rejects_self_messaging(self):
        user = KeeperProfileFactory().user

        with pytest.raises(IntegrityError), transaction.atomic():
            Conversation.objects.create(keeper=user, participant=user)

    def test_message_sequence_and_idempotency_key_are_unique(self):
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


class TestConversationAuthorization:
    def test_only_space_keeper_can_message_registered_or_previous_participants(self):
        space = SpaceFactory()
        keeper = KeeperProfileFactory(user=space.author).user
        participant = UserFactory()
        session = SessionFactory(space=space)
        session.attendees.add(participant)
        previous_participant = UserFactory()
        session.joined.add(previous_participant)

        replacement_keeper = UserFactory()
        room = Room.objects.get_or_create_for_session(session)
        room.keeper = replacement_keeper.slug
        room.save()

        assert can_start_conversation(participant, keeper)
        assert can_start_conversation(keeper, participant)
        assert can_start_conversation(previous_participant, keeper)
        assert not can_start_conversation(participant, replacement_keeper)
        assert not can_start_conversation(keeper, keeper)

    def test_session_ban_does_not_suspend_an_established_private_conversation(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")
        room = Room.objects.get_or_create_for_session(session)
        room.banned_participants = [participant.slug]
        room.save()
        assert can_send_conversation(participant, conversation)

    def test_staff_without_keeper_profile_cannot_act_as_keeper(self):
        staff = UserFactory(is_staff=True)
        participant = UserFactory()
        session = SessionFactory(space__author=staff)
        session.attendees.add(participant)

        assert not can_start_conversation(participant, staff)
        assert not can_start_conversation(staff, participant)

    def test_session_ban_only_removes_that_session_as_a_relationship(self):
        keeper = KeeperProfileFactory().user
        another_keeper = KeeperProfileFactory().user
        participant = UserFactory()
        banned_session = SessionFactory(space__author=keeper)
        allowed_session = SessionFactory(space__author=another_keeper)
        banned_session.attendees.add(participant)
        allowed_session.attendees.add(participant)
        room = Room.objects.get_or_create_for_session(banned_session)
        room.banned_participants = [participant.slug]
        room.save()

        assert not can_start_conversation(participant, keeper)
        assert can_start_conversation(participant, another_keeper)

    def test_empty_conversation_does_not_grant_messaging_eligibility(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)

        assert not can_view_conversation(participant, conversation)

    def test_existing_conversation_with_history_survives_space_reassignment(self):
        space = SpaceFactory()
        keeper = KeeperProfileFactory(user=space.author).user
        participant = UserFactory()
        session = SessionFactory(space=space)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")

        replacement_keeper = UserFactory()
        space.author = replacement_keeper
        space.save()

        assert can_view_conversation(participant, conversation)
        assert can_view_conversation(keeper, conversation)
        assert not can_view_conversation(replacement_keeper, conversation)

    def test_keeper_profile_removal_preserves_history_as_read_only(self):
        keeper_profile = KeeperProfileFactory()
        keeper = keeper_profile.user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")
        keeper_profile.delete()
        conversation.refresh_from_db()

        assert can_view_conversation(participant, conversation)
        assert not can_send_conversation(participant, conversation)

    def test_keeper_cannot_access_a_keeper_to_keeper_conversation(self):
        first_keeper = KeeperProfileFactory().user
        second_keeper = KeeperProfileFactory().user
        conversation = Conversation.objects.create(keeper=first_keeper, participant=second_keeper)
        Message.objects.create(conversation=conversation, sender=first_keeper, sequence=1, body="Hello")

        assert not can_view_conversation(first_keeper, conversation)

    def test_historical_conversation_remains_readable_but_not_sendable_after_role_change(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")

        KeeperProfileFactory(user=participant)
        conversation.refresh_from_db()
        assert can_view_conversation(participant, conversation)
        assert not can_send_conversation(participant, conversation)

    def test_existing_conversation_remains_sendable_after_session_relationship_ends(self):
        keeper = KeeperProfileFactory().user
        participant = UserFactory()
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversation = Conversation.objects.create(keeper=keeper, participant=participant)
        Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="Hello")
        session.attendees.remove(participant)

        assert can_view_conversation(participant, conversation)
        assert can_send_conversation(participant, conversation)


class TestMessagingModelRegistration:
    def test_high_churn_messaging_models_are_not_audited(self):
        for model in (Conversation, Message, MessagingRateLimit, BulkMessageRequest):
            assert not auditlog.contains(model)

    def test_message_model_is_not_registered_in_admin(self):
        assert not admin.site.is_registered(Message)
