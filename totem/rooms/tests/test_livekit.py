import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import jwt
import pytest
from django.test import override_settings
from livekit import api

from totem.rooms import livekit
from totem.rooms.livekit import (
    LiveKitConfigurationError,
    create_access_token,
    disable_camera_participant,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    remove_participant,
)
from totem.rooms.schemas import RemoveReason
from totem.users.models import User
from totem.users.tests.factories import UserFactory

LK_SETTINGS = {
    "LIVEKIT_URL": "ws://localhost:7880",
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

        token = create_access_token(user, session.slug, admitted=True)

        assert isinstance(token, str)
        assert len(token) > 0

    @override_settings(LIVEKIT_API_KEY=None, LIVEKIT_API_SECRET=None)
    def test_raises_when_not_configured(self):
        user = UserFactory()
        session = MagicMock()
        session.slug = "test-session"
        session.attendees.count.return_value = 5

        with pytest.raises(LiveKitConfigurationError):
            create_access_token(user, session.slug, admitted=True)


# ---------------------------------------------------------------------------
# get_connected_participants
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestGetRoomParticipants:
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
            participants = get_room_participants("room-1")

        assert participants == {"user-1": connected}

    @override_settings(**LK_SETTINGS)
    def test_returns_empty_snapshot_when_all_disconnected(self):
        disconnected_1 = _make_participant("user-1")
        disconnected_1.state = api.ParticipantInfo.State.DISCONNECTED

        disconnected_2 = _make_participant("user-2")
        disconnected_2.state = api.ParticipantInfo.State.DISCONNECTED

        mock_resp = MagicMock()
        mock_resp.participants = [disconnected_1, disconnected_2]

        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.return_value = mock_resp

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            participants = get_room_participants("room-1")

        assert participants == {}

    @override_settings(**LK_SETTINGS)
    def test_presence_errors_are_not_empty_snapshots(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.list_participants.side_effect = api.TwirpError(
            code="unavailable", status=503, msg="livekit unavailable"
        )
        with (
            patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi),
            pytest.raises(livekit.LiveKitPermissionError) as exc,
        ):
            get_room_participants("room-1")
        assert exc.value.code == "unavailable"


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


# ---------------------------------------------------------------------------
# remove_participant
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestRemoveParticipant:
    @pytest.mark.parametrize("reason", list(RemoveReason))
    @override_settings(**LK_SETTINGS)
    def test_removes_participant(self, reason):
        mock_lkapi = _make_mock_lkapi()
        calls = []
        mock_lkapi.room.send_data.side_effect = lambda request: calls.append("notify")
        mock_lkapi.room.remove_participant.side_effect = lambda request: calls.append("remove")

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            remove_participant("room-1", "user-1", reason)

        request = mock_lkapi.room.send_data.await_args.args[0]
        assert request.room == "room-1"
        assert request.topic == "lk-participant-removed-topic"
        assert request.kind == api.DataPacket.Kind.RELIABLE
        assert list(request.destination_identities) == ["user-1"]
        assert json.loads(request.data) == {
            "action": "remove_participant",
            "identity": "user-1",
            "reason": reason.value,
        }
        assert calls == ["notify", "remove"]
        removal = mock_lkapi.room.remove_participant.await_args.args[0]
        assert (removal.room, removal.identity) == ("room-1", "user-1")
        assert removal.revoke_token_ts > 0

    @pytest.mark.parametrize("error", [RuntimeError("send failed"), TimeoutError()])
    @override_settings(**LK_SETTINGS)
    def test_notification_failure_does_not_prevent_removal(self, error):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.send_data.side_effect = error

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            remove_participant("room-1", "user-1")

        mock_lkapi.room.remove_participant.assert_awaited_once()

    @pytest.mark.parametrize("message", ["participant not found", "room not found"])
    @override_settings(**LK_SETTINGS)
    def test_already_absent_after_notification_is_success(self, message):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.remove_participant.side_effect = api.TwirpError(code="not_found", msg=message, status=404)

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            remove_participant("room-1", "user-1")

        mock_lkapi.room.send_data.assert_awaited_once()
        mock_lkapi.room.remove_participant.assert_awaited_once()

    @pytest.mark.parametrize("error", [Exception("API error"), aiohttp.ClientConnectionError("API error")])
    @override_settings(**LK_SETTINGS)
    def test_raises_on_failure(self, error):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.remove_participant.side_effect = error

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            with pytest.raises(Exception, match="API error"):
                remove_participant("room-1", "user-1")


KEY = "test-key-test-key-test-key-test-key-test-key"
SECRET = "test-secret-test-secret-test-secret-test-secret-test-secret"


def participant(sid="PA_1", *, admitted=True, state=api.ParticipantInfo.ACTIVE):
    return api.ParticipantInfo(
        sid=sid,
        identity="user",
        state=state,
        permission=api.ParticipantPermission(can_publish=admitted, can_subscribe=admitted, can_publish_data=admitted),
    )


def mock_api(*snapshots):
    client = MagicMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=None)
    client.room.get_participant = AsyncMock(side_effect=list(snapshots))
    client.room.update_participant = AsyncMock()
    client.room.remove_participant = AsyncMock()
    return client


@pytest.mark.parametrize("admitted", [True, False])
@override_settings(LIVEKIT_API_KEY=KEY, LIVEKIT_API_SECRET=SECRET)
def test_token_permission_profiles(admitted):
    user = User(slug="user", name="Name")
    claims = jwt.decode(livekit.create_access_token(user, "room", admitted=admitted), SECRET, algorithms=["HS256"])
    assert claims["sub"] == "user"
    assert claims["exp"] - claims["nbf"] == 60
    assert claims["video"]["roomJoin"] is True
    assert claims["video"]["canPublish"] is admitted
    assert claims["video"]["canSubscribe"] is admitted
    assert claims["video"]["canPublishData"] is admitted
    assert claims["video"]["roomAdmin"] is False
    assert claims["video"]["hidden"] is False
    assert claims["roomConfig"]["maxParticipants"] == 15


def test_desired_permissions_and_access_policy():
    admitted = participant()
    waiting = participant(admitted=False)
    disconnected = participant(state=api.ParticipantInfo.DISCONNECTED)
    assert livekit.participant_has_access(admitted)
    assert not livekit.participant_has_access(waiting)
    assert not livekit.participant_has_access(disconnected)
    assert livekit.desired_permissions(False).can_publish is False


def test_update_permissions_does_not_read_or_verify():
    client = mock_api()
    with patch.object(livekit, "_get_api", return_value=client):
        assert livekit.update_participant_permissions("room", "user", admitted=False)
    client.room.get_participant.assert_not_awaited()
    assert client.room.update_participant.await_args.args[0].permission == livekit.desired_permissions(False)


def test_missing_participant_update_returns_false():
    client = mock_api()
    client.room.update_participant.side_effect = api.TwirpError(code="not_found", msg="not found", status=404)
    with patch.object(livekit, "_get_api", return_value=client):
        assert livekit.update_participant_permissions("room", "user", admitted=False) is False


def test_room_participants_maps_missing_room_to_empty_and_preserves_info():
    client = mock_api()
    active = participant()
    client.room.list_participants = AsyncMock(return_value=SimpleNamespace(participants=[active]))
    with patch.object(livekit, "_get_api", return_value=client):
        assert livekit.get_room_participants("room") == {"user": active}


def test_remove_uses_revocation_and_reports_missing():
    client = mock_api()
    client.room.send_data = AsyncMock()
    client.room.remove_participant.side_effect = api.TwirpError(code="not_found", msg="not found", status=404)
    with patch.object(livekit, "_get_api", return_value=client):
        assert livekit.remove_participant("room", "user") is False
    assert client.room.remove_participant.await_args.args[0].revoke_token_ts > 0


def test_token_requires_explicit_admission():
    with pytest.raises(TypeError):
        livekit.create_access_token(User(slug="user", name=""), "room")
