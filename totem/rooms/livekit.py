"""
LiveKit integration helpers.

All LiveKit API calls live here — nowhere else in the app talks to LiveKit.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta

import aiohttp
from asgiref.sync import async_to_sync
from django.conf import settings
from livekit import api

from totem.users.models import User

from .schemas import RemoveReason, RoomState

logger = logging.getLogger(__name__)


def _get_api():
    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        raise LiveKitConfigurationError("LiveKit API key or secret not configured")
    return api.LiveKitAPI(
        api_key=settings.LIVEKIT_API_KEY,
        api_secret=settings.LIVEKIT_API_SECRET,
    )


async def _raw_list_participants(room_name: str, lkapi: api.LiveKitAPI) -> api.ListParticipantsResponse:
    return await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))


async def _get_connected_participants(room_name: str) -> set[str]:
    return set(await _list_participants(room_name, missing_is_empty=False))


async def _publish_state(room_name: str, state: RoomState) -> None:
    async with _bounded_api() as lkapi:
        await lkapi.room.update_room_metadata(
            update=api.UpdateRoomMetadataRequest(
                room=room_name,
                metadata=state.model_dump_json(),
            )
        )


@async_to_sync
async def get_connected_participants(room_name: str) -> set[str] | None:
    """
    Returns the set of user slugs currently connected to the LiveKit room.
    Returns None when LiveKit is unreachable so callers can distinguish
    "empty room" from "could not check room".
    """
    try:
        return await _get_connected_participants(room_name)
    except (api.TwirpError, LiveKitPermissionError):
        logger.debug("Could not fetch participants for room %s", room_name, exc_info=True)
        return None


@async_to_sync
async def publish_state(room_name: str, state: RoomState) -> None:
    """
    Publishes the state snapshot to LiveKit room metadata.
    Synchronous and bounded — failures are logged but don't raise.
    """
    try:
        await _publish_state(room_name, state)
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            logger.debug("LiveKit room %s does not exist; no room state to publish", room_name)
        else:
            logger.exception("Failed to publish room state for session %s", room_name)
    except Exception:
        logger.exception("Failed to publish room state for session %s", room_name)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ROOM_EMPTY_TIMEOUT_SECONDS = 60 * 60  # 1 hour
MAX_PARTICIPANTS = 10

ACCESS_TOKEN_TTL_SECONDS = 60
PERMISSION_UPDATE_TIMEOUT_SECONDS = 5


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LiveKitConfigurationError(Exception):
    """Raised when LiveKit API key/secret are not configured."""


class LiveKitPermissionError(Exception):
    """A bounded LiveKit operation failed."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def desired_permissions(admitted: bool) -> api.ParticipantPermission:
    return api.ParticipantPermission(
        can_publish=admitted,
        can_subscribe=admitted,
        can_publish_data=admitted,
    )


def participant_has_access(participant: api.ParticipantInfo) -> bool:
    return (
        participant.state == api.ParticipantInfo.State.ACTIVE
        and participant.HasField("permission")
        and participant.permission.can_publish
        and participant.permission.can_subscribe
        and participant.permission.can_publish_data
    )


@asynccontextmanager
async def _bounded_api() -> AsyncIterator[api.LiveKitAPI]:
    try:
        async with asyncio.timeout(PERMISSION_UPDATE_TIMEOUT_SECONDS):
            async with _get_api() as lkapi:
                yield lkapi
    except TimeoutError as exc:
        raise LiveKitPermissionError("timeout", "LiveKit request timed out") from exc
    except api.TwirpError as exc:
        code = "not_found" if exc.code == "not_found" else "unavailable"
        raise LiveKitPermissionError(code, str(exc)) from exc
    except (aiohttp.ClientError, OSError) as exc:
        raise LiveKitPermissionError("unavailable", str(exc)) from exc


async def _list_participants(room_name: str, *, missing_is_empty: bool = True) -> dict[str, api.ParticipantInfo]:
    try:
        async with _bounded_api() as lkapi:
            response = await _raw_list_participants(room_name, lkapi)
    except LiveKitPermissionError as exc:
        if missing_is_empty and exc.code == "not_found":
            return {}
        raise
    return {
        participant.identity: participant
        for participant in response.participants
        if participant.state != api.ParticipantInfo.State.DISCONNECTED
    }


get_room_participants = async_to_sync(_list_participants)


# ---------------------------------------------------------------------------
# Token generation
# ---------------------------------------------------------------------------


def create_access_token(user: User, room_name: str, *, admitted: bool, admission_state: str) -> str:
    """
    Create a LiveKit access token for a user to join a session room.
    Raises LiveKitConfigurationError if LiveKit is not configured.
    """
    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        raise LiveKitConfigurationError("LiveKit API key and secret are not configured.")

    permission = desired_permissions(admitted)
    token = (
        api.AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
        .with_identity(user.slug)
        .with_name(user.name or "Anonymous")
        .with_attributes({"totem.admission.state": admission_state})
        .with_ttl(timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS))
        .with_grants(
            api.VideoGrants(
                room=room_name,
                room_join=True,
                room_admin=False,
                can_publish=permission.can_publish,
                can_subscribe=permission.can_subscribe,
                can_publish_data=permission.can_publish_data,
                can_update_own_metadata=False,
                hidden=permission.hidden,
            )
        )
        .with_room_config(
            config=api.RoomConfiguration(
                name=room_name,
                empty_timeout=ROOM_EMPTY_TIMEOUT_SECONDS,
                max_participants=MAX_PARTICIPANTS,
            )
        )
    )

    return token.to_jwt()


async def _update_participant_permissions(
    room_name: str, identity: str, *, admitted: bool, admission_state: str
) -> bool:
    try:
        async with _bounded_api() as lkapi:
            await lkapi.room.update_participant(
                api.UpdateParticipantRequest(
                    room=room_name,
                    identity=identity,
                    permission=desired_permissions(admitted),
                    attributes={"totem.admission.state": admission_state},
                )
            )
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            return False
        raise
    return True


def _attributes_match(participant: api.ParticipantInfo, admission_state: str) -> bool:
    return participant.attributes.get("totem.admission.state") == admission_state


def _permissions_match(participant: api.ParticipantInfo, admitted: bool, admission_state: str) -> bool:
    return (
        participant.HasField("permission")
        and participant.permission == desired_permissions(admitted)
        and _attributes_match(participant, admission_state)
    )


@async_to_sync
async def sync_participant_permissions(
    room_name: str, identity: str, *, admitted: bool, admission_state: str
) -> api.ParticipantInfo | None:
    try:
        async with _bounded_api() as lkapi:
            participant = await lkapi.room.get_participant(
                api.RoomParticipantIdentity(room=room_name, identity=identity)
            )
            if participant.state == api.ParticipantInfo.State.DISCONNECTED:
                return None
            if not _permissions_match(participant, admitted, admission_state):
                participant = await lkapi.room.update_participant(
                    api.UpdateParticipantRequest(
                        room=room_name,
                        identity=identity,
                        permission=desired_permissions(admitted),
                        attributes={"totem.admission.state": admission_state},
                    )
                )
            return participant
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            return None
        raise


@async_to_sync
async def apply_participant_permissions(room_name: str, permissions: dict[str, tuple[bool | None, str]]) -> set[str]:
    """Run bounded effects together, keeping the Session lock until they all finish."""
    participants = (
        await _list_participants(room_name) if any(admitted is not None for admitted, _ in permissions.values()) else {}
    )
    confirmed = {
        identity
        for identity, (admitted, state) in permissions.items()
        if admitted is not None
        and identity in participants
        and _permissions_match(participants[identity], admitted, state)
    }
    pending = {
        identity: (admitted, state)
        for identity, (admitted, state) in permissions.items()
        if admitted is None or (identity in participants and identity not in confirmed)
    }
    results = await asyncio.gather(
        *(
            _remove_participant(room_name, identity, admission_state=state)
            if admitted is None
            else _update_participant_permissions(
                room_name,
                identity,
                admitted=admitted,
                admission_state=state,
            )
            for identity, (admitted, state) in pending.items()
        ),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    # A remove returns None after confirmed removal or confirmed absence.
    return confirmed | {identity for identity, result in zip(pending, results, strict=True) if result is not False}


# ---------------------------------------------------------------------------
# Participant management
# ---------------------------------------------------------------------------


async def _mute_track_for_participant(room_name: str, identity: str, track_source: api.TrackSource) -> None:
    """Mute a participant's track by source (MICROPHONE or CAMERA).

    Matching on source, not type, so screen-share tracks (also AUDIO/VIDEO
    typed) are left alone.
    """
    async with _bounded_api() as lkapi:
        participant = await lkapi.room.get_participant(api.RoomParticipantIdentity(room=room_name, identity=identity))
        if not participant:
            return

        track_sid = None
        for track in participant.tracks:
            if track.source == track_source:
                track_sid = track.sid
                break

        if track_sid is None:
            return

        await lkapi.room.mute_published_track(
            api.MuteRoomTrackRequest(
                room=room_name,
                identity=identity,
                track_sid=track_sid,
                muted=True,
            )
        )


async def _mute_track_for_all_participants(
    room_name: str, track_source: api.TrackSource, except_identity: str | None = None
) -> None:
    """Mute tracks of a given source for all participants in a room. Uses asyncio.gather for concurrency."""
    label = api.TrackSource.Name(track_source).lower()
    async with _bounded_api() as lkapi:
        resp = await _raw_list_participants(room_name, lkapi)
        tasks = []
        for participant in resp.participants:
            if except_identity and participant.identity == except_identity:
                continue
            if participant.state == api.ParticipantInfo.State.DISCONNECTED:
                continue
            for track in participant.tracks:
                if track.source == track_source:
                    tasks.append(
                        lkapi.room.mute_published_track(
                            api.MuteRoomTrackRequest(
                                room=room_name,
                                identity=participant.identity,
                                track_sid=track.sid,
                                muted=True,
                            )
                        )
                    )
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                logger.exception("Failed to mute %s for participant in room %s", label, room_name, exc_info=result)


async def _remove_participant(
    room_name: str,
    identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
    *,
    admission_state: str | None = None,
) -> None:
    update_error = None
    if admission_state is not None:
        try:
            await _update_participant_permissions(room_name, identity, admitted=False, admission_state=admission_state)
        except Exception as exc:
            update_error = exc

    try:
        async with _bounded_api() as lkapi:
            # LiveKit Cloud compares second-resolution JWT nbf with a strict cutoff.
            await lkapi.room.remove_participant(
                api.RoomParticipantIdentity(room=room_name, identity=identity, revoke_token_ts=int(time.time()) + 1)
            )
    except LiveKitPermissionError as exc:
        if exc.code != "not_found":
            raise
    if update_error is not None:
        raise update_error


@async_to_sync
async def mute_participant(room_name: str, identity: str) -> None:
    """Mute a specific participant's microphone track."""
    await _mute_track_for_participant(room_name, identity, api.TrackSource.MICROPHONE)


@async_to_sync
async def mute_all_participants(room_name: str, except_identity: str | None = None) -> None:
    """Mute all participants, optionally skipping one. Logs and continues on individual failures."""
    await _mute_track_for_all_participants(room_name, api.TrackSource.MICROPHONE, except_identity)


@async_to_sync
async def disable_camera_participant(room_name: str, identity: str) -> None:
    """Disable a specific participant's camera track."""
    await _mute_track_for_participant(room_name, identity, api.TrackSource.CAMERA)


@async_to_sync
async def remove_participant(
    room_name: str,
    identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
    *,
    admission_state: str | None = None,
) -> None:
    """Remove a participant, updating admission state first when supplied."""
    await _remove_participant(room_name, identity, reason, admission_state=admission_state)
