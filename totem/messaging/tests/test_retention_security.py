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


@pytest.mark.django_db
def test_account_deletion_preserves_conversation_messages_and_revisions():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message, _ = send_message(keeper, str(conversation.public_id), "Original", uuid4())
    edited, _ = edit_message(keeper, str(conversation.public_id), str(message.public_id), "Edited")

    participant.delete()

    conversation.refresh_from_db()
    edited.refresh_from_db()
    assert conversation.messages.filter(pk=message.pk).exists()
    assert edited.text == "Edited"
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
def test_deleting_message_sender_account_preserves_message_and_revisions():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message, _ = send_message(participant, str(conversation.public_id), "Before", uuid4())
    edited, _ = edit_message(participant, str(conversation.public_id), str(message.public_id), "After")

    participant.delete()

    edited.refresh_from_db()
    assert Message.objects.filter(pk=edited.pk, text="After", sender__isnull=True).exists()
    assert list(edited.revisions.values_list("old_text", flat=True)) == ["Before"]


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


@pytest.mark.django_db
def test_deleted_message_is_redacted_from_detail_history_and_inbox(settings):
    settings.MESSAGING_ENABLED = True
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    message = Message.objects.create(conversation=conversation, sender=keeper, text="private body")
    client = Client()
    client.force_login(participant)

    deleted, changed = delete_message(keeper, str(conversation.public_id), str(message.public_id))

    assert changed
    assert deleted.deleted_at is not None
    detail = client.get(
        reverse("mobile-api:messages_conversation_detail", kwargs={"conversation_id": str(conversation.public_id)})
    ).json()
    history = client.get(
        reverse("mobile-api:messages_history", kwargs={"conversation_id": str(conversation.public_id)})
    ).json()
    inbox = client.get(reverse("mobile-api:messages_conversations")).json()

    assert detail["last_message"]["text"] is None
    assert history["items"][0]["text"] is None
    assert inbox["items"][0]["last_message"]["text"] is None
    assert all(row.get("deleted_at") for row in [detail["last_message"], history["items"][0]])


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
def test_attendee_cannot_access_another_attendees_conversation(settings):
    settings.MESSAGING_ENABLED = True
    keeper = KeeperProfileFactory().user
    first, second = UserFactory(), UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(first, second)
    conversation = Conversation.objects.create(keeper=keeper, participant=first)
    client = Client()
    client.force_login(second)
    conversation_id = str(conversation.public_id)

    assert (
        client.post(
            reverse("mobile-api:messages_conversation_create"),
            {"recipient_slug": first.slug},
            content_type="application/json",
        ).status_code
        == 404
    )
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
    assert (
        client.post(
            reverse("mobile-api:messages_send", kwargs={"conversation_id": conversation_id}),
            {"text": "private", "client_message_id": str(uuid4())},
            content_type="application/json",
        ).status_code
        == 404
    )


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
