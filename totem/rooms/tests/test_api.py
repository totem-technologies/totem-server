import datetime
from unittest.mock import patch

import pytest
from django.test import Client
from django.utils import timezone
from livekit import api

from totem.rooms.livekit import LiveKitPermissionError, desired_permissions
from totem.rooms.models import AdmissionDecision, Room, RoomEventLog, SessionAdmission
from totem.rooms.schemas import RemoveReason, RoomStatus, TurnState
from totem.spaces.models import SessionPrompt, SessionRound, SessionRoundState, Space
from totem.spaces.tests.factories import SessionFactory
from totem.users.models import User
from totem.users.tests.factories import UserFactory


def _admit_participant(session, user):
    SessionAdmission.objects.update_or_create(
        session=session, user=user, defaults={"decision": AdmissionDecision.ADMITTED}
    )
    return _participant_info(user.slug)


def _participant_info(identity):
    return api.ParticipantInfo(
        identity=identity,
        state=api.ParticipantInfo.ACTIVE,
        permission=desired_permissions(True),
    )


def _admit_attendees(session):
    for user in session.attendees.exclude(slug=session.room.keeper):
        _admit_participant(session, user)


def _presence(identities):
    return {identity: _participant_info(identity) for identity in identities}


def _post_event(client: Client, session_slug: str, event: dict, version: int):
    return client.post(
        f"/api/mobile/protected/rooms/{session_slug}/event",
        data={"event": event, "last_seen_version": version},
        content_type="application/json",
    )


def _get_state(client: Client, session_slug: str):
    return client.get(f"/api/mobile/protected/rooms/{session_slug}/state")


def _post_reconcile(client: Client, session_slug: str):
    return client.post(f"/api/mobile/protected/rooms/{session_slug}/state/reconcile")


@pytest.mark.django_db
class TestPostEvent:
    def test_empty_room_event_is_not_public(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug})),
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_event(client, session.slug, {"type": "empty"}, 0)

        assert resp.status_code == 422
        mock_publish.assert_not_called()
        assert not RoomEventLog.objects.filter(room=room).exists()

    def test_start_room(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "active"
        assert data["current_speaker"] == user.slug
        assert data["version"] == 1

    def test_start_room_does_not_assign_prepared_prompt_to_round(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        prompt = SessionPrompt.objects.create(session=session, prompt="From the list", position=1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({user.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)

        assert resp.status_code == 200
        assert resp.json()["round_message"] is None
        prompt.refresh_from_db()
        assert prompt.position == 1
        assert SessionRound.objects.get(session=session, number=1).prompt == ""
        assert SessionRound.objects.get(session=session, number=1).state == "active"

    def test_keeper_pass_without_prompt_preserves_round_prompt(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, participant)
        prompt = SessionPrompt.objects.create(session=session, prompt="For this round", position=1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug, participant.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            assert _post_event(client, session.slug, {"type": "start_room"}, 0).status_code == 200
            assert (
                _post_event(client, session.slug, {"type": "set_prompt", "session_prompt_id": prompt.pk}, 1).status_code
                == 200
            )
            response = _post_event(client, session.slug, {"type": "pass_stick"}, 2)

        assert response.status_code == 200
        assert response.json()["round_message"] == "For this round"
        assert response.json()["round_prompt_id"] == prompt.pk
        round = SessionRound.objects.get(session=session, number=1)
        assert round.prompt == "For this round"
        assert round.prepared_prompt == prompt

    def test_start_room_with_prompt_does_not_assign_session_prompt(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        prompt = SessionPrompt.objects.create(session=session, prompt="From the list", position=1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            resp = _post_event(
                client,
                session.slug,
                {"type": "start_room", "prompt": "Welcome everyone"},
                0,
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["round_number"] == 1
        assert data["round_message"] == "Welcome everyone"
        prompt.refresh_from_db()
        assert prompt.position == 1
        round = SessionRound.objects.get(session=session, number=1)
        assert round.prompt == "Welcome everyone"
        assert round.state == SessionRoundState.ACTIVE

    def test_start_room_prompt_exceeds_max_length(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({user.slug})),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(
                client,
                session.slug,
                {"type": "start_room", "prompt": "x" * 2001},
                0,
            )

        assert resp.status_code == 422

    def test_full_pass_accept_cycle(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        user1 = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        connected = {keeper.slug, user1.slug}

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence(connected),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            # Start
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)
            assert resp.status_code == 200

            # Pass
            resp = _post_event(client, session.slug, {"type": "pass_stick"}, 1)
            assert resp.status_code == 200
            assert resp.json()["turn_state"] == "passing"

    def test_stale_version_returns_409(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)
            resp = _post_event(client, session.slug, {"type": "pass_stick"}, 0)  # stale

        assert resp.status_code == 409
        assert resp.json()["code"] == "stale_version"

    def test_non_attendee_returns_403(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({keeper.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_in_room"

    def test_room_not_found_returns_404(self, client_with_user: tuple[Client, User]):
        client, _ = client_with_user

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence(set()),
            ),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(client, "nonexistent", {"type": "start_room"}, 0)

        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"

    def test_not_keeper_returns_403(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({keeper.slug, user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"

    def test_end_room(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = _make_joinable_session(user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
            patch("totem.rooms.admission.services.delete_room") as disconnect,
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)
            resp = _post_event(
                client,
                session.slug,
                {"type": "end_room", "reason": "keeper_ended"},
                1,
            )

        disconnect.assert_called_once_with(session.slug)
        assert resp.status_code == 200
        assert resp.json()["status"] == "ended"
        assert SessionRound.objects.get(session=session, number=1).state == SessionRoundState.COMPLETED

    def test_end_room_sets_ended_at(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = _make_joinable_session(user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        assert session.ended_at is None

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
            patch("totem.rooms.admission.services.delete_room") as disconnect,
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)
            _post_event(
                client,
                session.slug,
                {"type": "end_room", "reason": "keeper_ended"},
                1,
            )

        session.refresh_from_db()
        assert session.ended_at is not None
        disconnect.assert_called_once_with(session.slug)

    def test_start_room_mutes_all_except_speaker(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants") as mock_mute_all,
        ):
            resp = _post_event(client, session.slug, {"type": "start_room"}, 0)

        assert resp.status_code == 200
        mock_mute_all.assert_called_once_with(
            session.slug, except_identity=user.slug, participants=_presence({user.slug})
        )

    def test_keeper_pass_can_include_optional_prompt(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        user1 = UserFactory()
        user2 = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user1, user2)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        connected = {keeper.slug, user1.slug, user2.slug}

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(connected)),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            start = _post_event(client, session.slug, {"type": "start_room"}, 0)
            assert start.status_code == 200

            resp = _post_event(
                client,
                session.slug,
                {"type": "pass_stick", "prompt": "What are you carrying today?"},
                1,
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["round_number"] == 1
        assert data["round_message"] == "What are you carrying today?"
        assert SessionRound.objects.get(session=session, number=1).prepared_prompt is None

    def test_keeper_pass_can_consume_prepared_prompt(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, participant)
        prepared_prompt = SessionPrompt.objects.create(session=session, prompt="From the list", position=1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        participant_client = Client()
        participant_client.force_login(participant)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug, participant.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            assert _post_event(client, session.slug, {"type": "start_room"}, 0).status_code == 200
            response = _post_event(
                client, session.slug, {"type": "pass_stick", "session_prompt_id": prepared_prompt.pk}, 1
            )
            assert response.status_code == 200
            assert _post_event(participant_client, session.slug, {"type": "accept_stick"}, 2).status_code == 200
            assert _post_event(participant_client, session.slug, {"type": "pass_stick"}, 3).status_code == 200
            assert _post_event(client, session.slug, {"type": "accept_stick"}, 4).status_code == 200
            response = _post_event(
                client, session.slug, {"type": "pass_stick", "session_prompt_id": prepared_prompt.pk}, 5
            )

        assert response.status_code == 200
        assert response.json()["round_number"] == 2
        assert response.json()["round_message"] == "From the list"
        assert response.json()["round_prompt_id"] == prepared_prompt.pk
        session.refresh_from_db()
        assert session.prompts_revision == 2
        for round_number in [1, 2]:
            round = SessionRound.objects.get(session=session, number=round_number)
            assert round.prompt == "From the list"
            assert round.prepared_prompt == prepared_prompt

    def test_selecting_same_text_prepared_prompt_changes_room_state(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, participant)
        prepared_prompt = SessionPrompt.objects.create(session=session, prompt="Same prompt", position=1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug, participant.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            started = _post_event(client, session.slug, {"type": "start_room", "prompt": "Same prompt"}, 0)
            assert started.status_code == 200
            assert started.json()["round_prompt_id"] is None

            response = _post_event(
                client,
                session.slug,
                {"type": "set_prompt", "session_prompt_id": prepared_prompt.pk},
                1,
            )

        assert response.status_code == 200
        assert response.json()["round_message"] == "Same prompt"
        assert response.json()["round_prompt_id"] == prepared_prompt.pk
        assert response.json()["version"] == 2

    def test_set_prompt(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        user1 = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        connected = {keeper.slug, user1.slug}

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(connected)),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            start = _post_event(client, session.slug, {"type": "start_room"}, 0)
            assert start.status_code == 200

            resp = _post_event(
                client,
                session.slug,
                {"type": "set_prompt", "prompt": "Updated mid-round"},
                1,
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["round_message"] == "Updated mid-round"
        assert data["round_number"] == 1  # round doesn't change
        assert SessionRound.objects.get(session=session, number=1).prompt == "Updated mid-round"

    def test_set_prompt_non_keeper_rejected(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        user1 = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        connected = {keeper.slug, user1.slug}

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(connected)),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)

        user1_client = Client()
        user1_client.force_login(user1)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(connected)),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(
                user1_client,
                session.slug,
                {"type": "set_prompt", "prompt": "Hijacked"},
                1,
            )

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"

    def test_set_prompt_exceeds_max_length(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        user1 = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, user1)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        connected = {keeper.slug, user1.slug}

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(connected)),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)

            resp = _post_event(
                client,
                session.slug,
                {"type": "set_prompt", "prompt": "x" * 2001},
                1,
            )

        assert resp.status_code == 422


@pytest.mark.django_db
class TestGetState:
    def test_returns_state(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        resp = _get_state(client, session.slug)

        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "waiting_room"
        assert data["session_slug"] == session.slug
        assert data["keeper"] == user.slug

    def test_state_request_does_not_reconcile(self, client_with_user: tuple[Client, User]):
        client, attendee = client_with_user
        keeper = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(attendee)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _get_state(client, session.slug)

        assert resp.status_code == 200
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()

    def test_non_attendee_returns_403(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _get_state(client, session.slug)

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_in_room"
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()

    def test_room_not_found_returns_404(self, client_with_user: tuple[Client, User]):
        client, _ = client_with_user

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _get_state(client, "nonexistent")

        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()

    def test_state_reflects_mutations(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=user)
        session.attendees.add(user)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({user.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.api.mute_all_participants"),
        ):
            _post_event(client, session.slug, {"type": "start_room"}, 0)

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _get_state(client, session.slug)
        assert resp.status_code == 200
        assert resp.json()["status"] == "active"
        assert resp.json()["version"] == 1
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()


@pytest.mark.django_db
class TestReconcileRoom:
    def test_non_keeper_returns_403_without_calling_livekit(self, client_with_user: tuple[Client, User]):
        client, attendee = client_with_user
        keeper = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, attendee)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()

    def test_room_not_found_returns_404_without_calling_livekit(self, client_with_user: tuple[Client, User]):
        client, _ = client_with_user

        with (
            patch("totem.rooms.api.get_room_participants") as mock_connected,
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_reconcile(client, "nonexistent")

        assert resp.status_code == 404
        assert resp.json()["code"] == "not_found"
        mock_connected.assert_not_called()
        mock_publish.assert_not_called()

    def test_reconciles_and_persists_participants(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        session.attendees.add(participant)
        _admit_participant(session, participant)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({keeper.slug, participant.slug}),
            ),
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 200
        assert resp.json()["talking_order"] == [keeper.slug, participant.slug]
        room.refresh_from_db()
        assert room.talking_order == [keeper.slug, participant.slug]
        assert room.state_version == 1
        mock_publish.assert_called_once()
        published_slug, published_state = mock_publish.call_args.args
        assert published_slug == session.slug
        assert published_state.talking_order == [keeper.slug, participant.slug]
        assert published_state.version == 1
        log = RoomEventLog.objects.get(room=room)
        assert log.version == 1
        assert log.event_type == "empty"
        assert log.actor == keeper.slug
        assert log.snapshot == published_state.model_dump(mode="json")

    def test_noop_does_not_increment_version_or_log(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        room.talking_order = [keeper.slug]
        room.save(update_fields=["talking_order"])

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug})),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 200
        assert resp.json()["version"] == 0
        room.refresh_from_db()
        assert room.state_version == 0
        assert not RoomEventLog.objects.filter(room=room).exists()

    def test_preserves_pending_pass_without_writing(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        current_speaker = UserFactory()
        next_speaker = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, current_speaker, next_speaker)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        room.talking_order = [keeper.slug, current_speaker.slug, next_speaker.slug]
        room.status = RoomStatus.ACTIVE
        room.turn_state = TurnState.PASSING
        room.current_speaker = current_speaker.slug
        room.next_speaker = next_speaker.slug
        room.save()

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value=_presence({keeper.slug, next_speaker.slug}),
            ),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 200
        assert resp.json()["current_speaker"] == current_speaker.slug
        assert resp.json()["next_speaker"] == next_speaker.slug
        assert resp.json()["turn_state"] == "passing"
        room.refresh_from_db()
        assert room.current_speaker == current_speaker.slug
        assert room.next_speaker == next_speaker.slug
        assert room.turn_state == TurnState.PASSING
        assert room.state_version == 0
        assert not RoomEventLog.objects.filter(room=room).exists()

    def test_livekit_failure_does_not_mutate_room(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        original_order = room.talking_order

        with (
            patch("totem.rooms.api.get_room_participants", side_effect=LiveKitPermissionError("timeout", "timeout")),
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 504
        room.refresh_from_db()
        assert room.talking_order == original_order
        mock_publish.assert_not_called()

    def test_empty_livekit_room_does_not_clear_active_speakers(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = SessionFactory(start=timezone.now() - datetime.timedelta(minutes=5), space__author=keeper)
        session.attendees.add(keeper, participant)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        room.talking_order = [keeper.slug, participant.slug]
        room.status = RoomStatus.ACTIVE
        room.turn_state = TurnState.PASSING
        room.current_speaker = participant.slug
        room.next_speaker = keeper.slug
        room.save()

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence(set())),
            patch("totem.rooms.api.publish_state") as mock_publish,
        ):
            resp = _post_reconcile(client, session.slug)

        assert resp.status_code == 200
        assert resp.json()["current_speaker"] == participant.slug
        assert resp.json()["next_speaker"] == keeper.slug
        assert resp.json()["turn_state"] == "passing"
        room.refresh_from_db()
        assert room.current_speaker == participant.slug
        assert room.next_speaker == keeper.slug
        assert room.turn_state == TurnState.PASSING
        mock_publish.assert_called_once()


# ---------------------------------------------------------------------------
# Join
# ---------------------------------------------------------------------------

BASE = "/api/mobile/protected/rooms"


def _make_joinable_session(keeper: User, attendees: list[User] | None = None):
    """Create a session that is currently joinable (start time in the near past)."""
    start = timezone.now() - datetime.timedelta(minutes=5)
    session = SessionFactory(
        space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT, start=start
    )
    session.attendees.add(keeper)
    if attendees:
        for u in attendees:
            session.attendees.add(u)
    return session


@pytest.mark.django_db
class TestJoinRoom:
    @pytest.mark.parametrize("is_keeper", [True, False])
    def test_google_meet_join_cannot_create_livekit_room(self, client_with_user, is_keeper):
        client, user = client_with_user
        keeper = user if is_keeper else UserFactory()
        session = _make_joinable_session(keeper, [user])
        session.space.meeting_provider = Space.MeetingProviderChoices.GOOGLE_MEET
        session.space.save(update_fields=["meeting_provider"])
        with patch("totem.rooms.admission.services.get_room_participants") as presence:
            response = client.post(f"{BASE}/{session.slug}/join")
        assert response.status_code == 403
        assert not Room.objects.filter(session=session).exists()
        presence.assert_not_called()

    def test_livekit_backstop_blocks_rejoin_before_presence_lookup(self, client_with_user):
        client, user = client_with_user
        session = _make_joinable_session(user)
        room = Room.objects.get_or_create_for_session(session)
        session.start = timezone.now() - datetime.timedelta(hours=4)
        session.save(update_fields=["start"])
        Room.objects.filter(pk=room.pk).update(date_created=session.start)
        with patch("totem.rooms.admission.services.get_room_participants") as presence:
            response = client.post(f"{BASE}/{session.slug}/join")
        assert response.status_code == 403
        assert response.json()["code"] == "ended"
        presence.assert_not_called()

    def test_join_already_connected(self, client_with_user):
        client, keeper = client_with_user
        session = _make_joinable_session(keeper)
        with (
            patch("totem.rooms.admission.services.create_access_token", return_value="token"),
            patch("totem.rooms.admission.services.get_room_participants", return_value=_presence({keeper.slug})),
        ):
            response = client.post(f"{BASE}/{session.slug}/join")
        assert response.status_code == 200
        assert response.json()["is_already_present"] is True


# ---------------------------------------------------------------------------
# Mute
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestMuteParticipant:
    def test_mute_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        Room.objects.get_or_create_for_session(session)
        info = _admit_participant(session, participant)

        with (
            patch("totem.rooms.api.get_room_participants", return_value={participant.slug: info}),
            patch("totem.rooms.api.mute_participant") as mock_mute,
        ):
            resp = client.post(f"{BASE}/{session.slug}/mute/{participant.slug}")

        assert resp.status_code == 200
        mock_mute.assert_called_once_with(session.slug, participant.slug)

        with (
            patch(
                "totem.rooms.api.get_room_participants",
                return_value={
                    participant.slug: api.ParticipantInfo(
                        identity=participant.slug,
                        state=api.ParticipantInfo.ACTIVE,
                        permission=desired_permissions(False),
                    )
                },
            ),
            patch("totem.rooms.api.mute_participant") as mock_mute,
        ):
            resp = client.post(f"{BASE}/{session.slug}/mute/{participant.slug}")

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_in_room"
        mock_mute.assert_not_called()

    def test_mute_not_keeper(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session.attendees.add(keeper, user)
        Room.objects.get_or_create_for_session(session)

        resp = client.post(f"{BASE}/{session.slug}/mute/some-participant")

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"

    def test_mute_room_not_found(self, client_with_user: tuple[Client, User]):
        client, _ = client_with_user

        resp = client.post(f"{BASE}/nonexistent/mute/some-participant")

        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Mute All
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestMuteAll:
    def test_mute_all_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        Room.objects.get_or_create_for_session(session)
        info = _admit_participant(session, participant)

        with (
            patch("totem.rooms.api.get_room_participants", return_value={participant.slug: info}),
            patch("totem.rooms.api.mute_all_participants") as mock_mute_all,
        ):
            resp = client.post(f"{BASE}/{session.slug}/mute-all")

        assert resp.status_code == 200
        mock_mute_all.assert_called_once_with(
            session.slug, except_identity=keeper.slug, participants=_presence({participant.slug})
        )

    def test_mute_all_not_keeper(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session.attendees.add(keeper, user)
        Room.objects.get_or_create_for_session(session)

        resp = client.post(f"{BASE}/{session.slug}/mute-all")

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"


# ---------------------------------------------------------------------------
# Remove
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestRemoveParticipant:
    def test_remove_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        Room.objects.get_or_create_for_session(session)
        _admit_participant(session, participant)

        with patch("totem.rooms.admission.services.remove_participant") as mock_remove:
            resp = client.post(f"{BASE}/{session.slug}/remove/{participant.slug}")

        assert resp.status_code == 200
        mock_remove.assert_called_once_with(session.slug, participant.slug, RemoveReason.REMOVE)
        assert SessionAdmission.objects.get(session=session, user=participant).decision == AdmissionDecision.REVOKED

    def test_remove_not_keeper(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session.attendees.add(keeper, user)
        Room.objects.get_or_create_for_session(session)

        resp = client.post(f"{BASE}/{session.slug}/remove/some-participant")

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"

    def test_cannot_remove_self(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        session = SessionFactory(space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session.attendees.add(keeper)
        Room.objects.get_or_create_for_session(session)

        resp = client.post(f"{BASE}/{session.slug}/remove/{keeper.slug}")

        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_transition"


# ---------------------------------------------------------------------------
# Disable Camera
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestDisableCamera:
    def test_disable_camera_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        Room.objects.get_or_create_for_session(session)
        info = _admit_participant(session, participant)

        with (
            patch("totem.rooms.api.get_room_participants", return_value={participant.slug: info}),
            patch("totem.rooms.api.disable_camera_participant") as mock_disable,
        ):
            resp = client.post(f"{BASE}/{session.slug}/disable-camera/{participant.slug}")

        assert resp.status_code == 200
        mock_disable.assert_called_once_with(session.slug, participant.slug)

    def test_disable_camera_not_keeper(self, client_with_user: tuple[Client, User]):
        client, user = client_with_user
        keeper = UserFactory()
        session = SessionFactory(space__author=keeper, space__meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
        session.attendees.add(keeper, user)
        Room.objects.get_or_create_for_session(session)

        resp = client.post(f"{BASE}/{session.slug}/disable-camera/some-participant")

        assert resp.status_code == 403
        assert resp.json()["code"] == "not_keeper"

    def test_disable_camera_room_not_found(self, client_with_user: tuple[Client, User]):
        client, _ = client_with_user

        resp = client.post(f"{BASE}/nonexistent/disable-camera/some-participant")

        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Ban / Unban
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestBanParticipant:
    def test_ban_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        session.attendees.add(keeper, participant)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug, participant.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.admission.services.remove_participant"),
        ):
            resp = _post_event(
                client, session.slug, {"type": "ban_participant", "participant_slug": participant.slug}, 0
            )

        assert resp.status_code == 200
        assert participant.slug in resp.json()["banned_participants"]

    def test_ban_calls_remove_participant(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        session.attendees.add(keeper, participant)
        Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug, participant.slug})),
            patch("totem.rooms.api.publish_state"),
            patch("totem.rooms.admission.services.remove_participant") as mock_remove,
        ):
            _post_event(client, session.slug, {"type": "ban_participant", "participant_slug": participant.slug}, 0)

        mock_remove.assert_called_once_with(session.slug, participant.slug, RemoveReason.BAN)


@pytest.mark.django_db
class TestUnbanParticipant:
    def test_unban_success(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, [participant])
        session.attendees.add(keeper, participant)
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        room.banned_participants = [participant.slug]
        room.save()

        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug})),
            patch("totem.rooms.api.publish_state"),
        ):
            resp = _post_event(
                client, session.slug, {"type": "unban_participant", "participant_slug": participant.slug}, 0
            )

        assert resp.status_code == 200
        assert participant.slug not in resp.json()["banned_participants"]

    def test_unbanned_user_can_rejoin(self, client_with_user: tuple[Client, User]):
        client, keeper = client_with_user
        participant = UserFactory()
        session = _make_joinable_session(keeper, attendees=[participant])
        room = Room.objects.get_or_create_for_session(session)
        _admit_attendees(session)
        room.banned_participants = [participant.slug]
        room.save()

        # Banned user cannot join
        participant_client = Client()
        participant_client.force_login(participant)
        with patch("totem.rooms.api.get_room_participants", return_value=set()):
            resp = participant_client.post(f"{BASE}/{session.slug}/join")
        assert resp.status_code == 403
        assert resp.json()["code"] == "banned"

        # Keeper unbans the participant
        with (
            patch("totem.rooms.api.get_room_participants", return_value=_presence({keeper.slug})),
            patch("totem.rooms.api.publish_state"),
        ):
            unban_resp = _post_event(
                client, session.slug, {"type": "unban_participant", "participant_slug": participant.slug}, 0
            )
        assert unban_resp.status_code == 200

        # Unbanned user can now join
        with (
            patch("totem.rooms.admission.services.create_access_token", return_value="fake-jwt-token"),
            patch("totem.rooms.admission.services.get_room_participants", return_value=_presence({keeper.slug})),
        ):
            join_resp = participant_client.post(f"{BASE}/{session.slug}/join")

        assert join_resp.status_code == 200
        assert join_resp.json()["token"] == "fake-jwt-token"
