from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import transaction
from django.http import Http404
from django.test import Client, RequestFactory
from django.urls import reverse

from totem.messaging.api import get_conversation
from totem.messaging.models import Conversation, Message
from totem.messaging.services import MessagingError, delete_message, edit_message, send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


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
def test_same_email_re_registration_cannot_access_old_conversation_endpoints(settings):
    settings.MESSAGING_ENABLED = True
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
def test_reassigned_keeper_cannot_access_conversation_as_new_session_author(settings):
    settings.MESSAGING_ENABLED = True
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
def test_impersonated_staff_request_cannot_read_conversation(settings):
    settings.MESSAGING_ENABLED = True
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    staff = UserFactory(is_staff=True)
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    request = RequestFactory().get("/")
    request.user = keeper
    request.impersonator = staff

    with pytest.raises(Http404):
        get_conversation(request, str(conversation.public_id))
