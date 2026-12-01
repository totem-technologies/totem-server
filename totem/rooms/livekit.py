"""LiveKit integration helpers."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import TYPE_CHECKING

import aiohttp
from asgiref.sync import async_to_sync
from django.conf import settings
from livekit import api

from .schemas import RemoveParticipantPayload, RemoveReason, RoomState

if TYPE_CHECKING:
    from totem.users.models import User

logger = logging.getLogger(__name__)
ROOM_EMPTY_TIMEOUT_SECONDS = 60 * 60
MAX_PARTICIPANTS = 10
WAITING_CONNECTION_LIMIT = 5
ENFORCED_MAX_PARTICIPANTS = MAX_PARTICIPANTS + WAITING_CONNECTION_LIMIT
ACCESS_TOKEN_TTL_SECONDS = 60
PERMISSION_UPDATE_TIMEOUT_SECONDS = 5


class LiveKitConfigurationError(Exception):
    """Raised when LiveKit credentials are not configured."""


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
        can_update_metadata=False,
        hidden=False,
        recorder=False,
        agent=False,
        can_subscribe_metrics=False,
        can_manage_agent_session=False,
    )


def participant_has_access(participant: api.ParticipantInfo) -> bool:
    return (
        participant.state == api.ParticipantInfo.State.ACTIVE
        and participant.HasField("permission")
        and participant.permission.can_publish
        and participant.permission.can_subscribe
        and participant.permission.can_publish_data
    )


def _get_api() -> api.LiveKitAPI:
    if not settings.LIVEKIT_URL or not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        raise LiveKitConfigurationError("LiveKit URL, API key or secret not configured")
    return api.LiveKitAPI(
        url=settings.LIVEKIT_URL, api_key=settings.LIVEKIT_API_KEY, api_secret=settings.LIVEKIT_API_SECRET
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
    except (aiohttp.ClientError, OSError, LiveKitConfigurationError) as exc:
        raise LiveKitPermissionError("unavailable", str(exc)) from exc


async def _list_participants(room_name: str) -> dict[str, api.ParticipantInfo]:
    try:
        async with _bounded_api() as lkapi:
            response = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            return {}
        raise
    return {
        participant.identity: participant
        for participant in response.participants
        if participant.state != api.ParticipantInfo.State.DISCONNECTED
    }


get_room_participants = async_to_sync(_list_participants)


async def _publish_state(room_name: str, state: RoomState) -> None:
    async with _bounded_api() as lkapi:
        await lkapi.room.update_room_metadata(
            update=api.UpdateRoomMetadataRequest(room=room_name, metadata=state.model_dump_json())
        )


@async_to_sync
async def publish_state(room_name: str, state: RoomState) -> None:
    try:
        await _publish_state(room_name, state)
    except Exception:
        logger.exception("Failed to publish room state for session %s", room_name)


def create_access_token(user: User, room_name: str, *, admitted: bool) -> str:
    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        raise LiveKitConfigurationError("LiveKit API key and secret are not configured.")
    permission = desired_permissions(admitted)
    return (
        api.AccessToken(settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET)
        .with_identity(user.slug)
        .with_name(user.name or "Anonymous")
        .with_ttl(timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS))
        .with_grants(
            api.VideoGrants(
                room=room_name,
                room_join=True,
                room_admin=False,
                can_publish=permission.can_publish,
                can_subscribe=permission.can_subscribe,
                can_publish_data=permission.can_publish_data,
                can_update_own_metadata=permission.can_update_metadata,
                hidden=permission.hidden,
            )
        )
        .with_room_config(
            config=api.RoomConfiguration(
                name=room_name,
                empty_timeout=ROOM_EMPTY_TIMEOUT_SECONDS,
                max_participants=ENFORCED_MAX_PARTICIPANTS,
            )
        )
        .to_jwt()
    )


async def _update_participant_permissions(room_name: str, identity: str, *, admitted: bool) -> bool:
    try:
        async with _bounded_api() as lkapi:
            await lkapi.room.update_participant(
                api.UpdateParticipantRequest(
                    room=room_name, identity=identity, permission=desired_permissions(admitted)
                )
            )
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            return False
        raise
    return True


update_participant_permissions = async_to_sync(_update_participant_permissions)


@async_to_sync
async def update_participants_permissions(room_name: str, identities: list[str]) -> None:
    results = await asyncio.gather(
        *(_update_participant_permissions(room_name, identity, admitted=True) for identity in identities),
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result


async def _mute_track_for_participant(room_name: str, identity: str, track_source: api.TrackSource) -> None:
    async with _bounded_api() as lkapi:
        participant = await lkapi.room.get_participant(api.RoomParticipantIdentity(room=room_name, identity=identity))
        if not participant:
            return
        track = next((track for track in participant.tracks if track.source == track_source), None)
        if track is not None:
            await lkapi.room.mute_published_track(
                api.MuteRoomTrackRequest(room=room_name, identity=identity, track_sid=track.sid, muted=True)
            )


async def _mute_track_for_all_participants(
    room_name: str,
    track_source: api.TrackSource,
    except_identity: str | None = None,
    participants: dict[str, api.ParticipantInfo] | None = None,
) -> None:
    label = api.TrackSource.Name(track_source).lower()
    async with _bounded_api() as lkapi:
        projected = participants if participants is not None else await _list_participants(room_name)
        tasks = [
            lkapi.room.mute_published_track(
                api.MuteRoomTrackRequest(room=room_name, identity=identity, track_sid=track.sid, muted=True)
            )
            for identity, participant in projected.items()
            if identity != except_identity and participant.state != api.ParticipantInfo.State.DISCONNECTED
            for track in participant.tracks
            if track.source == track_source
        ]
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if isinstance(result, Exception):
                logger.error("Failed to mute %s for participant in room %s", label, room_name, exc_info=result)


async def _remove_participant(room_name: str, identity: str, reason: RemoveReason) -> bool:
    try:
        async with _bounded_api() as lkapi:
            try:
                async with asyncio.timeout(0.5):
                    await lkapi.room.send_data(
                        api.SendDataRequest(
                            room=room_name,
                            topic="lk-participant-removed-topic",
                            data=RemoveParticipantPayload(identity=identity, reason=reason).model_dump_json().encode(),
                            kind=api.DataPacket.Kind.RELIABLE,
                            destination_identities=[identity],
                        )
                    )
            except Exception:
                logger.info("Could not notify %s before removal from %s", identity, room_name, exc_info=True)
            # LiveKit Cloud compares second-resolution JWT nbf with a strict cutoff.
            await lkapi.room.remove_participant(
                api.RoomParticipantIdentity(room=room_name, identity=identity, revoke_token_ts=int(time.time()) + 1)
            )
    except LiveKitPermissionError as exc:
        if exc.code == "not_found":
            return False
        raise
    return True


@async_to_sync
async def delete_room(room_name: str) -> None:
    try:
        async with _bounded_api() as lkapi:
            await lkapi.room.delete_room(api.DeleteRoomRequest(room=room_name))
    except LiveKitPermissionError as exc:
        if exc.code != "not_found":
            raise


@async_to_sync
async def mute_participant(room_name: str, identity: str) -> None:
    await _mute_track_for_participant(room_name, identity, api.TrackSource.MICROPHONE)


@async_to_sync
async def mute_all_participants(
    room_name: str,
    except_identity: str | None = None,
    participants: dict[str, api.ParticipantInfo] | None = None,
) -> None:
    await _mute_track_for_all_participants(room_name, api.TrackSource.MICROPHONE, except_identity, participants)


@async_to_sync
async def disable_camera_participant(room_name: str, identity: str) -> None:
    await _mute_track_for_participant(room_name, identity, api.TrackSource.CAMERA)


@async_to_sync
async def remove_participant(room_name: str, identity: str, reason: RemoveReason = RemoveReason.REMOVE) -> bool:
    return await _remove_participant(room_name, identity, reason)
