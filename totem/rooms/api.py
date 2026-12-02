"""
Room API endpoints.

This is the composition root — it wires together the state machine,
LiveKit integration, and HTTP concerns. Kept as thin as possible.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from uuid import UUID, uuid4

from django.db import transaction
from django.db.models import Prefetch, prefetch_related_objects
from django.http import HttpRequest
from django.utils import timezone
from livekit import api as livekit_api
from ninja import Router, Status

from totem.spaces.models import Session, Space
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
    publish_state,
    remove_participant,
    sync_participant_permissions,
)
from .models import AdmissionDecision, RequestOutcome, Room, SessionAdmission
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
from .state_machine import apply_event, prune_participant, record_join

# rooms.schemas loads before Django's model registry is ready.
AdmissionEntry.model_rebuild(_types_namespace={"PublicUserSchema": PublicUserSchema})

router = Router(tags=["rooms"])
logger = logging.getLogger(__name__)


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


def _record_attendance(session: Session, user: User) -> None:
    if record_join(session, user):
        transaction.on_commit(lambda: analytics.event_joined(user, session))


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

        # Side effects outside the DB transaction — best-effort.
        # If these fail, clients will catch up via polling.
        publish_state(session_slug, state)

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
                remove_participant(session_slug, slug, reason=RemoveReason.BAN)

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

    return Status(200, room.to_state())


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
            return Status(200, room.to_state())

        state = apply_event(session_slug, user.slug, EmptyRoomEvent(), None, connected)

        # Side effect outside the DB transaction — best-effort.
        publish_state(session_slug, state)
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
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            room = getattr(session, "room", None)
            if room and room.status == RoomStatus.ENDED and not session.cancelled:
                raise TransitionError(ErrorCode.ROOM_ALREADY_ENDED, "This session has ended")
            if not session.can_join(user):
                admission.require_eligible(session, user)
                raise TransitionError(ErrorCode.NOT_JOINABLE, "Session is not joinable at this time")

            entry = admission.admission_for(session, user) or SessionAdmission(session=session, user=user)
            original_admission = (entry.decision, entry.request_id, entry.requested_at, entry.request_outcome)
            admission.require_eligible(session, user, entry.decision)
            now = timezone.now()
            admitted = admission.is_admitted(session, user, entry.decision)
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
                if not deadline:
                    entry.request_id, entry.requested_at, entry.request_outcome = uuid4(), now, ""
                if not room.approval_required and entry.decision == AdmissionDecision.NONE:
                    entry.decision = AdmissionDecision.ADMITTED
                    admitted = True
                entry.save()

            if original_admission != (entry.decision, entry.request_id, entry.requested_at, entry.request_outcome):
                admission.notify_changed(session)

            token = create_access_token(user, session.slug, admitted=admitted)
            response = JoinResponse(
                token=token, is_already_present=user.slug in connected, admission=admission.view(session, user, entry)
            )

        if admitted and (participant := connected.get(user.slug)) is not None and participant_has_access(participant):
            _record_attendance(session, user)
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
    request_id: UUID | None = None,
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
                    request_id is not None
                    and admission.current_request(session, request_id).user.slug != participant_identity
                ):
                    raise TransitionError(ErrorCode.STALE_REQUEST, "The participant has a newer entry request")
                admission_changed = removed_user is not None and admission.revoke(room, removed_user)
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
            admission.remove_revoked(session_slug, user, participant_identity, effective_reason, request_id)
        else:
            remove_participant(session_slug, participant_identity, reason=effective_reason)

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
        return admission.view(session, user, admission.admission_for(session, user))
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()


@router.get("/{session_slug}/admission", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def get_admission(request: HttpRequest, session_slug: str) -> AdmissionSnapshot | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        session = admission.get_session(session_slug)
        admission.require_keeper(session, user)
        waiting = list(admission.waiting_entries(session, timezone.now()))
        blocked = list(
            session.admissions.filter(decision=AdmissionDecision.BLOCKED, request_id__isnull=False)
            .exclude(user__slug=admission.keeper_identity(session))
            .select_related("user")
        )
        prefetch_related_objects(
            [entry.user for entry, _ in waiting] + [entry.user for entry in blocked],
            Prefetch("sessions_joined", queryset=Session.objects.only("id")),
        )
        return AdmissionSnapshot(
            approval_required=session.room.approval_required if getattr(session, "room", None) else True,
            admitted=sorted(admission.admitted_slugs(session)),
            waiting=[
                AdmissionEntry(
                    user=PublicUserSchema.model_validate(entry.user),
                    request_id=entry.request_id,
                    requested_at=entry.requested_at,
                    expires_at=deadline,
                    reason="requires_reapproval" if entry.decision == AdmissionDecision.REVOKED else None,
                )
                for entry, deadline in waiting
                if entry.request_id is not None
            ],
            permanently_declined=[
                AdmissionEntry(user=PublicUserSchema.model_validate(entry.user), request_id=entry.request_id)
                for entry in blocked
                if entry.request_id is not None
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

            newly_approved: set[UUID] = set()
            if not approval_required:
                waiting = [
                    entry
                    for entry, _ in admission.waiting_entries(session, timezone.now())
                    if entry.decision == AdmissionDecision.NONE
                ]
                newly_approved = admission.approve(session, waiting)
                admission_changed = admission_changed or bool(newly_approved)
            selected = set()
            if not approval_required:
                selected = {
                    request_id
                    for request_id in session.admissions.filter(decision=AdmissionDecision.ADMITTED).values_list(
                        "request_id", flat=True
                    )
                    if request_id is not None
                }
                selected.update(newly_approved)

        try:
            admission.enforce_decisions(session_slug, user, selected, AdmissionDecision.ADMITTED)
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
        ids = set(body.request_ids)
        livekit_error: LiveKitConfigurationError | LiveKitPermissionError | None = None
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            admission.require_keeper(session, user)
            entries = admission.selected_requests(session, ids)
            changed = False
            if action == AdmissionAction.APPROVE:
                for entry in entries:
                    if entry.decision == AdmissionDecision.ADMITTED:
                        admission.require_eligible(session, entry.user, entry.decision)
                    else:
                        admission.require_waiting(session, entry)
                previously_admitted = {
                    entry.request_id for entry in entries if entry.decision == AdmissionDecision.ADMITTED
                }
                ids = admission.approve(session, entries)
                changed = bool(ids - previously_admitted)

            else:
                for entry in entries:
                    if action == AdmissionAction.ALLOW:
                        if entry.decision != AdmissionDecision.BLOCKED:
                            raise TransitionError(
                                ErrorCode.STALE_REQUEST, "The participant is no longer permanently declined"
                            )
                        entry.decision = AdmissionDecision.NONE
                    elif action == AdmissionAction.PERMANENTLY_DECLINE and entry.decision == AdmissionDecision.BLOCKED:
                        continue
                    else:
                        admission.require_waiting(session, entry)
                        if action == AdmissionAction.PERMANENTLY_DECLINE:
                            entry.decision = AdmissionDecision.BLOCKED
                        entry.request_outcome = RequestOutcome.DECLINED
                    entry.save(update_fields=["decision", "request_outcome", "date_modified"])
                    changed = True
                    if action == AdmissionAction.DECLINE:
                        if entry.request_id is None:
                            raise TransitionError(ErrorCode.STALE_REQUEST, "This is no longer the current request")
                        # Keep the Session lock until LiveKit removal finishes so a retry cannot race it.
                        try:
                            admission.remove_revoked(
                                session_slug, user, entry.user.slug, RemoveReason.DECLINED, entry.request_id
                            )
                        except (LiveKitConfigurationError, LiveKitPermissionError) as error:
                            livekit_error = livekit_error or error
            if changed and action != AdmissionAction.APPROVE:
                admission.notify_changed(session)

        if action == AdmissionAction.APPROVE:
            try:
                admission.enforce_decisions(session_slug, user, ids, AdmissionDecision.ADMITTED)
            finally:
                if changed:
                    admission.notify_changed(session)
        elif action == AdmissionAction.PERMANENTLY_DECLINE:
            admission.enforce_decisions(session_slug, user, ids, AdmissionDecision.BLOCKED)
        if livekit_error is not None:
            raise livekit_error
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)


@router.delete("/{session_slug}/admission/entries/{request_id}", response={204: None, **ERROR_RESPONSES})
def cancel(request: HttpRequest, session_slug: str, request_id: UUID) -> Status[None] | Status[RoomErrorResponse]:
    try:
        user: User = request.user  # type: ignore
        with transaction.atomic():
            session = admission.get_session(session_slug, lock=True)
            entry = admission.current_request(session, request_id, user)
            if entry.request_outcome != RequestOutcome.CANCELLED:
                admission.require_waiting(session, entry)
                entry.request_outcome = RequestOutcome.CANCELLED
                entry.save(update_fields=["request_outcome", "date_modified"])
                admission.notify_changed(session)
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()


@router.post("/{session_slug}/admission/sync", response={204: None, **ERROR_RESPONSES})
def sync(
    request: HttpRequest, session_slug: str, identity: str | None = None
) -> Status[None] | Status[RoomErrorResponse]:
    try:
        actor: User = request.user  # type: ignore
        target = actor
        with transaction.atomic():
            # Keep permission updates serialized with admission changes to prevent stale grants.
            session = admission.get_session(session_slug, lock=True)
            if identity is not None and identity != actor.slug:
                admission.require_keeper(session, actor, check_closed=False)
                participant = User.objects.filter(slug=identity).first()
                if participant is None:
                    raise TransitionError(ErrorCode.NOT_FOUND, "Participant not found")
                target = participant
            entry = admission.admission_for(session, target) or SessionAdmission(session=session, user=target)
            if target == actor:
                admission.require_eligible(session, actor, entry.decision)
                if not admission.is_admitted(session, actor, entry.decision):
                    raise TransitionError(ErrorCode.NOT_IN_ROOM, "No current admission to synchronize")
            eligible = admission.eligibility_reason(session, target, entry.decision) is None
            admitted = eligible and admission.is_admitted(session, target, entry.decision)
            if not eligible or (not admitted and entry.decision == AdmissionDecision.REVOKED):
                admission.enforce_permissions(session, [entry])
            else:
                present = sync_participant_permissions(session_slug, target.slug, admitted=admitted)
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
                    _record_attendance(session, actor)
        return Status(204, None)
    except TransitionError as error:
        return RoomErrorResponse(code=error.code, message=error.message, detail=error.detail).as_http_response()
    except (LiveKitConfigurationError, LiveKitPermissionError) as error:
        return _livekit_error_response(error)
