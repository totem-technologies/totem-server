from datetime import timedelta
from unittest.mock import patch

import pytest
from django.utils import timezone
from livekit import api

from totem.rooms.livekit import desired_permissions
from totem.rooms.models import AdmissionDecision, Room, SessionAdmission
from totem.rooms.schemas import EndReason, RoomStatus, TurnState
from totem.rooms.tasks import end_sessions_without_keeper
from totem.spaces.models import Space
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.tests.factories import UserFactory
from totem.utils.management.commands.totem_tasks import ALL_TASKS


def _active_session():
    keeper = UserFactory()
    space = SpaceFactory(author=keeper, meeting_provider=Space.MeetingProviderChoices.LIVEKIT)
    session = SessionFactory(space=space, start=timezone.now() - timedelta(minutes=10))
    return session, keeper


def _participant(*, access: bool = False) -> api.ParticipantInfo:
    return api.ParticipantInfo(state=api.ParticipantInfo.ACTIVE, permission=desired_permissions(access))


def test_room_lifecycle_task_remains_scheduled():
    scheduled_tasks = [task for group in ALL_TASKS for task in group]
    assert end_sessions_without_keeper in scheduled_tasks


@pytest.mark.django_db
def test_ends_empty_room():
    session, _keeper = _active_session()
    room = Room.objects.get_or_create_for_session(session)
    with (
        patch("totem.rooms.tasks.get_room_participants", return_value={}),
        patch("totem.rooms.tasks.publish_state"),
    ):
        count = end_sessions_without_keeper()
    assert count == 1
    room.refresh_from_db()
    assert room.status == RoomStatus.ENDED
    assert room.turn_state == TurnState.IDLE
    assert room.end_reason == EndReason.ROOM_EMPTY


@pytest.mark.django_db
def test_waiting_participant_does_not_make_reason_keeper_absent():
    session, keeper = _active_session()
    room = Room.objects.get_or_create_for_session(session)
    attendee = UserFactory()
    session.attendees.add(attendee)
    with (
        patch("totem.rooms.tasks.get_room_participants", return_value={attendee.slug: _participant()}),
        patch("totem.rooms.tasks.publish_state"),
    ):
        assert end_sessions_without_keeper() == 1
    room.refresh_from_db()
    assert room.end_reason == EndReason.ROOM_EMPTY


@pytest.mark.django_db
def test_active_admitted_presence_makes_reason_keeper_absent():
    session, _keeper = _active_session()
    room = Room.objects.get_or_create_for_session(session)
    attendee = UserFactory()
    session.attendees.add(attendee)
    SessionAdmission.objects.create(session=session, user=attendee, decision=AdmissionDecision.ADMITTED)
    with (
        patch("totem.rooms.tasks.get_room_participants", return_value={attendee.slug: _participant(access=True)}),
        patch("totem.rooms.tasks.publish_state"),
    ):
        assert end_sessions_without_keeper() == 1
    room.refresh_from_db()
    assert room.end_reason == EndReason.KEEPER_ABSENT


@pytest.mark.django_db
def test_presence_lookup_failure_does_not_end_session():
    session, _keeper = _active_session()
    room = Room.objects.get_or_create_for_session(session)
    with patch("totem.rooms.tasks.get_room_participants", side_effect=RuntimeError("unavailable")):
        assert end_sessions_without_keeper() == 0
    session.refresh_from_db()
    room.refresh_from_db()
    assert session.ended_at is None
    assert room.status != RoomStatus.ENDED


@pytest.mark.django_db
def test_task_checks_the_current_keeper_after_presence_snapshot():
    session, original_keeper = _active_session()
    room = Room.objects.get_or_create_for_session(session)
    new_keeper = UserFactory()
    session.attendees.add(new_keeper)
    room.keeper = new_keeper.slug
    room.save(update_fields=["keeper"])
    presence = {new_keeper.slug: _participant(access=True)}
    with (
        patch("totem.rooms.tasks.get_room_participants", return_value=presence),
        patch("totem.rooms.tasks.publish_state"),
    ):
        assert end_sessions_without_keeper() == 0
    room.refresh_from_db()
    assert room.status != RoomStatus.ENDED


@pytest.mark.django_db
def test_no_room_still_ends_session():
    session, _keeper = _active_session()
    with (
        patch("totem.rooms.tasks.get_room_participants", return_value={}),
        patch("totem.rooms.tasks.publish_state"),
    ):
        assert end_sessions_without_keeper() == 1
    session.refresh_from_db()
    assert session.ended_at is not None
