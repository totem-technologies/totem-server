from datetime import timedelta

import pytest
from django.core.management import call_command
from django.utils import timezone

from totem.rooms.models import AdmissionEvent, Room, RoomStatus, SessionAdmission
from totem.spaces.models import Space
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.tests.factories import UserFactory


@pytest.mark.django_db
class TestReconcileHistoricalAttendance:
    def test_imports_missing_pairs_once_and_reports_counts(self, capsys):
        session = SessionFactory()
        user = UserFactory()
        session.joined.add(user)

        call_command("reconcile_historical_attendance")
        call_command("reconcile_historical_attendance")

        event = SessionAdmission.objects.get(
            session=session,
            user=user,
            event=AdmissionEvent.JOINED,
        )
        assert event.actor == "historical_import"
        assert (
            SessionAdmission.objects.filter(
                session=session,
                user=user,
                event=AdmissionEvent.JOINED,
            ).count()
            == 1
        )
        output = capsys.readouterr().out
        assert "Imported 1 missing JOINED event(s)." in output
        assert "Imported 0 missing JOINED event(s)." in output
        assert "per-user/session count mismatches: 0." in output

    @pytest.mark.parametrize(
        ("provider", "room_status", "existing_event", "banned", "should_restore"),
        [
            (Space.MeetingProviderChoices.LIVEKIT, RoomStatus.ACTIVE, None, False, True),
            (Space.MeetingProviderChoices.LIVEKIT, RoomStatus.ACTIVE, AdmissionEvent.REVOKED, False, False),
            (Space.MeetingProviderChoices.LIVEKIT, RoomStatus.ACTIVE, AdmissionEvent.BLOCKED, False, False),
            (Space.MeetingProviderChoices.LIVEKIT, RoomStatus.ACTIVE, None, True, False),
            (Space.MeetingProviderChoices.LIVEKIT, RoomStatus.ENDED, None, False, False),
            (Space.MeetingProviderChoices.GOOGLE_MEET, RoomStatus.ACTIVE, None, False, False),
        ],
    )
    def test_restores_only_currently_eligible_livekit_admissions(
        self, provider, room_status, existing_event, banned, should_restore
    ):
        keeper, user = UserFactory.create_batch(2)
        space = SpaceFactory(author=keeper, meeting_provider=provider)
        session = SessionFactory(space=space, start=timezone.now() - timedelta(minutes=5))
        session.attendees.add(user)
        room = Room.objects.get_or_create_for_session(session)
        room.status = room_status
        room.banned_participants = [user.slug] if banned else []
        room.save(update_fields=["status", "banned_participants"])
        session.joined.add(user)
        if existing_event is not None:
            SessionAdmission.objects.create(session=session, user=user, event=existing_event)
        before = timezone.now()

        call_command("reconcile_historical_attendance")
        call_command("reconcile_historical_attendance")

        grants = SessionAdmission.objects.filter(
            session=session,
            user=user,
            event=AdmissionEvent.ADMITTED,
        )
        assert grants.count() == int(should_restore)
        if should_restore:
            grant = grants.get()
            assert grant.actor == "legacy_access_restore"
            assert grant.date_created >= before
        if existing_event is not None:
            assert (
                SessionAdmission.objects.filter(
                    session=session,
                    user=user,
                    event=existing_event,
                ).count()
                == 1
            )
