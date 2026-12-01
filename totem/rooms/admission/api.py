from typing import cast
from uuid import UUID

from django.http import HttpRequest
from ninja import Router

from totem.users.models import User

from . import services
from .schemas import (
    AdmissionError,
    AdmissionSnapshot,
    AdmissionView,
    AllowInput,
    DecisionInput,
    EnforcementResult,
    ErrorSchema,
    KeeperInput,
    SettingsInput,
    SyncInput,
)

router = Router(tags=["admission"])
ERROR_RESPONSES = {code: ErrorSchema for code in (400, 403, 404, 409, 503, 504)}


@router.get("/{session_slug}/admission/me", response={200: AdmissionView, **ERROR_RESPONSES})
def get_my_admission(request: HttpRequest, session_slug: str) -> AdmissionView:
    return services.my_admission(session_slug, cast(User, request.user))


@router.get("/{session_slug}/admission", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def get_admission(request: HttpRequest, session_slug: str) -> AdmissionSnapshot:
    return services.keeper_snapshot(session_slug, cast(User, request.user))


@router.patch("/{session_slug}/admission/settings", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def update_settings(request: HttpRequest, session_slug: str, body: SettingsInput) -> AdmissionSnapshot:
    return services.set_approval_required(session_slug, cast(User, request.user), body.approval_required)


@router.post(
    "/{session_slug}/admission/entries/{request_id}/decision", response={200: AdmissionView, **ERROR_RESPONSES}
)
def decide(request: HttpRequest, session_slug: str, request_id: UUID, body: DecisionInput) -> AdmissionView:
    user = cast(User, request.user)
    if body.decision == "approve":
        return services.approve_participant(session_slug, user, request_id)
    return services.decline_participant(
        session_slug, user, request_id, permanent=body.decision == "permanently_decline"
    )


@router.post("/{session_slug}/admission/admit-all", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def admit_all(request: HttpRequest, session_slug: str) -> AdmissionSnapshot:
    return services.admit_all(session_slug, cast(User, request.user))


@router.delete("/{session_slug}/admission/entries/{request_id}", response={200: AdmissionView, **ERROR_RESPONSES})
def cancel(request: HttpRequest, session_slug: str, request_id: UUID) -> AdmissionView:
    return services.cancel_request(session_slug, cast(User, request.user), request_id)


@router.post("/{session_slug}/admission/{identity}/allow", response={200: AdmissionView, **ERROR_RESPONSES})
def allow(request: HttpRequest, session_slug: str, identity: str, body: AllowInput) -> AdmissionView:
    return services.allow_participant(session_slug, cast(User, request.user), identity, body.request_id)


@router.post("/{session_slug}/admission/sync", response={200: EnforcementResult, **ERROR_RESPONSES})
def sync(request: HttpRequest, session_slug: str, body: SyncInput | None = None) -> EnforcementResult:
    actor = cast(User, request.user)
    user = User.objects.filter(slug=body.identity).first() if body and body.identity else actor
    if user is None:
        raise AdmissionError("not_found", "Participant not found", 404)
    _, enforcement = services.apply_current_permissions(session_slug, user, actor=actor)
    return enforcement


@router.patch("/{session_slug}/keeper", response={200: AdmissionSnapshot, **ERROR_RESPONSES})
def change_keeper(request: HttpRequest, session_slug: str, body: KeeperInput) -> AdmissionSnapshot:
    return services.reassign_keeper(session_slug, cast(User, request.user), body.identity)
