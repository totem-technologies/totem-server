from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.db import models
from livekit import api

from totem.rooms.livekit import _get_api
from totem.rooms.models import Room
from totem.spaces.models import Session
from totem.users.models import User

from .schemas import MessagingChangedPayload

if TYPE_CHECKING:
    from .schemas import EveryoneMessagePayload

logger = logging.getLogger(__name__)
TOPIC = "totem.messaging.changed"
EVERYONE_MESSAGE_TOPIC = "totem-everyone-message"


def _resolve_targets(member_ids: set[int], only_user_id: int | None) -> tuple[set[str], set[str]]:
    member_slugs = set(User.objects.filter(pk__in=member_ids).values_list("slug", flat=True))
    if only_user_id is not None:
        target = User.objects.filter(pk=only_user_id).values_list("slug", flat=True).first()
        member_slugs.intersection_update({target} if target else set())
    if not member_slugs:
        return set(), set()

    room_slugs = set(
        Room.objects.filter(
            status__in=("waiting_room", "active"),
        )
        .filter(
            models.Q(session__space__author_id__in=member_ids)
            | models.Q(keeper__in=member_slugs)
            | models.Q(
                session_id__in=Session.attendees.through.objects.filter(user_id__in=member_ids).values("session_id")
            )
            | models.Q(
                session_id__in=Session.joined.through.objects.filter(user_id__in=member_ids).values("session_id")
            )
        )
        .values_list("session__slug", flat=True)
    )
    return member_slugs, room_slugs


async def _dispatch(member_ids: set[int], only_user_id: int | None = None) -> set[str]:
    if not settings.LIVEKIT_API_KEY or not settings.LIVEKIT_API_SECRET:
        return set()
    member_slugs, room_slugs = await sync_to_async(_resolve_targets, thread_sensitive=True)(member_ids, only_user_id)
    if not room_slugs:
        return set()

    delivered: set[str] = set()
    async with _get_api() as lkapi:
        response = await lkapi.room.list_rooms(api.ListRoomsRequest(names=list(room_slugs)))
        live_rooms = {room.name for room in response.rooms} & room_slugs
        for room_name in live_rooms:
            try:
                participants = await lkapi.room.list_participants(api.ListParticipantsRequest(room=room_name))
                destinations = member_slugs & {
                    participant.identity
                    for participant in participants.participants
                    if participant.state != api.ParticipantInfo.State.DISCONNECTED
                }
                if not destinations:
                    continue
                await lkapi.room.send_data(
                    api.SendDataRequest(
                        room=room_name,
                        topic=TOPIC,
                        data=MessagingChangedPayload().model_dump_json().encode(),
                        destination_identities=sorted(destinations),
                        kind=api.DataPacket.Kind.RELIABLE,
                    )
                )
                delivered.update(destinations)
            except Exception as error:
                logger.warning(
                    "Could not deliver messaging LiveKit update in room %s (%s)", room_name, type(error).__name__
                )
    return delivered


def dispatch_message_changed(member_ids: set[int], only_user_id: int | None = None) -> set[str]:
    try:
        return async_to_sync(_dispatch)(member_ids, only_user_id)
    except Exception as error:
        logger.warning("Could not deliver messaging LiveKit update (%s)", type(error).__name__)
        return set()


async def _publish_everyone_message(room_name: str, payload: EveryoneMessagePayload) -> None:
    async with _get_api() as lkapi:
        await lkapi.room.send_data(
            api.SendDataRequest(
                room=room_name,
                topic=EVERYONE_MESSAGE_TOPIC,
                data=payload.model_dump_json(exclude_none=True).encode(),
                kind=api.DataPacket.Kind.RELIABLE,
            )
        )


def publish_everyone_message(room_name: str, payload: EveryoneMessagePayload) -> None:
    """Publish reliable Everyone events.

    Receiver-visible sender metadata is not verified by this server-side code;
    client rollout must remain blocked until receiver SDK metadata is verified
    to distinguish server-originated packets from participant packets.
    """
    async_to_sync(_publish_everyone_message)(room_name, payload)
