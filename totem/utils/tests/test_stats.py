from datetime import datetime
from datetime import timezone as dt_timezone

import pytest

from totem.rooms.models import AdmissionEvent, SessionAdmission
from totem.spaces.tests.factories import SessionFactory
from totem.users.tests.factories import UserFactory
from totem.utils.stats import DateRange, compute_session_stats

pytestmark = pytest.mark.django_db


def test_session_stats_count_distinct_joined_users_per_session():
    first = SessionFactory(start=datetime(2025, 6, 1, tzinfo=dt_timezone.utc))
    second = SessionFactory(start=datetime(2025, 6, 2, tzinfo=dt_timezone.utc))
    first_participant = UserFactory()
    second_participant = UserFactory()
    first.attendees.add(first_participant, second_participant)
    second.attendees.add(first_participant)
    first.record_join(first_participant)
    first.record_join(second_participant)
    second.record_join(first_participant)
    SessionAdmission.objects.create(session=first, user=first_participant, event=AdmissionEvent.JOINED)

    stats = compute_session_stats(
        date_range=DateRange(
            start=datetime(2025, 1, 1, tzinfo=dt_timezone.utc),
            end=datetime(2026, 1, 1, tzinfo=dt_timezone.utc),
        )
    )

    assert stats.total_participants == 3
    assert stats.unique_participants == 2
    assert stats.sessions_with_participants == 1
    assert stats.sessions_no_participants == 1
    assert [session["participants"] for session in stats.top_sessions] == [2, 1]
