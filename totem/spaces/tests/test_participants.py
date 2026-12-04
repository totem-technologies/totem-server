import datetime
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from totem.rooms.models import AdmissionEvent, Room, SessionAdmission
from totem.users.tests.factories import UserFactory

from ..participants import participant_insights
from .factories import SessionFactory

pytestmark = pytest.mark.django_db


def past_session(**kwargs):
    return SessionFactory(start=timezone.now() - datetime.timedelta(days=7), **kwargs)


class TestParticipantInsights:
    def test_lists_attendees_with_name_and_email(self):
        session = SessionFactory()
        user = UserFactory(name="Claire")
        session.attendees.add(user)

        (insight,) = participant_insights(session)

        assert insight.name == "Claire"
        assert insight.email == user.email
        assert insight.slug == user.slug

    def test_counts_past_rsvps_and_attendance(self):
        session = SessionFactory()
        user = UserFactory()
        session.attendees.add(user)
        for _ in range(4):
            past = past_session()
            past.attendees.add(user)
        attended = past_session()
        attended.attendees.add(user)
        attended.record_join(user)

        (insight,) = participant_insights(session)

        assert insight.rsvps == 5
        assert insight.attended == 1
        assert insight.attendance_percent == 20

    def test_upcoming_sessions_do_not_count_as_rsvps(self):
        session = SessionFactory()
        user = UserFactory()
        session.attendees.add(user)
        upcoming = SessionFactory(start=timezone.now() + datetime.timedelta(days=1))
        upcoming.attendees.add(user)

        (insight,) = participant_insights(session)

        assert insight.rsvps == 0
        assert insight.attendance_percent == 0

    def test_cancelled_sessions_are_not_held_against_anyone(self):
        session = SessionFactory()
        user = UserFactory()
        session.attendees.add(user)
        cancelled = past_session(cancelled=True)
        cancelled.attendees.add(user)
        attended = past_session()
        attended.attendees.add(user)
        attended.record_join(user)

        (insight,) = participant_insights(session)

        assert insight.rsvps == 1
        assert insight.attendance_percent == 100

    def test_the_session_being_viewed_is_not_part_of_its_own_history(self):
        session = past_session()
        user = UserFactory()
        session.attendees.add(user)
        session.record_join(user)
        other = past_session()
        SessionAdmission.objects.create(session=other, user=user, event=AdmissionEvent.REVOKED)

        (insight,) = participant_insights(session)

        assert insight.rsvps == 0
        assert insight.attended == 0
        assert insight.first_time is True
        assert insight.joined_this_session is True

    def test_joining_without_an_rsvp_still_counts_as_a_signup(self):
        # attendees and joined are independent, so someone can be removed from
        # attendees after the fact. Never report more attended than RSVPed.
        session = SessionFactory()
        user = UserFactory()
        session.attendees.add(user)
        past = past_session()
        past.record_join(user)

        (insight,) = participant_insights(session)

        assert insight.attended == 1
        assert insight.rsvps == 1
        assert insight.attendance_percent == 100

    def test_first_time_when_never_attended(self):
        session = SessionFactory()
        newcomer = UserFactory()
        regular = UserFactory()
        session.attendees.add(newcomer, regular)
        # A no-show RSVP does not make someone a returning participant.
        no_show = past_session()
        no_show.attendees.add(newcomer)
        attended = past_session()
        attended.attendees.add(regular)
        attended.record_join(regular)

        insights = {i.slug: i for i in participant_insights(session)}

        assert insights[newcomer.slug].first_time is True
        assert insights[regular.slug].first_time is False

    def test_banned_from_another_space(self):
        session = SessionFactory()
        banned_user = UserFactory()
        other_user = UserFactory()
        session.attendees.add(banned_user, other_user)
        other_session = past_session()
        Room.objects.create(
            session=other_session,
            keeper=other_session.space.author.slug,
            banned_participants=[banned_user.slug],
        )

        insights = {i.slug: i for i in participant_insights(session)}

        assert insights[banned_user.slug].banned is True
        assert insights[other_user.slug].banned is False

    def test_joined_this_session(self):
        session = past_session()
        joiner = UserFactory()
        absent = UserFactory()
        session.attendees.add(joiner, absent)
        session.record_join(joiner)

        insights = {i.slug: i for i in participant_insights(session)}

        assert insights[joiner.slug].joined_this_session is True
        assert insights[absent.slug].joined_this_session is False

    def test_no_attendees(self):
        insights = participant_insights(SessionFactory())

        assert insights == []
        assert insights.approval_required is True

    def test_join_history_does_not_override_current_revoked_admission(self):
        session = SessionFactory(space__meeting_provider="livekit")
        user = UserFactory()
        session.attendees.add(user)
        SessionAdmission.objects.create(session=session, user=user, event=AdmissionEvent.JOINED)
        SessionAdmission.objects.create(session=session, user=user, event=AdmissionEvent.ADMITTED)
        SessionAdmission.objects.create(session=session, user=user, event=AdmissionEvent.REVOKED)

        (insight,) = participant_insights(session)

        assert insight.joined_this_session is True
        assert insight.status == "revoked"

    def test_admitted_and_declined_statuses_follow_current_policy_projection(self):
        session = SessionFactory(space__meeting_provider="livekit")
        admitted, declined = UserFactory(), UserFactory()
        session.attendees.add(admitted, declined)
        request_id = uuid4()
        SessionAdmission.objects.create(session=session, user=admitted, event=AdmissionEvent.ADMITTED)
        SessionAdmission.objects.create(
            session=session, user=declined, event=AdmissionEvent.REVOKED, request_id=request_id
        )
        SessionAdmission.objects.create(
            session=session, user=declined, event=AdmissionEvent.DECLINED, request_id=request_id
        )

        insights = {insight.pk: insight for insight in participant_insights(session)}

        assert insights[admitted.pk].status == "admitted"
        assert insights[declined.pk].status == "declined"

    def test_expired_request_status(self):
        session = SessionFactory(
            space__meeting_provider="livekit", start=timezone.now() - datetime.timedelta(minutes=30)
        )
        user = UserFactory()
        session.attendees.add(user)
        request = SessionAdmission.objects.create(
            session=session, user=user, event=AdmissionEvent.REQUESTED, request_id=uuid4()
        )
        SessionAdmission.objects.filter(pk=request.pk).update(date_created=timezone.now() - datetime.timedelta(hours=1))

        (insight,) = participant_insights(session)

        assert insight.status == "expired"

    def test_imported_history_includes_label_and_imported_flag(self):
        session = SessionFactory()
        user = UserFactory()
        SessionAdmission.objects.create(
            session=session, user=user, event=AdmissionEvent.JOINED, actor="historical_import"
        )

        (insight,) = participant_insights(session)

        assert insight.history[0].imported is True
        assert insight.history[0].label == "Joined"

    def test_past_session_keeps_revoked_and_declined_admission_states(self):
        session = past_session(space__meeting_provider="livekit")
        revoked, declined = UserFactory(), UserFactory()
        session.attendees.add(revoked, declined)
        declined_request = uuid4()
        SessionAdmission.objects.create(session=session, user=revoked, event=AdmissionEvent.REVOKED)
        SessionAdmission.objects.create(
            session=session, user=declined, event=AdmissionEvent.REVOKED, request_id=declined_request
        )
        SessionAdmission.objects.create(
            session=session, user=declined, event=AdmissionEvent.DECLINED, request_id=declined_request
        )

        insights = {insight.pk: insight for insight in participant_insights(session)}

        assert insights[revoked.pk].status == "revoked"
        assert insights[declined.pk].status == "declined"

    def test_room_keeper_and_ineligible_admitted_users_follow_policy(self):
        session = SessionFactory(space__meeting_provider="livekit")
        keeper, banned, unregistered = UserFactory(), UserFactory(), UserFactory()
        session.attendees.add(keeper, banned)
        Room.objects.create(
            session=session, keeper=keeper.slug, approval_required=False, banned_participants=[banned.slug]
        )
        SessionAdmission.objects.create(session=session, user=banned, event=AdmissionEvent.ADMITTED)
        SessionAdmission.objects.create(session=session, user=unregistered, event=AdmissionEvent.ADMITTED)

        insights = {insight.pk: insight for insight in participant_insights(session)}

        assert insights[keeper.pk].status == "admitted"
        assert insights[banned.pk].status == "banned"
        assert insights[unregistered.pk].status == "not_eligible"
        assert all(not insight.approval_required for insight in insights.values())

    def test_query_count_does_not_grow_with_participant_count(self):
        query_counts = []
        for participant_count in (1, 8):
            session = SessionFactory(space__meeting_provider="livekit")
            for user in UserFactory.create_batch(participant_count):
                session.attendees.add(user)
                SessionAdmission.objects.create(session=session, user=user, event=AdmissionEvent.ADMITTED)

            with CaptureQueriesContext(connection) as queries:
                participant_insights(session)
            query_counts.append(len(queries))

        assert query_counts[0] == query_counts[1]

    def test_non_livekit_session_has_no_admission_status(self):
        session = SessionFactory(space__meeting_provider="google_meet")
        user = UserFactory()
        session.attendees.add(user)

        (insight,) = participant_insights(session)

        assert insight.status is None

    def test_includes_non_rsvp_joiner_and_admission_history(self):
        session = SessionFactory(space__meeting_provider="livekit")
        joined_user, requested_user = UserFactory(), UserFactory()
        session.attendees.add(requested_user)
        SessionAdmission.objects.create(session=session, user=joined_user, event=AdmissionEvent.JOINED, actor="keeper")
        requested = SessionAdmission.objects.create(
            session=session,
            user=requested_user,
            event=AdmissionEvent.REQUESTED,
            actor="participant",
            request_id=uuid4(),
        )

        insights = {insight.pk: insight for insight in participant_insights(session)}

        assert set(insights) == {joined_user.pk, requested_user.pk}
        assert insights[joined_user.pk].status == "not_eligible"
        assert insights[joined_user.pk].history[0].actor == "keeper"
        assert insights[requested_user.pk].status == "waiting"
        assert insights[requested_user.pk].history[0].request_id == requested.request_id
        assert participant_insights(session).unique_joined == 1
        assert participant_insights(session).waiting == 1
