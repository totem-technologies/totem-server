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
from totem.messaging.models import Conversation, InboxState, Message
from totem.messaging.services import ConversationForbidden, mark_read, send_message
from totem.messaging.workflows import AudienceChanged, SessionForbidden, send_session_message, session_audience
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import KeeperProfileFactory, UserFactory


@pytest.mark.django_db(transaction=True)
def test_initial_inbox_anchor_cannot_miss_a_concurrent_send():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    token = generate_jwt_token(keeper)
    barrier = Barrier(2)
    inbox_url = reverse("mobile-api:messages_conversations")

    def load_inbox() -> dict:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").get(inbox_url)
            assert response.status_code == 200
            return response.json()
        finally:
            close_old_connections()

    def send() -> int:
        close_old_connections()
        try:
            barrier.wait(timeout=5)
            sender = User.objects.get(pk=keeper.pk)
            return send_message(sender, conversation.slug, "racing send", uuid4())[0].sequence
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        inbox_future = executor.submit(load_inbox)
        send_future = executor.submit(send)
        inbox = inbox_future.result(timeout=10)
        sent_sequence = send_future.result(timeout=10)

    summary = next((item for item in inbox["items"] if item["id"] == conversation.slug), None)
    if summary is None or summary["latest_message_sequence"] < sent_sequence:
        delta = (
            Client(HTTP_AUTHORIZATION=f"Bearer {token}")
            .get(reverse("mobile-api:messages_sync"), {"revision": inbox["sync_revision"]})
            .json()
        )
        delta_summary = next(item for item in delta["conversations"] if item["id"] == conversation.slug)
        assert delta_summary["latest_message_sequence"] >= sent_sequence


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("endpoint", ["inbox", "sync"])
def test_polling_reads_do_not_block_a_send_for_the_same_user(endpoint, monkeypatch):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    send_message(keeper, conversation.slug, "existing message", uuid4())

    read_paused = Event()
    resume_read = Event()
    original = messaging_api._summary_schema if endpoint == "inbox" else messaging_api._sync_page

    def pause_after_state_read(*args, **kwargs):
        read_paused.set()
        assert resume_read.wait(timeout=5)
        return original(*args, **kwargs)

    target = "_summary_schema" if endpoint == "inbox" else "_sync_page"
    monkeypatch.setattr(messaging_api, target, pause_after_state_read)
    token = generate_jwt_token(keeper)
    url = reverse(f"mobile-api:messages_{'conversations' if endpoint == 'inbox' else 'sync'}")

    def poll() -> None:
        close_old_connections()
        try:
            params = {} if endpoint == "inbox" else {"revision": "0"}
            response = Client(HTTP_AUTHORIZATION=f"Bearer {token}").get(url, params)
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
    participant_state = InboxState.objects.get(user=participant)
    assert sorted(message.sequence for message in messages) == [1, 2]
    assert conversation.latest_message_sequence == 2
    assert conversation.participant_unread_count == 2
    assert participant_state.total_unread_count == 2


@pytest.mark.django_db(transaction=True)
def test_sync_revisions_follow_lock_and_commit_order():
    keeper = KeeperProfileFactory().user
    participants = [UserFactory(), UserFactory()]
    conversations = []
    for participant in participants:
        session = SessionFactory(space__author=keeper)
        session.attendees.add(participant)
        conversations.append(Conversation.objects.create(keeper=keeper, participant=participant))

    first_write_done = Event()
    allow_first_commit = Event()
    second_write_started = Event()

    def first_write() -> None:
        close_old_connections()
        try:
            with transaction.atomic():
                send_message(keeper, conversations[0].slug, "first", uuid4())
                first_write_done.set()
                assert allow_first_commit.wait(timeout=5)
        finally:
            close_old_connections()

    def second_write() -> None:
        close_old_connections()
        try:
            assert first_write_done.wait(timeout=5)
            second_write_started.set()
            send_message(keeper, conversations[1].slug, "second", uuid4())
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(first_write)
        assert first_write_done.wait(timeout=5)
        second = executor.submit(second_write)
        assert second_write_started.wait(timeout=5)
        allow_first_commit.set()
        first.result(timeout=10)
        second.result(timeout=10)

    revisions = list(
        Conversation.objects.filter(keeper=keeper).order_by("keeper_revision").values_list("keeper_revision", flat=True)
    )
    assert revisions == [1, 2]


@pytest.mark.django_db(transaction=True)
def test_account_deletion_racing_with_send_repairs_committed_unread_state():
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
            target.delete()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(send), executor.submit(delete)]
        for future in futures:
            future.result(timeout=15)

    keeper_state = InboxState.objects.filter(user=keeper).first()
    assert not User.objects.filter(pk=participant.pk).exists()
    assert not Conversation.objects.filter(pk=conversation.pk).exists()
    if keeper_state is not None:
        assert keeper_state.total_unread_count == 0
        assert keeper_state.reset_revision == keeper_state.revision


@pytest.mark.parametrize("operation", ["read", "bulk"])
@pytest.mark.django_db(transaction=True)
def test_account_deletion_races_with_read_and_bulk_send(operation: str):
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    conversation = Conversation.objects.create(keeper=keeper, participant=participant)
    first_message, _created = send_message(keeper, conversation.slug, "initial", uuid4())
    audience_version = session_audience(session, "attendees")[1]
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
                        audience_version=audience_version,
                        audience="attendees",
                        recipient_slugs=None,
                        all_recipients=True,
                        excluded_recipient_slugs=[],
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

    keeper_state = InboxState.objects.get(user=keeper)
    assert not Conversation.objects.filter(pk=conversation.pk).exists()
    assert keeper_state.total_unread_count == 0


@pytest.mark.django_db(transaction=True)
def test_registration_change_during_bulk_confirmation_is_rejected(monkeypatch):
    keeper = KeeperProfileFactory().user
    first = UserFactory()
    late = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(first)
    audience_version = session_audience(session, "attendees")[1]
    snapshot_ready = Event()
    continue_send = Event()
    original_snapshot = messaging_workflows.session_audience
    snapshot_calls = 0

    def pause_after_snapshot(target_session, audience):
        nonlocal snapshot_calls
        snapshot = original_snapshot(target_session, audience)
        if snapshot_calls == 0:
            snapshot_calls += 1
            snapshot_ready.set()
            assert continue_send.wait(timeout=5)
        return snapshot

    monkeypatch.setattr(messaging_workflows, "session_audience", pause_after_snapshot)

    def send() -> bool:
        close_old_connections()
        try:
            try:
                send_session_message(
                    keeper,
                    session.slug,
                    body="audience snapshot",
                    client_request_id=uuid4(),
                    audience_version=audience_version,
                    audience="attendees",
                    recipient_slugs=None,
                    all_recipients=True,
                    excluded_recipient_slugs=[],
                )
            except AudienceChanged:
                return True
            return False
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(send)
        assert snapshot_ready.wait(timeout=5)
        session.attendees.add(late)
        continue_send.set()
        assert future.result(timeout=15) is True

    assert Message.objects.count() == 0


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
    InboxState.objects.create(user=keeper)
    InboxState.objects.create(user=participant, total_unread_count=1)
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
    participant_state = InboxState.objects.get(user=participant)
    assert conversation.participant_read_through_sequence == 1
    assert conversation.participant_unread_count == 1
    assert participant_state.total_unread_count == 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_identical_bulk_requests_persist_and_count_once():
    keeper = KeeperProfileFactory().user
    participant = UserFactory()
    session = SessionFactory(space__author=keeper)
    session.attendees.add(participant)
    audience_version = session_audience(session, "attendees")[1]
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
                audience_version=audience_version,
                audience="attendees",
                recipient_slugs=[participant.slug],
                all_recipients=False,
                excluded_recipient_slugs=[],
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
    audience_version = session_audience(session, "attendees")[1]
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
                audience_version=audience_version,
                audience="attendees",
                recipient_slugs=[participant.slug],
                all_recipients=False,
                excluded_recipient_slugs=[],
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
