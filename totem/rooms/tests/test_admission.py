from datetime import timedelta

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
    monkeypatch.setattr("totem.rooms.api.remove_participant", lambda *args, **kwargs: None)
    monkeypatch.setattr("totem.rooms.state_machine.publish_state", lambda *args: None)
    from django.urls import reverse

    base = reverse("mobile-api:join_room", kwargs={"session_slug": session.slug}).removesuffix("/join")
    return client, session, keeper, member, other, presence, base


def join(client: Client, base: str, user, **body):
    client.force_login(user)
    return client.post(f"{base}/join", query_params=body)


def decide(client: Client, base: str, keeper, request_id: str, decision: str):
    client.force_login(keeper)
    return client.post(
        f"{base}/admission/entries/{request_id}/decision", {"decision": decision}, content_type="application/json"
    )


def grants(token: str, settings):
    return api.TokenVerifier(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET).verify(token).video


@pytest.mark.django_db
def test_approval_is_durable_without_a_connection(context, monkeypatch, settings):
    client, session, keeper, member, _, presence, base = context
    calls = []

    def update(room: str, identity: str, *, admitted: bool):
        calls.append((room, identity, admitted))
        return identity in presence

    monkeypatch.setattr("totem.rooms.api.update_participant_permissions", update)
    assert grants(join(client, base, keeper).json()["token"], settings).can_publish
    initial = join(client, base, member).json()
    waiting = grants(initial["token"], settings)
    assert not waiting.can_publish and not waiting.can_subscribe and not waiting.can_publish_data
    assert not waiting.room_admin and not waiting.can_update_own_metadata
    assert not session.joined.exists()
    assert decide(client, base, keeper, initial["admission"]["request_id"], "approve").status_code == 200
    assert calls == [(session.slug, member.slug, True)]
    assert not session.joined.exists()
    assert grants(join(client, base, member).json()["token"], settings).can_publish
    presence[member.slug] = api.ParticipantInfo(
        identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions(True)
    )
    assert client.get(f"{base}/admission/me").json()["state"] == "admitted"
    assert client.get(f"{base}/admission/me").status_code == 200
    assert not session.joined.exists()
    assert client.post(f"{base}/admission/sync", {}, content_type="application/json").status_code == 200
    assert list(session.joined.all()) == [member]


@pytest.mark.django_db
@pytest.mark.parametrize("decision", ["decline", "permanently_decline"])
def test_decline_does_not_reopen_on_retry(context, decision):
    client, session, keeper, member, _, _, base = context
    current = join(client, base, member).json()["admission"]["request_id"]
    assert decide(client, base, keeper, current, decision).status_code == 200
    assert decide(client, base, keeper, current, "approve").status_code == 409
    assert join(client, base, member).status_code == (403 if decision == "permanently_decline" else 409)
    if decision == "permanently_decline":
        client.force_login(keeper)
        assert (
            client.post(
                f"{base}/admission/{member.slug}/allow", {"request_id": current}, content_type="application/json"
            ).status_code
            == 200
        )
    new_id = join(client, base, member, restart_after=current).json()["admission"]["request_id"]
    assert new_id != current
    assert join(client, base, member, restart_after=current).status_code == 409
    assert decide(client, base, keeper, current, "approve").status_code == 409


@pytest.mark.django_db
@pytest.mark.parametrize("code, status", [("timeout", 504), ("unavailable", 503)])
def test_livekit_errors_preserve_decisions_and_removal_can_retry(context, monkeypatch, code, status):
    client, session, keeper, member, _, _, base = context
    current = join(client, base, member).json()["admission"]["request_id"]

    def fail(*args, **kwargs):
        raise LiveKitPermissionError(code, "try again")

    monkeypatch.setattr("totem.rooms.api.update_participant_permissions", fail)
    assert decide(client, base, keeper, current, "approve").status_code == status
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    client.force_login(keeper)
    monkeypatch.setattr("totem.rooms.api.remove_participant", fail)
    url = f"{base}/remove/{member.slug}"
    assert client.post(url).status_code == status
    assert join(client, base, member).status_code == 409
    client.force_login(keeper)
    calls = []
    monkeypatch.setattr("totem.rooms.api.remove_participant", lambda *args, **kwargs: calls.append(args))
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
    assert join(client, base, member, restart_after=current).status_code == 403


@pytest.mark.django_db
def test_disabling_approval_admits_fifo_and_reserves_keeper_seat(context, monkeypatch):
    client, session, keeper, member, other, _, base = context
    session.seats = 2
    session.save(update_fields=["seats"])
    first = join(client, base, member).json()["admission"]["request_id"]
    second = join(client, base, other).json()["admission"]["request_id"]
    grants = []
    monkeypatch.setattr(
        "totem.rooms.api.update_participants_permissions",
        lambda room, identities: grants.extend(identities),
    )
    client.force_login(keeper)
    result = client.patch(f"{base}/admission/settings", {"approval_required": False}, content_type="application/json")
    assert result.status_code == 200
    assert set(result.json()["admitted"]) == {keeper.slug, member.slug}
    assert result.json()["waiting"][0]["request_id"] == second
    assert grants == [member.slug]
    assert decide(client, base, keeper, second, "approve").json()["code"] == "admission_full"
    assert (
        client.patch(
            f"{base}/admission/settings", {"approval_required": True}, content_type="application/json"
        ).status_code
        == 200
    )
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    assert client.get(f"{base}/admission/me").json()["request_id"] == first


@pytest.mark.django_db
def test_auto_admission_does_not_override_explicit_revocation(context, monkeypatch):
    monkeypatch.setattr("totem.rooms.api.update_participants_permissions", lambda *args: None)
    client, _, keeper, member, _, _, base = context
    client.force_login(keeper)
    assert (
        client.patch(
            f"{base}/admission/settings", {"approval_required": False}, content_type="application/json"
        ).status_code
        == 200
    )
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
    waiting = join(client, base, member, restart_after=initial["request_id"]).json()["admission"]
    assert waiting["reason"] == "requires_reapproval"
    client.force_login(keeper)
    assert client.get(f"{base}/admission").json()["waiting"][0]["request_id"] == waiting["request_id"]
    assert (
        client.post(
            f"{base}/admission/admit-all", {"request_ids": [waiting["request_id"]]}, content_type="application/json"
        ).status_code
        == 200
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
    assert (
        client.post(f"{base}/admission/sync", {"identity": member.slug}, content_type="application/json").status_code
        == 403
    )
    client.force_login(member)
    assert client.delete(path).json()["reason"] == "cancelled"
    assert client.delete(path).json()["reason"] == "cancelled"
    assert decide(client, base, keeper, entry, "approve").status_code == 409
    assert join(client, base, member).status_code == 409
    assert join(client, base, member, restart_after=entry).json()["admission"]["request_id"] != entry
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
    assert (response.status_code, response.json()["code"]) == (403, reason)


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
        "totem.rooms.api.update_participant_permissions",
        lambda room, slug, *, admitted: updates.append((slug, admitted)),
    )
    assert (
        client.post(f"{base}/admission/sync", {"identity": keeper.slug}, content_type="application/json").status_code
        == 200
    )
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

    from totem.rooms import api as room_api

    client, session, keeper, member, _, _, base = context
    request_id = join(client, base, member).json()["admission"]["request_id"]
    before_grant = Event()
    removed = Event()
    effects = []
    load_session = room_api._admission_session

    def wait_before_second_lock(slug, *, lock=False):
        if (
            lock
            and not before_grant.is_set()
            and session.admissions.filter(request_id=request_id, decision="admitted").exists()
        ):
            before_grant.set()
            assert removed.wait(5)
        return load_session(slug, lock=lock)

    monkeypatch.setattr(room_api, "_admission_session", wait_before_second_lock)
    monkeypatch.setattr(room_api, "update_participant_permissions", lambda *args, **kwargs: effects.append("grant"))
    monkeypatch.setattr(room_api, "remove_participant", lambda *args, **kwargs: effects.append("remove"))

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
    assert join(client, base, member, restart_after=request_id).json()["admission"]["state"] == "waiting"


@pytest.mark.django_db
def test_admit_all_retry_keeps_its_original_selection(context, monkeypatch):
    client, session, keeper, member, other, _, base = context
    first = join(client, base, member).json()["admission"]["request_id"]
    client.force_login(keeper)

    def fail(*args):
        raise LiveKitPermissionError("timeout", "uncertain")

    monkeypatch.setattr("totem.rooms.api.update_participants_permissions", fail)
    selected = {"request_ids": [first]}
    assert client.post(f"{base}/admission/admit-all", selected, content_type="application/json").status_code == 504
    second = join(client, base, other).json()["admission"]["request_id"]
    calls = []
    monkeypatch.setattr(
        "totem.rooms.api.update_participants_permissions", lambda _, identities: calls.extend(identities)
    )
    client.force_login(keeper)
    result = client.post(f"{base}/admission/admit-all", selected, content_type="application/json")
    assert result.status_code == 200
    assert calls == [member.slug]
    assert [entry["request_id"] for entry in result.json()["waiting"]] == [second]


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
    monkeypatch.setattr("totem.rooms.api.update_participant_permissions", lambda *args, **kwargs: True)

    def event(event_type: str, version: int, **details):
        return client.post(
            f"{base}/event",
            {"event": {"type": event_type, **details}, "last_seen_version": version},
            content_type="application/json",
        )

    assert event("pass_stick", 0).status_code == 403
    assert client.post(f"{base}/admission/sync", {}, content_type="application/json").status_code == 403
    client.force_login(keeper)
    started = event("start_room", 0).json()
    assert started["talking_order"] == [keeper.slug]
    assert not session.joined.filter(pk=member.pk).exists()
    assert decide(client, base, keeper, request_id, "approve").status_code == 200
    banned = event("ban_participant", started["version"], participant_slug=member.slug)
    assert banned.status_code == 200
    assert join(client, base, member).json()["code"] == "banned"
    client.force_login(keeper)
    assert event("unban_participant", banned.json()["version"], participant_slug=member.slug).status_code == 200
    assert join(client, base, member).status_code == 409
    assert join(client, base, member, restart_after=request_id).json()["admission"]["state"] == "waiting"
