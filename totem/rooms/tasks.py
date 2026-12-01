import logging
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from livekit import api

from totem.rooms.livekit import get_room_participants, publish_state
from totem.rooms.models import Room
from totem.rooms.room_participants import participant_projection
from totem.rooms.schemas import EndReason, RoomState, RoomStatus
from totem.rooms.state_machine import end_room, persist_room_state_change
from totem.spaces.models import Session


def _end_session(session: Session, participants: dict[str, api.ParticipantInfo]) -> bool:
    state: RoomState | None = None
    with transaction.atomic():
        session = (
            Session.objects.select_related("space__author")
            .select_for_update(of=("self",), no_key=True)
            .get(pk=session.pk)
        )
        room = Room.objects.filter(session=session).first()
        keeper = room.keeper if room else session.space.author.slug
        if session.cancelled or session.ended_at is not None or keeper in participants:
            return False
        if room is not None and room.status != RoomStatus.ENDED:
            room.session = session
            present = participant_projection(room, participants).connected
            reason = EndReason.KEEPER_ABSENT if present else EndReason.ROOM_EMPTY
            before = room.to_state()
            end_room(room, reason)
            state = persist_room_state_change(room, before, "end_room", keeper)
        else:
            session.ended_at = timezone.now()
            session.save(update_fields=["ended_at"])

    if state is not None:
        try:
            publish_state(session.slug, state)
        except Exception:
            logging.exception("Failed to publish room state for session %s", session.slug)
    logging.warning("Ended session %s", session.slug)
    return True


def end_sessions_without_keeper() -> int:
    """End recent sessions without a Keeper, but never interpret an outage as absence."""
    now = timezone.now()
    sessions = Session.objects.filter(
        start__lte=now - timedelta(minutes=5),
        start__gte=now - timedelta(hours=1),
        ended_at__isnull=True,
        cancelled=False,
    )
    ended = 0
    for session in sessions:
        try:
            participants = get_room_participants(session.slug)
        except Exception:
            logging.exception("Skipped session %s because LiveKit presence failed", session.slug)
            continue
        ended += int(_end_session(session, participants))
    return ended


tasks = [end_sessions_without_keeper]
