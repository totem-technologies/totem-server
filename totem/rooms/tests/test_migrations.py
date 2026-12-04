from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class ImportJoinedSessionsMigrationTests(TransactionTestCase):
    migrate_from = [
        ("rooms", "0005_remove_room_round_message"),
        ("spaces", "0007_alter_space_author"),
    ]
    migrate_to = ("rooms", "0006_room_approval_required_sessionadmission")

    def setUp(self):
        super().setUp()
        self.executor = MigrationExecutor(connection)
        self.executor.migrate(self.migrate_from)
        old_apps = self.executor.loader.project_state(self.migrate_from).apps

        User = old_apps.get_model(*settings.AUTH_USER_MODEL.split("."))
        Space = old_apps.get_model("spaces", "Space")
        Session = old_apps.get_model("spaces", "Session")
        user = User.objects.create(email="historical@example.com", is_active=True)
        space = Space.objects.create(
            title="Historical space",
            subtitle="",
            recurring="Weekly",
            author_id=user.pk,
            meeting_provider="google_meet",
        )
        livekit_space = Space.objects.create(
            title="Historical LiveKit space",
            subtitle="",
            recurring="Weekly",
            author_id=user.pk,
            meeting_provider="livekit",
        )
        from datetime import timedelta

        from django.utils import timezone

        start = timezone.now() - timedelta(hours=2)
        self.sessions = [
            Session.objects.create(space_id=space.pk, start=start, duration_minutes=60),
            Session.objects.create(space_id=space.pk, start=start - timedelta(minutes=5), duration_minutes=60),
            Session.objects.create(space_id=livekit_space.pk, start=start, duration_minutes=60),
        ]
        self.legacy_joined = {}
        self.legacy_attendees = {}
        self.users = [
            User.objects.create(email="joined@example.com", is_active=True),
            User.objects.create(email="inactive@example.com", is_active=False),
            User.objects.create(email="banned@example.com", is_active=True),
            User.objects.create(email="blocked@example.com", is_active=True),
            User.objects.create(email="attendee-only@example.com", is_active=True),
        ]
        self.sessions[0].joined.add(*self.users)
        self.sessions[1].joined.add(self.users[0])
        self.sessions[2].joined.add(self.users[1], self.users[0], self.users[2], self.users[3])
        self.sessions[2].attendees.add(*self.users)
        for session in self.sessions:
            self.legacy_joined[session.pk] = set(session.joined.values_list("pk", flat=True))
            self.legacy_attendees[session.pk] = set(session.attendees.values_list("pk", flat=True))
        Room = old_apps.get_model("rooms", "Room")
        room = Room.objects.create(
            session_id=self.sessions[2].pk,
            keeper=user.slug,
            status="active",
            banned_participants=[self.users[2].slug],
        )
        Room.objects.filter(pk=room.pk).update(date_created=start + timedelta(minutes=10))

        self.executor = MigrationExecutor(connection)
        self.executor.migrate([self.migrate_to])
        self.apps = self.executor.loader.project_state([self.migrate_to]).apps

    def tearDown(self):
        MigrationExecutor(connection).migrate(MigrationExecutor(connection).loader.graph.leaf_nodes())
        super().tearDown()

    def test_import_preserves_attendance_pairs_and_aggregate_counts(self):
        Admission = self.apps.get_model("rooms", "SessionAdmission")
        imported = Admission.objects.filter(event="joined")
        expected_pairs = {
            *((self.sessions[0].pk, user.pk) for user in self.users),
            (self.sessions[1].pk, self.users[0].pk),
            *((self.sessions[2].pk, self.users[index].pk) for index in range(4)),
        }
        actual_pairs = set(imported.values_list("session_id", "user_id"))

        self.assertEqual(actual_pairs, expected_pairs)
        self.assertEqual(imported.count(), len(expected_pairs))
        self.assertEqual(
            list(imported.order_by().values_list("actor", flat=True).distinct()),
            ["historical_import"],
        )

        from totem.users.models import User

        self.assertEqual(User.objects.get(pk=self.users[0].pk).circle_count, 3)
        self.assertEqual(User.objects.get(pk=self.users[1].pk).circle_count, 2)
        self.assertEqual(User.objects.get(pk=self.users[2].pk).circle_count, 2)
        self.assertEqual(User.objects.get(pk=self.users[3].pk).circle_count, 2)
        self.assertEqual(User.objects.get(pk=self.users[4].pk).circle_count, 1)

    def test_reporting_and_participant_insights_match_legacy_history(self):
        from datetime import timedelta

        from django.utils import timezone

        from totem.reporting.facts import load_session_facts
        from totem.reporting.metrics import session_metrics
        from totem.reporting.periods import ReportPeriod
        from totem.reporting.types import ReportFilters
        from totem.spaces.models import Session
        from totem.spaces.participants import participant_insights

        now = timezone.now()
        period = ReportPeriod(
            start=now - timedelta(days=1),
            end=now + timedelta(days=1),
            timezone="UTC",
            kind="test",
            label="migration parity",
        )
        slugs = tuple(Session.objects.filter(pk__in=[s.pk for s in self.sessions]).values_list("slug", flat=True))
        facts = load_session_facts(period=period, filters=ReportFilters(session_slugs=slugs))
        by_slug = {fact.session_slug: fact for fact in facts}

        for session in self.sessions:
            runtime_session = Session.objects.get(pk=session.pk)
            fact = by_slug[runtime_session.slug]
            keeper_id = runtime_session.space.author_id
            self.assertEqual(fact.beneficiary_attendance_ids, self.legacy_joined[session.pk] - {keeper_id})
            self.assertEqual(fact.beneficiary_rsvp_ids, self.legacy_attendees[session.pk] - {keeper_id})

            insights = {item.pk: item for item in participant_insights(runtime_session)}
            for user in self.users:
                if user.pk not in self.legacy_attendees[session.pk] and user.pk not in self.legacy_joined[session.pk]:
                    continue
                prior_sessions = [candidate for candidate in self.sessions if candidate.pk != session.pk]
                expected_rsvps = sum(user.pk in self.legacy_attendees[candidate.pk] for candidate in prior_sessions)
                expected_attended = sum(user.pk in self.legacy_joined[candidate.pk] for candidate in prior_sessions)
                insight = insights[user.pk]
                self.assertEqual(insight.rsvps, max(expected_rsvps, expected_attended))
                self.assertEqual(insight.attended, expected_attended)
                self.assertEqual(
                    insight.attendance_percent,
                    round(100 * expected_attended / max(expected_rsvps, expected_attended))
                    if expected_rsvps or expected_attended
                    else 0,
                )

        metrics = {
            metric.metric_name: metric
            for metric in session_metrics(period=period, as_of=now, filters=ReportFilters(session_slugs=slugs))
        }
        expected_attendance = sum(
            len(self.legacy_joined[s.pk] - {Session.objects.get(pk=s.pk).space.author_id}) for s in self.sessions
        )
        expected_rsvps = sum(
            len(self.legacy_attendees[s.pk] - {Session.objects.get(pk=s.pk).space.author_id}) for s in self.sessions
        )
        self.assertEqual(metrics["service_units"].value, expected_attendance)
        self.assertEqual(metrics["final_beneficiary_rsvps"].value, expected_rsvps)
        self.assertEqual(metrics["attendance_rate"].numerator, expected_attendance)
        expected_cohort = sum(
            len(
                (self.legacy_attendees[s.pk] | self.legacy_joined[s.pk])
                - {Session.objects.get(pk=s.pk).space.author_id}
            )
            for s in self.sessions
        )
        self.assertEqual(metrics["attendance_rate"].denominator, expected_cohort)

    def test_livekit_legacy_access_restores_only_eligible_active_participants(self):
        from datetime import timedelta

        from django.utils import timezone

        Admission = self.apps.get_model("rooms", "SessionAdmission")
        session = self.sessions[2]
        now = timezone.now()
        # The initial migration grants eligible users; later decisions must win
        # when the import is replayed.
        Admission.objects.create(session_id=session.pk, user_id=self.users[0].pk, event="revoked", actor="test")
        Admission.objects.create(session_id=session.pk, user_id=self.users[3].pk, event="blocked", actor="test")
        counts_before_replay = Admission.objects.count()
        # Ensure the active-room window is unambiguously open for restoration.
        Session = self.apps.get_model("spaces", "Session")
        Session.objects.filter(pk=session.pk).update(start=now - timedelta(minutes=5))

        from importlib import import_module

        migration = import_module("totem.rooms.migrations.0006_room_approval_required_sessionadmission")
        with connection.schema_editor() as schema_editor:
            migration.import_joined_sessions(self.apps, schema_editor)

        events = {}
        for user_id, event in (
            Admission.objects.filter(session_id=session.pk).order_by("user_id", "-pk").values_list("user_id", "event")
        ):
            events.setdefault(user_id, event)
        self.assertEqual(events[self.users[0].pk], "revoked")
        self.assertEqual(events[self.users[1].pk], "joined")
        self.assertEqual(events[self.users[2].pk], "joined")
        self.assertEqual(events[self.users[3].pk], "blocked")
        self.assertEqual(Admission.objects.count(), counts_before_replay)
        self.assertNotIn(self.users[4].pk, events)

        restored = Admission.objects.filter(session_id=session.pk, event="admitted", actor="legacy_access_restore")
        self.assertEqual(
            set(restored.values_list("user_id", flat=True)),
            {self.users[0].pk, self.users[3].pk},
        )

    def test_joined_admission_is_unique_per_session_and_user(self):
        Admission = self.apps.get_model("rooms", "SessionAdmission")
        session_id, user_id = next(iter(Admission.objects.filter(event="joined").values_list("session_id", "user_id")))

        with self.assertRaises(IntegrityError), transaction.atomic():
            Admission.objects.create(session_id=session_id, user_id=user_id, event="joined")

        Admission.objects.create(session_id=session_id, user_id=user_id, event="admitted")

    def test_repeated_migration_import_is_idempotent(self):
        from importlib import import_module

        migration = import_module("totem.rooms.migrations.0006_room_approval_required_sessionadmission")
        Admission = self.apps.get_model("rooms", "SessionAdmission")
        self.assertNotIn("request_id", {field.name for field in Admission._meta.get_fields()})
        before = list(
            Admission.objects.order_by("session_id", "user_id").values_list("session_id", "user_id", "event", "actor")
        )
        with connection.schema_editor() as schema_editor:
            migration.import_joined_sessions(self.apps, schema_editor)
        after = list(
            Admission.objects.order_by("session_id", "user_id").values_list("session_id", "user_id", "event", "actor")
        )
        self.assertEqual(after, before)
