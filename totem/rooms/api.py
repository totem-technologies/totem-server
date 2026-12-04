"""
Room API endpoints.

This is the composition root — it wires together the state machine,
LiveKit integration, and HTTP concerns. Kept as thin as possible.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from livekit import api as livekit_api
from ninja import Router, Status

from totem.spaces.models import Space
from totem.users import analytics
from totem.users.models import User
from totem.users.schemas import PublicUserSchema

from . import admission
from .livekit import (
    LiveKitConfigurationError,
    LiveKitPermissionError,
    create_access_token,
    disable_camera_participant,
    get_room_participants,
    mute_all_participants,
    mute_participant,
    participant_has_access,
    remove_participant,
    sync_participant_permissions,
)
from .models import AdmissionEvent, Room, SessionAdmission
from .schemas import (
    AcceptStickEvent,
    AdmissionAction,
    AdmissionDecisionInput,
    AdmissionEntry,
    AdmissionSnapshot,
    AdmissionView,
    BanParticipantEvent,
    EmptyRoomEvent,
    EndRoomEvent,
    ErrorCode,
    EventRequest,
    ForcePassStickEvent,
    JoinResponse,
    RemoveParticipantPayload,
    RemoveReason,
    RoomErrorResponse,
    RoomState,
    RoomStatus,
    StartRoomEvent,
    TransitionError,
)
from .state_machine import apply_event, prune_participant, publish_latest_state

# rooms.schemas loads before Django's model registry is ready.
AdmissionEntry.model_rebuild(_types_namespace={"PublicUserSchema": PublicUserSchema})

router = Router(tags=["rooms"])
logger = logging.getLogger(__name__)


def _admission_revision(session_id: int) -> int:
    return (
        SessionAdmission.objects.filter(session_id=session_id).order_by("-pk").values_list("pk", flat=True).first() or 0
    )


def _room_state(room: Room, state: RoomState | None = None) -> RoomState:
    state = state or room.to_state()
    return state.model_copy(
        update={
            "approval_required": room.approval_required,
            "admission_revision": _admission_revision(room.session_id),
        }
    )


def _livekit_error_response(error: LiveKitConfigurationError | LiveKitPermissionError) -> Status[RoomErrorResponse]:
    if isinstance(error, LiveKitConfigurationError):
        logger.exception("LiveKit is not configured")
        return Status(
            500,
            RoomErrorResponse(code=ErrorCode.LIVEKIT_ERROR, message="LiveKit service is not properly configured"),
        )
    logger.warning("LiveKit operation failed (code=%s)", error.code)
    return Status(
        504 if error.code == "timeout" else 503,
        RoomErrorResponse(
            code=ErrorCode.LIVEKIT_ERROR,
            detail=error.code,
            message="LiveKit did not confirm the operation; please retry",
        ),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

ERROR_RESPONSES = {
    400: RoomErrorResponse,
    403: RoomErrorResponse,
    404: RoomErrorResponse,
    409: RoomErrorResponse,
    500: RoomErrorResponse,
    503: RoomErrorResponse,
    504: RoomErrorResponse,
}


@router.post(
    "/{session_slug}/event",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Submit a state transition event",
    description=(
        "All state mutations go through this endpoint. "
        "The server validates the transition, persists it, "
        "and broadcasts the new state to LiveKit. "
        "A ban can commit even if LiveKit removal returns an error. Fetch the state; "
        "if the participant is banned, retry POST /{session_slug}/remove/{participant_identity}?reason=ban "
        "rather than replaying the ban event."
    ),
)
def post_event(
    request: HttpRequest,
    session_slug: str,
    body: EventRequest,
) -> Status[RoomState] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        actor = user.slug
        room = Room.objects.for_session(session_slug).first()
        if isinstance(body.event, EndRoomEvent):
            connected = set()
        else:
            try:
                connected = admission.connected_admitted(room.session) if room else set()
            except (LiveKitConfigurationError, LiveKitPermissionError):
                if not isinstance(body.event, BanParticipantEvent):
                    raise
                connected = None

        state = apply_event(session_slug, actor, body.event, body.last_seen_version, connected)
        updated_room = Room.objects.for_session(session_slug).first()
        if updated_room is not None:
            state = _room_state(updated_room, state)

        # Side effects outside the DB transaction — best-effort.
        # If these fail, clients will catch up via polling.
        publish_latest_state(session_slug)

        try:
            match body.event:
                case StartRoomEvent() | ForcePassStickEvent():
                    mute_all_participants(session_slug, except_identity=state.current_speaker)
                case AcceptStickEvent():
                    mute_all_participants(session_slug, except_identity=actor)
                case EndRoomEvent():
                    mute_all_participants(session_slug)
        except (LiveKitConfigurationError, LiveKitPermissionError):
            logger.exception("Failed to mute participants after room event for session %s", session_slug)

        if isinstance(body.event, BanParticipantEvent):
            slug = body.event.participant_slug
            banned_user = User.objects.filter(slug=slug).first()
            if banned_user is not None:
                analytics.user_banned_from_room(banned_user, session_slug)
            if room and room.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT:
                admission.remove_revoked(session_slug, user, slug, RemoveReason.BAN)
            else:
                remove_participant(session_slug, slug, admission_state="blocked")

        return Status(200, state)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.get(
    "/{session_slug}/state",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Get current room state",
    description=(
        "Returns the current state snapshot. Used by clients on reconnect "
        "or as a fallback poll when LiveKit data messages may have been missed. "
    ),
)
def get_state(request: HttpRequest, session_slug: str) -> Status[RoomState] | Status[RoomErrorResponse]:
    user: User = request.user  # type: ignore
    room = Room.objects.for_session(session_slug).first()

    if not room:
        return Status(
            404,
            RoomErrorResponse(
                code=ErrorCode.NOT_FOUND,
                message="Room not found",
            ),
        )

    if not room.session.attendees.filter(slug=user.slug).exists():
        return Status(
            403,
            RoomErrorResponse(
                code=ErrorCode.NOT_IN_ROOM,
                message="You are not an attendee of this session",
            ),
        )

    return Status(200, _room_state(room))


@router.post(
    "/{session_slug}/state/reconcile",
    response={200: RoomState, **ERROR_RESPONSES},
    summary="Reconcile room state",
    description=(
        "Keeper-only command that reconciles room state with connected "
        "LiveKit participants and broadcasts the resulting state."
    ),
)
def reconcile_room(request: HttpRequest, session_slug: str) -> Status[RoomState] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        room = admission.require_room_keeper(session_slug, user)
        connected = admission.connected_admitted(room.session)
        if not connected:
            return Status(200, _room_state(room))

        state = apply_event(session_slug, user.slug, EmptyRoomEvent(), None, connected)
        updated_room = Room.objects.for_session(session_slug).first()
        if updated_room is not None:
            state = _room_state(updated_room, state)

        # Side effect outside the DB transaction — best-effort.
        publish_latest_state(session_slug)
        return Status(200, state)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


# ---------------------------------------------------------------------------
# Join / LiveKit management
# ---------------------------------------------------------------------------


@router.post(
    "/{session_slug}/join",
    response={200: JoinResponse, **ERROR_RESPONSES},
    summary="Join a session room",
    description="Returns a LiveKit access token. Creates the Room if needed.",
)
def join_room(
    request: HttpRequest,
    session_slug: str,
) -> Status[JoinResponse] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        attendance_candidate: livekit_api.ParticipantInfo | None = None
        recorded_attendance = False
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            room = getattr(session, "room", None)
            if room and room.status == RoomStatus.ENDED and not session.cancelled:
                raise TransitionError(ErrorCode.ROOM_ALREADY_ENDED, "This session has ended")
            if not user.is_authenticated:
                admission.require_eligible(session, user)
            if not session.can_join(user):
                admission.require_eligible(session, user)
                raise TransitionError(ErrorCode.NOT_JOINABLE, "Session is not joinable at this time")

            entry = admission.admission_for(session, user)
            decision = entry.decision if entry else ""
            admission.require_eligible(session, user, decision)
            now = timezone.now()
            admitted = admission.is_admitted(session, user, decision)
            deadline = admission.waiting_deadline(session, entry, now)

            connected = get_room_participants(session_slug)
            if now > session.end() and user != session.space.author and not connected:
                raise TransitionError(ErrorCode.NOT_JOINABLE, "This session has ended")
            if admission.closure_reason(session):
                raise TransitionError(ErrorCode.NOT_JOINABLE, "This session has ended")
            if not admitted and deadline and deadline <= timezone.now():
                raise TransitionError(ErrorCode.STALE_REQUEST, "This request has expired")

            room = room or Room.objects.get_or_create_for_session(session)
            session.room = room
            if not admitted:
                changed = False
                needs_reapproval = (
                    decision == AdmissionEvent.REVOKED
                    and entry is not None
                    and entry.authorization is not None
                    and (
                        entry.action is None
                        or entry.action.event != AdmissionEvent.REQUESTED
                        or entry.action.pk < entry.authorization.pk
                    )
                )
                if (not deadline or needs_reapproval) and (room.approval_required or needs_reapproval):
                    admission.append_event(session, user, AdmissionEvent.REQUESTED, user.slug)
                    changed = True
                if not room.approval_required and decision == "":
                    admission.append_event(session, user, AdmissionEvent.ADMITTED, user.slug)
                    admitted = True
                    changed = True
                if changed:
                    admission.notify_changed(session)
                entry = admission.admission_for(session, user)

            profile_state = admission.admission_state(session, user, entry)
            token = create_access_token(user, session.slug, admission_state=profile_state)
            response = JoinResponse(token=token, is_already_present=user.slug in connected)
            if admitted:
                attendance_candidate = connected.get(user.slug)
        if attendance_candidate is not None:
            try:
                recorded_attendance = admission.record_verified_attendance(session, user, attendance_candidate)
            except Exception:
                logger.exception("Failed to record LiveKit attendance for %s in session %s", user.slug, session.slug)
        if recorded_attendance:
            transaction.on_commit(lambda: analytics.event_joined(user, session), robust=True)
        return Status(200, response)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


def _keeper_livekit_action(
    session_slug: str, user: User, action: Callable[[], None], *, identity: str | None = None
) -> Status[None] | Status[RoomErrorResponse]:
    try:
        room = admission.require_room_keeper(session_slug, user)
        if (
            identity is not None
            and room.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT
            and identity not in admission.connected_admitted(room.session)
        ):
            raise TransitionError(ErrorCode.NOT_IN_ROOM, "Participant is not admitted and connected")
        action()
        return Status(200, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.post(
    "/{session_slug}/mute/{participant_identity}",
    response={200: None, **ERROR_RESPONSES},
    summary="Mute a participant",
    description="Keeper mutes a specific participant's audio.",
)
def mute(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
) -> Status[None] | Status[RoomErrorResponse]:
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        session_slug, user, lambda: mute_participant(session_slug, participant_identity), identity=participant_identity
    )


@router.post(
    "/{session_slug}/disable-camera/{participant_identity}",
    response={200: None, **ERROR_RESPONSES},
    summary="Disable a participant's camera",
    description="Keeper disables a specific participant's camera.",
)
def disable_camera(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
) -> Status[None] | Status[RoomErrorResponse]:
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        session_slug,
        user,
        lambda: disable_camera_participant(session_slug, participant_identity),
        identity=participant_identity,
    )


@router.post(
    "/{session_slug}/mute-all",
    response={200: None, **ERROR_RESPONSES},
    summary="Mute all participants",
    description="Keeper mutes everyone except themselves.",
)
def mute_all(
    request: HttpRequest,
    session_slug: str,
) -> Status[None] | Status[RoomErrorResponse]:
    user: User = request.user  # type: ignore
    return _keeper_livekit_action(
        session_slug, user, lambda: mute_all_participants(session_slug, except_identity=user.slug)
    )


@router.post(
    "/{session_slug}/remove/{participant_identity}",
    response={200: RemoveParticipantPayload, **ERROR_RESPONSES},
    summary="Remove a participant",
    description="Emits a remove event to a specific participant",
)
def remove(
    request: HttpRequest,
    session_slug: str,
    participant_identity: str,
    reason: RemoveReason = RemoveReason.REMOVE,
    event_id: int | None = None,
) -> Status[RemoveParticipantPayload] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        result = admission.require_room_keeper(session_slug, user)

        if participant_identity == user.slug:
            return RoomErrorResponse(
                code=ErrorCode.INVALID_TRANSITION,
                message="Cannot remove yourself from the room",
            ).as_http_response()

        removed_user = User.objects.filter(slug=participant_identity).first()
        effective_reason = reason
        if result.session.space.meeting_provider == Space.MeetingProviderChoices.LIVEKIT:
            with transaction.atomic():
                session = admission.get_session(session_slug, lock=True)
                admission.require_keeper(session, user, check_closed=False)
                room = getattr(session, "room", None)
                if room is None:
                    raise TransitionError(ErrorCode.NOT_FOUND, "Room not found")
                if participant_identity in room.banned_participants:
                    effective_reason = RemoveReason.BAN
                if (
                    event_id is not None
                    and admission.current_request(session, event_id).user.slug != participant_identity
                ):
                    raise TransitionError(ErrorCode.STALE_REQUEST, "The participant has a newer entry request")
                admission_changed = (
                    admission.revoke(room, removed_user, actor=user.slug) if removed_user is not None else False
                )
                if removed_user is not None and effective_reason == RemoveReason.DECLINED:
                    entry = admission.admission_for(session, removed_user)
                    if entry is not None and entry.request_outcome != AdmissionEvent.DECLINED:
                        admission.append_event(
                            session,
                            removed_user,
                            AdmissionEvent.DECLINED,
                            user.slug,
                        )
                        admission_changed = True
                before = room.to_state()
                if effective_reason == RemoveReason.BAN and participant_identity not in room.banned_participants:
                    room.banned_participants.append(participant_identity)
                    admission_changed = True
                connected = None
                if participant_identity in (room.current_speaker, room.next_speaker):
                    try:
                        connected = admission.connected_admitted(session)
                    except (LiveKitConfigurationError, LiveKitPermissionError):
                        logger.warning(
                            "Could not reconcile room after removing %s from %s",
                            participant_identity,
                            session_slug,
                            exc_info=True,
                        )
                prune_participant(room, participant_identity, actor=user.slug, state_before=before, connected=connected)
                if admission_changed:
                    admission.notify_changed(session)
            admission.remove_revoked(session_slug, user, participant_identity, effective_reason, event_id)
        else:
            remove_participant(
                session_slug,
                participant_identity,
                admission_state={
                    RemoveReason.REMOVE: "removed",
                    RemoveReason.BAN: "blocked",
                    RemoveReason.DECLINED: "declined",
                }[effective_reason],
            )

        if removed_user:
            analytics.user_removed_from_room(removed_user, session_slug)

        return Status(200, RemoveParticipantPayload(identity=participant_identity, reason=effective_reason))
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


# ---------------------------------------------------------------------------
# Participant admission
# ---------------------------------------------------------------------------


@router.get("/{session_slug}/admission/me", response={200: AdmissionView, **ERROR_RESPONSES})
def get_my_admission(request: HttpRequest, session_slug: str) -> AdmissionView | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        session = admission.get_session(session_slug)
        view = admission.view(session, user, admission.admission_for(session, user))
        return AdmissionView(
            state=view.state,
            reason=view.reason,
            event_id=view.event_id,
            expires_at=view.expires_at,
        )
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()


@router.get("/{session_slug}/admission", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def get_admission(request: HttpRequest, session_slug: str) -> AdmissionSnapshot | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        session = admission.get_session(session_slug)
        admission.require_keeper(session, user)
        waiting = list(admission.waiting_entries(session, timezone.now()))
        blocked = [
            status
            for status in admission.admission_statuses(session)
            if status.decision == AdmissionEvent.BLOCKED
            and status.event_id is not None
            and status.user.slug != admission.keeper_identity(session)
        ]

        admission_revision = _admission_revision(session.pk)
        return AdmissionSnapshot(
            approval_required=session.room.approval_required if getattr(session, "room", None) else True,
            admission_revision=admission_revision,
            waiting=[
                AdmissionEntry(
                    user=PublicUserSchema.model_validate(entry.user),
                    event_id=entry.event_id,
                    requested_at=entry.requested_at,
                    expires_at=deadline,
                    reason="requires_reapproval" if entry.decision == AdmissionEvent.REVOKED else None,
                )
                for entry, deadline in waiting
                if entry.event_id is not None
            ],
            permanently_declined=[
                AdmissionEntry(user=PublicUserSchema.model_validate(entry.user), event_id=entry.event_id)
                for entry in blocked
                if entry.event_id is not None
            ],
        )
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()


@router.patch("/{session_slug}/admission/settings", response={204: None, **ERROR_RESPONSES})
def update_settings(
    request: HttpRequest, session_slug: str, approval_required: bool
) -> Status[None] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            admission.require_keeper(session, user)
            room = Room.objects.get_or_create_for_session(session)
            admission_changed = room.approval_required != approval_required
            if admission_changed:
                room.approval_required = approval_required
                room.save(update_fields=["approval_required", "date_modified"])

            newly_approved: set[int] = set()
            if not approval_required:
                waiting = [
                    entry for entry, _ in admission.waiting_entries(session, timezone.now()) if entry.decision == ""
                ]
                newly_approved = admission.approve(session, waiting, actor=user.slug)
                admission_changed = admission_changed or bool(newly_approved)
            selected = set(newly_approved)
            if not approval_required:
                admitted_user_ids = {
                    status.user.pk
                    for status in admission.admission_statuses(session)
                    if status.decision == AdmissionEvent.ADMITTED
                }
                latest_requests: dict[int, int] = {}
                for user_id, event_id in (
                    SessionAdmission.objects.filter(
                        session=session, user_id__in=admitted_user_ids, event=AdmissionEvent.REQUESTED
                    )
                    .order_by("user_id", "-pk")
                    .values_list("user_id", "pk")
                ):
                    latest_requests.setdefault(user_id, event_id)
                selected.update(latest_requests.values())

        try:
            admission.enforce_decisions(session_slug, user, selected, AdmissionEvent.ADMITTED)
        finally:
            if admission_changed:
                admission.notify_changed(session)
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.post("/{session_slug}/admission/decision", response={204: None, **ERROR_RESPONSES})
def decide(
    request: HttpRequest, session_slug: str, body: AdmissionDecisionInput
) -> Status[None] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        action = body.decision
        ids = set(body.event_ids)
        livekit_error: LiveKitConfigurationError | LiveKitPermissionError | None = None
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            admission.require_keeper(session, user)
            entries = admission.selected_requests(session, ids, allow_historical=action == AdmissionAction.APPROVE)
            if action == AdmissionAction.APPROVE:
                for event_id in ids:
                    admission.current_request(session, event_id)
            changed = False
            if action == AdmissionAction.APPROVE:
                for entry in entries:
                    if entry.decision == AdmissionEvent.ADMITTED:
                        admission.require_eligible(session, entry.user, entry.decision)
                    else:
                        admission.require_waiting(session, entry)
                changed = any(entry.decision != AdmissionEvent.ADMITTED for entry in entries)
                admission.approve(session, entries, actor=user.slug)

            else:
                for entry in entries:
                    request_event_id = entry.event_id
                    if action == AdmissionAction.DECLINE:
                        if request_event_id is None:
                            raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current request")
                        admission.current_request(session, request_event_id, entry.user)
                    if action == AdmissionAction.ALLOW:
                        if entry.decision != AdmissionEvent.BLOCKED:
                            raise TransitionError(
                                ErrorCode.STALE_REQUEST, "The participant is no longer permanently declined"
                            )
                        admission.append_event(session, entry.user, AdmissionEvent.ALLOWED, user.slug)
                    elif action == AdmissionAction.PERMANENTLY_DECLINE and entry.decision == AdmissionEvent.BLOCKED:
                        continue
                    else:
                        admission.require_waiting(session, entry)
                        if action == AdmissionAction.PERMANENTLY_DECLINE:
                            blocked_event = admission.append_event(
                                session,
                                entry.user,
                                AdmissionEvent.BLOCKED,
                                user.slug,
                            )
                            if entry.event_id is not None:
                                ids.discard(entry.event_id)
                            ids.add(blocked_event.pk)
                        else:
                            admission.append_event(
                                session,
                                entry.user,
                                AdmissionEvent.DECLINED,
                                user.slug,
                            )
                    changed = True
                    if action == AdmissionAction.DECLINE:
                        # Keep the Session lock until LiveKit removal finishes so a retry cannot race it.
                        try:
                            admission.remove_revoked(
                                session_slug, user, entry.user.slug, RemoveReason.DECLINED, request_event_id
                            )
                        except (LiveKitConfigurationError, LiveKitPermissionError) as error:
                            livekit_error = livekit_error or error
            if changed and action != AdmissionAction.APPROVE:
                admission.notify_changed(session)

        if action == AdmissionAction.APPROVE:
            try:
                admission.enforce_decisions(session_slug, user, ids, AdmissionEvent.ADMITTED)
            finally:
                if changed:
                    admission.notify_changed(session)
        elif action == AdmissionAction.PERMANENTLY_DECLINE:
            admission.enforce_decisions(session_slug, user, ids, AdmissionEvent.BLOCKED)
        if livekit_error is not None:
            raise livekit_error
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.delete("/{session_slug}/admission/entries/{event_id}", response={204: None, **ERROR_RESPONSES})
def cancel(request: HttpRequest, session_slug: str, event_id: int) -> Status[None] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        livekit_error: LiveKitConfigurationError | LiveKitPermissionError | None = None
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            entry = admission.current_request(session, event_id, user)
            if entry.request_outcome != AdmissionEvent.CANCELLED:
                admission.require_waiting(session, entry)
                admission.append_event(session, user, AdmissionEvent.CANCELLED, user.slug)
                admission.notify_changed(session)
                entry = admission.admission_for(session, user)
            try:
                admission.enforce_permissions(session, [entry] if entry is not None else [])
            except (LiveKitConfigurationError, LiveKitPermissionError) as error:
                livekit_error = error
        if livekit_error is not None:
            raise livekit_error
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.post("/{session_slug}/admission/sync", response={204: None, **ERROR_RESPONSES})
def sync(
    request: HttpRequest, session_slug: str, identity: str | None = None
) -> Status[None] | Status[RoomErrorResponse]:
    try:
        actor: User = request.user  # type: ignore
        target = actor
        recorded_attendance = False
        with transaction.atomic():
            # Keep permission updates serialized with admission changes to prevent stale grants.
            session = admission.get_session(session_slug, lock=True)
            if identity is not None and identity != actor.slug:
                admission.require_keeper(session, actor, check_closed=False)
                participant = User.objects.filter(slug=identity).first()
                if participant is None:
                    raise TransitionError(ErrorCode.NOT_FOUND, "Participant not found")
                target = participant
            entry = admission.admission_for(session, target)
            decision = entry.decision if entry else ""
            if target == actor:
                admission.require_eligible(session, actor, decision)
                if not admission.is_admitted(session, actor, decision):
                    raise TransitionError(ErrorCode.NOT_IN_ROOM, "No current admission to synchronize")
            eligible = admission.eligibility_reason(session, target, decision) is None
            admitted = eligible and admission.is_admitted(session, target, decision)
            no_admission_state = entry is None or entry.action is None or entry.action.event == AdmissionEvent.ALLOWED
            if target != actor and eligible and no_admission_state and not admission.is_keeper(session, target.slug):
                return Status(204, None)
            if entry is not None and (not eligible or (not admitted and decision == AdmissionEvent.REVOKED)):
                admission.enforce_permissions(session, [entry])
            else:
                profile_state = admission.admission_state(session, target, entry)
                present = sync_participant_permissions(session_slug, target.slug, admission_state=profile_state)
                if present is None or present.state == livekit_api.ParticipantInfo.State.DISCONNECTED:
                    raise TransitionError(ErrorCode.NOT_FOUND, "Participant is not connected to LiveKit")
                if present.identity != target.slug:
                    raise LiveKitPermissionError("unavailable", "LiveKit returned a different participant")
                if target == actor:
                    if present.state != livekit_api.ParticipantInfo.State.ACTIVE:
                        return Status(
                            409,
                            RoomErrorResponse(
                                code=ErrorCode.INVALID_TRANSITION,
                                message="Participant is still connecting",
                                detail="participant_connecting",
                            ),
                        )
                    if not participant_has_access(present):
                        raise LiveKitPermissionError("unavailable", "LiveKit did not confirm participant permissions")
                    recorded_attendance = admission.record_verified_attendance(session, actor, present)
        if recorded_attendance:
            transaction.on_commit(lambda: analytics.event_joined(actor, session), robust=True)
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)
