from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

from django.contrib.postgres.fields import ArrayField
from django.db import models

from totem.utils.models import BaseModel

from .schemas import (
    ActiveDetail,
    EndedDetail,
    EndReason,
    RoomState,
    RoomStatus,
    StatusDetail,
    TurnState,
    WaitingRoomDetail,
)

if TYPE_CHECKING:
    from totem.spaces.models import Session, SessionRound


class RoomManager(models.Manager["Room"]):
    def for_session(self, session_slug: str) -> models.QuerySet[Room]:
        return self.select_related("session").filter(session__slug=session_slug)

    def get_or_create_for_session(self, session: Session) -> Room:
        """Get or create a Room for a Session, initializing from Session data."""
        room, _created = self.get_or_create(
            session=session,
            defaults={
                "keeper": session.space.author.slug,
                "talking_order": (
                    []
                    if session.space.meeting_provider == session.space.MeetingProviderChoices.LIVEKIT
                    else [a.slug for a in session.attendees.all()]
                ),
            },
        )
        return room


class Room(BaseModel):
    """
    Real-time room state. This is the ephemeral state machine row,
    not the Session model that tracks signups, title, etc.

    User references are stored as slugs (short public IDs) rather than
    FKs, since this is transient state and we don't need referential integrity.

    current_speaker and next_speaker are normally set while the room is active.
    They can be the same person in a solo room or temporarily unset after revocation.
    """

    objects: ClassVar[RoomManager] = RoomManager()  # type: ignore[assignment]

    session = models.OneToOneField(
        "spaces.Session",
        on_delete=models.CASCADE,
        related_name="room",
    )
    status = models.CharField(
        max_length=20,
        choices=[(s.value, s.value) for s in RoomStatus],
        default=RoomStatus.WAITING_ROOM,
    )
    turn_state = models.CharField(
        max_length=20,
        choices=[(s.value, s.value) for s in TurnState],
        default=TurnState.IDLE,
    )
    keeper = models.CharField(max_length=50)  # user slug
    current_speaker = models.CharField(max_length=50, null=True)  # user slug
    next_speaker = models.CharField(max_length=50, null=True)  # user slug
    talking_order = ArrayField(models.CharField(max_length=50), default=list)  # user slugs
    banned_participants = ArrayField(models.CharField(max_length=50), default=list)  # user slugs
    round_number = models.PositiveIntegerField(default=0)
    state_version = models.PositiveIntegerField(default=0)
    approval_required = models.BooleanField(default=True)
    end_reason = models.CharField(
        max_length=20,
        choices=[(r.value, r.value) for r in EndReason],
        null=True,
        default=None,
    )

    def _build_status_detail(self) -> StatusDetail:
        match self.status:
            case RoomStatus.ENDED:
                return EndedDetail(reason=EndReason(self.end_reason))
            case RoomStatus.ACTIVE:
                return ActiveDetail()
            case _:
                return WaitingRoomDetail()

    def _session_round(self) -> SessionRound | None:
        from totem.spaces.models import SessionRound

        return SessionRound.objects.filter(session_id=self.session_id, number=self.round_number).first()

    @property
    def round_message(self) -> str | None:
        round = self._session_round()
        return round.prompt or None if round else None

    def to_state(self) -> RoomState:
        round = self._session_round()
        return RoomState(
            session_slug=self.session.slug,
            version=self.state_version,
            status=RoomStatus(self.status),
            turn_state=TurnState(self.turn_state),
            status_detail=self._build_status_detail(),
            current_speaker=self.current_speaker,
            next_speaker=self.next_speaker,
            talking_order=self.talking_order,
            keeper=self.keeper,
            banned_participants=self.banned_participants,
            round_number=self.round_number,
            round_message=round.prompt or None if round else None,
            round_prompt_id=round.prepared_prompt_id if round else None,
            approval_required=self.approval_required,
            admission_revision=(
                SessionAdmission.objects.filter(session_id=self.session_id)
                .order_by("-pk")
                .values_list("pk", flat=True)
                .first()
                or 0
            ),
        )


class AdmissionEvent(models.TextChoices):
    JOINED = "joined"
    REQUESTED = "requested"
    ADMITTED = "admitted"
    REVOKED = "revoked"
    BLOCKED = "blocked"
    DECLINED = "declined"
    CANCELLED = "cancelled"
    ALLOWED = "allowed"


class SessionAdmission(models.Model):
    """Append-only record of a session admission event."""

    if TYPE_CHECKING:
        session_id: int
        user_id: int

    date_created = models.DateTimeField(auto_now_add=True)
    session = models.ForeignKey("spaces.Session", on_delete=models.CASCADE, related_name="admissions")
    user = models.ForeignKey("users.User", on_delete=models.CASCADE, related_name="session_admissions")
    event = models.CharField(max_length=24, choices=AdmissionEvent.choices)

    actor = models.CharField(max_length=50, blank=True)

    class Meta:
        ordering = ["date_created", "pk"]
        indexes = [models.Index(fields=["session", "user", "event", "-date_created"], name="admsessusr_evt_dt_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "user"],
                condition=models.Q(event=AdmissionEvent.JOINED),
                name="unique_joined_admission_per_session_user",
            ),
        ]


class RoomEventLog(BaseModel):
    """Append-only log of every state transition."""

    room = models.ForeignKey(Room, on_delete=models.CASCADE, related_name="events")
    version = models.PositiveIntegerField()
    event_type = models.CharField(max_length=50)
    actor = models.CharField(max_length=50)  # user slug
    snapshot = models.JSONField()

    class Meta:  # pyright: ignore[reportIncompatibleVariableOverride]
        ordering = ["version"]
