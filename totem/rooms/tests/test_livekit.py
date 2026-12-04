import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import jwt
import pytest
from django.test import override_settings
from livekit import api

from totem.rooms import livekit
from totem.rooms.livekit import (
    LiveKitConfigurationError,
    apply_participant_permissions,
    create_access_token,
    disable_camera_participant,
    get_connected_participants,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    publish_state,
    remove_participant,
)
from totem.rooms.schemas import RoomState, RoomStatus, TurnState, WaitingRoomDetail
from totem.users.models import User
from totem.users.tests.factories import UserFactory

LK_SETTINGS = {
    "LIVEKIT_API_KEY": "test-key-test-key-test-key-test-key-test-key",
    "LIVEKIT_API_SECRET": "test-secret-test-secret-test-secret-test-secret-test-secret",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_track(track_type: api.TrackType, source: api.TrackSource, sid: str) -> MagicMock:
    track = MagicMock()
    track.type = track_type
    track.source = source
    track.sid = sid
    return track


def _make_participant(
    identity: str, has_audio: bool = True, has_video: bool = True, has_screen_share: bool = False
) -> MagicMock:
    participant = MagicMock()
    participant.identity = identity
    tracks: list[MagicMock] = []
    if has_screen_share:
        # Screen-share tracks come first so type-only matching would pick them
        # over the camera/microphone tracks.
        tracks.append(_make_track(api.TrackType.VIDEO, api.TrackSource.SCREEN_SHARE, "track-screen-789"))
        tracks.append(_make_track(api.TrackType.AUDIO, api.TrackSource.SCREEN_SHARE_AUDIO, "track-screen-audio-987"))
    if has_audio:
        tracks.append(_make_track(api.TrackType.AUDIO, api.TrackSource.MICROPHONE, "track-audio-123"))
    if has_video:
        tracks.append(_make_track(api.TrackType.VIDEO, api.TrackSource.CAMERA, "track-video-456"))
    participant.tracks = tracks
    return participant


def _make_mock_lkapi() -> MagicMock:
    mock = MagicMock()
    mock.room.get_participant = AsyncMock()
    mock.room.mute_published_track = AsyncMock()
    mock.room.list_participants = AsyncMock()
    mock.room.remove_participant = AsyncMock()
    mock.room.update_participant = AsyncMock()
    mock.room.send_data = AsyncMock()
    # Support async context manager: async with _get_api() as lkapi
    mock.__aenter__ = AsyncMock(return_value=mock)
    mock.__aexit__ = AsyncMock(return_value=False)
    return mock


# ---------------------------------------------------------------------------
# create_access_token
# ---------------------------------------------------------------------------


@pytest.mark.django_db
class TestCreateAccessToken:
    @override_settings(**LK_SETTINGS)
    def test_returns_jwt_string(self):
        user = UserFactory()
        session = MagicMock()
        session.slug = "test-session"
        session.attendees.count.return_value = 5

        token = create_access_token(user, session.slug, admission_state="admitted")

        assert isinstance(token, str)
        assert len(token) > 0

    @override_settings(LIVEKIT_API_KEY=None, LIVEKIT_API_SECRET=None)
    def test_raises_when_not_configured(self):
        user = UserFactory()
        session = MagicMock()
        session.slug = "test-session"
        session.attendees.count.return_value = 5

        with pytest.raises(LiveKitConfigurationError):
            create_access_token(user, session.slug, admission_state="admitted")


# ---------------------------------------------------------------------------
# Permission and participant snapshot helpers
# ---------------------------------------------------------------------------


@override_settings(**LK_SETTINGS)
def test_access_token_has_admission_profile_and_short_ttl():
    user = User(slug="user-1", name="User")
    token = create_access_token(user, "room-1", admission_state="waiting")
    claims = jwt.decode(token, LK_SETTINGS["LIVEKIT_API_SECRET"], algorithms=["HS256"])
    assert claims["exp"] - claims["nbf"] == 60
    assert claims["video"]["canPublish"] is False
    assert claims["video"]["canSubscribe"] is False
    assert claims["video"]["canPublishData"] is False
    assert claims["video"]["canUpdateOwnMetadata"] is False
    assert claims["attributes"] == {"totem.admission.state": "waiting"}
    assert claims["roomConfig"]["maxParticipants"] == 10


@override_settings(**LK_SETTINGS)
def test_admitted_token_cannot_update_own_metadata():
    user = User(slug="keeper", name="Keeper")
    token = create_access_token(user, "room-1", admission_state="admitted")
    claims = jwt.decode(token, LK_SETTINGS["LIVEKIT_API_SECRET"], algorithms=["HS256"])
    assert claims["video"]["canUpdateOwnMetadata"] is False
    assert claims["attributes"] == {"totem.admission.state": "admitted"}


def test_sync_updates_stale_attribute_even_when_permissions_match():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.get_participant.return_value = api.ParticipantInfo(
        identity="user-1",
        state=api.ParticipantInfo.ACTIVE,
        permission=livekit.desired_permissions("admitted"),
        attributes={"totem.admission.state": "waiting", "custom": "keep"},
    )
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        livekit.sync_participant_permissions("room-1", "user-1", admission_state="admitted")
    request = mock_lkapi.room.update_participant.await_args.args[0]
    assert request.permission == livekit.desired_permissions("admitted")
    assert dict(request.attributes) == {"totem.admission.state": "admitted"}


def test_participant_has_access_requires_active_and_effective_permissions():
    waiting = api.ParticipantInfo(
        identity="user-1",
        state=api.ParticipantInfo.State.ACTIVE,
        permission=livekit.desired_permissions("waiting"),
    )
    assert not waiting.permission.can_publish
    assert not waiting.permission.can_subscribe
    assert not waiting.permission.can_publish_data
    assert not livekit.participant_has_access(waiting)

    admitted = api.ParticipantInfo(
        identity="user-1",
        state=api.ParticipantInfo.State.ACTIVE,
        permission=livekit.desired_permissions("admitted"),
    )
    assert livekit.participant_has_access(admitted)
    admitted.permission.can_publish_data = False
    assert not livekit.participant_has_access(admitted)


@pytest.mark.parametrize("state", ["admitted", "waiting"])
def test_sync_permissions_reuses_matching_participant_without_update(state: str):
    info = api.ParticipantInfo(
        identity="user-1",
        state=api.ParticipantInfo.ACTIVE,
        permission=livekit.desired_permissions(state),
        attributes={"totem.admission.state": state},
    )
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.get_participant.return_value = info
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert livekit.sync_participant_permissions("room-1", "user-1", admission_state=state) == info
    mock_lkapi.room.update_participant.assert_not_awaited()
    mock_lkapi.room.list_participants.assert_not_awaited()


def test_sync_permissions_returns_updated_participant():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.get_participant.return_value = api.ParticipantInfo(
        identity="user-1", permission=livekit.desired_permissions("waiting"), attributes={"custom": "keep"}
    )
    updated = api.ParticipantInfo(
        identity="user-1", state=api.ParticipantInfo.ACTIVE, permission=livekit.desired_permissions("admitted")
    )
    mock_lkapi.room.update_participant.return_value = updated
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert livekit.sync_participant_permissions("room-1", "user-1", admission_state="admitted") == updated
    mock_lkapi.room.update_participant.assert_awaited_once()
    request = mock_lkapi.room.update_participant.await_args.args[0]
    assert dict(request.attributes) == {"totem.admission.state": "admitted"}
    mock_lkapi.room.list_participants.assert_not_awaited()


def test_sync_permissions_returns_none_for_confirmed_absence():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.get_participant.side_effect = api.TwirpError(code="not_found", msg="missing", status=404)
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert livekit.sync_participant_permissions("room-1", "user-1", admission_state="admitted") is None
    mock_lkapi.room.update_participant.assert_not_awaited()


def test_apply_participant_permissions_updates_removal_state_before_removing():
    participant = api.ParticipantInfo(
        identity="remove",
        state=api.ParticipantInfo.State.ACTIVE,
        attributes={"custom": "keep"},
    )
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[participant, api.ParticipantInfo(identity="admit", state=api.ParticipantInfo.State.ACTIVE)]
    )
    calls = []
    mock_lkapi.room.update_participant.side_effect = lambda request: calls.append(("update", request))
    mock_lkapi.room.remove_participant.side_effect = lambda request: calls.append(("remove", request))

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert apply_participant_permissions("room-1", {"remove": "blocked", "admit": "admitted"}) == {
            "remove",
            "admit",
        }

    removal_updates = [request for action, request in calls if action == "update" and request.identity == "remove"]
    removal_calls = [request for action, request in calls if action == "remove"]
    assert calls.index(("update", removal_updates[0])) < calls.index(("remove", removal_calls[0]))
    update = removal_updates[0]
    assert dict(update.attributes) == {"totem.admission.state": "blocked"}
    assert not update.permission.can_publish


def test_apply_participant_permissions_keeps_revoked_participant_waiting_and_restricted():
    participant = api.ParticipantInfo(
        identity="revoked",
        state=api.ParticipantInfo.State.ACTIVE,
        permission=livekit.desired_permissions("admitted"),
        attributes={"totem.admission.state": "admitted"},
    )
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=[participant])

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert apply_participant_permissions("room-1", {"revoked": "waiting"}) == {"revoked"}

    mock_lkapi.room.update_participant.assert_awaited_once()
    request = mock_lkapi.room.update_participant.await_args.args[0]
    assert request.permission == livekit.desired_permissions("waiting")
    assert dict(request.attributes) == {"totem.admission.state": "waiting"}
    mock_lkapi.room.remove_participant.assert_not_awaited()


def test_apply_participant_permissions_removes_even_when_state_update_fails():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[api.ParticipantInfo(identity="remove", state=api.ParticipantInfo.State.ACTIVE)]
    )
    mock_lkapi.room.update_participant.side_effect = api.TwirpError(code="unavailable", msg="offline", status=503)

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        with pytest.raises(livekit.LiveKitPermissionError):
            apply_participant_permissions("room-1", {"remove": "blocked"})

    mock_lkapi.room.update_participant.assert_awaited_once()
    mock_lkapi.room.remove_participant.assert_awaited_once()
    assert mock_lkapi.room.remove_participant.await_args.args[0].revoke_token_ts > 0


def test_apply_participant_permissions_updates_admission_and_removes_in_batch():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[
            api.ParticipantInfo(identity=identity, state=api.ParticipantInfo.State.ACTIVE)
            for identity in ("admit", "restrict", "remove")
        ]
    )
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        confirmed = apply_participant_permissions(
            "room-1", {"admit": "admitted", "restrict": "waiting", "remove": "blocked"}
        )

    assert confirmed == {"admit", "restrict", "remove"}
    mock_lkapi.room.list_participants.assert_awaited_once()
    mock_lkapi.room.get_participant.assert_not_awaited()
    assert {
        call.args[0].identity: call.args[0].permission for call in mock_lkapi.room.update_participant.await_args_list
    } == {
        "admit": livekit.desired_permissions("admitted"),
        "restrict": livekit.desired_permissions("waiting"),
        "remove": livekit.desired_permissions("waiting"),
    }
    mock_lkapi.room.remove_participant.assert_awaited_once()
    removal = mock_lkapi.room.remove_participant.await_args.args[0]
    assert removal.identity == "remove"
    assert removal.revoke_token_ts > 0

    assert mock_lkapi.__aexit__.await_count == 5


def test_apply_participant_permissions_waits_for_other_operations_after_failure():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[
            api.ParticipantInfo(identity=identity, state=api.ParticipantInfo.ACTIVE) for identity in ("fail", "succeed")
        ]
    )
    completed = []

    async def update(request):
        if request.identity == "fail":
            raise api.TwirpError(code="unavailable", msg="offline", status=503)
        await asyncio.sleep(0.01)
        completed.append(request.identity)

    mock_lkapi.room.update_participant.side_effect = update
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        with pytest.raises(livekit.LiveKitPermissionError) as error:
            apply_participant_permissions("room-1", {"fail": "admitted", "succeed": "admitted"})
    assert error.value.code == "unavailable"
    assert completed == ["succeed"]
    assert mock_lkapi.__aexit__.await_count == 3


def test_apply_participant_permissions_timeout_waits_for_other_operations():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[
            api.ParticipantInfo(identity=identity, state=api.ParticipantInfo.ACTIVE) for identity in ("slow", "succeed")
        ]
    )
    completed = []

    async def update(request):
        if request.identity == "slow":
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(0.005)
            completed.append(request.identity)

    mock_lkapi.room.update_participant.side_effect = update
    with (
        patch("totem.rooms.livekit._get_api", return_value=mock_lkapi),
        patch("totem.rooms.livekit.PERMISSION_UPDATE_TIMEOUT_SECONDS", 0.05),
        pytest.raises(livekit.LiveKitPermissionError) as error,
    ):
        apply_participant_permissions("room-1", {"slow": "admitted", "succeed": "admitted"})
    assert error.value.code == "timeout"
    assert completed == ["succeed"]
    assert mock_lkapi.__aexit__.await_count == 3


def test_apply_participant_permissions_confirms_absent_removal():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.remove_participant.side_effect = api.TwirpError(code="not_found", msg="missing", status=404)
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert apply_participant_permissions("room-1", {"missing": "blocked"}) == {"missing"}
    mock_lkapi.room.list_participants.assert_not_awaited()
    mock_lkapi.room.update_participant.assert_awaited_once()
    assert mock_lkapi.room.remove_participant.await_args.args[0].revoke_token_ts > 0
    assert mock_lkapi.__aexit__.await_count == 2


def test_apply_participant_permissions_skips_unchanged_profiles_and_batches_mismatches():
    unchanged = api.ParticipantInfo(
        identity="unchanged",
        state=api.ParticipantInfo.State.ACTIVE,
        permission=livekit.desired_permissions("admitted"),
        attributes={"totem.admission.state": "admitted"},
    )
    mismatched = api.ParticipantInfo(
        identity="mismatched",
        state=api.ParticipantInfo.State.ACTIVE,
        permission=livekit.desired_permissions("admitted"),
    )
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=[unchanged, mismatched])
    updated = api.ParticipantInfo(
        identity="mismatched", state=api.ParticipantInfo.State.ACTIVE, permission=livekit.desired_permissions("waiting")
    )
    mock_lkapi.room.update_participant.return_value = updated

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        confirmed = apply_participant_permissions("room-1", {"unchanged": "admitted", "mismatched": "waiting"})

    assert confirmed == {"unchanged", "mismatched"}
    mock_lkapi.room.list_participants.assert_awaited_once()
    mock_lkapi.room.get_participant.assert_not_awaited()
    mock_lkapi.room.update_participant.assert_awaited_once()
    assert mock_lkapi.room.update_participant.await_args.args[0].identity == "mismatched"
    assert mock_lkapi.room.update_participant.await_args.args[0].permission == livekit.desired_permissions("waiting")


def test_apply_participant_permissions_retry_only_updates_remaining_mismatch():
    participants = {
        identity: api.ParticipantInfo(
            identity=identity,
            state=api.ParticipantInfo.ACTIVE,
            permission=livekit.desired_permissions("waiting"),
            attributes={"totem.admission.state": "waiting"},
        )
        for identity in ("first", "second")
    }
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=list(participants.values()))
    attempts = []

    async def update(request):
        attempts.append(request.identity)
        if request.identity == "second" and attempts.count("second") == 1:
            raise api.TwirpError(code="unavailable", msg="offline", status=503)
        participants[request.identity].permission.CopyFrom(request.permission)
        participants[request.identity].attributes.update(request.attributes)
        return participants[request.identity]

    mock_lkapi.room.update_participant.side_effect = update
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        with pytest.raises(livekit.LiveKitPermissionError):
            apply_participant_permissions("room-1", {"first": "admitted", "second": "admitted"})
        assert apply_participant_permissions("room-1", {"first": "admitted", "second": "admitted"}) == {
            "first",
            "second",
        }

    assert attempts.count("first") == 1
    assert attempts.count("second") == 2


def test_apply_participant_permissions_detects_any_permission_field_difference():
    current_permission = livekit.desired_permissions("admitted")
    current_permission.can_update_metadata = True
    participant = api.ParticipantInfo(
        identity="user-1", state=api.ParticipantInfo.State.ACTIVE, permission=current_permission
    )
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=[participant])

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        confirmed = apply_participant_permissions("room-1", {"user-1": "admitted"})

    assert confirmed == {"user-1"}
    mock_lkapi.room.list_participants.assert_awaited_once()
    mock_lkapi.room.get_participant.assert_not_awaited()
    mock_lkapi.room.update_participant.assert_awaited_once()
    assert mock_lkapi.room.update_participant.await_args.args[0].permission == livekit.desired_permissions("admitted")


def test_apply_participant_permissions_omits_disconnected_and_absent_participants():
    disconnected = api.ParticipantInfo(identity="disconnected", state=api.ParticipantInfo.State.DISCONNECTED)
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=[disconnected])

    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        confirmed = apply_participant_permissions("room-1", {"disconnected": "admitted", "absent": "waiting"})

    assert confirmed == set()
    mock_lkapi.room.list_participants.assert_awaited_once()
    mock_lkapi.room.get_participant.assert_not_awaited()
    mock_lkapi.room.update_participant.assert_not_awaited()
    mock_lkapi.room.remove_participant.assert_not_awaited()


def test_apply_participant_permissions_excludes_update_not_found_after_snapshot():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(
        participants=[api.ParticipantInfo(identity="missing", state=api.ParticipantInfo.State.ACTIVE)]
    )
    mock_lkapi.room.update_participant.side_effect = api.TwirpError(code="not_found", msg="missing", status=404)
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert apply_participant_permissions("room-1", {"missing": "admitted"}) == set()
    mock_lkapi.room.list_participants.assert_awaited_once()
    mock_lkapi.room.update_participant.assert_awaited_once()


def test_room_participants_returns_snapshot_and_only_missing_room_is_empty():
    info = api.ParticipantInfo(identity="user-1", state=api.ParticipantInfo.State.ACTIVE)
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.return_value = SimpleNamespace(participants=[info])
    with patch("totem.rooms.livekit._get_api", return_value=mock_lkapi):
        assert get_room_participants("room-1") == {"user-1": info}


def test_room_participants_does_not_turn_outages_into_empty_snapshots():
    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.side_effect = api.TwirpError(code="unavailable", msg="offline", status=503)
    with (
        patch("totem.rooms.livekit._get_api", return_value=mock_lkapi),
        pytest.raises(livekit.LiveKitPermissionError, match="offline"),
    ):
        get_room_participants("room-1")


def test_room_participant_lookup_classifies_timeout_and_network_errors():
    import aiohttp

    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.side_effect = TimeoutError
    with (
        patch("totem.rooms.livekit._get_api", return_value=mock_lkapi),
        patch("totem.rooms.livekit.PERMISSION_UPDATE_TIMEOUT_SECONDS", 0.01),
        pytest.raises(livekit.LiveKitPermissionError) as timeout_error,
    ):
        get_room_participants("room-timeout")
    assert timeout_error.value.code == "timeout"

    mock_lkapi = _make_mock_lkapi()
    mock_lkapi.room.list_participants.side_effect = aiohttp.ClientError("offline")
    with (
        patch("totem.rooms.livekit._get_api", return_value=mock_lkapi),
        pytest.raises(livekit.LiveKitPermissionError) as network_error,
    ):
        get_room_participants("room-network")
    assert network_error.value.code == "unavailable"


@override_settings(LIVEKIT_API_KEY=None, LIVEKIT_API_SECRET=None)
def test_room_participant_lookup_preserves_configuration_error():
    with pytest.raises(LiveKitConfigurationError):
        get_room_participants("room-1")


# ---------------------------------------------------------------------------
# get_connected_participants
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestGetConnectedParticipants:
    @override_settings(**LK_SETTINGS)
    def test_excludes_disconnected_participants(self):
        connected = _make_participant("user-1")
        connected.state = api.ParticipantInfo.State.ACTIVE

        disconnected = _make_participant("user-2")
        disconnected.state = api.ParticipantInfo.State.DISCONNECTED

        mock_resp = MagicMock()
        mock_resp.participants = [connected, disconnected]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            identities = get_connected_participants("room-1")

        assert identities == {"user-1"}

    @override_settings(**LK_SETTINGS)
    def test_returns_empty_set_when_all_disconnected(self):
        disconnected_1 = _make_participant("user-1")
        disconnected_1.state = api.ParticipantInfo.State.DISCONNECTED

        disconnected_2 = _make_participant("user-2")
        disconnected_2.state = api.ParticipantInfo.State.DISCONNECTED

        mock_resp = MagicMock()
        mock_resp.participants = [disconnected_1, disconnected_2]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            identities = get_connected_participants("room-1")

        assert identities == set()

    @override_settings(**LK_SETTINGS)
    def test_returns_none_when_livekit_unreachable(self):
        with patch(
            "totem.rooms.livekit._get_connected_participants",
            side_effect=api.TwirpError(code="500", status=1, msg="livekit unavailable"),
        ):
            identities = get_connected_participants("room-1")

        assert identities is None


# ---------------------------------------------------------------------------
# mute_participant
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestMuteParticipant:
    @override_settings(**LK_SETTINGS)
    def test_mutes_audio_track(self):
        participant = _make_participant("user-1")
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_called_once()
        req = mock_lkapi.room.mute_published_track.call_args[0][0]
        assert req.room == "room-1"
        assert req.identity == "user-1"
        assert req.muted is True

    @override_settings(**LK_SETTINGS)
    def test_mutes_microphone_not_screen_share_audio(self):
        participant = _make_participant("user-1", has_screen_share=True)
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_called_once()
        req = mock_lkapi.room.mute_published_track.call_args[0][0]
        assert req.track_sid == "track-audio-123"

    @override_settings(**LK_SETTINGS)
    def test_no_audio_track_is_noop(self):
        participant = _make_participant("user-1", has_audio=False)
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_not_called()

    @override_settings(**LK_SETTINGS)
    def test_participant_not_found_is_noop(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = None

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_not_called()


# ---------------------------------------------------------------------------
# mute_all_participants
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestMuteAllParticipants:
    @override_settings(**LK_SETTINGS)
    def test_mutes_all_except_identity(self):
        p1 = _make_participant("user-1")
        p2 = _make_participant("user-2")
        p3 = _make_participant("keeper")

        mock_resp = MagicMock()
        mock_resp.participants = [p1, p2, p3]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_all_participants("room-1", except_identity="keeper")

        # Should mute user-1 and user-2, skip keeper
        assert mock_lkapi.room.mute_published_track.call_count == 2

    @override_settings(**LK_SETTINGS)
    def test_mutes_all_when_no_exception(self):
        p1 = _make_participant("user-1")
        p2 = _make_participant("user-2")

        mock_resp = MagicMock()
        mock_resp.participants = [p1, p2]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_all_participants("room-1")

        assert mock_lkapi.room.mute_published_track.call_count == 2

    @override_settings(**LK_SETTINGS)
    def test_skips_screen_share_audio_tracks(self):
        p1 = _make_participant("user-1", has_screen_share=True)
        p2 = _make_participant("user-2")

        mock_resp = MagicMock()
        mock_resp.participants = [p1, p2]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            mute_all_participants("room-1")

        muted_sids = {call[0][0].track_sid for call in mock_lkapi.room.mute_published_track.call_args_list}
        assert muted_sids == {"track-audio-123"}


# ---------------------------------------------------------------------------
# disable_camera_participant
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestDisableCameraParticipant:
    @override_settings(**LK_SETTINGS)
    def test_disables_video_track(self):
        participant = _make_participant("user-1")
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            disable_camera_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_called_once()
        req = mock_lkapi.room.mute_published_track.call_args[0][0]
        assert req.room == "room-1"
        assert req.identity == "user-1"
        assert req.track_sid == "track-video-456"
        assert req.muted is True

    @override_settings(**LK_SETTINGS)
    def test_mutes_camera_not_screen_share(self):
        participant = _make_participant("user-1", has_screen_share=True)
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            disable_camera_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_called_once()
        req = mock_lkapi.room.mute_published_track.call_args[0][0]
        assert req.track_sid == "track-video-456"

    @override_settings(**LK_SETTINGS)
    def test_no_video_track_is_noop(self):
        participant = _make_participant("user-1", has_video=False)
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = participant

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            disable_camera_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_not_called()

    @override_settings(**LK_SETTINGS)
    def test_participant_not_found_is_noop(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.get_participant.return_value = None

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            disable_camera_participant("room-1", "user-1")

        mock_lkapi.room.mute_published_track.assert_not_called()


class TestPublishState:
    def _state(self) -> RoomState:
        return RoomState(
            session_slug="room-1",
            version=7,
            status=RoomStatus.WAITING_ROOM,
            turn_state=TurnState.SPEAKING,
            status_detail=WaitingRoomDetail(),
            talking_order=["keeper-1", "user-2"],
            keeper="keeper-1",
            round_number=3,
        )

    @override_settings(**LK_SETTINGS)
    def test_publishes_exact_room_state_json(self):
        mock_lkapi = _make_mock_lkapi()

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            publish_state("room-1", self._state())

        request = mock_lkapi.room.update_room_metadata.call_args.kwargs["update"]
        assert request.room == "room-1"
        assert request.metadata == self._state().model_dump_json()

    @override_settings(**LK_SETTINGS)
    def test_missing_room_is_not_logged_as_an_error(self, caplog):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.update_room_metadata = AsyncMock(
            side_effect=api.TwirpError(code="not_found", msg="requested room does not exist", status=404)
        )
        with (
            patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi),
            caplog.at_level(logging.DEBUG, logger="totem.rooms.livekit"),
        ):
            publish_state("room-absent", self._state())

        mock_lkapi.room.update_room_metadata.assert_awaited_once()
        assert not [record for record in caplog.records if record.levelno >= logging.ERROR]

    @override_settings(**LK_SETTINGS)
    def test_timeout_is_logged_and_swallowed(self, caplog):
        mock_lkapi = _make_mock_lkapi()

        async def slow_request(*args, **kwargs):
            await asyncio.sleep(1)

        mock_lkapi.room.update_room_metadata.side_effect = slow_request
        with (
            patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi),
            patch("totem.rooms.livekit.PERMISSION_UPDATE_TIMEOUT_SECONDS", 0.01),
            caplog.at_level(logging.ERROR, logger="totem.rooms.livekit"),
        ):
            publish_state("room-timeout", self._state())

        assert "Failed to publish room state for session room-timeout" in caplog.text
        assert "timed out" in caplog.text.lower()

    @pytest.mark.parametrize("failure", [LiveKitConfigurationError("not configured"), OSError("offline")])
    def test_configuration_and_infrastructure_errors_are_logged_and_swallowed(self, failure, caplog):
        with (
            patch("totem.rooms.livekit._get_api", side_effect=failure),
            caplog.at_level(logging.ERROR, logger="totem.rooms.livekit"),
        ):
            publish_state("room-1", self._state())

        assert "Failed to publish room state for session room-1" in caplog.text
        assert str(failure) in caplog.text


# ---------------------------------------------------------------------------
# remove_participant
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestRemoveParticipant:
    @override_settings(**LK_SETTINGS)
    def test_removes_participant(self):
        mock_lkapi = _make_mock_lkapi()

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            assert remove_participant("room-1", "user-1") is None

        mock_lkapi.room.update_participant.assert_not_awaited()
        mock_lkapi.room.remove_participant.assert_called_once()
        assert mock_lkapi.room.remove_participant.call_args.args[0].revoke_token_ts > 0

    @override_settings(**LK_SETTINGS)
    def test_updates_admission_state_before_removing_when_provided(self):
        mock_lkapi = _make_mock_lkapi()
        calls = []
        mock_lkapi.room.update_participant.side_effect = lambda request: calls.append(("update", request))
        mock_lkapi.room.remove_participant.side_effect = lambda request: calls.append(("remove", request))

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            remove_participant("room-1", "user-1", admission_state="blocked")

        assert [action for action, _ in calls] == ["update", "remove"]
        update = calls[0][1]
        assert dict(update.attributes) == {"totem.admission.state": "blocked"}
        assert not update.permission.can_publish

    @override_settings(**LK_SETTINGS)
    def test_raises_on_failure(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.remove_participant.side_effect = Exception("API error")

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            with pytest.raises(Exception, match="API error"):
                remove_participant("room-1", "user-1")
