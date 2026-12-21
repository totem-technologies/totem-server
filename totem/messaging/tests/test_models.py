import pytest
from django.db import IntegrityError, transaction

from totem.messaging.models import Conversation, Message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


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
