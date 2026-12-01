from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.db import transaction
from django.utils import timezone

from totem.spaces.models import Session, Space
from totem.users.models import User

from ..livekit import (
    ACCESS_TOKEN_TTL_SECONDS,
    ENFORCED_MAX_PARTICIPANTS,
    WAITING_CONNECTION_LIMIT,
    LiveKitPermissionError,
    create_access_token,
    delete_room,
    get_room_participants,
    participant_has_access,
    remove_participant,
    update_participant_permissions,
    update_participants_permissions,
)
from ..models import AdmissionDecision, RequestOutcome, Room, SessionAdmission
from ..schemas import RemoveReason, RoomStatus
from ..state_machine import persist_room_state_change, prune_participant, record_join
from .policy import (
    admission_capacity,
    can_auto_admit,
    can_request_entry,
    eligibility_reason,
    entry_state,
    has_admission_capacity,
    is_admitted,
    is_keeper,
    room_closed,
    waiting_deadline,
)
from .schemas import (
    AdmissionError,
    AdmissionSnapshot,
    AdmissionUser,
    AdmissionView,
    EnforcementResult,
    Entry,
    JoinResponse,
)


def _room(session_slug: str, *, lock: bool = False) -> Room:
    sessions = Session.objects.select_related("space__author")
    if lock:
        sessions = sessions.select_for_update(of=("self",), no_key=True)
    session = sessions.filter(slug=session_slug).first()
    if session is None:
        raise AdmissionError("not_found", "Session not found", 404)
    if session.space.meeting_provider != Space.MeetingProviderChoices.LIVEKIT:
        raise AdmissionError("not_joinable", "This session does not use LiveKit", 403)
    room = session.admission_room()
    room.session = session
    return room


@contextmanager
def locked_room(session_slug: str) -> Iterator[Room]:
    with transaction.atomic():
        yield _room(session_slug, lock=True)


def _require_eligible(
    room: Room, user: User, decision: str = AdmissionDecision.NONE, *, check_closed: bool = True
) -> None:
    if reason := eligibility_reason(room, user, decision, check_closed=check_closed):
        raise AdmissionError(
            reason,
            {
                "cancelled": "The session has been cancelled",
                "ended": "The session has ended",
                "banned": "You have been banned from this session",
                "permanently_declined": "Admission has been permanently declined",
                "not_eligible": "An active RSVP is required",
            }[reason],
            403,
        )


def require_keeper(room: Room, user: User, *, check_closed: bool = True) -> None:
    if not is_keeper(room, user.slug):
        raise AdmissionError("not_keeper", "Only the current Keeper may perform this action", 403)
    _require_eligible(room, user, check_closed=check_closed)


def _admission(room: Room, user: User) -> SessionAdmission:
    return SessionAdmission.objects.filter(session=room.session, user=user).first() or SessionAdmission(
        session=room.session, user=user
    )


def _admitted_identities(room: Room) -> set[str]:
    # One durable seat is reserved for the Keeper even while disconnected.
    return {room.keeper} | set(
        room.session.admissions.filter(
            decision=AdmissionDecision.ADMITTED,
        ).values_list("user__slug", flat=True)
    )


def _view(room: Room, user: User, admission: SessionAdmission) -> AdmissionView:
    state, reason = entry_state(room, user, admission)
    return AdmissionView(
        state=state,
        reason=reason,
        request_id=admission.request_id,
        expires_at=waiting_deadline(room, admission, timezone.now()) if state == "waiting" else None,
    )


def join_session(session_slug: str, user: User, *, restart_after: UUID | None = None) -> JoinResponse:
    error: AdmissionError | LiveKitPermissionError
    with locked_room(session_slug) as room:
        admission = _admission(room, user)
        _require_eligible(room, user, admission.decision)
        now = timezone.now()
        admitted = is_admitted(room, user, admission.decision)
        deadline = waiting_deadline(room, admission, now)
        if not admitted and (
            (deadline is not None and restart_after is not None)
            or (deadline is None and admission.request_id != restart_after)
        ):
            raise AdmissionError("stale_request", "Read your current admission before starting another request")
        if not can_request_entry(room, user, admission.decision, now, pending_deadline=deadline):
            raise AdmissionError("not_joinable", "The session is not joinable at this time", 403)

        authorized = _admitted_identities(room)
        if not admitted:
            if deadline is None:
                admission.request_id = uuid4()
                admission.requested_at = now
                admission.request_outcome = ""
            if can_auto_admit(room, admission.decision) and has_admission_capacity(room, len(authorized)):
                admission.decision = AdmissionDecision.ADMITTED
                admitted = True
                authorized.add(user.slug)
            admission.save()

        # LiveKit cannot tell us about signed JWTs that have not been used yet.
        # Count them for the short JWT lifetime, including after cancellation.
        try:
            connected = get_room_participants(session_slug)
        except LiveKitPermissionError as exc:
            # Commit the request/automatic decision even if no token can be issued.
            error = exc
        else:
            issued = room.session.admissions.filter(
                last_token_issued_at__gt=now - timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)
            ).values_list("user__slug", flat=True)
            occupied = set(connected).union(issued)
            if user.slug not in occupied and len(occupied | {room.keeper, user.slug}) > ENFORCED_MAX_PARTICIPANTS:
                error = AdmissionError("room_full", "LiveKit connection capacity is full")
            elif not admitted and user.slug not in occupied and len(occupied - authorized) >= WAITING_CONNECTION_LIMIT:
                error = AdmissionError("waiting_full", "Waiting connections are full; your request is queued")
            else:
                _require_eligible(room, user, admission.decision)
                now = timezone.now()
                if not admitted and waiting_deadline(room, admission, now) is None:
                    raise AdmissionError("stale_request", "This request is no longer waiting")
                if room._state.adding:
                    room.save()
                token = create_access_token(user, session_slug, admitted=admitted)
                admission.last_token_issued_at = now
                admission.save()
                return JoinResponse(
                    token=token, is_already_present=user.slug in connected, admission=_view(room, user, admission)
                )
    raise error


def my_admission(session_slug: str, user: User) -> AdmissionView:
    room = _room(session_slug)
    view = _view(room, user, _admission(room, user))
    if room.pk is not None and view.state == "admitted" and not room.session.joined.filter(pk=user.pk).exists():
        # A read still returns the durable decision when presence is unavailable.
        # No attendance is recorded until LiveKit verifies actual participation.
        try:
            present = get_room_participants(session_slug).get(user.slug)
        except LiveKitPermissionError:
            return view
        if present is not None and participant_has_access(present):
            with locked_room(session_slug) as current:
                view = _view(current, user, _admission(current, user))
                if current.pk is not None and view.state == "admitted":
                    record_join(current, user)
    return view


def _waiting(room: Room, now: datetime) -> Iterator[tuple[SessionAdmission, datetime]]:
    attendees = set(room.session.attendees.all())
    for entry in (
        room.session.admissions.filter(
            requested_at__isnull=False,
            request_outcome="",
            decision__in=(
                AdmissionDecision.NONE,
                AdmissionDecision.REVOKED,
            ),
        )
        .select_related("user")
        .order_by("requested_at", "pk")
    ):
        deadline = waiting_deadline(room, entry, now)
        if (
            deadline
            and not is_keeper(room, entry.user.slug)
            and not eligibility_reason(room, entry.user, entry.decision, attendees=attendees)
        ):
            yield entry, deadline


def keeper_snapshot(session_slug: str, keeper: User) -> AdmissionSnapshot:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        waiting = [
            Entry(
                user=AdmissionUser.model_validate(entry.user),
                request_id=entry.request_id,
                requested_at=entry.requested_at,
                expires_at=deadline,
                reason="requires_reapproval" if entry.decision == AdmissionDecision.REVOKED else None,
            )
            for entry, deadline in _waiting(room, timezone.now())
            if entry.request_id is not None
        ]
        declined = [
            Entry(user=AdmissionUser.model_validate(entry.user), request_id=entry.request_id)
            for entry in room.session.admissions.filter(decision=AdmissionDecision.BLOCKED).select_related("user")
            if entry.request_id is not None and not is_keeper(room, entry.user.slug)
        ]
        return AdmissionSnapshot(
            approval_required=room.approval_required,
            waiting=waiting,
            permanently_declined=declined,
            capacity=admission_capacity(room),
            admitted=sorted(_admitted_identities(room)),
        )


def _current_request(room: Room, request_id: UUID, *, owner: User | None = None) -> SessionAdmission:
    entries = room.session.admissions.filter(request_id=request_id)
    if owner is not None:
        entries = entries.filter(user=owner)
    entry = entries.select_related("user").first()
    if entry is None:
        raise AdmissionError("stale_request", "This is no longer the current request")
    return entry


def _require_waiting(room: Room, entry: SessionAdmission) -> None:
    if is_keeper(room, entry.user.slug) or waiting_deadline(room, entry, timezone.now()) is None:
        raise AdmissionError("stale_request", "This request is no longer waiting")


def approve_participant(session_slug: str, keeper: User, request_id: UUID) -> AdmissionView:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        entry = _current_request(room, request_id)
        if entry.decision != AdmissionDecision.ADMITTED:
            _require_waiting(room, entry)
            _require_eligible(room, entry.user, entry.decision)
            if not has_admission_capacity(room, len(_admitted_identities(room))):
                raise AdmissionError("admission_full", "The session has no unreserved admission seats")
            entry.decision = AdmissionDecision.ADMITTED
            entry.save(update_fields=["decision", "date_modified"])
    current, _ = apply_current_permissions(session_slug, entry.user, expected_admitted=True)
    return current


def decline_participant(session_slug: str, keeper: User, request_id: UUID, *, permanent: bool) -> AdmissionView:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        entry = _current_request(room, request_id)
        if not (permanent and entry.decision == AdmissionDecision.BLOCKED):
            _require_waiting(room, entry)
            _require_eligible(room, entry.user, entry.decision)
            if permanent:
                entry.decision = AdmissionDecision.BLOCKED
            entry.request_outcome = RequestOutcome.DECLINED
            entry.save(update_fields=["decision", "request_outcome", "date_modified"])
        view = _view(room, entry.user, entry)
    if permanent:
        view, _ = apply_current_permissions(session_slug, entry.user, expected_admitted=False)
    return view


def cancel_request(session_slug: str, user: User, request_id: UUID) -> AdmissionView:
    with locked_room(session_slug) as room:
        _require_eligible(room, user)
        entry = _current_request(room, request_id, owner=user)
        if entry.request_outcome != RequestOutcome.CANCELLED:
            _require_waiting(room, entry)
            entry.request_outcome = RequestOutcome.CANCELLED
            entry.save(update_fields=["request_outcome", "date_modified"])
        return _view(room, user, entry)


def allow_participant(session_slug: str, keeper: User, identity: str, request_id: UUID) -> AdmissionView:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        entry = _current_request(room, request_id)
        if entry.user.slug != identity or entry.decision != AdmissionDecision.BLOCKED:
            raise AdmissionError("stale_request", "This participant is no longer permanently declined")
        entry.decision = AdmissionDecision.NONE
        entry.save(update_fields=["decision", "date_modified"])
        return _view(room, entry.user, entry)


def _admit_waiting(room: Room) -> list[User]:
    occupied = len(_admitted_identities(room))
    approved = []
    for entry, _ in _waiting(room, timezone.now()):
        if not has_admission_capacity(room, occupied):
            break
        if entry.decision == AdmissionDecision.REVOKED:
            continue
        entry.decision = AdmissionDecision.ADMITTED
        entry.save(update_fields=["decision", "date_modified"])
        occupied += 1
        approved.append(entry.user)
    return approved


def set_approval_required(session_slug: str, keeper: User, required: bool) -> AdmissionSnapshot:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        room.approval_required = required
        if room._state.adding:
            room.save()
        else:
            room.save(update_fields=["approval_required", "date_modified"])
        approved = [] if required else _admit_waiting(room)
    _apply_batch_grants(session_slug, approved)
    return keeper_snapshot(session_slug, keeper)


def admit_all(session_slug: str, keeper: User) -> AdmissionSnapshot:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        approved = _admit_waiting(room)
    _apply_batch_grants(session_slug, approved)
    return keeper_snapshot(session_slug, keeper)


def _apply_batch_grants(session_slug: str, users: list[User]) -> None:
    if not users:
        return
    with locked_room(session_slug) as room:
        if room_closed(room):
            return
        attendees = set(room.session.attendees.all())
        entries = room.session.admissions.filter(user__in=users).select_related("user")
        authorized = [
            entry.user.slug
            for entry in entries
            if is_admitted(room, entry.user, entry.decision)
            and not eligibility_reason(room, entry.user, entry.decision, attendees=attendees, check_closed=False)
        ]
        update_participants_permissions(session_slug, authorized)


def apply_current_permissions(
    session_slug: str,
    user: User,
    *,
    expected_admitted: bool | None = None,
    removal_reason: RemoveReason = RemoveReason.REMOVE,
    actor: User | None = None,
) -> tuple[AdmissionView, EnforcementResult]:
    """Serialize the bounded effect against token issuance and later decisions, not the preceding commit."""
    with locked_room(session_slug) as room:
        if actor is not None and actor != user:
            require_keeper(room, actor, check_closed=False)
        entry = _admission(room, user)
        view = _view(room, user, entry)
        admitted = view.state == "admitted"
        if actor == user and not admitted:
            _require_eligible(room, user, entry.decision)
            raise AdmissionError("not_admitted", "Only admitted participants may synchronize their own access", 403)
        if expected_admitted is not None and admitted != expected_admitted:
            raise AdmissionError("decision_changed", "The admission decision changed; reload before retrying")
        if view.state in {"closed", "blocked"} or (not admitted and entry.decision == AdmissionDecision.REVOKED):
            applied = remove_participant(session_slug, user.slug, removal_reason)
        else:
            applied = update_participant_permissions(session_slug, user.slug, admitted=admitted)
        return view, EnforcementResult(enforcement="applied" if applied else "not_connected")


def remove_member(
    session_slug: str, keeper: User, identity: str, reason: RemoveReason, request_id: UUID | None
) -> EnforcementResult:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper, check_closed=False)
        if room._state.adding:
            raise AdmissionError("not_found", "Room not found", 404)
        if is_keeper(room, identity):
            raise AdmissionError("invalid_transition", "The Keeper cannot remove themselves", 400)
        user = User.objects.filter(slug=identity).first()
        if user is None:
            raise AdmissionError("not_found", "Participant not found", 404)
        entry = _admission(room, user)
        if request_id is not None and entry.request_id != request_id:
            raise AdmissionError("stale_request", "The participant has a newer entry request")
        if room_closed(room):
            if entry.decision not in {AdmissionDecision.REVOKED, AdmissionDecision.BLOCKED}:
                _require_eligible(room, keeper)
        else:
            if entry._state.adding:
                _require_eligible(room, user)
                entry.save()
            entry.revoke()
            state_before = room.to_state()
            if reason == RemoveReason.BAN and identity not in room.banned_participants:
                room.banned_participants.append(identity)
            prune_participant(room, identity, actor=keeper.slug, state_before=state_before)
    _, enforcement = apply_current_permissions(session_slug, user, expected_admitted=False, removal_reason=reason)
    return enforcement


def disconnect_ended_room(session_slug: str) -> None:
    with locked_room(session_slug) as room:
        if room.status != RoomStatus.ENDED:
            raise AdmissionError("decision_changed", "The room was reopened; reload its state before retrying")
        delete_room(session_slug)


def reassign_keeper(session_slug: str, keeper: User, identity: str) -> AdmissionSnapshot:
    with locked_room(session_slug) as room:
        require_keeper(room, keeper)
        if room._state.adding:
            raise AdmissionError("not_found", "Room not found", 404)
        new_keeper = User.objects.filter(slug=identity).first()
        if new_keeper is None:
            raise AdmissionError("not_found", "Participant not found", 404)
        new_admission = _admission(room, new_keeper)
        _require_eligible(room, new_keeper, new_admission.decision)
        if not is_keeper(room, identity):
            if new_admission.requested_at is not None and new_admission.decision != AdmissionDecision.ADMITTED:
                # It is no longer an actionable entry once this user becomes Keeper.
                new_admission.request_outcome = RequestOutcome.CANCELLED
                new_admission.save(update_fields=["request_outcome", "date_modified"])
            state_before = room.to_state()
            room.keeper = identity
            old_admission = _admission(room, keeper)
            if not is_admitted(room, keeper, old_admission.decision):
                if old_admission._state.adding:
                    old_admission.save()
                old_admission.revoke()
                prune_participant(room, keeper.slug, actor=keeper.slug, state_before=state_before)
            else:
                persist_room_state_change(room, state_before, "keeper_reassigned", keeper.slug, publish=True)
    error = None
    for user in dict.fromkeys((keeper, new_keeper)):
        try:
            apply_current_permissions(session_slug, user)
        except LiveKitPermissionError as exc:
            error = exc
    if error is not None:
        raise error
    return keeper_snapshot(session_slug, new_keeper)
