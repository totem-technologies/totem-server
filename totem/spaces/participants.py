"""Read-only participant insights for the Session admin.

Keepers and admins use this to see who is signed up for a Session and how
reliably they've shown up in the past, without digging through the raw
attendee/joined many-to-many fields.
"""

from dataclasses import dataclass

from django.db.models import Count, Q, prefetch_related_objects
from django.utils import timezone

from totem.rooms.admission import AdmissionStatus, admission_statuses, keeper_identity, view
from totem.rooms.models import AdmissionEvent, Room, SessionAdmission
from totem.users.models import User

from .models import Session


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
    history: list[SessionAdmission]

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
    user: User,
    statuses: dict[int, AdmissionStatus],
    is_livekit: bool,
    is_banned: bool,
    session: Session,
) -> str | None:
    if not is_livekit:
        return None
    if is_banned:
        return "banned"
    status = statuses.get(user_id)
    if user.slug == keeper_identity(session):
        return "admitted"
    if status and status.action and session.ended():
        past_session_status = {
            AdmissionEvent.DECLINED: "declined",
            AdmissionEvent.CANCELLED: "cancelled",
            AdmissionEvent.REVOKED: "revoked",
            AdmissionEvent.REQUESTED: "expired",
        }.get(status.action.event)
        if past_session_status:
            return past_session_status
    if status and status.decision == AdmissionEvent.REVOKED and not status.request_outcome:
        return "revoked"
    admission_view = view(session, user, status)
    if admission_view.reason and admission_view.state in ("blocked", "closed", "not_waiting"):
        return admission_view.reason
    if admission_view.state == "removed":
        return "revoked"
    if admission_view.state == "not_waiting" and status and status.decision == AdmissionEvent.REVOKED:
        return "revoked"
    return admission_view.state


def participant_insights(session: Session) -> ParticipantInsights:
    now = timezone.now()
    prefetch_related_objects([session], "attendees")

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
    users = User.objects.in_bulk(participant_ids)
    event_rows = SessionAdmission.objects.filter(session=session, user_id__in=participant_ids).order_by(
        "user_id", "date_created", "pk"
    )
    histories: dict[int, list[SessionAdmission]] = {}
    for event in event_rows:
        histories.setdefault(event.user_id, []).append(event)
    joined = set(
        SessionAdmission.objects.filter(session=session, event=AdmissionEvent.JOINED).values_list(
            "user__slug", flat=True
        )
    )
    room = getattr(session, "room", None)
    approval_required = room.approval_required if room else True
    is_livekit = session.space.meeting_provider == session.space.MeetingProviderChoices.LIVEKIT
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
                    users[row["pk"]],
                    admission_users,
                    is_livekit,
                    row["slug"] in banned_this_session,
                    session,
                ),
                approval_required=approval_required,
                history=histories.get(row["pk"], []),
            )
            for row in rows
        ],
        approval_required=approval_required,
    )
