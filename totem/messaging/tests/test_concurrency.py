from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections

from totem.messaging.models import Conversation, Message
from totem.messaging.services import MessagingError, resolve_conversation, send_message
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db(transaction=True)
def test_concurrent_sends_persist_both_messages():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    SessionFactory(space__author=keeper).attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    barrier = Barrier(2)

    def send():
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            return send_message(User.objects.get(pk=keeper.pk), conversation.slug, "hello", uuid4())[0].pk
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: send(), range(2)))
    assert Message.objects.filter(pk__in=ids).count() == 2


@pytest.mark.django_db(transaction=True)
def test_concurrent_conversation_creation_returns_one_pair():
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
def test_account_deletion_racing_with_send_does_not_leave_broken_conversation():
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
                send_message(User.objects.get(pk=keeper.pk), conversation.slug, "hello", uuid4())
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
