from datetime import timedelta
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone
from livekit import api

from totem.rooms.livekit import LiveKitPermissionError, desired_permissions
from totem.rooms.models import Room
from totem.spaces.models import Space
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.tests.factories import UserFactory


@pytest.fixture
def context(client: Client, monkeypatch: pytest.MonkeyPatch, settings):
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret-with-at-least-32-bytes"
    keeper, member, other = UserFactory.create_batch(3)
    space = SpaceFactory(author=keeper, meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
    session = SessionFactory(space=space, start=timezone.now() + timedelta(minutes=1), seats=4)
    session.attendees.add(keeper, member, other)
    presence = {}
    monkeypatch.setattr("totem.rooms.api.get_room_participants", lambda _: presence)
    monkeypatch.setattr("totem.rooms.services.get_room_participants", lambda _: presence)
    monkeypatch.setattr("totem.rooms.api.remove_participant", lambda *args, **kwargs: None)
    monkeypatch.setattr("totem.rooms.services.remove_participant", lambda *args, **kwargs: None)
    monkeypatch.setattr("totem.rooms.state_machine.publish_state", lambda *args: None)
    from django.urls import reverse

    base = reverse("mobile-api:join_room", kwargs={"session_slug": session.slug}).removesuffix("/join")
    return client, session, keeper, member, other, presence, base


def join(client: Client, base: str, user, **body):
    client.force_login(user)
    return client.post(f"{base}/join", query_params=body)


def decide(client, base: str, keeper, request_id: str, decision: str):
    client.force_login(keeper)
    return client.post(
        f"{base}/admission/decision",
        {"request_ids": [request_id], "decision": decision},
        content_type="application/json",
    )


def grants(token: str, settings):
    return api.TokenVerifier(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET).verify(token).video


@pytest.mark.django_db
def test_decision_route_accepts_bounded_selection_and_returns_empty_204(context, monkeypatch):
    client, session, keeper, member, _, _, base = context
    request_id = join(client, base, member).json()["admission"]["request_id"]
    applied = []
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions",
        lambda room_slug, policies: applied.append((room_slug, policies)) or set(),
    )
    client.force_login(keeper)

    response = client.post(
        f"{base}/admission/decision",
        {"request_ids": [request_id], "decision": "approve"},
        content_type="application/json",
    )

    assert response.status_code == 204
    assert response.content == b""
    assert applied == [(session.slug, {member.slug: True})]


@pytest.mark.django_db
def test_sync_returns_not_found_for_confirmed_absence(context, monkeypatch):
    client, session, keeper, _, _, _, base = context
    join(client, base, keeper)
    applied = []
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions",
        lambda room, policies: applied.append((room, policies)) or set(),
    )
    response = client.post(f"{base}/admission/sync")
    assert (response.status_code, response.json()["code"]) == (404, "not_found")
    assert applied == [(session.slug, {keeper.slug: True})]


@pytest.mark.django_db
@pytest.mark.parametrize("request_ids", [[], [str(uuid4()) for _ in range(51)]])
def test_decision_rejects_empty_or_oversized_selection(context, request_ids):
    client, _, keeper, _, _, _, base = context
    client.force_login(keeper)
    response = client.post(
        f"{base}/admission/decision",
        {"request_ids": request_ids, "decision": "approve"},
        content_type="application/json",
    )
    assert response.status_code == 422


@pytest.mark.django_db
def test_approval_is_durable_without_a_connection(context, monkeypatch, settings):
    client, session, keeper, member, _, presence, base = context
    calls = []

    def apply(room: str, policies: dict[str, bool | None]) -> set[str]:
        calls.extend((room, identity, admitted) for identity, admitted in policies.items())
        return {identity for identity in policies if identity in presence}

    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", apply)
    assert grants(join(client, base, keeper).json()["token"], settings).can_publish
    initial = join(client, base, member).json()
    waiting = grants(initial["token"], settings)
    assert not waiting.can_publish and not waiting.can_subscribe and not waiting.can_publish_data
    assert not waiting.room_admin and not waiting.can_update_own_metadata
    assert not session.joined.exists()
    assert decide(client, base, keeper, initial["admission"]["request_id"], "approve").status_code == 204
    assert calls == [(session.slug, member.slug, True)]
    assert not session.joined.exists()
    assert grants(join(client, base, member).json()["token"], settings).can_publish
    presence[member.slug] = api.ParticipantInfo(
        identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions(True)
    )
    assert client.get(f"{base}/admission/me").json()["state"] == "admitted"
    assert client.get(f"{base}/admission/me").status_code == 200
    assert not session.joined.exists()
    assert client.post(f"{base}/admission/sync?identity={member.slug}").status_code == 204
    assert list(session.joined.all()) == [member]


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["decline", "permanently_decline"])
def test_declined_request_can_be_restarted_without_request_id(context, decision, monkeypatch):
    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", lambda *args: set())
    client, session, keeper, member, _, _, base = context
    current = join(client, base, member).json()["admission"]["request_id"]
    assert decide(client, base, keeper, current, decision).status_code == 204
    assert decide(client, base, keeper, current, "approve").status_code == 409
    restarted = join(client, base, member)
    if decision == "permanently_decline":
        assert restarted.status_code == 403
        client.force_login(keeper)
        assert (
            client.post(
                f"{base}/admission/decision",
                {"request_ids": [current], "decision": "allow"},
                content_type="application/json",
            ).status_code
            == 204
        )
        restarted = join(client, base, member)
    assert restarted.status_code == 200
    new_id = restarted.json()["admission"]["request_id"]
    assert new_id != current
    retried = join(client, base, member)
    assert retried.status_code == 200
    assert retried.json()["admission"]["request_id"] == new_id
    assert decide(client, base, keeper, current, "approve").status_code == 409


@pytest.mark.django_db
@pytest.mark.parametrize("code, status", [("timeout", 504), ("unavailable", 503)])
def test_livekit_errors_preserve_decisions_and_removal_can_retry(context, monkeypatch, code, status):
    client, session, keeper, member, _, _, base = context
    current = join(client, base, member).json()["admission"]["request_id"]

    def fail(*args, **kwargs):
        raise LiveKitPermissionError(code, "try again")

    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", fail)
    response = decide(client, base, keeper, current, "approve")
    assert (response.status_code, response.json()["code"], response.json()["detail"]) == (status, "livekit_error", code)
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    assert client.post(f"{base}/admission/sync").status_code == status
    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", lambda _, policies: set(policies))
    assert client.post(f"{base}/admission/sync").status_code == 204
    client.force_login(keeper)
    monkeypatch.setattr("totem.rooms.services.remove_participant", fail)
    url = f"{base}/remove/{member.slug}"
    assert client.post(url).status_code == status
    assert join(client, base, member).json()["admission"]["state"] == "waiting"
    client.force_login(keeper)
    calls = []
    monkeypatch.setattr("totem.rooms.services.remove_participant", lambda *args, **kwargs: calls.append(args))
    assert client.post(url).status_code == 200
    assert len(calls) == 1


@pytest.mark.django_db
def test_expired_requests_are_not_actionable(context, monkeypatch):
    client, session, keeper, member, _, _, base = context
    current = join(client, base, member).json()["admission"]["request_id"]
    monkeypatch.setattr(timezone, "now", lambda: session.start + timedelta(minutes=21))
    client.force_login(keeper)
    assert client.get(f"{base}/admission").json()["waiting"] == []
    assert decide(client, base, keeper, current, "approve").status_code == 409
    assert join(client, base, member).status_code == 403
    assert client.get(f"{base}/admission/me").json()["reason"] == "expired"
    assert join(client, base, member).status_code == 403


@pytest.mark.django_db
def test_disabling_approval_admits_fifo_and_reserves_keeper_seat(context, monkeypatch):
    client, session, keeper, member, other, _, base = context
    session.seats = 2
    session.save(update_fields=["seats"])
    first = join(client, base, member).json()["admission"]["request_id"]
    second = join(client, base, other).json()["admission"]["request_id"]
    grants = []
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions",
        lambda room, policies: grants.extend(identity for identity, allowed in policies.items() if allowed),
    )
    client.force_login(keeper)
    result = client.patch(f"{base}/admission/settings?approval_required=false")
    assert result.status_code == 204
    assert result.content == b""
    assert grants == [member.slug]
    response = decide(client, base, keeper, second, "approve")
    assert (response.status_code, response.json()["code"]) == (409, "admission_full")
    assert client.patch(f"{base}/admission/settings?approval_required=true").status_code == 204
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    assert client.get(f"{base}/admission/me").json()["request_id"] == first


@pytest.mark.django_db
def test_auto_admission_does_not_override_explicit_revocation(context, monkeypatch):
    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", lambda *args: set())
    client, _, keeper, member, _, _, base = context
    client.force_login(keeper)
    assert client.patch(f"{base}/admission/settings?approval_required=false").status_code == 204
    initial = join(client, base, member).json()["admission"]
    assert initial["state"] == "admitted"
    client.force_login(keeper)
    assert (
        client.post(
            f"{base}/remove/{member.slug}",
            query_params={"request_id": initial["request_id"]},
        ).status_code
        == 200
    )
    waiting = join(client, base, member).json()["admission"]
    assert waiting["reason"] == "requires_reapproval"
    client.force_login(keeper)
    assert client.get(f"{base}/admission").json()["waiting"][0]["request_id"] == waiting["request_id"]
    assert (
        client.post(
            f"{base}/admission/decision",
            {"request_ids": [waiting["request_id"]], "decision": "approve"},
            content_type="application/json",
        ).status_code
        == 204
    )
    assert join(client, base, member).json()["admission"]["state"] == "admitted"


@pytest.mark.django_db
def test_cancel_closes_exact_request_and_is_private(context):
    client, _, keeper, member, other, _, base = context
    entry = join(client, base, member).json()["admission"]["request_id"]
    path = f"{base}/admission/entries/{entry}"
    client.force_login(other)
    assert client.delete(path).status_code == 409
    assert decide(client, base, other, entry, "approve").status_code == 403
    assert client.get(f"{base}/admission").status_code == 403
    assert client.post(f"{base}/admission/sync?identity={member.slug}").status_code == 403
    client.force_login(member)
    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 204
    assert decide(client, base, keeper, entry, "approve").status_code == 409
    restarted = join(client, base, member)
    assert restarted.status_code == 200
    assert restarted.json()["admission"]["request_id"] != entry
    assert client.delete(path).status_code == 409


@pytest.mark.django_db
@pytest.mark.parametrize("closed_field, reason", [("cancelled", "cancelled"), ("ended_at", "ended")])
def test_closed_sessions_deny_join_and_pending_approvals(context, closed_field, reason):
    client, session, keeper, member, _, _, base = context
    entry = join(client, base, member).json()["admission"]["request_id"]
    setattr(session, closed_field, True if closed_field == "cancelled" else timezone.now())
    session.save(update_fields=[closed_field])
    assert join(client, base, member).json()["detail"] == reason
    assert client.get(f"{base}/admission/me").json()["state"] == "closed"
    response = decide(client, base, keeper, entry, "approve")
    assert (response.status_code, response.json()["code"], response.json()["detail"]) == (403, "not_joinable", reason)


@pytest.mark.django_db
def test_role_only_access_is_not_durable_after_keeper_changes(context, monkeypatch, settings):
    client, session, keeper, member, _, _, base = context
    assert grants(join(client, base, keeper).json()["token"], settings).can_publish
    Room.objects.filter(session=session).update(keeper=member.slug)
    assert not grants(join(client, base, keeper).json()["token"], settings).can_publish
    assert client.get(f"{base}/admission").status_code == 403
    assert grants(join(client, base, member).json()["token"], settings).can_publish
    updates = []
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions",
        lambda room, policies: updates.extend(policies.items()) or set(policies),
    )
    assert client.post(f"{base}/admission/sync?identity={keeper.slug}").status_code == 204
    assert updates == [(keeper.slug, False)]


@pytest.mark.django_db
def test_connection_capacity_counts_unused_tokens_and_preserves_queue(context):
    client, session, keeper, member, _, presence, base = context
    from totem.rooms.livekit import WAITING_CONNECTION_LIMIT

    waiters = UserFactory.create_batch(WAITING_CONNECTION_LIMIT)
    session.attendees.add(*waiters)
    for waiter in waiters:
        assert join(client, base, waiter).status_code == 200
    assert not presence
    response = join(client, base, member)
    assert (response.status_code, response.json()["code"]) == (409, "waiting_full")
    assert client.get(f"{base}/admission/me").json()["state"] == "waiting"
    assert join(client, base, keeper).status_code == 200
    assert join(client, base, waiters[0]).status_code == 200


@pytest.mark.django_db(transaction=True)
def test_approval_does_not_apply_a_stale_grant_after_concurrent_removal(context, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db import connections

    from totem.rooms import services as room_services

    client, session, keeper, member, _, _, base = context
    request_id = join(client, base, member).json()["admission"]["request_id"]
    before_grant = Event()
    removed = Event()
    effects = []
    load_session = room_services.admission_session

    def wait_before_second_lock(slug, *, lock=False):
        if (
            lock
            and not before_grant.is_set()
            and session.admissions.filter(request_id=request_id, decision="admitted").exists()
        ):
            before_grant.set()
            assert removed.wait(5)
        return load_session(slug, lock=lock)

    monkeypatch.setattr(room_services, "admission_session", wait_before_second_lock)
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions", lambda *_: effects.append("grant") or set()
    )
    monkeypatch.setattr(room_services, "remove_participant", lambda *args, **kwargs: effects.append("remove"))

    def approve():
        try:
            return decide(Client(), base, keeper, request_id, "approve").status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        grant = pool.submit(approve)
        try:
            assert before_grant.wait(5)
            client.force_login(keeper)
            assert (
                client.post(f"{base}/remove/{member.slug}", query_params={"request_id": request_id}).status_code == 200
            )
        finally:
            removed.set()
        assert grant.result(timeout=5) == 409
    assert effects == ["remove"]
    assert join(client, base, member).json()["admission"]["state"] == "waiting"


@pytest.mark.django_db
def test_decision_retry_keeps_its_original_selection(context, monkeypatch):
    client, session, keeper, member, other, _, base = context
    captured = [join(client, base, user).json()["admission"]["request_id"] for user in (member, other)]
    selected = {"request_ids": captured, "decision": "approve"}

    def fail(*args):
        raise LiveKitPermissionError("timeout", "uncertain")

    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", fail)
    client.force_login(keeper)
    assert client.post(f"{base}/admission/decision", selected, content_type="application/json").status_code == 504
    newcomer = UserFactory()
    session.attendees.add(newcomer)
    new_request = join(client, base, newcomer).json()["admission"]["request_id"]
    calls = []
    monkeypatch.setattr(
        "totem.rooms.admission.apply_participant_permissions",
        lambda room, policies: calls.append((room, policies)) or set(),
    )
    client.force_login(keeper)
    result = client.post(f"{base}/admission/decision", selected, content_type="application/json")
    assert result.status_code == 204
    assert result.content == b""
    assert calls == [(session.slug, {member.slug: True, other.slug: True})]
    assert [entry["request_id"] for entry in client.get(f"{base}/admission").json()["waiting"]] == [new_request]


@pytest.mark.django_db
def test_waiting_connections_cannot_take_turns_and_ban_revokes_admission(context, monkeypatch):
    client, session, keeper, member, _, presence, base = context
    request_id = join(client, base, member).json()["admission"]["request_id"]
    for user, admitted in ((keeper, True), (member, False)):
        presence[user.slug] = api.ParticipantInfo(
            identity=user.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions(admitted)
        )
    monkeypatch.setattr("totem.rooms.api.publish_state", lambda *args: None)
    monkeypatch.setattr("totem.rooms.api.mute_all_participants", lambda *args, **kwargs: None)
    monkeypatch.setattr("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set())

    def event(event_type: str, version: int, **details):
        return client.post(
            f"{base}/event",
            {"event": {"type": event_type, **details}, "last_seen_version": version},
            content_type="application/json",
        )

    assert event("pass_stick", 0).status_code == 403
    assert client.post(f"{base}/admission/sync").status_code == 403
    client.force_login(keeper)
    started = event("start_room", 0).json()
    assert started["talking_order"] == [keeper.slug]
    assert not session.joined.filter(pk=member.pk).exists()
    assert decide(client, base, keeper, request_id, "approve").status_code == 204
    banned = event("ban_participant", started["version"], participant_slug=member.slug)
    assert banned.status_code == 200
    assert join(client, base, member).json()["code"] == "banned"
    client.force_login(keeper)
    assert event("unban_participant", banned.json()["version"], participant_slug=member.slug).status_code == 200
    assert join(client, base, member).json()["admission"]["state"] == "waiting"
