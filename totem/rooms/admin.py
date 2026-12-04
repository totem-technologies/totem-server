from typing import final, override

from django.contrib import admin
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from totem.rooms.admission import notify_changed
from totem.rooms.models import Room, RoomEventLog, SessionAdmission
from totem.rooms.schemas import RoomStatus
from totem.spaces.models import Session
from totem.users.models import User
from totem.utils.admin import StaleDataCheckAdminMixin


@admin.register(SessionAdmission)
class SessionAdmissionAdmin(admin.ModelAdmin):
    list_display = ("date_created", "session", "user", "event", "request_id", "actor")
    list_filter = (
        ("session", admin.RelatedOnlyFieldListFilter),
        ("user", admin.RelatedOnlyFieldListFilter),
        "event",
    )
    search_fields = ("session__slug", "session__title", "user__slug", "user__email", "user__name")
    date_hierarchy = "date_created"
    list_select_related = ("session", "user")
    readonly_fields = ("date_created", "session", "user", "event", "request_id", "actor")

    def get_queryset(self, request):
        queryset = super().get_queryset(request).select_related("session__space", "session__room", "user")
        if request.user.is_keeper() and not request.user.is_superuser:
            queryset = queryset.filter(
                Q(session__space__author=request.user) | Q(session__room__keeper=request.user.slug)
            )
        return queryset

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class RoomEventLogInline(admin.TabularInline):
    model = RoomEventLog
    extra = 0
    can_delete = False
    readonly_fields = ("version", "event_type", "actor", "snapshot")

    @override
    def has_add_permission(self, request, obj=None):
        return False


@final
@admin.register(Room)
class RoomAdmin(StaleDataCheckAdminMixin, admin.ModelAdmin):
    list_display = ("session", "status", "turn_state", "state_version")
    list_filter = ("status",)
    readonly_fields = (
        "session_link",
        "turn_state",
        "state_version",
        "keeper",
        "current_speaker",
        "next_speaker",
        "talking_order_display",
        "banned_participants_display",
        "round_number",
        "round_message",
    )
    inlines = [RoomEventLogInline]

    fieldsets = (
        (None, {"fields": ("session_link", "status", "end_reason")}),
        (
            "State",
            {
                "fields": (
                    "turn_state",
                    "state_version",
                    "keeper",
                    "current_speaker",
                    "next_speaker",
                    "round_number",
                    "round_message",
                )
            },
        ),
        ("Participants", {"fields": ("talking_order_display", "banned_participants_display")}),
    )

    @override
    def has_add_permission(self, request):
        return False

    @staticmethod
    def _resolve_names(slugs: list[str]) -> dict[str, str]:
        # Slugs missing from the DB fall back to the slug itself.
        result: dict[str, str] = {s: s for s in slugs}
        for u in User.objects.filter(slug__in=slugs).values("slug", "name", "email"):
            result[u["slug"]] = u["name"] or u["email"] or u["slug"]
        return result

    def _format_slug_list(self, slugs: list[str]) -> str:
        if not slugs:
            return "—"
        names = self._resolve_names(slugs)
        return format_html_join(mark_safe("<br>"), "{} ({})", ((names[s], s) for s in slugs))

    @admin.display(description="Banned Participants")
    def banned_participants_display(self, obj: Room) -> str:
        return self._format_slug_list(obj.banned_participants)

    @admin.display(description="Talking Order")
    def talking_order_display(self, obj: Room) -> str:
        return self._format_slug_list(obj.talking_order)

    def _format_choice_label(self, value: object, fallback_label: object) -> str:
        if isinstance(value, str) and value:
            return value.replace("_", " ").title()
        return str(fallback_label)

    @override
    def formfield_for_dbfield(self, db_field, request, **kwargs):
        form_field = super().formfield_for_dbfield(db_field, request, **kwargs)
        if form_field is None:
            return None
        if db_field.name in {"status", "end_reason"}:
            form_field.choices = [
                (value, self._format_choice_label(value, label)) for value, label in form_field.choices
            ]
        return form_field

    @admin.display(description="Session")
    def session_link(self, obj: Room) -> str:
        from django.urls import reverse

        url = reverse("admin:spaces_session_change", args=[obj.session_id])
        return format_html('<a href="{}">{}</a>', url, obj.session)

    @override
    def save_model(self, request, obj, form, change):
        with transaction.atomic():
            # The Session lock serializes this save with room events and prompt edits.
            session = Session.objects.select_for_update().get(pk=obj.session_id)
            # This field is not in the admin form; preserve a concurrent Keeper setting change.
            original_status, obj.approval_required = Room.objects.values_list("status", "approval_required").get(
                pk=obj.pk
            )
            if not change:
                original_status = None
            super().save_model(request, obj, form, change)
            if (
                session.space.meeting_provider == session.space.MeetingProviderChoices.LIVEKIT
                and original_status != obj.status
                and (original_status == RoomStatus.ENDED or obj.status == RoomStatus.ENDED)
            ):
                notify_changed(session)
            # Sync session.ended_at when room status changes
            if obj.status == RoomStatus.ENDED and session.ended_at is None:
                session.ended_at = timezone.now()
                session.save(update_fields=["ended_at"])
            elif obj.status != RoomStatus.ENDED and session.ended_at is not None:
                session.ended_at = None
                session.save(update_fields=["ended_at"])
