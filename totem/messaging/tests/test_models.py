import pytest
from django.db import IntegrityError, transaction

from totem.messaging.models import Conversation, Message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory

pytestmark = pytest.mark.django_db


def test_conversation_is_unique_unordered_pair_and_not_self():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    Conversation.objects.create(keeper=keeper, participant=participant)
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(keeper=participant, participant=keeper)
    with pytest.raises(IntegrityError), transaction.atomic():
        Conversation.objects.create(keeper=keeper, participant=keeper)


def test_message_retry_key_is_scoped_to_sender_and_conversation():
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
    Message.objects.create(conversation=second, sender=keeper, text="Hi", client_message_id=key)


def test_only_two_messaging_domain_models_exist():
    assert {model.__name__ for model in Conversation._meta.apps.get_app_config("messaging").get_models()} == {
        "Conversation",
        "Message",
    }
