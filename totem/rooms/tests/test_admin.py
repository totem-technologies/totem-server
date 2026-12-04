from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any
from unittest.mock import patch

import pytest
from django.contrib import admin
from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import Permission
from django.db import connection, connections
from django.test import RequestFactory
from django.urls import reverse

from totem.rooms.admin import RoomAdmin, SessionAdmissionAdmin
from totem.rooms.models import Room, SessionAdmission
from totem.rooms.schemas import EmptyRoomEvent, EndReason, RoomStatus
from totem.rooms.state_machine import apply_event
from totem.spaces.tests.factories import SessionFactory, SpaceFactory
from totem.users.models import KeeperProfile
from totem.users.tests.factories import UserFactory


class TestSessionAdmissionAdmin:
    @pytest.mark.django_db
    def test_keeper_log_is_limited_to_owned_or_currently_kept_sessions(self, client, admin_client):
        keeper = UserFactory(is_staff=True)
        KeeperProfile.objects.create(user=keeper)
        keeper.user_permissions.add(
            Permission.objects.get(codename="view_sessionadmission", content_type__app_label="rooms")
        )
        currently_kept = SessionFactory()
        Room.objects.get_or_create_for_session(currently_kept)
        room = Room.objects.get(session=currently_kept)
        room.keeper = keeper.slug
        room.save(update_fields=["keeper"])
        owned = SessionFactory(space=SpaceFactory(author=keeper))
        unrelated = SessionFactory(title="PRIVATE_SESSION_CHOICE")
        for session in (currently_kept, owned):
            SessionAdmission.objects.create(session=session, user=session.space.author, event="requested")
        private_user = UserFactory(name="PRIVATE_PARTICIPANT_CHOICE", email="private-choice@example.com")
        SessionAdmission.objects.create(session=unrelated, user=private_user, event="requested")
        client.force_login(keeper)

        response = client.get(reverse("admin:rooms_sessionadmission_changelist"))

        assert response.status_code == 200
        assert set(response.context["cl"].queryset.values_list("session_id", flat=True)) == {
            currently_kept.pk,
            owned.pk,
        }
        content = response.content.decode()
        assert "PRIVATE_SESSION_CHOICE" not in content
        assert "PRIVATE_PARTICIPANT_CHOICE" not in content
        assert "private-choice@example.com" not in content
        assert admin_client.get(reverse("admin:rooms_sessionadmission_changelist")).context["cl"].queryset.count() == 3

    @pytest.mark.django_db
    def test_admission_is_read_only_in_admin(self, admin_client):
        session = SessionFactory()
        admission = SessionAdmission.objects.create(
            session=session,
            user=session.space.author,
            event="requested",
            actor="keeper",
        )

        changelist = admin_client.get(reverse("admin:rooms_sessionadmission_changelist"))
        assert changelist.status_code == 200
        assert SessionAdmissionAdmin.list_filter == (
            ("session", admin.RelatedOnlyFieldListFilter),
            ("user", admin.RelatedOnlyFieldListFilter),
            "event",
        )
        assert "date_created" == SessionAdmissionAdmin.date_hierarchy
        assert "request_id" not in SessionAdmissionAdmin.list_display
        assert "request_id" not in SessionAdmissionAdmin.readonly_fields
        assert admin_client.get(reverse("admin:rooms_sessionadmission_add")).status_code == 403
        response = admin_client.get(reverse("admin:rooms_sessionadmission_change", args=[admission.pk]))
        assert response.status_code == 200
        assert set(response.context["adminform"].readonly_fields) == set(SessionAdmissionAdmin.readonly_fields)

    @pytest.mark.django_db
    def test_permissions_are_read_only(self):
        model_admin = SessionAdmissionAdmin(SessionAdmission, AdminSite())
        request = RequestFactory().get("/")

        assert {field.name for field in SessionAdmission._meta.fields} == {
            "id",
            "date_created",
            "session",
            "user",
            "event",
            "actor",
        }
        assert "allowed" in dict(SessionAdmission._meta.get_field("event").choices)
        assert not model_admin.has_add_permission(request)
        assert not model_admin.has_change_permission(request)
        assert not model_admin.has_delete_permission(request)


class TestRoomAdmin:
    def test_add_page_is_disabled(self, admin_client):
        response = admin_client.get(reverse("admin:rooms_room_add"))

        assert response.status_code == 403

    def test_change_page_remains_available(self, admin_client):
        room = Room.objects.get_or_create_for_session(SessionFactory())
        url = reverse("admin:rooms_room_change", args=[room.pk])

        assert admin_client.get(url).status_code == 200

    @pytest.mark.django_db
    def test_status_save_preserves_approval_required(self):
        session = SessionFactory()
        room = Room.objects.get_or_create_for_session(session)
        room.approval_required = True
        room.save(update_fields=["approval_required"])
        obj = Room.objects.get(pk=room.pk)
        obj.approval_required = False
        request = RequestFactory().post("/")
        request.user = session.space.author

        RoomAdmin(Room, AdminSite()).save_model(request, obj, None, True)

        room.refresh_from_db()
        assert room.approval_required is True

    @pytest.mark.django_db
    def test_room_closure_broadcasts_admission_change(self, django_capture_on_commit_callbacks):
        session = SessionFactory()
        session.space.meeting_provider = session.space.MeetingProviderChoices.LIVEKIT
        session.space.save(update_fields=["meeting_provider"])
        room = Room.objects.get_or_create_for_session(session)
        room.status = RoomStatus.ENDED
        room.end_reason = EndReason.KEEPER_ENDED
        request = RequestFactory().post("/")
        request.user = session.space.author

        with (
            patch("totem.rooms.admission._publish_admission_invalidation") as publish,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            RoomAdmin(Room, AdminSite()).save_model(request, room, None, True)

        assert len(callbacks) == 1
        publish.assert_called_once_with(session.slug)

    @pytest.mark.django_db
    def test_non_livekit_room_closure_does_not_broadcast(self, django_capture_on_commit_callbacks):
        session = SessionFactory()
        room = Room.objects.get_or_create_for_session(session)
        room.status = RoomStatus.ENDED
        room.end_reason = EndReason.KEEPER_ENDED
        request = RequestFactory().post("/")
        request.user = session.space.author

        with (
            patch("totem.rooms.admission._publish_admission_invalidation") as publish,
            django_capture_on_commit_callbacks(execute=True) as callbacks,
        ):
            RoomAdmin(Room, AdminSite()).save_model(request, room, None, True)

        assert callbacks == []
        publish.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_admin_can_save_while_room_event_holds_session_lock(self) -> None:
        session = SessionFactory()
        room = Room.objects.get_or_create_for_session(session)
        session_locked = Event()
        admin_lock_requested = Event()

        def run_event() -> None:
            def coordinate_event(
                execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
            ) -> Any:
                result = execute(sql, params, many, context)
                if '"spaces_session"' in sql and "FOR UPDATE" in sql:
                    # The event holds Session; let the admin reach its own Session lock.
                    session_locked.set()
                    assert admin_lock_requested.wait(10), "Admin did not request the Session lock"
                return result

            try:
                with connection.execute_wrapper(coordinate_event):
                    apply_event(session.slug, room.keeper, EmptyRoomEvent(), None, set())
            finally:
                connections.close_all()

        def run_admin() -> None:
            def coordinate_admin(
                execute: Callable[..., Any], sql: str, params: Any, many: bool, context: dict[str, Any]
            ) -> Any:
                if '"spaces_session"' in sql and "FOR UPDATE" in sql:
                    admin_lock_requested.set()
                return execute(sql, params, many, context)

            try:
                assert session_locked.wait(10), "Room event did not acquire the Session lock"
                obj = Room.objects.get(pk=room.pk)
                obj.status = RoomStatus.ENDED
                obj.end_reason = EndReason.KEEPER_ENDED
                request = RequestFactory().post("/")
                request.user = session.space.author
                with connection.execute_wrapper(coordinate_admin):
                    RoomAdmin(Room, AdminSite()).save_model(request, obj, None, True)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            event_future = pool.submit(run_event)
            admin_future = pool.submit(run_admin)
            event_future.result(timeout=20)
            admin_future.result(timeout=20)

        room.refresh_from_db()
        session.refresh_from_db()
        assert room.status == RoomStatus.ENDED
        assert session.ended_at is not None
