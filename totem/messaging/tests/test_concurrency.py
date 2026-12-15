from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from uuid import uuid4

import pytest
from django.db import close_old_connections, transaction
from django.test import Client
from django.urls import reverse

from totem.api.auth import generate_jwt_token
from totem.messaging import api as messaging_api
from totem.messaging import services as messaging_services
from totem.messaging import workflows as messaging_workflows
from totem.messaging.models import Conversation, Message
from totem.messaging.services import ConversationForbidden, mark_read, send_message
from totem.messaging.workflows import AudienceChanged, SessionForbidden, send_session_message
from totem.spaces.models import Session
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db(transaction=True)
def test_inbox_reads_do_not_block_a_send_for_the_same_user(monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    send_message(keeper, conversation.slug, "existing message", uuid4())

    read_paused = Event()
    resume_read = Event()
    original = messaging_api._summary_schema

    def pause_after_state_read(*args, **kwargs):
        read_paused.set()
        assert resume_read.wait(timeout=5)
        return original(*args, **kwargs)

    monkeypatch.setattr(messaging_api, "_summary_schema", pause_after_state_read)
    token = generate_jwt_token(keeper)
    url = reverse("mobile-api:messages_conversations")

    def poll() -> None:
        close_old_connections()
        try:
            response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").get(url)
            assert response.status_code == 200
        finally:
            close_old_connections()

    def send() -> None:
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            send_message(sender, conversation.slug, "concurrent message", uuid4())
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        poll_future = executor.submit(poll)
        try:
            assert read_paused.wait(timeout=5)
            send_future = executor.submit(send)
            send_future.result(timeout=3)
        finally:
            resume_read.set()
        poll_future.result(timeout=5)


@pytest.mark.django_db(transaction=True)
def test_send_does_not_block_unrelated_user_profile_updates(monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)

    lock_acquired = Event()
    resume_send = Event()
    original = messaging_services._lock_authorized_conversation

    def pause_after_messaging_locks(*args, **kwargs):
        result = original(*args, **kwargs)
        lock_acquired.set()
        assert resume_send.wait(timeout=5)
        return result

    monkeypatch.setattr(messaging_services, "_lock_authorized_conversation", pause_after_messaging_locks)

    def send() -> None:
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            send_message(sender, conversation.slug, "message", uuid4())
        finally:
            close_old_connections()

    def update_profile() -> None:
        close_old_connections()
        try:
            profile = User.objects.get(pk=keeper.pk)
            profile.name = "Updated profile"
            profile.save(update_fields=["name"])
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        send_future = executor.submit(send)
        try:
            assert lock_acquired.wait(timeout=5)
            update_future = executor.submit(update_profile)
            update_future.result(timeout=3)
        finally:
            resume_send.set()
        send_future.result(timeout=5)


@pytest.mark.django_db(transaction=True)
def test_simultaneous_conversation_resolution_returns_one_canonical_conversation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    token = generate_jwt_token(participant)
    barrier = Barrier(2)
    url = reverse("mobile-api:messages_conversations")

    def resolve() -> dict:
        close_old_connections()
        try:
            client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
            barrier.wait(timeout=5)
            response = client.post(
                url,
                data={"recipient_slug": keeper.slug},
                content_type="application/json",
            )
            assert response.status_code == 200
            return response.json()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = [future.result(timeout=10) for future in [executor.submit(resolve), executor.submit(resolve)]]

    assert first["id"] == second["id"]
    assert Conversation.objects.filter(keeper=keeper, participant=participant).count() == 1


@pytest.mark.django_db(transaction=True)
def test_account_deletion_races_with_conversation_creation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    token = generate_jwt_token(participant)
    barrier = Barrier(2)
    resolve_url = reverse("mobile-api:messages_conversations")

    def resolve() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").post(
                resolve_url,
                data={"recipient_slug": keeper.slug},
                content_type="application/json",
            )
            assert response.status_code in {200, 401, 404}
        finally:
            close_old_connections()

    def delete() -> None:
        close_old_connections()
        try:
            target = User.objects.get(pk=participant.pk)
            barrier.wait(timeout=5)
            target.delete()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(resolve), executor.submit(delete)]
        for future in futures:
            future.result(timeout=15)

    assert not User.objects.filter(pk=participant.pk).exists()
    assert not Conversation.objects.filter(keeper=keeper, participant_id=participant.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_sends_advance_sequences_without_lost_unread_updates():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    barrier = Barrier(2)

    def send(body: str) -> Message:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            return send_message(keeper, conversation.slug, body, uuid4())[0]
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(send, "one"), executor.submit(send, "two")]
        messages = [future.result(timeout=10) for future in futures]

    conversation.refresh_from_db()
    assert sorted(message.sequence for message in messages) == [1, 2]
    assert conversation.latest_message_sequence == 2
    assert conversation.participant_unread_count == 2


@pytest.mark.parametrize("deletion_method", ["instance", "queryset"])
@pytest.mark.django_db(transaction=True)
def test_account_deletion_racing_with_send_repairs_committed_unread_state(deletion_method: str):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    barrier = Barrier(2)

    def send() -> None:
        close_old_connections()
        try:
            sender = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            try:
                send_message(sender, conversation.slug, "race", uuid4())
            except ConversationForbidden:
                pass
        finally:
            close_old_connections()

    def delete() -> None:
        close_old_connections()
        try:
            target = User.objects.get(pk=participant.pk)
            barrier.wait(timeout=5)
            if deletion_method == "instance":
                target.delete()
            else:
                User.objects.filter(pk=target.pk).delete()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(send), executor.submit(delete)]
        for future in futures:
            future.result(timeout=15)

    assert not User.objects.filter(pk=participant.pk).exists()
    assert not Conversation.objects.filter(pk=conversation.pk).exists()


@pytest.mark.parametrize("operation", ["read", "bulk"])
@pytest.mark.django_db(transaction=True)
def test_account_deletion_races_with_read_and_bulk_send(operation: str):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    first_message, _created = send_message(keeper, conversation.slug, "initial", uuid4())
    barrier = Barrier(2)

    def mutate() -> None:
        close_old_connections()
        try:
            actor = User.objects.get(pk=participant.pk if operation == "read" else keeper.pk)
            barrier.wait(timeout=5)
            try:
                if operation == "read":
                    mark_read(actor, conversation.slug, first_message.sequence)
                else:
                    send_session_message(
                        actor,
                        session.slug,
                        body="bulk race",
                        client_request_id=uuid4(),
                        audience="attendees",
                        recipient_slugs=[participant.slug],
                    )
            except (ConversationForbidden, SessionForbidden, AudienceChanged):
                pass
        finally:
            close_old_connections()

    def delete() -> None:
        close_old_connections()
        try:
            target = User.objects.get(pk=participant.pk)
            barrier.wait(timeout=5)
            target.delete()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(mutate), executor.submit(delete)]
        for future in futures:
            future.result(timeout=15)

    assert not Conversation.objects.filter(pk=conversation.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_new_registration_does_not_expand_an_explicit_bulk_selection(monkeypatch):
    keeper = KeeperProfileFactory().user
    first = UserFactory()
    late = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(first)
    snapshot_ready = Event()
    continue_send = Event()
    lock_users = messaging_workflows._lock_messaging_users

    def pause_after_user_locks(user_ids):
        users = lock_users(user_ids)
        snapshot_ready.set()
        assert continue_send.wait(timeout=5)
        return users

    monkeypatch.setattr(messaging_workflows, "_lock_messaging_users", pause_after_user_locks)

    def send() -> None:
        close_old_connections()
        try:
            send_session_message(
                User.objects.get(pk=keeper.pk),
                session.slug,
                body="explicit audience",
                client_request_id=uuid4(),
                audience="attendees",
                recipient_slugs=[first.slug],
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(send)
        assert snapshot_ready.wait(timeout=5)
        session.attendees.add(late)
        continue_send.set()
        future.result(timeout=15)

    assert Message.objects.count() == 1
    assert Conversation.objects.filter(keeper=keeper, participant=first).count() == 1
    assert not Conversation.objects.filter(keeper=keeper, participant=late).exists()


@pytest.mark.django_db(transaction=True)
def test_unregistration_after_selection_is_rejected_before_persistence(monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    lock_users = messaging_workflows._lock_messaging_users

    def unregister_before_account_locks(user_ids):
        session.attendees.remove(participant)
        return lock_users(user_ids)

    monkeypatch.setattr(messaging_workflows, "_lock_messaging_users", unregister_before_account_locks)

    with pytest.raises(AudienceChanged):
        send_session_message(
            keeper,
            session.slug,
            body="Selected recipient left",
            client_request_id=uuid4(),
            audience="attendees",
            recipient_slugs=[participant.slug],
        )

    assert not Conversation.objects.exists()
    assert not Message.objects.exists()


@pytest.mark.django_db(transaction=True)
def test_overlapping_account_deletions_do_not_leave_conversation_or_messages():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    conversation = Conversation.objects.create(
        keeper=keeper,
        participant=participant,
        participant_unread_count=1,
    )
    Message.objects.create(conversation=conversation, sender=keeper, sequence=1, body="hello")

    barrier = Barrier(2)

    def delete_user(user_id: int) -> None:
        close_old_connections()
        try:
            user = User.objects.get(pk=user_id)
            barrier.wait(timeout=5)
            user.delete()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(delete_user, user_id) for user_id in (keeper.pk, participant.pk)]
        for future in futures:
            future.result(timeout=15)

    assert not User.objects.filter(pk__in=[keeper.pk, participant.pk]).exists()
    assert not Conversation.objects.filter(pk=conversation.pk).exists()
    assert not Message.objects.filter(conversation_id=conversation.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_read_send_race_preserves_unread_for_the_newer_message():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    first_message, _ = send_message(keeper, conversation.slug, "one", uuid4())
    barrier = Barrier(2)

    def read() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            mark_read(participant, conversation.slug, first_message.sequence)
        finally:
            close_old_connections()

    def send() -> None:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            send_message(keeper, conversation.slug, "two", uuid4())
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(read), executor.submit(send)]
        for future in futures:
            future.result(timeout=10)

    conversation.refresh_from_db()
    assert conversation.participant_read_through_sequence == 1
    assert conversation.participant_unread_count == 1


@pytest.mark.django_db(transaction=True)
def test_bulk_lock_is_compatible_with_room_admission_foreign_key_checks(monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    session_locked = Event()
    recipient_locked = Event()
    lock_users = messaging_workflows._lock_messaging_users

    def signal_after_user_locks(user_ids):
        users = lock_users(user_ids)
        if participant.pk in user_ids:
            recipient_locked.set()
        return users

    monkeypatch.setattr(messaging_workflows, "_lock_messaging_users", signal_after_user_locks)

    def room_admission():
        close_old_connections()
        try:
            with transaction.atomic():
                locked_session = Session.objects.select_for_update().get(pk=session.pk)
                session_locked.set()
                assert recipient_locked.wait(timeout=5)
                locked_session.joined.add(participant.pk)
        finally:
            close_old_connections()

    def bulk_send():
        close_old_connections()
        try:
            assert session_locked.wait(timeout=5)
            actor = User.objects.get(pk=keeper.pk)
            return send_session_message(
                actor,
                session.slug,
                body="Admission race",
                client_request_id=uuid4(),
                audience="attendees",
                recipient_slugs=[participant.slug],
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        admission = executor.submit(room_admission)
        result = executor.submit(bulk_send).result(timeout=15)
        admission.result(timeout=15)

    assert result.sent_count == 1
    assert session.joined.filter(pk=participant.pk).exists()


@pytest.mark.django_db(transaction=True)
def test_concurrent_identical_bulk_requests_persist_and_count_once():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    request_id = uuid4()
    barrier = Barrier(2)

    def send():
        close_old_connections()
        try:
            actor = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            return send_session_message(
                actor,
                session.slug,
                body="One delivery",
                client_request_id=request_id,
                audience="attendees",
                recipient_slugs=[participant.slug],
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = [future.result(timeout=15) for future in (executor.submit(send), executor.submit(send))]

    assert [result.sent_count for result in results] == [1, 1]
    assert sum(result.created for result in results) == 1
    assert Conversation.objects.filter(keeper=keeper, participant=participant).count() == 1
    assert Message.objects.filter(conversation__keeper=keeper).count() == 1


@pytest.mark.django_db(transaction=True)
def test_direct_resolution_overlapping_bulk_send_uses_one_canonical_conversation():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    token = generate_jwt_token(keeper)
    barrier = Barrier(2)
    resolve_url = reverse("mobile-api:messages_conversations")

    def resolve():
        close_old_connections()
        try:
            client = Client(HTTP_AUTHORIZATION=f"Bearer {token}")
            barrier.wait(timeout=5)
            response = client.post(
                resolve_url,
                data={"recipient_slug": participant.slug},
                content_type="application/json",
            )
            assert response.status_code == 200
            return response.json()["id"]
        finally:
            close_old_connections()

    def bulk_send():
        close_old_connections()
        try:
            actor = User.objects.get(pk=keeper.pk)
            barrier.wait(timeout=5)
            return send_session_message(
                actor,
                session.slug,
                body="Bulk delivery",
                client_request_id=uuid4(),
                audience="attendees",
                recipient_slugs=[participant.slug],
            )
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        resolved = executor.submit(resolve)
        sent = executor.submit(bulk_send)
        conversation_id = resolved.result(timeout=15)
        result = sent.result(timeout=15)

    conversation = Conversation.objects.get(keeper=keeper, participant=participant)
    assert conversation.slug == conversation_id
    assert result.sent_count == 1
    assert Message.objects.filter(conversation=conversation).count() == 1
