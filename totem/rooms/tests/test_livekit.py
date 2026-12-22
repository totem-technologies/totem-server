from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.test import override_settings
from livekit import api

from totem.rooms.livekit import (
    LiveKitConfigurationError,
    create_access_token,
    disable_camera_participant,
    get_connected_participants,
    mute_all_participants,
    mute_participant,
    publish_everyone_message,
    remove_participant,
)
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

        token = create_access_token(user, session.slug)

        assert isinstance(token, str)
        assert len(token) > 0

    @override_settings(LIVEKIT_API_KEY=None, LIVEKIT_API_SECRET=None)
    def test_raises_when_not_configured(self):
        user = UserFactory()
        session = MagicMock()
        session.slug = "test-session"
        session.attendees.count.return_value = 5

        with pytest.raises(LiveKitConfigurationError):
            create_access_token(user, session.slug)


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
# publish_everyone_message
# ---------------------------------------------------------------------------


@pytest.mark.enable_socket
class TestPublishEveryoneMessage:
    @override_settings(**LK_SETTINGS)
    def test_publishes_reliable_payload_on_dedicated_topic(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.send_data = AsyncMock()
        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            publish_everyone_message("room-1", {"action": "unsend", "message_id": "m-1"})
        request = mock_lkapi.room.send_data.call_args.args[0]
        assert request.room == "room-1"
        assert request.topic == "totem-everyone-message"
        assert request.kind == api.DataPacket.Kind.RELIABLE
        assert request.data == b'{"action":"unsend","message_id":"m-1"}'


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
    @override_settings(**LK_SETTINGS)
    def test_removes_participant(self):
        mock_lkapi = _make_mock_lkapi()

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            remove_participant("room-1", "user-1")

        mock_lkapi.room.remove_participant.assert_called_once()

    @override_settings(**LK_SETTINGS)
    def test_raises_on_failure(self):
        mock_lkapi = _make_mock_lkapi()
        mock_lkapi.room.remove_participant.side_effect = Exception("API error")

        with patch("totem.rooms.livekit.api.LiveKitAPI", return_value=mock_lkapi):
            with pytest.raises(Exception, match="API error"):
                remove_participant("room-1", "user-1")
