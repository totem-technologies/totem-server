import datetime
from collections.abc import Mapping
from typing import Any, final, override

from django import forms
from django.contrib import admin, messages
from django.contrib.admin.widgets import AutocompleteSelect
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.db.models.functions import TruncMonth
from django.db.models.query import QuerySet
from django.forms import ModelForm
from django.http import Http404, HttpRequest, HttpResponse
from django.shortcuts import redirect, render
from django.urls import URLPattern, URLResolver, path, reverse
from django.utils import timezone
from django.utils.html import format_html

from totem.reporting.facts import beneficiary_feedback
from totem.rooms.models import Room
from totem.rooms.state_machine import syncing_session_prompts
from totem.users.models import User
from totem.utils.admin import StaleDataCheckAdminMixin
from totem.utils.exports import csv_response

from .models import Session, SessionFeedback, SessionFeedbackOptions, SessionPrompt, Space, SpaceCategory
from .participants import participant_insights


@final
class SpaceDropdownFilter(admin.SimpleListFilter):
    template = "admin/dropdown_filter.html"
    parameter_name = "space"
    title = "space"

    @override
    def lookups(self, request, model_admin):
        return Space.objects.order_by("title").values_list("slug", "title")

    @override
    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(space__slug=self.value())
        return queryset


@final
class AuthorDropdownFilter(admin.SimpleListFilter):
    template = "admin/dropdown_filter.html"
    parameter_name = "space__author"
    title = "author"

    @override
    def lookups(self, request, model_admin):
        return User.objects.filter(keeper_profile__isnull=False).values_list("slug", "name")

    @override
    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(space__author__slug=self.value())
        return queryset


@final
@admin.register(SpaceCategory)
class SpaceCategoryAdmin(admin.ModelAdmin):
    list_display = ("name", "slug")
    search_fields = ("name", "description")


@final
class SessionInline(StaleDataCheckAdminMixin, admin.StackedInline):
    model = Session
    extra = 0
    autocomplete_fields = ["attendees"]
    readonly_fields = ("attendance_summary", "participants_link")
    fieldsets = [
        (
            None,
            {
                "fields": [
                    "title",
                    "start",
                    "open",
                    "listed",
                    "cancelled",
                    "seats",
                    "attendees",
                    "attendance_summary",
                    "participants_link",
                ]
            },
        ),
        ("Content", {"fields": ["content"], "classes": ["collapse"]}),
        (
            "Advanced",
            {
                "fields": ["meeting_url", "notified", "notified_missed", "notified_tomorrow", "advertised"],
                "classes": ["collapse"],
            },
        ),
    ]

    @override
    def get_queryset(self, request):
        qs = super().get_queryset(request)
        now_minus_2_hour = timezone.now() - datetime.timedelta(hours=2)
        return (
            qs.filter(start__gte=now_minus_2_hour)
            .order_by("start")
            .prefetch_related("attendees")
            .annotate(
                _admin_registered_count=Count("attendees", distinct=True),
                _admin_joined_count=Count("admissions__user", filter=Q(admissions__event="joined"), distinct=True),
            )
        )

    @admin.display(description="Attendance")
    def attendance_summary(self, obj: Session) -> str:
        if not obj.pk:
            return "Save the session first"
        return f"{obj._admin_registered_count} registered · {obj._admin_joined_count} joined"

    @admin.display(description="Participants")
    def participants_link(self, obj: Session) -> str:
        if not obj.pk:
            return "Save the session first"
        url = reverse("admin:spaces_session_participants", args=[obj.pk])
        return format_html('<a href="{}">View participant insights</a>', url)

    @override
    def get_formset(self, request, obj=None, **kwargs):
        formset = super().get_formset(request, obj, **kwargs)
        formset.form.base_fields["attendees"].initial = [request.user]  # type: ignore
        return formset


@final
@admin.register(Space)
class SpaceAdmin(admin.ModelAdmin):
    save_on_top = True
    list_display = ("title", "author_name", "published")
    list_select_related = ("author",)
    ordering = ("title",)
    readonly_fields = ("slug", "subscribed_list", "feedback_report_link", "date_created", "date_modified")
    autocomplete_fields = ["subscribed", "categories"]
    inlines = [
        SessionInline,
    ]

    @override
    def get_fields(
        self, request: HttpRequest, obj: Space | None = None
    ) -> tuple[str | list[str] | tuple[str, ...], ...]:
        fields = [field for field in super().get_fields(request, obj) if field != "slug"]
        # An unsaved space has no slug worth showing: the add form would display
        # a freshly generated default that differs from the one eventually saved.
        if obj is not None:
            fields.insert(fields.index("title") + 1, "slug")
        return tuple(fields)

    @admin.display(description="Author", ordering="author__name")
    def author_name(self, obj: Space) -> str:
        return obj.author.name

    @admin.display(description="Session feedback report")
    def feedback_report_link(self, obj: Space | None) -> str:
        if obj is None or not obj.pk:
            return "Save the space first"
        url = reverse("admin:spaces_session_feedback_report")
        return format_html('<a href="{}?space={}">View session feedback report</a>', url, obj.pk)

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change, **kwargs)
        form.base_fields["author"].initial = request.user  # type: ignore
        form.base_fields["subscribed"].initial = [request.user]  # type: ignore
        return form

    def save_formset(self, request: HttpRequest, form: Any, formset: Any, change: bool) -> None:
        if change:
            obj_list = formset.save(commit=False)
            for obj in obj_list:
                if isinstance(obj, Session):
                    obj.save_to_calendar()
        super().save_formset(request, form, formset, change)


def copy_session(modeladmin, request, queryset: QuerySet[Session]):
    if queryset.count() != 1:
        modeladmin.message_user(request, "Please select exactly one item to copy.", level=messages.ERROR)
        return
    session = queryset.first()
    if not session:
        return
    obj = Session.objects.create(
        title=session.title,
        open=False,
        listed=False,
        # start now
        start=timezone.now(),
        duration_minutes=session.duration_minutes,
        seats=session.seats,
        space=session.space,
        content=session.content,
    )
    SessionPrompt.objects.bulk_create(
        [
            SessionPrompt(session=obj, prompt=prompt.prompt, position=prompt.position)
            for prompt in session.discussion_prompts.all()
        ]
    )
    change_url = reverse(f"admin:{obj._meta.app_label}_{obj._meta.model_name}_change", args=[obj.pk])
    return redirect(change_url)


class SessionFeedbackInline(admin.TabularInline):
    model = SessionFeedback
    can_delete = False
    extra = 0
    readonly_fields = ("feedback_user", "feedback", "message", "date_created")
    fields = readonly_fields

    @admin.display(description="User")
    def feedback_user(self, obj: SessionFeedback) -> str:
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:users_user_change", args=[obj.user_id]),
            obj.user.name or obj.user.email,
        )

    @override
    def has_add_permission(self, request: HttpRequest, obj: Session | None = None) -> bool:
        return False


class SessionPromptInlineForm(ModelForm):
    position = forms.IntegerField(label="", widget=forms.HiddenInput)

    def has_changed(self) -> bool:
        if not self.instance.pk and not self.data.get(self.add_prefix("prompt"), "").strip():
            return False
        return super().has_changed()

    class Meta:
        model = SessionPrompt
        fields = ("prompt", "position")


class SessionPromptInline(admin.TabularInline):
    model = SessionPrompt
    form = SessionPromptInlineForm
    extra = 0

    class Media:
        js = ("js/admin/session_prompt_order.js",)
        css = {"all": ("css/admin/session_prompt_order.css",)}


FEEDBACK_COUNTS = {
    "positive": Count("pk", filter=Q(feedback=SessionFeedbackOptions.UP)),
    "negative": Count("pk", filter=Q(feedback=SessionFeedbackOptions.DOWN)),
}


class FeedbackReportForm(forms.Form):
    start_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    end_date = forms.DateField(required=False, widget=forms.DateInput(attrs={"type": "date"}))
    space = forms.ModelChoiceField(queryset=Space.objects.order_by("title"), required=False)
    session = forms.ModelChoiceField(
        queryset=Session.objects.select_related("space"),
        required=False,
        widget=AutocompleteSelect(SessionFeedback._meta.get_field("session"), admin.site),
    )

    @override
    def clean(self) -> dict[str, Any] | None:
        data = super().clean()
        if data and data.get("start_date") and data.get("end_date") and data["start_date"] > data["end_date"]:
            raise forms.ValidationError("Start date must be on or before end date.")
        return data


def local_day_start(day: datetime.date) -> datetime.datetime:
    return datetime.datetime.combine(day, datetime.time.min, tzinfo=timezone.get_current_timezone())


def filtered_feedback(filters: dict[str, Any]) -> QuerySet[SessionFeedback]:
    feedback = beneficiary_feedback(as_of=timezone.now())
    if filters["start_date"]:
        feedback = feedback.filter(session__start__gte=local_day_start(filters["start_date"]))
    if filters["end_date"]:
        next_day = filters["end_date"] + datetime.timedelta(days=1)
        feedback = feedback.filter(session__start__lt=local_day_start(next_day))
    if filters["space"]:
        feedback = feedback.filter(session__space=filters["space"])
    if filters["session"]:
        feedback = feedback.filter(session=filters["session"])
    return feedback


def add_percentages(counts: Mapping[str, Any]) -> dict[str, Any]:
    total = counts["positive"] + counts["negative"]
    return {
        **counts,
        "total": total,
        "positive_percent": 100 * counts["positive"] / total if total else None,
        "negative_percent": 100 * counts["negative"] / total if total else None,
    }


def feedback_csv(feedback: QuerySet[SessionFeedback]) -> HttpResponse:
    rows = [
        [
            item.session.session_title_or_title(),
            timezone.localtime(item.session.start).isoformat(),
            item.session.space.title,
            item.user.name,
            item.user.email,
            item.feedback,
            item.message,
        ]
        for item in feedback.select_related("session__space", "user").order_by("-session__start", "-pk")
    ]
    columns = ["session", "date", "space", "user_name", "user_email", "feedback", "message"]
    return csv_response("session-feedback", columns, rows)


@final
@admin.register(Session)
class SessionAdmin(StaleDataCheckAdminMixin, admin.ModelAdmin):
    list_display = ("start", "title", "space", "slug")
    search_fields = ("title", "space__title", "slug")
    ordering = ("-start",)
    list_filter = [AuthorDropdownFilter, SpaceDropdownFilter, "start", "listed", "open", "cancelled"]
    autocomplete_fields = ["attendees"]
    readonly_fields = (
        "attendee_email_list",
        "attendance_summary",
        "participants_link",
        "date_created",
        "date_modified",
        "room_link",
    )
    actions = [copy_session]
    inlines = [SessionPromptInline, SessionFeedbackInline]

    @override
    def get_queryset(self, request: HttpRequest) -> QuerySet[Session]:
        return (
            super()
            .get_queryset(request)
            .select_related("space", "space__author")
            .annotate(
                _admin_registered_count=Count("attendees", distinct=True),
                _admin_joined_count=Count("admissions__user", filter=Q(admissions__event="joined"), distinct=True),
            )
        )

    @override
    def save_formset(self, request: HttpRequest, form: Any, formset: Any, change: bool) -> None:
        if formset.model is not SessionPrompt:
            return super().save_formset(request, form, formset, change)

        with transaction.atomic():
            session = Session.objects.select_for_update().get(pk=form.instance.pk)
            formset.instance = session
            with syncing_session_prompts(session, request.user.slug):
                super().save_formset(request, form, formset, change)

    @override
    def get_urls(self) -> list[URLPattern | URLResolver]:
        custom_urls = [
            path(
                "feedback-report/",
                self.admin_site.admin_view(self.feedback_report_view),
                name="spaces_session_feedback_report",
            ),
            path(
                "<int:object_id>/participants/",
                self.admin_site.admin_view(self.participants_view),
                name="spaces_session_participants",
            ),
        ]
        return custom_urls + super().get_urls()

    def feedback_report_view(self, request: HttpRequest) -> HttpResponse:
        if not self.has_view_permission(request):
            raise Http404("Report not found")
        form = FeedbackReportForm(request.GET)
        context: dict[str, Any] = {
            **self.admin_site.each_context(request),
            "title": "Session feedback report",
            "form": form,
            "report_timezone": timezone.get_current_timezone_name(),
        }
        if not form.is_valid():
            return render(request, "admin/spaces/feedback_report.html", context)

        feedback = filtered_feedback(form.cleaned_data)
        if request.GET.get("export") == "csv":
            return feedback_csv(feedback)

        downvotes = (
            feedback.filter(feedback=SessionFeedbackOptions.DOWN)
            .exclude(message="")
            .select_related("session__space", "user")
            .order_by("-session__start", "-pk")
        )
        filter_query = request.GET.copy()
        filter_query.pop("messages_page", None)
        by_space = (
            feedback.values("session__space_id", "session__space__title")
            .annotate(**FEEDBACK_COUNTS)
            .order_by("session__space__title")
        )
        by_month = (
            feedback.annotate(month=TruncMonth("session__start"))
            .values("month")
            .annotate(**FEEDBACK_COUNTS)
            .order_by("month")
        )
        context |= {
            "totals": add_percentages(feedback.aggregate(**FEEDBACK_COUNTS)),
            "by_space": [add_percentages(row) for row in by_space],
            "by_month": [add_percentages(row) for row in by_month],
            "downvotes": Paginator(downvotes, 200).get_page(request.GET.get("messages_page")),
            "filter_query": filter_query.urlencode(),
        }
        return render(request, "admin/spaces/feedback_report.html", context)

    def participants_view(self, request: HttpRequest, object_id: int) -> HttpResponse:
        session = self.get_object(request, str(object_id))
        if session is None or not self.has_view_permission(request, session):
            raise Http404("Session not found")
        is_keeper = request.user.is_keeper()
        room = getattr(session, "room", None)
        if (
            is_keeper
            and not request.user.is_superuser
            and session.space.author_id != request.user.pk
            and (room is None or room.keeper != request.user.slug)
        ):
            raise Http404("Session not found")
        insights = participant_insights(session)
        query = request.GET.get("q", "").strip()
        status = request.GET.get("status", "").strip()
        ordering = request.GET.get("ordering", "name")
        participants = list(insights)
        if query:
            query_lower = query.casefold()
            participants = [
                participant
                for participant in participants
                if query_lower in participant.name.casefold()
                or query_lower in participant.email.casefold()
                or query_lower in participant.slug.casefold()
            ]
        if status == "joined":
            participants = [participant for participant in participants if participant.joined_this_session]
        elif status == "not_joined":
            participants = [
                participant
                for participant in participants
                if participant.registered and not participant.joined_this_session
            ]
        elif status:
            participants = [participant for participant in participants if participant.status == status]
        if ordering == "status":
            participants.sort(key=lambda participant: (participant.status or "", participant.name.casefold()))
        else:
            participants.sort(key=lambda participant: (participant.name.casefold(), participant.email.casefold()))
        participants = type(insights)(participants, approval_required=insights.approval_required)
        context = {
            **self.admin_site.each_context(request),
            "title": f"Participants: {session.session_title_or_title()}",
            "opts": self.model._meta,
            "session": session,
            "insights": insights,
            "participants": participants,
            "is_livekit": session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT,
            "q": query,
            "status": status,
            "ordering": ordering,
            "session_change_url": reverse("admin:spaces_session_change", args=[session.pk]),
        }
        return render(request, "admin/spaces/session_participants.html", context)

    @admin.display(description="Attendance")
    def attendance_summary(self, obj: Session) -> str:
        if not obj.pk:
            return "Save the session first"
        return f"{obj._admin_registered_count} registered · {obj._admin_joined_count} joined"

    @admin.display(description="Participants")
    def participants_link(self, obj: Session) -> str:
        if not obj.pk:
            return "Save the session first"
        url = reverse("admin:spaces_session_participants", args=[obj.pk])
        return format_html('<a href="{}">View participant insights</a>', url)

    @override
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "space":
            kwargs["queryset"] = Space.objects.order_by("title")
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    fieldsets = (
        (
            None,
            {
                "fields": (
                    "space",
                    "title",
                    "start",
                    "duration_minutes",
                    "seats",
                    "content",
                    "attendees",
                    "attendee_email_list",
                    "attendance_summary",
                    "participants_link",
                    "meeting_url",
                )
            },
        ),
        ("Room", {"fields": ("room_link",)}),
        ("Visibility", {"fields": ("listed", "open", "cancelled")}),
        (
            "Automated Sent Notifications (Advanced)",
            {"fields": ("notified", "notified_missed", "notified_tomorrow", "advertised"), "classes": ("collapse",)},
        ),
    )

    @admin.display(description="Room")
    def room_link(self, obj: Session) -> str:
        from django.utils.html import format_html

        try:
            room = obj.room
        except Room.DoesNotExist:
            return "No room created yet"
        url = reverse("admin:rooms_room_change", args=[room.pk])
        return format_html('<a href="{}">View Room ({})</a>', url, room.status)

    @override
    def save_model(self, request: HttpRequest, obj: Session, form: "ModelForm[Session]", change: bool):
        obj.save_to_calendar()
        super().save_model(request, obj, form, change)
