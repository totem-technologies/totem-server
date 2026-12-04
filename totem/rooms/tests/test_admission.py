from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, Mock, call, patch

import pytest
from django.test import Client
from django.utils import timezone
from livekit import api

from totem.api.auth import generate_jwt_token
from totem.rooms.admission import admission_for
from totem.rooms.livekit import LiveKitPermissionError, desired_permissions
from totem.rooms.models import AdmissionEvent, Room, SessionAdmission
from totem.rooms.schemas import AdmissionAction
from totem.spaces.models import Space
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.models import User
from totem.users.tests.factories import UserFactory


def _authenticate(client: Client, user: User) -> None:
    client.defaults["HTTP_AUTHORIZATION"] = f"Bearer {generate_jwt_token(user)}"


def join(client: Client, base: str, user: User, **body):
    _authenticate(client, user)
    response = client.post(f"{base}/join", query_params=body)
    if response.status_code == 200:
        admission = client.get(f"{base}/admission/me").json()
        payload = response.json()
        response.json = lambda: {**payload, "admission": admission}
    return response


def decide(client: Client, base: str, keeper: User, event_id: int, decision: AdmissionAction):
    _authenticate(client, keeper)
    return client.post(
        f"{base}/admission/decision",
        {"event_ids": [event_id], "decision": decision},
        content_type="application/json",
    )


def grants(token: str, settings):
    return api.TokenVerifier(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET).verify(token).video


def joined_users(session):
    return list(
        User.objects.filter(session_admissions__session=session, session_admissions__event=AdmissionEvent.JOINED)
    )


def has_joined(session, user: User) -> bool:
    return SessionAdmission.objects.filter(session=session, user=user, event=AdmissionEvent.JOINED).exists()


@pytest.mark.django_db
class TestAdmission:
    @pytest.fixture(autouse=True)
    def setup(self, client_with_user: tuple[Client, User], settings):
        settings.LIVEKIT_API_KEY = "test-key"
        settings.LIVEKIT_API_SECRET = "test-secret-with-at-least-32-bytes"
        client, member = client_with_user
        keeper, other = UserFactory.create_batch(2)
        space = SpaceFactory(author=keeper, meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session = SessionFactory(space=space, start=timezone.now() + timedelta(minutes=1), seats=4)
        session.attendees.add(keeper, member, other)
        presence = {}

        def sync_permission(room: str, identity: str, *, admission_state: str):
            participant = presence.get(identity)
            if participant is None:
                return None
            participant = api.ParticipantInfo(
                identity=identity, state=participant.state, permission=desired_permissions(admission_state)
            )
            presence[identity] = participant
            return participant

        from django.urls import reverse

        base = reverse("mobile-api:join_room", kwargs={"session_slug": session.slug}).removesuffix("/join")
        self.client = client
        self.session = session
        self.keeper = keeper
        self.member = member
        self.other = other
        self.presence = presence
        self.base = base
        with (
            patch("totem.rooms.api.get_room_participants", lambda _: presence),
            patch("totem.rooms.admission.get_room_participants", lambda _: presence),
            patch("totem.rooms.api.sync_participant_permissions", sync_permission),
            patch("totem.rooms.api.remove_participant", lambda *args, **kwargs: None),
            patch("totem.rooms.admission.remove_participant", lambda *args, **kwargs: None),
            patch("totem.rooms.api.publish_latest_state", lambda *args: None),
            patch("totem.rooms.state_machine.publish_state", lambda *args: None),
        ):
            yield

    def test_admitted_slugs_excludes_ineligible_users_and_preserves_durable_admissions(self):
        from totem.rooms.admission import admitted_slugs
        from totem.rooms.models import RoomStatus

        keeper, member, session = self.keeper, self.member, self.session
        room = Room.objects.get_or_create_for_session(session)
        banned, inactive, withdrawn, absent = UserFactory.create_batch(4)
        session.attendees.add(banned, inactive, withdrawn)
        session.attendees.remove(withdrawn)
        inactive.is_active = False
        inactive.save(update_fields=["is_active"])
        room.banned_participants = [banned.slug]
        room.save(update_fields=["banned_participants"])
        for user in (member, banned, inactive, withdrawn, absent):
            SessionAdmission.objects.create(session=session, user=user, event=AdmissionEvent.ADMITTED)

        # Member has a durable admission despite having no current LiveKit connection.
        assert self.presence == {}
        assert admitted_slugs(session) == {keeper.slug, member.slug}
        _authenticate(self.client, keeper)
        response = self.client.get(f"{self.base}/admission")
        assert response.status_code == 200

        room.status = RoomStatus.ENDED
        room.save(update_fields=["status"])
        assert admitted_slugs(session) == set()

    def test_decision_route_accepts_bounded_selection_and_returns_empty_204(self):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        applied = Mock(return_value=set())
        with patch("totem.rooms.admission.apply_participant_permissions", applied):
            _authenticate(client, keeper)

            response = client.post(
                f"{base}/admission/decision",
                {"event_ids": [request_id], "decision": "approve"},
                content_type="application/json",
            )

            assert response.status_code == 204
            assert response.content == b""
            applied.assert_called_once()
            assert applied.call_args.args[0] == session.slug
            assert applied.call_args.args[1][member.slug] == "admitted"

    @pytest.mark.parametrize(
        "state, expected_status",
        [(api.ParticipantInfo.ACTIVE, 204), (api.ParticipantInfo.JOINED, 409), (api.ParticipantInfo.DISCONNECTED, 404)],
    )
    def test_self_sync_requires_active_participant(self, state: int, expected_status: int):
        client, keeper, base = self.client, self.keeper, self.base
        assert join(client, base, keeper).status_code == 200
        info = api.ParticipantInfo(identity=keeper.slug, state=state, permission=desired_permissions("admitted"))
        self.presence[keeper.slug] = info
        response = client.post(f"{base}/admission/sync")
        assert response.status_code == expected_status
        assert SessionAdmission.objects.filter(
            session=self.session, user=keeper, event=AdmissionEvent.JOINED
        ).exists() == (state == api.ParticipantInfo.ACTIVE)

        if state == api.ParticipantInfo.JOINED:
            assert response.json()["code"] == "invalid_transition"
            assert response.json()["detail"] == "participant_connecting"
        if state == api.ParticipantInfo.ACTIVE:
            assert client.post(f"{base}/admission/sync").status_code == 204
            assert (
                SessionAdmission.objects.filter(session=self.session, user=keeper, event=AdmissionEvent.JOINED).count()
                == 1
            )

    def test_active_authorized_sync_records_joined_once_and_tracks_analytics_once(
        self, django_capture_on_commit_callbacks
    ):
        client, keeper, base = self.client, self.keeper, self.base
        assert join(client, base, keeper).status_code == 200
        self.presence[keeper.slug] = api.ParticipantInfo(
            identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
        )

        with (
            patch("totem.rooms.api.analytics.event_joined") as event_joined,
            django_capture_on_commit_callbacks(execute=True),
        ):
            assert client.post(f"{base}/admission/sync").status_code == 204
            assert client.post(f"{base}/admission/sync").status_code == 204

        assert (
            SessionAdmission.objects.filter(session=self.session, user=keeper, event=AdmissionEvent.JOINED).count() == 1
        )
        assert list(self.session.joined.all()) == [keeper]
        assert list(
            SessionAdmission.objects.filter(session=self.session, user=keeper).values_list("event", flat=True)
        ) == [AdmissionEvent.JOINED]
        event_joined.assert_called_once_with(keeper, self.session)

    def test_keeper_self_sync_uses_single_participant_lookup(self):
        from totem.rooms.livekit import sync_participant_permissions

        client, keeper, base = self.client, self.keeper, self.base
        assert join(client, base, keeper).status_code == 200
        participant = api.ParticipantInfo(
            identity=keeper.slug,
            state=api.ParticipantInfo.ACTIVE,
            permission=desired_permissions("admitted"),
            attributes={"totem.admission.state": "admitted"},
        )
        lkapi = MagicMock()
        lkapi.__aenter__ = AsyncMock(return_value=lkapi)
        lkapi.__aexit__ = AsyncMock(return_value=False)
        lkapi.room.get_participant = AsyncMock(return_value=participant)
        lkapi.room.update_participant = AsyncMock()
        lkapi.room.list_participants = AsyncMock()
        with (
            patch("totem.rooms.livekit._get_api", lambda: lkapi),
            patch("totem.rooms.api.sync_participant_permissions", sync_participant_permissions),
        ):
            assert client.post(f"{base}/admission/sync").status_code == 204
            lkapi.room.get_participant.assert_awaited_once()
            lkapi.room.update_participant.assert_not_awaited()
            lkapi.room.list_participants.assert_not_awaited()
            assert SessionAdmission.objects.filter(
                session=self.session, user=keeper, event=AdmissionEvent.JOINED
            ).exists()

    @pytest.mark.django_db(transaction=True)
    def test_state_publication_failure_does_not_undo_verified_entry(self, caplog):
        from totem.rooms.livekit import publish_state
        from totem.rooms.models import RoomEventLog

        client, keeper, base = self.client, self.keeper, self.base
        assert join(client, base, keeper).status_code == 200
        self.presence[keeper.slug] = api.ParticipantInfo(
            identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
        )
        with (
            patch("totem.rooms.state_machine.publish_state", publish_state),
            patch("totem.rooms.livekit._get_api", Mock(side_effect=OSError("offline"))),
            patch("totem.rooms.api.analytics.event_joined", Mock()),
        ):
            response = client.post(f"{base}/admission/sync")

            assert response.status_code == 204
            assert SessionAdmission.objects.filter(
                session=self.session, user=keeper, event=AdmissionEvent.JOINED
            ).exists()
            room = Room.objects.get(session=self.session)
            assert room.state_version == 1
            assert RoomEventLog.objects.filter(room=room, version=1, event_type="join").exists()
            state = client.get(f"{base}/state")
            assert state.status_code == 200
            assert state.json()["version"] == 1
            assert state.json()["talking_order"] == [keeper.slug]
            assert f"Failed to publish room state for session {self.session.slug}" in caplog.text

    def test_self_sync_rejects_unconfirmed_permissions(self):
        client, keeper, base = self.client, self.keeper, self.base
        assert join(client, base, keeper).status_code == 200
        participant = api.ParticipantInfo(
            identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )
        with patch("totem.rooms.api.sync_participant_permissions", lambda *args, **kwargs: participant):
            response = client.post(f"{base}/admission/sync")
            assert (response.status_code, response.json()["code"]) == (503, "livekit_error")
            assert not SessionAdmission.objects.filter(
                session=self.session, user=keeper, event=AdmissionEvent.JOINED
            ).exists()

    def test_sync_returns_not_found_for_confirmed_absence(self):
        client = self.client
        keeper = self.keeper
        base = self.base
        join(client, base, keeper)
        response = client.post(f"{base}/admission/sync")
        assert (response.status_code, response.json()["code"]) == (404, "not_found")

    @pytest.mark.parametrize("event_ids", [[], list(range(1, 52))])
    def test_decision_rejects_empty_or_oversized_selection(self, event_ids):
        client = self.client
        keeper = self.keeper
        base = self.base
        _authenticate(client, keeper)
        response = client.post(
            f"{base}/admission/decision",
            {"event_ids": event_ids, "decision": "approve"},
            content_type="application/json",
        )
        assert response.status_code == 422

    def test_approval_is_durable_without_a_connection(self, settings):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        presence = self.presence
        base = self.base
        apply = Mock(side_effect=lambda room, policies: {identity for identity in policies if identity in presence})
        with patch("totem.rooms.admission.apply_participant_permissions", apply):
            assert grants(join(client, base, keeper).json()["token"], settings).can_publish
            initial = join(client, base, member).json()
            waiting = grants(initial["token"], settings)
            assert not waiting.can_publish and not waiting.can_subscribe and not waiting.can_publish_data
            assert not waiting.room_admin and not waiting.can_update_own_metadata
            assert not SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).exists()
            assert (
                decide(client, base, keeper, initial["admission"]["event_id"], AdmissionAction.APPROVE).status_code
                == 204
            )
            assert apply.call_args.args[0] == session.slug
            assert apply.call_args.args[1][member.slug] == "admitted"
            assert not SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).exists()
            with patch.object(timezone, "now", lambda: session.start + timedelta(minutes=21)):
                assert not session.can_join(member)
                assert join(client, base, member).status_code == 403
                presence[member.slug] = api.ParticipantInfo(
                    identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
                )
                assert client.get(f"{base}/admission/me").json()["state"] == "admitted"
                assert client.get(f"{base}/admission/me").status_code == 200
                assert not SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).exists()
                assert client.post(f"{base}/admission/sync?identity={member.slug}").status_code == 204
                assert joined_users(session) == [member]

    def test_temporary_decline_removes_before_retry_and_fences_stale_request(self, django_capture_on_commit_callbacks):
        from totem.rooms import admission
        from totem.rooms.schemas import RemoveReason, TransitionError

        client, keeper, member, base = self.client, self.keeper, self.member, self.base
        presence = self.presence
        request_id = join(client, base, member).json()["admission"]["event_id"]
        presence[member.slug] = api.ParticipantInfo(
            identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )
        effects = []

        def remove(room, identity, *, admission_state):
            effects.append(("remove", room, identity, admission_state))
            presence.pop(identity, None)

        publish = Mock(side_effect=lambda room: effects.append(("notify", room)))
        with (
            patch("totem.rooms.admission.remove_participant", remove),
            patch("totem.rooms.admission._publish_admission_invalidation", publish),
            django_capture_on_commit_callbacks(execute=True),
        ):
            response = decide(client, base, keeper, request_id, AdmissionAction.DECLINE)

        assert response.status_code == 204, response.json()
        entry = admission.admission_for(self.session, member)
        assert entry.action.event == AdmissionEvent.DECLINED
        assert entry.decision == ""
        assert [effect[0] for effect in effects] == ["remove", "notify"]
        assert effects[0][3] == "declined"
        assert member.slug not in presence
        _authenticate(client, member)
        assert client.get(f"{base}/admission/me").json()["state"] == "declined"
        _authenticate(client, keeper)

        assert decide(client, base, keeper, request_id, AdmissionAction.DECLINE).status_code == 409
        restarted = join(client, base, member)
        assert restarted.status_code == 200
        assert restarted.json()["is_already_present"] is False
        new_request_id = restarted.json()["admission"]["event_id"]
        assert new_request_id != request_id

        with pytest.raises(TransitionError):
            admission.remove_revoked(self.session.slug, keeper, member.slug, RemoveReason.REMOVE, request_id)
        assert [effect[0] for effect in effects] == ["remove", "notify"]

    def test_temporary_decline_livekit_failure_keeps_decline_and_returns_error(self):
        from totem.rooms.admission import admission_for

        request_id = join(self.client, self.base, self.member).json()["admission"]["event_id"]

        def fail(*args, **kwargs):
            raise LiveKitPermissionError("unavailable", "try again")

        with patch("totem.rooms.admission.remove_participant", fail):
            response = decide(self.client, self.base, self.keeper, request_id, AdmissionAction.DECLINE)

        assert (response.status_code, response.json()["code"], response.json()["detail"]) == (
            503,
            "livekit_error",
            "unavailable",
        )
        entry = admission_for(self.session, self.member)
        assert entry.action.event == AdmissionEvent.DECLINED
        assert entry.decision == ""

    @pytest.mark.parametrize("decision", [AdmissionAction.DECLINE, AdmissionAction.PERMANENTLY_DECLINE])
    def test_declined_request_can_be_restarted_without_request_id(self, decision: AdmissionAction):
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            client = self.client
            keeper = self.keeper
            member = self.member
            base = self.base
            current = join(client, base, member).json()["admission"]["event_id"]
            assert decide(client, base, keeper, current, decision).status_code == 204
            assert decide(client, base, keeper, current, AdmissionAction.APPROVE).status_code == 409
        restarted = join(client, base, member)
        if decision == AdmissionAction.PERMANENTLY_DECLINE:
            assert restarted.status_code == 403
            assert restarted.json()["code"] == "permanently_declined"
            assert "token" not in restarted.json()
            _authenticate(client, member)
            blocked_event_id = client.get(f"{base}/admission/me").json()["event_id"]
            _authenticate(client, keeper)
            with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
                assert (
                    client.post(
                        f"{base}/admission/decision",
                        {"event_ids": [blocked_event_id], "decision": "allow"},
                        content_type="application/json",
                    ).status_code
                    == 204
                )
            restarted = join(client, base, member)
        assert restarted.status_code == 200
        new_id = restarted.json()["admission"]["event_id"]
        assert new_id != current
        retried = join(client, base, member)
        assert retried.status_code == 200
        assert retried.json()["admission"]["event_id"] == new_id
        assert decide(client, base, keeper, current, AdmissionAction.APPROVE).status_code == 409
        events = list(
            SessionAdmission.objects.filter(session=self.session, user=member)
            .order_by("date_created", "pk")
            .values_list("event", "pk")
        )
        expected_events = (
            [AdmissionEvent.REQUESTED, AdmissionEvent.BLOCKED, AdmissionEvent.ALLOWED, AdmissionEvent.REQUESTED]
            if decision == AdmissionAction.PERMANENTLY_DECLINE
            else [AdmissionEvent.REQUESTED, AdmissionEvent.DECLINED, AdmissionEvent.REQUESTED]
        )
        assert [event for event, _ in events] == expected_events
        requested_ids = [pk for event, pk in events if event == AdmissionEvent.REQUESTED]
        assert requested_ids == [current, new_id]

    @pytest.mark.parametrize("code, status", [("timeout", 504), ("unavailable", 503)])
    def test_livekit_errors_preserve_decisions_and_removal_can_retry(self, code, status):
        client = self.client
        keeper = self.keeper
        member = self.member
        base = self.base
        current = join(client, base, member).json()["admission"]["event_id"]

        def fail(*args, **kwargs):
            raise LiveKitPermissionError(code, "try again")

        with patch("totem.rooms.admission.apply_participant_permissions", fail):
            response = decide(client, base, keeper, current, AdmissionAction.APPROVE)
        assert (response.status_code, response.json()["code"], response.json()["detail"]) == (
            status,
            "livekit_error",
            code,
        )
        assert join(client, base, member).json()["admission"]["state"] == "admitted"
        presence = self.presence
        presence[member.slug] = api.ParticipantInfo(
            identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )
        sync = Mock(
            side_effect=[
                LiveKitPermissionError(code, "try again"),
                api.ParticipantInfo(
                    identity=member.slug,
                    state=api.ParticipantInfo.ACTIVE,
                    permission=desired_permissions("admitted"),
                ),
            ]
        )
        with patch("totem.rooms.api.sync_participant_permissions", sync):
            assert client.post(f"{base}/admission/sync").status_code == status
            assert client.post(f"{base}/admission/sync").status_code == 204
        assert len(sync.call_args_list) == 2

        assert all(call.kwargs["admission_state"] == "admitted" for call in sync.call_args_list)
        _authenticate(client, keeper)
        url = f"{base}/remove/{member.slug}"
        with patch("totem.rooms.admission.remove_participant", fail):
            assert client.post(url).status_code == status
        assert join(client, base, member).json()["admission"]["state"] == "waiting"
        _authenticate(client, keeper)
        remove = Mock()
        with patch("totem.rooms.admission.remove_participant", remove):
            assert client.post(url).status_code == 200
        remove.assert_called_once()

    def test_absent_connection_does_not_revoke_admission(self):
        client, member, keeper, base = self.client, self.member, self.keeper, self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        with patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())):
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
        _authenticate(client, member)

        response = client.post(f"{base}/admission/sync")

        assert response.status_code == 404
        assert client.get(f"{base}/admission/me").json()["state"] == "admitted"
        assert join(client, base, member).json()["admission"]["state"] == "admitted"

    def test_waiting_request_can_be_approved_after_join_window(self) -> None:
        client = self.client
        session = self.session
        member = self.member
        keeper = self.keeper
        base = self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        self.presence[member.slug] = api.ParticipantInfo(
            identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )
        apply = Mock(return_value={member.slug})
        with (
            patch("totem.rooms.admission.apply_participant_permissions", apply),
            patch.object(timezone, "now", lambda: session.start + timedelta(minutes=11)),
        ):
            assert not session.can_join(member)
            assert join(client, base, member).status_code == 403
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
            apply.assert_called_once()
            assert apply.call_args.args[0] == session.slug
            assert apply.call_args.args[1][member.slug] == "admitted"
            assert not SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).exists()

    def test_expired_requests_are_not_actionable(self):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        current = join(client, base, member).json()["admission"]["event_id"]
        with patch.object(timezone, "now", lambda: session.start + timedelta(minutes=21)):
            _authenticate(client, keeper)
            assert client.get(f"{base}/admission").json()["waiting"] == []
            assert decide(client, base, keeper, current, AdmissionAction.APPROVE).status_code == 409
            assert join(client, base, member).status_code == 403
            assert client.get(f"{base}/admission/me").json()["state"] == "expired"
            assert join(client, base, member).status_code == 403

    def test_waiting_request_expiring_during_presence_lookup_is_rejected(self):
        client, member, session, base = self.client, self.member, self.session, self.base
        join(client, base, member)
        SessionAdmission.objects.create(session=session, user=member, event=AdmissionEvent.JOINED)
        now = session.start + timedelta(minutes=20) - timedelta(seconds=1)

        def lookup(_room: str):
            nonlocal now
            now += timedelta(seconds=2)
            return {}

        with (
            patch.object(timezone, "now", side_effect=lambda: now),
            patch("totem.rooms.api.get_room_participants", lookup),
        ):
            response = join(client, base, member)

        assert response.status_code == 409
        assert response.json()["code"] == "stale_request"

    def test_approval_is_not_limited_by_seats_or_disconnected_presence(self):
        client, session, keeper, member, base = self.client, self.session, self.keeper, self.member, self.base
        session.seats = 1
        session.save(update_fields=["seats"])
        request_id = join(client, base, member).json()["admission"]["event_id"]
        self.presence[member.slug] = api.ParticipantInfo(
            identity=member.slug,
            state=api.ParticipantInfo.DISCONNECTED,
            permission=desired_permissions("waiting"),
        )
        apply = Mock(return_value=set())
        with patch("totem.rooms.admission.apply_participant_permissions", apply):
            response = decide(client, base, keeper, request_id, AdmissionAction.APPROVE)

            assert response.status_code == 204
            apply.assert_called_once()
            assert apply.call_args.args[0] == session.slug
            assert apply.call_args.args[1][member.slug] == "admitted"
            assert client.get(f"{base}/admission/me").json()["state"] == "admitted"
            session.refresh_from_db()
            assert session.seats == 1

    def test_batch_approval_admits_every_selected_request_without_reserving_seats(self):
        client, session, keeper, member, other, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.other,
            self.base,
        )
        session.seats = 1
        session.save(update_fields=["seats"])
        extra = UserFactory()
        session.attendees.add(extra)
        with patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())):
            first = join(client, base, extra).json()["admission"]["event_id"]
            assert decide(client, base, keeper, first, AdmissionAction.APPROVE).status_code == 204
            requests = [join(client, base, user).json()["admission"]["event_id"] for user in (member, other)]
            attendees = set(session.attendees.values_list("pk", flat=True))
            _authenticate(client, keeper)

            response = client.post(
                f"{base}/admission/decision",
                {"event_ids": requests, "decision": "approve"},
                content_type="application/json",
            )

            assert response.status_code == 204
            assert {admission_for(session, user).decision for user in (extra, member, other)} == {"admitted"}
            session.refresh_from_db()
            assert session.seats == 1
            assert set(session.attendees.values_list("pk", flat=True)) == attendees
            assert "capacity" not in client.get(f"{base}/admission").json()

    def test_livekit_admission_removal_and_reapproval_preserve_room_state(self, django_capture_on_commit_callbacks):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        presence = self.presence
        base = self.base
        state_publish = Mock()
        analytics = Mock()
        with (
            patch("totem.rooms.state_machine.publish_state", state_publish),
            patch("totem.rooms.api.analytics", analytics),
            patch("totem.rooms.api.publish_latest_state", lambda *args: None),
            patch("totem.rooms.api.mute_all_participants", lambda *args, **kwargs: None),
            patch("totem.rooms.admission.get_connected_participants", lambda _: set(presence)),
            patch(
                "totem.rooms.admission.apply_participant_permissions",
                lambda _, policies: set(policies),
            ),
        ):
            keeper_join = join(client, base, keeper)
            assert keeper_join.status_code == 200
            presence[keeper.slug] = api.ParticipantInfo(
                identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
            )
            _authenticate(client, keeper)
            started = client.post(
                f"{base}/event",
                {"event": {"type": "start_room"}, "last_seen_version": 0},
                content_type="application/json",
            )
            assert started.status_code == 200
            assert started.json()["talking_order"] == [keeper.slug]

            first = join(client, base, member).json()
            request_id = first["admission"]["event_id"]
            presence[member.slug] = api.ParticipantInfo(
                identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
            )
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
            presence[member.slug] = api.ParticipantInfo(
                identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
            )
            _authenticate(client, keeper)
            with django_capture_on_commit_callbacks(execute=True):
                keeper_sync = client.post(f"{base}/admission/sync?identity={member.slug}")
            assert keeper_sync.status_code == 204
            _authenticate(client, member)
            with django_capture_on_commit_callbacks(execute=True):
                synced = client.post(f"{base}/admission/sync")
            assert synced.status_code == 204
            initial_room = Room.objects.get(session=session)
            assert initial_room.talking_order == [keeper.slug, member.slug]
            assert state_publish.call_args.args[1].talking_order == initial_room.talking_order
            assert joined_users(session) == [member]
            analytics.event_joined.assert_called_once_with(member, session)

            _authenticate(client, keeper)
            with django_capture_on_commit_callbacks(execute=True):
                removed = client.post(f"{base}/remove/{member.slug}")
            assert removed.status_code == 200
            presence.pop(member.slug)
            removed_state = Room.objects.get(session=session)
            assert removed_state.talking_order == [keeper.slug]
            assert state_publish.call_args.args[1].talking_order == [keeper.slug]

            waiting = join(client, base, member).json()
            assert waiting["admission"]["state"] == "waiting"
            assert Room.objects.get(session=session).talking_order == [keeper.slug]
            assert (
                decide(client, base, keeper, waiting["admission"]["event_id"], AdmissionAction.DECLINE).status_code
                == 204
            )
            assert Room.objects.get(session=session).talking_order == [keeper.slug]
            subsequent = join(client, base, member).json()
            subsequent_request = subsequent["admission"]["event_id"]
            assert subsequent_request != waiting["admission"]["event_id"]
            assert decide(client, base, keeper, subsequent_request, AdmissionAction.APPROVE).status_code == 204

            presence[member.slug] = api.ParticipantInfo(
                identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
            )
            _authenticate(client, keeper)
            with django_capture_on_commit_callbacks(execute=True):
                keeper_sync = client.post(f"{base}/admission/sync?identity={member.slug}")
            assert keeper_sync.status_code == 204
            _authenticate(client, member)
            with django_capture_on_commit_callbacks(execute=True):
                synced = client.post(f"{base}/admission/sync")
            assert synced.status_code == 204
            assert joined_users(session) == [member]
            analytics.event_joined.assert_called_once_with(member, session)
            re_admitted_room = Room.objects.get(session=session)
            assert re_admitted_room.talking_order == [keeper.slug, member.slug]
            assert re_admitted_room.state_version == removed_state.state_version + 1
            assert state_publish.call_args.args[1].talking_order == re_admitted_room.talking_order
            assert state_publish.call_args.args[1].version == re_admitted_room.state_version
            assert len(re_admitted_room.talking_order) == len(set(re_admitted_room.talking_order))
            assert re_admitted_room.talking_order[0] == keeper.slug

            reconnected = join(client, base, member)
            assert reconnected.status_code == 200
            assert reconnected.json()["admission"]["state"] == "admitted"
            final_room = Room.objects.get(session=session)
            assert final_room.talking_order == [keeper.slug, member.slug]
            assert len(final_room.talking_order) == len(set(final_room.talking_order))
            assert final_room.talking_order[0] == keeper.slug
            analytics.event_joined.assert_called_once_with(member, session)

    @pytest.mark.parametrize(
        "current, next_speaker, turn_state, expected_current, expected_next, expected_turn_state",
        [
            ("member", "other", "speaking", "keeper", "other", "speaking"),
            ("member", "keeper", "passing", "keeper", "other", "speaking"),
            ("keeper", "member", "speaking", "keeper", "other", "speaking"),
            ("keeper", "member", "passing", "keeper", "other", "passing"),
            ("keeper", "other", "speaking", "keeper", "other", "speaking"),
            ("keeper", "other", "passing", "keeper", "other", "passing"),
        ],
    )
    def test_explicit_removal_reconciles_livekit_turn_state_and_preserves_round(
        self,
        django_capture_on_commit_callbacks,
        current: str,
        next_speaker: str,
        turn_state: str,
        expected_current: str,
        expected_next: str,
        expected_turn_state: str,
    ):
        from totem.rooms.schemas import RoomStatus, TurnState
        from totem.spaces.models import SessionPrompt, SessionRound

        client, session, keeper, member, other, presence = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.other,
            self.presence,
        )
        slugs = {"keeper": keeper.slug, "member": member.slug, "other": other.slug}
        _authenticate(client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert client.patch(f"{self.base}/admission/settings?approval_required=false").status_code == 204
            for user in (keeper, member, other):
                assert join(client, self.base, user).status_code == 200
                presence[user.slug] = api.ParticipantInfo(
                    identity=user.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
                )

        room = Room.objects.get(session=session)
        room.status = RoomStatus.ACTIVE
        room.turn_state = TurnState(turn_state)
        room.talking_order = [keeper.slug, member.slug, other.slug]
        room.current_speaker = slugs[current]
        room.next_speaker = slugs[next_speaker]
        room.round_number = 1
        room.save()
        prompt = SessionPrompt.objects.create(session=session, prompt="Keep this prompt", position=1)
        round_ = SessionRound.objects.create(session=session, number=1, prompt=prompt.prompt, prepared_prompt=prompt)
        published = Mock()

        previous_version = room.state_version

        _authenticate(client, keeper)
        with patch("totem.rooms.state_machine.publish_state", published):
            with django_capture_on_commit_callbacks(execute=True):
                response = client.post(f"{self.base}/remove/{member.slug}")

        assert response.status_code == 200
        room.refresh_from_db()
        assert room.talking_order == [keeper.slug, other.slug]
        assert room.current_speaker == slugs[expected_current]
        assert room.next_speaker == slugs[expected_next]
        assert room.turn_state == expected_turn_state
        assert room.state_version == previous_version + 1
        assert room.round_number == 1
        assert published.call_args.args[1].version == room.state_version
        assert published.call_args.args[1].talking_order == room.talking_order
        round_.refresh_from_db()
        assert (round_.prompt, round_.prepared_prompt_id) == (prompt.prompt, prompt.pk)

    def test_explicit_removal_with_unavailable_presence_only_clears_removed_assignments(
        self, django_capture_on_commit_callbacks
    ):
        from totem.rooms.schemas import RoomStatus, TurnState

        keeper, member = self.keeper, self.member
        _authenticate(self.client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert self.client.patch(f"{self.base}/admission/settings?approval_required=false").status_code == 204
            assert join(self.client, self.base, member).status_code == 200
        room = Room.objects.get(session=self.session)
        room.status = RoomStatus.ACTIVE
        room.turn_state = TurnState.PASSING
        room.talking_order = [keeper.slug, member.slug, self.other.slug]
        room.current_speaker = member.slug
        room.next_speaker = self.other.slug
        room.save()
        presence_error = Mock(side_effect=LiveKitPermissionError("unavailable", "presence unavailable"))
        published = Mock()

        _authenticate(self.client, keeper)
        with (
            patch("totem.rooms.admission.get_room_participants", presence_error),
            patch("totem.rooms.state_machine.publish_state", published),
        ):
            with django_capture_on_commit_callbacks(execute=True):
                response = self.client.post(f"{self.base}/remove/{member.slug}")

        assert response.status_code == 200
        room.refresh_from_db()
        assert room.talking_order == [keeper.slug, self.other.slug]
        assert room.current_speaker is None
        assert room.next_speaker == self.other.slug
        assert room.turn_state == TurnState.IDLE
        assert published.call_args.args[1].version == room.state_version

        self.presence[keeper.slug] = api.ParticipantInfo(
            identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
        )
        with (
            patch("totem.rooms.admission.get_room_participants", lambda _: self.presence),
            patch("totem.rooms.api.publish_latest_state", lambda *args: None),
        ):
            response = self.client.post(f"{self.base}/state/reconcile")
        assert response.status_code == 200
        room.refresh_from_db()
        assert room.current_speaker == keeper.slug
        assert room.turn_state == TurnState.SPEAKING

    def test_keeper_cannot_be_explicitly_removed(self):
        assert join(self.client, self.base, self.keeper).status_code == 200
        response = self.client.post(f"{self.base}/remove/{self.keeper.slug}")
        assert response.status_code == 400

    def test_auto_admission_does_not_override_explicit_revocation(self):
        client = self.client
        keeper = self.keeper
        member = self.member
        base = self.base
        _authenticate(client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert client.patch(f"{base}/admission/settings?approval_required=false").status_code == 204
            initial = join(client, base, member).json()["admission"]
        assert initial["state"] == "admitted"
        _authenticate(client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert (
                client.post(
                    f"{base}/remove/{member.slug}",
                ).status_code
                == 200
            )
        waiting = join(client, base, member).json()["admission"]
        assert waiting["state"] == "waiting"
        _authenticate(client, member)
        assert client.get(f"{base}/admission/me").json()["state"] == "waiting"
        _authenticate(client, keeper)
        assert client.get(f"{base}/admission").json()["waiting"][0]["event_id"] == waiting["event_id"]
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert (
                client.post(
                    f"{base}/admission/decision",
                    {"event_ids": [waiting["event_id"]], "decision": "approve"},
                    content_type="application/json",
                ).status_code
                == 204
            )
            assert join(client, base, member).json()["admission"]["state"] == "admitted"

    def test_cancel_closes_exact_request_and_is_private(self):
        client = self.client
        keeper = self.keeper
        member = self.member
        other = self.other
        base = self.base
        entry = join(client, base, member).json()["admission"]["event_id"]
        path = f"{base}/admission/entries/{entry}"
        _authenticate(client, other)
        assert client.delete(path).status_code == 409
        assert decide(client, base, other, entry, AdmissionAction.APPROVE).status_code == 403
        assert client.get(f"{base}/admission").status_code == 403
        assert client.post(f"{base}/admission/sync?identity={member.slug}").status_code == 403
        _authenticate(client, member)
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args: set()):
            assert client.delete(path).status_code == 204
            assert client.delete(path).status_code == 204
        assert decide(client, base, keeper, entry, AdmissionAction.APPROVE).status_code == 409
        restarted = join(client, base, member)
        assert restarted.status_code == 200
        assert restarted.json()["admission"]["event_id"] != entry
        assert client.delete(path).status_code == 409

    def test_cancel_persists_outcome_when_livekit_sync_fails(self):
        member = self.member
        request_id = join(self.client, self.base, member).json()["admission"]["event_id"]
        _authenticate(self.client, member)

        with patch(
            "totem.rooms.admission.apply_participant_permissions",
            Mock(side_effect=LiveKitPermissionError("unavailable", "try again")),
        ):
            response = self.client.delete(f"{self.base}/admission/entries/{request_id}")

        assert response.status_code == 503
        assert admission_for(self.session, member).request_outcome == AdmissionEvent.CANCELLED

    @pytest.mark.parametrize("closed_field, reason", [("cancelled", "cancelled"), ("ended_at", "ended")])
    def test_closed_sessions_deny_join_and_pending_approvals(self, closed_field, reason):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        entry = join(client, base, member).json()["admission"]["event_id"]
        setattr(session, closed_field, True if closed_field == "cancelled" else timezone.now())
        session.save(update_fields=[closed_field])
        assert join(client, base, member).json()["detail"] == reason
        assert client.get(f"{base}/admission/me").json()["state"] == "closed"
        response = decide(client, base, keeper, entry, AdmissionAction.APPROVE)
        assert (response.status_code, response.json()["code"], response.json()["detail"]) == (
            403,
            "not_joinable",
            reason,
        )

    def test_role_only_access_is_not_durable_after_keeper_changes(self, settings):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        assert grants(join(client, base, keeper).json()["token"], settings).can_publish
        Room.objects.filter(session=session).update(keeper=member.slug)
        assert not grants(join(client, base, keeper).json()["token"], settings).can_publish
        assert client.get(f"{base}/admission").status_code == 403
        assert grants(join(client, base, member).json()["token"], settings).can_publish
        presence = self.presence
        presence[keeper.slug] = api.ParticipantInfo(
            identity=keeper.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
        )
        assert client.post(f"{base}/admission/sync?identity={keeper.slug}").status_code == 204
        assert presence[keeper.slug].permission == desired_permissions("waiting")
        assert not SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).exists()

    @pytest.mark.django_db(transaction=True)
    def test_approval_does_not_apply_a_stale_grant_after_concurrent_removal(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from django.db import connections

        from totem.rooms import admission as room_admission

        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        before_grant = Event()
        removed = Event()
        apply = Mock(return_value=set())
        remove = Mock()
        load_session = room_admission.get_session

        def wait_before_second_lock(slug, *, lock=False):
            if (
                lock
                and not before_grant.is_set()
                and session.admissions.filter(user=member, event=AdmissionEvent.ADMITTED).exists()
            ):
                before_grant.set()
                assert removed.wait(5)
            return load_session(slug, lock=lock)

        publish = Mock()

        def approve():
            try:
                return decide(Client(), base, keeper, request_id, AdmissionAction.APPROVE).status_code
            finally:
                connections.close_all()

        with (
            patch.object(room_admission, "get_session", wait_before_second_lock),
            patch("totem.rooms.admission.apply_participant_permissions", apply),
            patch.object(room_admission, "remove_participant", remove),
            patch.object(room_admission, "_publish_admission_invalidation", publish),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            grant = pool.submit(approve)
            try:
                assert before_grant.wait(5)
                publish.assert_not_called()
                _authenticate(client, keeper)
                assert (
                    client.post(f"{base}/remove/{member.slug}", query_params={"event_id": request_id}).status_code
                    == 200
                )
            finally:
                removed.set()
            assert grant.result(timeout=5) == 409
            assert publish.call_count == 2
            apply.assert_not_called()
            remove.assert_called_once()
            assert join(client, base, member).json()["admission"]["state"] == "waiting"

    @pytest.mark.django_db(transaction=True)
    def test_self_sync_serializes_permission_grant_and_attendance_with_revocation(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from django.db import connections

        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        with patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())):
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
        entered_sync = Event()
        allow_sync = Event()
        removal_started = Event()
        removal_finished = Event()
        actions = []

        def sync_permissions(room: str, identity: str, *, admission_state: str):
            actions.append(("sync", identity, admission_state))
            entered_sync.set()
            assert allow_sync.wait(5)
            return api.ParticipantInfo(
                identity=identity,
                state=api.ParticipantInfo.ACTIVE,
                permission=desired_permissions(admission_state),
            )

        def apply_permissions(room: str, policies: dict[str, str]):
            actions.append(("apply", policies.copy()))
            return set(policies)

        def remove_participant(room: str, identity: str, **kwargs):
            actions.append(("remove", identity))

        def sync():
            try:
                thread_client = Client()
                _authenticate(thread_client, member)
                return thread_client.post(f"{base}/admission/sync").status_code
            finally:
                connections.close_all()

        def remove():
            try:
                thread_client = Client()
                _authenticate(thread_client, keeper)
                removal_started.set()
                response = thread_client.post(f"{base}/remove/{member.slug}")
                return response.status_code
            finally:
                removal_finished.set()
                connections.close_all()

        with (
            patch("totem.rooms.api.sync_participant_permissions", sync_permissions),
            patch("totem.rooms.admission.apply_participant_permissions", apply_permissions),
            patch("totem.rooms.api.remove_participant", remove_participant),
            patch("totem.rooms.admission.remove_participant", remove_participant),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            syncing = pool.submit(sync)
            assert entered_sync.wait(5)
            removing = pool.submit(remove)
            assert removal_started.wait(5)
            assert not removal_finished.wait(0.1)
            allow_sync.set()
            assert syncing.result(timeout=5) == 204
            assert removing.result(timeout=5) == 200

            assert admission_for(session, member).decision == "revoked"
            assert joined_users(session) == [member]
            assert actions == [("sync", member.slug, "admitted"), ("remove", member.slug)]
            assert removal_finished.is_set()

    def test_decision_retry_keeps_its_original_selection(self):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        other = self.other
        base = self.base
        captured = [join(client, base, user).json()["admission"]["event_id"] for user in (member, other)]
        selected = {"event_ids": captured, "decision": "approve"}

        def fail(*args):
            raise LiveKitPermissionError("timeout", "uncertain")

        _authenticate(client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", fail):
            assert (
                client.post(f"{base}/admission/decision", selected, content_type="application/json").status_code == 504
            )
        newcomer = UserFactory()
        session.attendees.add(newcomer)
        new_request = join(client, base, newcomer).json()["admission"]["event_id"]
        apply = Mock(return_value=set())
        _authenticate(client, keeper)
        with patch("totem.rooms.admission.apply_participant_permissions", apply):
            result = client.post(f"{base}/admission/decision", selected, content_type="application/json")
            assert result.status_code == 204, result.json()
            assert result.content == b""
            apply.assert_called_once()
            assert apply.call_args.args[0] == session.slug
            assert {slug for slug, policy in apply.call_args.args[1].items() if policy == "admitted"} == {
                member.slug,
                other.slug,
            }
            assert [entry["event_id"] for entry in client.get(f"{base}/admission").json()["waiting"]] == [new_request]

    def test_enabling_approval_does_not_touch_livekit(self):
        client, keeper, base = self.client, self.keeper, self.base
        _authenticate(client, keeper)
        assert client.patch(f"{base}/admission/settings?approval_required=false").status_code == 204
        assert join(client, base, self.member).json()["admission"]["state"] == "admitted"
        get_api = Mock(side_effect=AssertionError("settings change must not call LiveKit"))
        _authenticate(client, keeper)

        with patch("totem.rooms.livekit._get_api", get_api):
            response = client.patch(f"{base}/admission/settings?approval_required=true")
            assert response.status_code == 204
            get_api.assert_not_called()

    def test_disabling_approval_batches_repairs_and_preserves_revocation(self):
        client, session, keeper, member, other, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.other,
            self.base,
        )
        session.seats = 2
        session.save(update_fields=["seats"])
        with patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())):
            member_request = join(client, base, member).json()["admission"]["event_id"]
            assert decide(client, base, keeper, member_request, AdmissionAction.APPROVE).status_code == 204
            revoked = UserFactory()
            session.attendees.add(revoked)
            revoked_request = join(client, base, revoked).json()["admission"]
            _authenticate(client, keeper)
            assert (
                client.post(
                    f"{base}/remove/{revoked.slug}", query_params={"event_id": revoked_request["event_id"]}
                ).status_code
                == 200
            )
            revoked_waiting = join(client, base, revoked).json()["admission"]
            assert revoked_waiting["state"] == "waiting"
            blocked = UserFactory()
            session.attendees.add(blocked)
            blocked_request = join(client, base, blocked).json()["admission"]["event_id"]
            assert decide(client, base, keeper, blocked_request, AdmissionAction.PERMANENTLY_DECLINE).status_code == 204
            join(client, base, other)

        from totem.rooms.livekit import apply_participant_permissions

        restricted = api.ParticipantInfo(
            identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )
        correct = api.ParticipantInfo(
            identity=other.slug,
            state=api.ParticipantInfo.ACTIVE,
            permission=desired_permissions("admitted"),
            attributes={"totem.admission.state": "admitted"},
        )
        stale = api.ParticipantInfo(
            identity=revoked.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("admitted")
        )
        lkapi = MagicMock()
        lkapi.__aenter__ = AsyncMock(return_value=lkapi)
        lkapi.__aexit__ = AsyncMock(return_value=False)
        lkapi.room.list_participants = AsyncMock(
            return_value=api.ListParticipantsResponse(participants=[restricted, correct, stale])
        )
        lkapi.room.get_participant = AsyncMock()
        lkapi.room.update_participant = AsyncMock()
        _authenticate(client, keeper)
        with (
            patch("totem.rooms.admission.apply_participant_permissions", apply_participant_permissions),
            patch("totem.rooms.livekit._get_api", Mock(return_value=lkapi)),
        ):
            response = client.patch(f"{base}/admission/settings?approval_required=false")

            assert response.status_code == 204
            lkapi.room.list_participants.assert_awaited_once()
            lkapi.room.get_participant.assert_not_awaited()
            lkapi.room.update_participant.assert_awaited_once()
            update = lkapi.room.update_participant.await_args.args[0]
            assert update.room == session.slug
            assert update.identity == member.slug
            assert update.permission == desired_permissions("admitted")
            assert admission_for(session, member).decision == "admitted"
            assert admission_for(session, other).decision == "admitted"
            assert admission_for(session, revoked).decision == "revoked"
            assert admission_for(session, blocked).decision == "blocked"
            session.refresh_from_db()
            assert session.seats == 2

    def test_settings_retry_reapplies_committed_admission(self):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        join(client, base, member)
        apply_permissions = Mock(side_effect=[LiveKitPermissionError("timeout", "uncertain"), set()])
        _authenticate(client, keeper)

        with patch("totem.rooms.admission.apply_participant_permissions", apply_permissions):
            first = client.patch(f"{base}/admission/settings?approval_required=false")
            assert first.status_code == 504
            second = client.patch(f"{base}/admission/settings?approval_required=false")

            assert second.status_code == 204
            assert apply_permissions.call_args.args[0] == session.slug
            assert apply_permissions.call_args.args[1][member.slug] == "admitted"
            assert apply_permissions.call_count == 2

    def test_request_broadcast_runs_only_after_commit(self, django_capture_on_commit_callbacks):
        client = self.client
        session = self.session
        member = self.member
        base = self.base
        publish = Mock()

        with patch("totem.rooms.admission._publish_admission_invalidation", publish):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = join(client, base, member)

        assert response.status_code == 200
        assert len(callbacks) == 1
        publish.assert_called_once_with(session.slug)

    def test_rolled_back_request_does_not_broadcast(
        self,
        django_capture_on_commit_callbacks,
        caplog,
    ):
        from totem.rooms.livekit import LiveKitConfigurationError

        client = self.client
        session = self.session
        member = self.member
        base = self.base
        publish = Mock()
        with (
            patch("totem.rooms.admission._publish_admission_invalidation", publish),
            patch(
                "totem.rooms.api.create_access_token",
                Mock(side_effect=LiveKitConfigurationError("missing")),
            ),
        ):
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = join(client, base, member)

        assert response.status_code == 500
        assert "LiveKit is not configured" in caplog.text
        assert "missing" not in response.content.decode()
        assert not callbacks
        publish.assert_not_called()
        assert not session.admissions.exists()

    def test_rolled_back_approval_does_not_broadcast(self):
        from totem.rooms import admission

        request_id = join(self.client, self.base, self.member).json()["admission"]["event_id"]
        approve = admission.approve
        publish = Mock()
        enforce = Mock()

        def fail_after_approval(*args, **kwargs):
            approve(*args, **kwargs)
            raise RuntimeError("rollback")

        with (
            patch.object(admission, "_publish_admission_invalidation", publish),
            patch.object(admission, "enforce_decisions", enforce),
            patch.object(admission, "approve", fail_after_approval),
            pytest.raises(RuntimeError, match="rollback"),
        ):
            decide(self.client, self.base, self.keeper, request_id, AdmissionAction.APPROVE)
        publish.assert_not_called()
        enforce.assert_not_called()
        assert not self.session.admissions.filter(user=self.member, event=AdmissionEvent.ADMITTED).exists()

    def test_committed_approval_broadcasts_even_when_permission_enforcement_fails(
        self, django_capture_on_commit_callbacks
    ):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        publish = Mock()
        with patch("totem.rooms.admission._publish_admission_invalidation", publish):
            request_id = join(client, base, member).json()["admission"]["event_id"]
            publish.reset_mock()
            with patch(
                "totem.rooms.admission.apply_participant_permissions",
                Mock(side_effect=LiveKitPermissionError("timeout", "unavailable")),
            ):
                _authenticate(client, keeper)

                with django_capture_on_commit_callbacks(execute=True) as callbacks:
                    response = client.post(
                        f"{base}/admission/decision",
                        {"event_ids": [request_id], "decision": "approve"},
                        content_type="application/json",
                    )

        assert response.status_code == 504
        assert len(callbacks) == 1
        publish.assert_called_once_with(session.slug)

    @pytest.mark.django_db(transaction=True)
    def test_approval_notification_runs_after_permission_enforcement(self):
        client, session, keeper, member, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.base,
        )
        request_id = join(client, base, member).json()["admission"]["event_id"]
        events = []
        self.presence[member.slug] = api.ParticipantInfo(
            identity=member.slug, state=api.ParticipantInfo.ACTIVE, permission=desired_permissions("waiting")
        )

        def enforce(room: str, permissions: dict[str, str]) -> set[str]:
            from concurrent.futures import ThreadPoolExecutor

            from django.db import connections

            def read_decision() -> str:
                try:
                    return admission_for(session, member).decision
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(read_decision).result(timeout=5) == "admitted"
            assert permissions[member.slug] == "admitted"
            self.presence[member.slug].permission.CopyFrom(desired_permissions("admitted"))
            events.append("enforce")
            return {member.slug}

        def notify(slug: str) -> None:
            from django.db import connection

            assert not connection.in_atomic_block
            assert self.presence[member.slug].permission == desired_permissions("admitted")
            events.append(("notify", slug))

        with (
            patch("totem.rooms.admission.apply_participant_permissions", enforce),
            patch("totem.rooms.admission._publish_admission_invalidation", notify),
        ):
            _authenticate(client, keeper)
            response = decide(client, base, keeper, request_id, AdmissionAction.APPROVE)

            assert response.status_code == 204
            assert events == ["enforce", ("notify", session.slug)]

    @pytest.mark.django_db(transaction=True)
    def test_settings_auto_approval_notification_runs_after_permission_enforcement(self):
        client, session, keeper, member, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.base,
        )
        join(client, base, member)
        events = []
        with (
            patch(
                "totem.rooms.admission.apply_participant_permissions",
                Mock(side_effect=lambda *args: events.append("enforce") or set()),
            ),
            patch(
                "totem.rooms.admission._publish_admission_invalidation",
                Mock(side_effect=lambda slug: events.append(("notify", slug))),
            ),
        ):
            _authenticate(client, keeper)
            response = client.patch(f"{base}/admission/settings?approval_required=false")

            assert response.status_code == 204
            assert events == ["enforce", ("notify", session.slug)]

    @pytest.mark.django_db(transaction=True)
    def test_approval_publishes_room_metadata_after_commit(self):
        client, session, keeper, member, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.base,
        )
        request_id = join(client, base, member).json()["admission"]["event_id"]
        publish = Mock()
        with (
            patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())),
            patch("totem.rooms.state_machine.publish_state", publish),
        ):
            _authenticate(client, keeper)
            response = decide(client, base, keeper, request_id, AdmissionAction.APPROVE)

            assert response.status_code == 204
            assert admission_for(session, member).decision == "admitted"
            publish.assert_called_once()
            room_state = publish.call_args.args[1]
            assert publish.call_args.args[0] == session.slug
            assert room_state.admission_revision > 0

    def test_stale_approval_does_not_notify(self):
        client, session, keeper, member, base = (
            self.client,
            self.session,
            self.keeper,
            self.member,
            self.base,
        )
        request_id = join(client, base, member).json()["admission"]["event_id"]
        publish = Mock()
        with (
            patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())),
            patch("totem.rooms.admission._publish_admission_invalidation", publish),
        ):
            _authenticate(client, keeper)
            assert decide(client, base, keeper, request_id, AdmissionAction.DECLINE).status_code == 204
            publish.reset_mock()
            response = decide(client, base, keeper, request_id, AdmissionAction.APPROVE)

            assert response.status_code == 409
            publish.assert_not_called()
            assert not session.admissions.filter(user=member, event=AdmissionEvent.ADMITTED).exists()

    @pytest.mark.parametrize(
        ("remove_reason", "admission_state"),
        [("declined", "declined"), ("ban", "blocked"), ("remove", "removed")],
    )
    def test_removal_state_is_recoverable_from_admission_view(self, remove_reason, admission_state):
        client, keeper, member, base = self.client, self.keeper, self.member, self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        _authenticate(client, keeper)

        response = client.post(f"{base}/remove/{member.slug}?reason={remove_reason}&event_id={request_id}")

        assert response.status_code == 200
        _authenticate(client, member)
        assert client.get(f"{base}/admission/me").json()["state"] == admission_state

    def test_ban_removal_retry_keeps_ban_reason(self):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        remove = Mock(side_effect=[LiveKitPermissionError("timeout", "unavailable"), None])
        with (
            patch("totem.rooms.admission.remove_participant", remove),
            patch("totem.rooms.admission._publish_admission_invalidation", Mock()),
        ):
            _authenticate(client, keeper)
            url = f"{base}/remove/{member.slug}?reason=ban&event_id={request_id}"

            first = client.post(url)
            assert first.status_code == 504
            assert member.slug in Room.objects.get(session=session).banned_participants
            second = client.post(url)
            assert second.status_code == 200
            remove.assert_has_calls(
                [
                    call(session.slug, member.slug, admission_state="blocked"),
                    call(session.slug, member.slug, admission_state="blocked"),
                ]
            )

    @pytest.mark.parametrize("code, status", [("unavailable", 503), ("timeout", 504)])
    def test_ban_event_commits_ban_when_livekit_removal_fails_and_can_retry(
        self, code, status, django_capture_on_commit_callbacks
    ):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        presence = self.presence
        join(client, base, member)
        remove = Mock(side_effect=[LiveKitPermissionError(code, "try again"), None])

        def event(event_type: str, version: int, **details):
            return client.post(
                f"{base}/event",
                {"event": {"type": event_type, **details}, "last_seen_version": version},
                content_type="application/json",
            )

        for user in (keeper, member):
            presence[user.slug] = api.ParticipantInfo(
                identity=user.slug,
                state=api.ParticipantInfo.ACTIVE,
                permission=desired_permissions("admitted"),
            )

        with (
            patch("totem.rooms.admission.remove_participant", remove),
            patch("totem.rooms.admission._publish_admission_invalidation", Mock()),
            patch("totem.rooms.api.publish_latest_state", lambda *args: None),
            patch("totem.rooms.api.mute_all_participants", lambda *args, **kwargs: None),
            patch("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set()),
        ):
            _authenticate(client, keeper)
            started = event("start_room", 0)
            assert started.status_code == 200
            with django_capture_on_commit_callbacks(execute=True):
                banned = event("ban_participant", started.json()["version"], participant_slug=member.slug)
            assert banned.status_code == status
            assert member.slug in Room.objects.get(session=session).banned_participants

            retried = client.post(f"{base}/remove/{member.slug}?reason=ban")
            assert retried.status_code == 200
            assert member.slug in Room.objects.get(session=session).banned_participants
            remove.assert_has_calls(
                [
                    call(session.slug, member.slug, admission_state="blocked"),
                    call(session.slug, member.slug, admission_state="blocked"),
                ]
            )

    def test_cancellation_decisions_and_settings_broadcast_committed_changes(self, django_capture_on_commit_callbacks):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        base = self.base
        publish = Mock()
        with (
            patch("totem.rooms.admission._publish_admission_invalidation", publish),
            patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())),
        ):
            request_id = join(client, base, member).json()["admission"]["event_id"]
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = client.delete(f"{base}/admission/entries/{request_id}")
            assert response.status_code == 204
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)

            request_id = join(client, base, member).json()["admission"]["event_id"]
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = decide(client, base, keeper, request_id, AdmissionAction.DECLINE)
            assert response.status_code == 204
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)

            request_id = join(client, base, member).json()["admission"]["event_id"]
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = decide(client, base, keeper, request_id, AdmissionAction.PERMANENTLY_DECLINE)
            assert response.status_code == 204
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)

            _authenticate(client, member)
            blocked_event_id = client.get(f"{base}/admission/me").json()["event_id"]
            _authenticate(client, keeper)
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = decide(client, base, keeper, blocked_event_id, AdmissionAction.ALLOW)
            assert response.status_code == 204
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)

            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                response = client.patch(f"{base}/admission/settings?approval_required=false")
            assert response.status_code == 204
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)

    def test_waiting_connections_cannot_take_turns_and_ban_revokes_admission(self, django_capture_on_commit_callbacks):
        client = self.client
        session = self.session
        keeper = self.keeper
        member = self.member
        presence = self.presence
        base = self.base
        publish = Mock()
        request_id = join(client, base, member).json()["admission"]["event_id"]
        for user, admission_state in ((keeper, "admitted"), (member, "waiting")):
            presence[user.slug] = api.ParticipantInfo(
                identity=user.slug,
                state=api.ParticipantInfo.ACTIVE,
                permission=desired_permissions(admission_state),
            )

        def event(event_type: str, version: int, **details):
            return client.post(
                f"{base}/event",
                {"event": {"type": event_type, **details}, "last_seen_version": version},
                content_type="application/json",
            )

        with (
            patch("totem.rooms.admission._publish_admission_invalidation", publish),
            patch("totem.rooms.api.publish_latest_state", lambda *args: None),
            patch("totem.rooms.api.mute_all_participants", lambda *args, **kwargs: None),
            patch("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set()),
        ):
            assert event("pass_stick", 0).status_code == 403
            assert client.post(f"{base}/admission/sync").status_code == 403
            _authenticate(client, keeper)
            started = event("start_room", 0).json()
            assert started["talking_order"] == [keeper.slug]
            assert not SessionAdmission.objects.filter(
                session=session, user=member, event=AdmissionEvent.JOINED
            ).exists()
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                banned = event("ban_participant", started["version"], participant_slug=member.slug)
            assert banned.status_code == 200
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)
            assert join(client, base, member).json()["code"] == "banned"
            _authenticate(client, keeper)
            publish.reset_mock()
            with django_capture_on_commit_callbacks(execute=True) as callbacks:
                unbanned = event("unban_participant", banned.json()["version"], participant_slug=member.slug)
            assert unbanned.status_code == 200
            assert len(callbacks) == 1
            publish.assert_called_once_with(session.slug)
            assert join(client, base, member).json()["admission"]["state"] == "waiting"

    def test_request_decline_retry_approval_preserves_request_history(self):
        client, keeper, member, base = self.client, self.keeper, self.member, self.base
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set()):
            first_id = join(client, base, member).json()["admission"]["event_id"]
            assert decide(client, base, keeper, first_id, AdmissionAction.APPROVE).status_code == 204
        _authenticate(client, keeper)
        assert client.post(f"{base}/remove/{member.slug}").status_code == 200

        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set()):
            second = join(client, base, member)
            assert second.status_code == 200
            second_id = second.json()["admission"]["event_id"]
            assert second_id != first_id
            assert decide(client, base, keeper, second_id, AdmissionAction.DECLINE).status_code == 204
            third = join(client, base, member)
            assert third.status_code == 200
            third_id = third.json()["admission"]["event_id"]
            assert third_id != second_id
            assert decide(client, base, keeper, third_id, AdmissionAction.APPROVE).status_code == 204

        history = list(
            SessionAdmission.objects.filter(session=self.session, user=member)
            .order_by("date_created", "pk")
            .values_list("event", "pk")
        )
        assert [event for event, _ in history] == [
            AdmissionEvent.REQUESTED,
            AdmissionEvent.ADMITTED,
            AdmissionEvent.REVOKED,
            AdmissionEvent.REQUESTED,
            AdmissionEvent.DECLINED,
            AdmissionEvent.REQUESTED,
            AdmissionEvent.ADMITTED,
        ]
        assert [pk for event, pk in history if event == AdmissionEvent.REQUESTED] == [first_id, second_id, third_id]
        _authenticate(client, member)
        assert client.get(f"{base}/admission/me").json()["state"] == "admitted"

    def test_removal_and_reconnection_preserve_prior_admission_events(self):
        client, keeper, member, base = self.client, self.keeper, self.member, self.base
        with patch("totem.rooms.admission.apply_participant_permissions", lambda *args, **kwargs: set()):
            request_id = join(client, base, member).json()["admission"]["event_id"]
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 204
        _authenticate(client, keeper)
        assert client.post(f"{base}/remove/{member.slug}").status_code == 200
        reconnected = join(client, base, member)
        assert reconnected.status_code == 200
        assert reconnected.json()["admission"]["state"] == "waiting"
        _authenticate(client, member)
        assert client.get(f"{base}/admission/me").json()["state"] == "waiting"

        history = list(
            SessionAdmission.objects.filter(session=self.session, user=member)
            .order_by("date_created", "pk")
            .values_list("event", "pk")
        )
        assert [event for event, _ in history] == [
            AdmissionEvent.REQUESTED,
            AdmissionEvent.ADMITTED,
            AdmissionEvent.REVOKED,
            AdmissionEvent.REQUESTED,
        ]
        assert history[0] == (AdmissionEvent.REQUESTED, request_id)
        assert history[3] == (AdmissionEvent.REQUESTED, reconnected.json()["admission"]["event_id"])

    def test_expired_request_and_stale_event_ids_do_not_mutate_history(self):
        client, keeper, member, base = self.client, self.keeper, self.member, self.base
        request_id = join(client, base, member).json()["admission"]["event_id"]
        with patch.object(timezone, "now", lambda: self.session.start + timedelta(minutes=21)):
            before = list(
                SessionAdmission.objects.filter(session=self.session, user=member)
                .order_by("date_created", "pk")
                .values_list("event", "pk")
            )
            assert decide(client, base, keeper, request_id, AdmissionAction.APPROVE).status_code == 409
            assert join(client, base, member).status_code == 403
            assert (
                list(
                    SessionAdmission.objects.filter(session=self.session, user=member)
                    .order_by("date_created", "pk")
                    .values_list("event", "pk")
                )
                == before
            )

        with patch("totem.rooms.admission.apply_participant_permissions", Mock(return_value=set())):
            stale = decide(client, base, keeper, 99999999, AdmissionAction.APPROVE)
        assert stale.status_code == 409
        assert (
            list(
                SessionAdmission.objects.filter(session=self.session, user=member)
                .order_by("date_created", "pk")
                .values_list("event", "pk")
            )
            == before
        )
