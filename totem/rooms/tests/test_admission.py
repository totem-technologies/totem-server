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
    monkeypatch.setattr("totem.rooms.admission.services.get_room_participants", lambda _: presence)
    monkeypatch.setattr("totem.rooms.admission.services.remove_participant", lambda *args: False)
    monkeypatch.setattr("totem.rooms.state_machine.publish_state", lambda *args: None)
    from django.urls import reverse

    base = reverse("mobile-api:join_room", kwargs={"session_slug": session.slug}).removesuffix("/join")
    return client, session, keeper, member, other, presence, base


def join(client: Client, base: str, user, **body):
    client.force_login(user)
    return client.post(f"{base}/join", body, content_type="application/json")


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

    monkeypatch.setattr("totem.rooms.admission.services.update_participant_permissions", update)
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

    monkeypatch.setattr("totem.rooms.admission.services.update_participant_permissions", fail)
    assert decide(client, base, keeper, current, "approve").status_code == status
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    client.force_login(keeper)
    monkeypatch.setattr("totem.rooms.admission.services.remove_participant", fail)
    url = f"{base}/remove/{member.slug}"
    assert client.post(url).status_code == status
    assert join(client, base, member).status_code == 409
    client.force_login(keeper)
    calls = []
    monkeypatch.setattr("totem.rooms.admission.services.remove_participant", lambda *args: calls.append(args))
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
    assert join(client, base, member).status_code == 409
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
        "totem.rooms.admission.services.update_participants_permissions",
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
def test_auto_admission_does_not_override_explicit_revocation(context):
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
    assert client.post(f"{base}/admission/admit-all").status_code == 200
    assert join(client, base, member).json()["admission"]["state"] == "waiting"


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
    assert join(client, base, member).json()["code"] == reason
    assert client.get(f"{base}/admission/me").json()["state"] == "closed"
    response = decide(client, base, keeper, entry, "approve")
    assert (response.status_code, response.json()["code"]) == (403, reason)


@pytest.mark.django_db
def test_reassignment_rechecks_permissions_for_both_identities(context, monkeypatch):
    client, session, keeper, member, _, _, base = context
    join(client, base, keeper)
    waiting = join(client, base, member).json()["admission"]["request_id"]
    effects = []
    monkeypatch.setattr(
        "totem.rooms.admission.services.remove_participant",
        lambda room, identity, reason: effects.append((identity, False)),
    )

    def apply(room, identity, *, admitted):
        effects.append((identity, admitted))
        return True

    monkeypatch.setattr("totem.rooms.admission.services.update_participant_permissions", apply)
    client.force_login(keeper)
    result = client.patch(f"{base}/keeper", {"identity": member.slug}, content_type="application/json")
    assert result.status_code == 200
    assert effects == [(keeper.slug, False), (member.slug, True)]
    assert Room.objects.get(session=session).keeper == member.slug
    assert client.get(f"{base}/admission").status_code == 403
    former = client.get(f"{base}/admission/me").json()
    assert former["reason"] == "revoked"
    assert join(client, base, keeper, restart_after=former["request_id"]).json()["admission"]["state"] == "waiting"
    assert join(client, base, member).json()["admission"]["state"] == "admitted"
    assert decide(client, base, member, waiting, "approve").status_code == 409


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
    from uuid import UUID

    from django.db import connections

    from totem.rooms.admission import services
    from totem.rooms.admission.schemas import AdmissionError
    from totem.rooms.schemas import RemoveReason

    client, session, keeper, member, _, _, base = context
    request_id = UUID(join(client, base, member).json()["admission"]["request_id"])
    committed = Event()
    removed = Event()
    effects = []
    apply_current_permissions = services.apply_current_permissions

    def apply_after_removal(*args, **kwargs):
        if kwargs.get("expected_admitted") is True:
            committed.set()
            assert removed.wait(5)
        return apply_current_permissions(*args, **kwargs)

    monkeypatch.setattr(services, "apply_current_permissions", apply_after_removal)
    monkeypatch.setattr(services, "update_participant_permissions", lambda *args, **kwargs: effects.append("grant"))
    monkeypatch.setattr(services, "remove_participant", lambda *args: effects.append("remove"))

    def approve():
        try:
            services.approve_participant(session.slug, keeper, request_id)
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        grant = pool.submit(approve)
        try:
            assert committed.wait(5)
            services.remove_member(session.slug, keeper, member.slug, RemoveReason.REMOVE, request_id)
        finally:
            removed.set()
        with pytest.raises(AdmissionError) as error:
            grant.result(timeout=5)
    assert error.value.code == "decision_changed"
    assert effects == ["remove"]
    assert join(client, base, member, restart_after=str(request_id)).json()["admission"]["state"] == "waiting"


@pytest.mark.django_db
def test_room_end_can_retry_livekit_deletion_after_a_timeout(context, monkeypatch):
    client, session, keeper, member, _, _, base = context
    join(client, base, keeper)
    join(client, base, member)
    client.force_login(keeper)
    monkeypatch.setattr("totem.rooms.api.get_room_participants", lambda _: {})
    monkeypatch.setattr("totem.rooms.api.publish_state", lambda *args: None)

    def timeout(room_name: str) -> None:
        raise LiveKitPermissionError("timeout", "uncertain")

    monkeypatch.setattr("totem.rooms.admission.services.delete_room", timeout)
    event = {"event": {"type": "end_room", "reason": "keeper_ended"}, "last_seen_version": 0}
    assert client.post(f"{base}/event", event, content_type="application/json").status_code == 504
    session.refresh_from_db()
    assert session.ended_at is not None
    assert join(client, base, member).json()["code"] == "ended"
    client.force_login(keeper)
    deleted = []
    monkeypatch.setattr("totem.rooms.admission.services.delete_room", deleted.append)
    assert client.post(f"{base}/event", event, content_type="application/json").json()["status"] == "ended"
    assert deleted == [session.slug]
