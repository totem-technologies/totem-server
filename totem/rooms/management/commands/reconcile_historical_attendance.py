from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Q

from totem.rooms.admission import eligibility_reason
from totem.rooms.models import AdmissionDecision, AdmissionEvent, RoomStatus, SessionAdmission
from totem.spaces.models import Session, Space
from totem.users.models import User

BATCH_SIZE = 500


class Command(BaseCommand):
    help = "Reconcile legacy Session.joined memberships into JOINED admission events."

    def handle(self, *args, **options):
        through = Session.joined.through
        last_pk = 0
        imported = 0
        restored = 0

        while True:
            joined_events = SessionAdmission.objects.filter(event=AdmissionEvent.JOINED)
            batch = list(
                through.objects.filter(pk__gt=last_pk)
                .annotate(
                    has_event=Exists(
                        joined_events.filter(session_id=OuterRef("session_id"), user_id=OuterRef("user_id"))
                    )
                )
                .filter(has_event=False)
                .order_by("pk")
                .values_list("pk", "session_id", "user_id")[:BATCH_SIZE]
            )
            if not batch:
                break
            last_pk = batch[-1][0]

            batch_pairs = [(session_id, user_id) for _, session_id, user_id in batch]
            session_ids = {session_id for session_id, _ in batch_pairs}
            pair_filter = Q(pk__in=[])
            for session_id, user_id in batch_pairs:
                pair_filter |= Q(session_id=session_id, user_id=user_id)

            with transaction.atomic():
                # Lock each affected Session once, matching record_joined's
                # serialization point before checking and inserting any pair.
                list(Session.objects.select_for_update().filter(pk__in=session_ids).order_by("pk"))
                existing_pairs = set(
                    SessionAdmission.objects.filter(
                        pair_filter,
                        event=AdmissionEvent.JOINED,
                    ).values_list("session_id", "user_id")
                )
                missing_pairs = set(batch_pairs) - existing_pairs
                SessionAdmission.objects.bulk_create(
                    [
                        SessionAdmission(
                            session_id=session_id,
                            user_id=user_id,
                            event=AdmissionEvent.JOINED,
                            actor="historical_import",
                        )
                        for session_id, user_id in missing_pairs
                    ]
                )
                imported += len(missing_pairs)
                restored_pairs = self._restorable_pairs(missing_pairs)
                SessionAdmission.objects.bulk_create(
                    [
                        SessionAdmission(
                            session_id=session_id,
                            user_id=user_id,
                            event=AdmissionEvent.ADMITTED,
                            actor="legacy_access_restore",
                        )
                        for session_id, user_id in restored_pairs
                    ]
                )
                restored += len(restored_pairs)

        joined_events = SessionAdmission.objects.filter(event=AdmissionEvent.JOINED)
        legacy_pair_count = through.objects.count()
        event_pair_count = joined_events.values("session_id", "user_id").distinct().count()
        missing = (
            through.objects.annotate(
                has_event=Exists(joined_events.filter(session_id=OuterRef("session_id"), user_id=OuterRef("user_id")))
            )
            .filter(has_event=False)
            .count()
        )
        extra = (
            joined_events.annotate(
                has_legacy=Exists(
                    through.objects.filter(session_id=OuterRef("session_id"), user_id=OuterRef("user_id"))
                )
            )
            .filter(has_legacy=False)
            .count()
        )
        count_mismatches = (
            joined_events.values("session_id", "user_id").annotate(count=Count("pk")).filter(count__gt=1).count()
        )

        self.stdout.write(f"Imported {imported} missing JOINED event(s).")
        self.stdout.write(f"Restored {restored} eligible LiveKit admission(s).")
        self.stdout.write(
            f"Compared {legacy_pair_count} legacy attendance pair(s) with "
            f"{event_pair_count} JOINED event pair(s); "
            f"per-user/session count mismatches: {count_mismatches}."
        )
        if missing or extra or count_mismatches:
            raise CommandError(
                "Attendance reconciliation mismatch: "
                f"missing={missing}, extra={extra}, "
                f"count_mismatches={count_mismatches}."
            )

    @staticmethod
    def _restorable_pairs(pairs):
        if not pairs:
            return set()

        pair_filter = Q(pk__in=[])
        for session_id, user_id in pairs:
            pair_filter |= Q(session_id=session_id, user_id=user_id)

        existing_authorizations = set(
            SessionAdmission.objects.filter(
                pair_filter,
                event__in=(
                    AdmissionEvent.ADMITTED,
                    AdmissionEvent.REVOKED,
                    AdmissionEvent.BLOCKED,
                    AdmissionEvent.ALLOWED,
                ),
            ).values_list("session_id", "user_id")
        )
        sessions = {
            session.pk: session
            for session in Session.objects.filter(pk__in={session_id for session_id, _ in pairs}).select_related(
                "space", "room"
            )
        }
        users = {user.pk: user for user in User.objects.filter(pk__in={user_id for _, user_id in pairs})}
        attended_pairs = set(Session.attendees.through.objects.filter(pair_filter).values_list("session_id", "user_id"))

        return {
            (session_id, user_id)
            for session_id, user_id in pairs
            if (session_id, user_id) not in existing_authorizations
            and session_id in sessions
            and user_id in users
            and sessions[session_id].space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT
            and getattr(sessions[session_id], "room", None) is not None
            and sessions[session_id].room.status in {RoomStatus.WAITING_ROOM, RoomStatus.ACTIVE}
            and sessions[session_id]._livekit_room_opened_in_time()
            and eligibility_reason(
                sessions[session_id],
                users[user_id],
                AdmissionDecision.NONE,
                attendees={users[user_id]} if (session_id, user_id) in attended_pairs else set(),
            )
            is None
        }
