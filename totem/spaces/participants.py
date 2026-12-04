"""Read-only participant insights for the Session admin.

Keepers and admins use this to see who is signed up for a Session and how
reliably they've shown up in the past, without digging through the raw
attendee/joined many-to-many fields.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.db.models import Count, Q
from django.utils import timezone

from totem.rooms.admission import AdmissionStatus, admission_statuses, closure_reason, keeper_identity, waiting_deadline
from totem.rooms.models import AdmissionDecision, AdmissionEvent, Room, SessionAdmission
from totem.users.models import User

from .models import Session


@dataclass(frozen=True)
class AdmissionHistory:
    event: str
    date_created: datetime
    actor: str
    request_id: UUID | None

    @property
    def imported(self) -> bool:
        return self.actor == "historical_import"

    @property
    def label(self) -> str:
        return AdmissionEvent(self.event).label


@dataclass(frozen=True)
class ParticipantInsight:
    pk: int
    slug: str
    name: str
    email: str
    #: Earlier sessions this person signed up for, excluding cancelled ones.
    rsvps: int
    #: Earlier sessions this person actually joined.
    attended: int
    #: Banned from some other session.
    banned: bool
    joined_this_session: bool
    registered: bool
    status: str | None
    approval_required: bool
    history: list[AdmissionHistory]

    @property
    def attendance_percent(self) -> int:
        if not self.rsvps:
            return 0
        return round(100 * self.attended / self.rsvps)

    @property
    def first_time(self) -> bool:
        """Never joined a Space. A no-show RSVP doesn't count as attending."""
        return self.attended == 0


def _globally_banned_slugs(slugs: list[str]) -> set[str]:
    """Which of these users are banned from any session's room, anywhere."""
    if not slugs:
        return set()
    banned_lists = Room.objects.filter(banned_participants__overlap=slugs).values_list("banned_participants", flat=True)
    return {slug for banned in banned_lists for slug in banned} & set(slugs)


class ParticipantInsights(list[ParticipantInsight]):
    def __init__(self, participants: list[ParticipantInsight], *, approval_required: bool) -> None:
        super().__init__(participants)
        self._approval_required = approval_required

    @property
    def registered(self) -> int:
        return sum(participant.registered for participant in self)

    @property
    def unique_joined(self) -> int:
        return sum(participant.joined_this_session for participant in self)

    @property
    def waiting(self) -> int:
        return sum(participant.status == "waiting" for participant in self)

    @property
    def not_joined(self) -> int:
        return sum(participant.registered and not participant.joined_this_session for participant in self)

    @property
    def approval_required(self) -> bool:
        return self._approval_required


def _participant_status(
    user_id: int,
    user_slug: str,
    statuses: dict[int, AdmissionStatus],
    is_livekit: bool,
    keeper_slug: str,
    is_active: bool,
    is_banned: bool,
    registered: bool,
    closure: str | None,
    session: Session,
) -> str | None:
    if not is_livekit:
        return None
    if not is_active:
        return "not_eligible"
    if is_banned:
        return "banned"
    status = statuses.get(user_id)
    is_keeper = user_slug == keeper_slug
    if status and status.decision == AdmissionDecision.BLOCKED and not is_keeper:
        return "permanently_declined"
    if status and status.request_outcome:
        return status.request_outcome
    if status and status.decision == AdmissionDecision.REVOKED and status.request_event != AdmissionEvent.REQUESTED:
        return "revoked"
    if not registered:
        return "not_eligible"
    if is_keeper or (status and status.decision == AdmissionDecision.ADMITTED):
        return "admitted"
    if status is None:
        return closure
    if status.request_event == AdmissionEvent.REQUESTED:
        if closure:
            return "expired"
        now = timezone.now()
        deadline = waiting_deadline(session, status, now)
        expired_at = max(session.start, status.requested_at) + timedelta(minutes=20) if status.requested_at else None
        return "expired" if deadline is None and expired_at is not None and expired_at <= now else "waiting"
    return closure


def participant_insights(session: Session) -> ParticipantInsights:
    now = timezone.now()

    def history(relation: str) -> Q:
        """Sessions that count towards a person's record: earlier than this one,
        and not cancelled. A session is never part of its own history, or a
        first-timer would lose the badge the moment they joined."""
        return Q(**{f"{relation}__start__lt": now, f"{relation}__cancelled": False}) & ~Q(
            **{f"{relation}__pk": session.pk}
        )

    # Include attendees plus anyone represented by this session's admission log;
    # the attendee relation may have been removed after a join or request.
    attendee_ids = list(session.attendees.values_list("pk", flat=True))
    admission_user_ids = SessionAdmission.objects.filter(session=session).values_list("user_id", flat=True).distinct()
    participant_ids = set(attendee_ids) | set(admission_user_ids)
    rows = list(
        User.objects.filter(pk__in=participant_ids)
        .annotate(
            rsvp_count=Count("sessions_attending", filter=history("sessions_attending"), distinct=True),
            attended_count=Count(
                "session_admissions__session",
                filter=Q(
                    session_admissions__event=AdmissionEvent.JOINED,
                    session_admissions__session__start__lt=now,
                    session_admissions__session__cancelled=False,
                )
                & ~Q(session_admissions__session_id=session.pk),
                distinct=True,
            ),
        )
        .order_by("name", "email")
        .values("pk", "slug", "name", "email", "is_active", "rsvp_count", "attended_count")
    )
    banned = _globally_banned_slugs([row["slug"] for row in rows])
    admission_users = {status.user.pk: status for status in admission_statuses(session, participant_ids)}
    event_rows = (
        SessionAdmission.objects.filter(session=session, user_id__in=participant_ids)
        .order_by("user_id", "date_created", "pk")
        .values("user_id", "event", "date_created", "actor", "request_id")
    )
    histories: dict[int, list[AdmissionHistory]] = {}
    for event in event_rows:
        histories.setdefault(event["user_id"], []).append(
            AdmissionHistory(event["event"], event["date_created"], event["actor"], event["request_id"])
        )
    joined = set(
        SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).values_list(
            "user__slug", flat=True
        )
    )
    room = getattr(session, "room", None)
    approval_required = room.approval_required if room else True
    is_livekit = session.space.meeting_provider == session.space.MeetingProviderChoices.LIVEKIT
    keeper_slug = keeper_identity(session)
    closure = closure_reason(session)
    banned_this_session = set(room.banned_participants) if room else set()
    return ParticipantInsights(
        [
            ParticipantInsight(
                pk=row["pk"],
                slug=row["slug"],
                name=row["name"],
                email=row["email"],
                # Someone can be dropped from attendees after the fact, so a join with no
                # RSVP is possible. Count it as a signup rather than report 1 out of 0.
                rsvps=max(row["rsvp_count"], row["attended_count"]),
                attended=row["attended_count"],
                banned=row["slug"] in banned,
                joined_this_session=row["slug"] in joined,
                registered=row["pk"] in attendee_ids,
                status=_participant_status(
                    row["pk"],
                    row["slug"],
                    admission_users,
                    is_livekit,
                    keeper_slug,
                    row["is_active"],
                    row["slug"] in banned_this_session,
                    row["pk"] in attendee_ids,
                    closure.value if closure else None,
                    session,
                ),
                approval_required=approval_required,
                history=histories.get(row["pk"], []),
            )
            for row in rows
        ],
        approval_required=approval_required,
    )
