"""Projection of durable room membership and a single LiveKit presence snapshot."""

from dataclasses import dataclass

from livekit import api

from .admission.policy import eligibility_reason, is_admitted, room_closed
from .livekit import participant_has_access
from .models import AdmissionDecision, Room


@dataclass(frozen=True)
class ParticipantProjection:
    retained: set[str]
    connected: set[str]


def participant_projection(room: Room, connected: dict[str, api.ParticipantInfo]) -> ParticipantProjection:
    """Compute durable membership and verified speaking presence from one snapshot."""
    if room_closed(room):
        return ParticipantProjection(set(), set())
    attendees = set(room.session.attendees.all())
    decisions = dict(room.session.admissions.values_list("user_id", "decision"))
    retained = set()
    for user in attendees:
        decision = decisions.get(user.pk, AdmissionDecision.NONE)
        if is_admitted(room, user, decision) and not eligibility_reason(
            room, user, decision, attendees=attendees, check_closed=False
        ):
            retained.add(user.slug)
    return ParticipantProjection(
        retained=retained,
        connected={identity for identity in retained & connected.keys() if participant_has_access(connected[identity])},
    )
