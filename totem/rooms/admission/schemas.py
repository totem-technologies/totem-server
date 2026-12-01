from datetime import datetime
from typing import Literal
from uuid import UUID

from ninja import ModelSchema, Schema
from pydantic import ConfigDict

from totem.users.models import User
from totem.users.schemas import ProfileAvatarTypeEnum

from ..schemas import RemoveParticipantPayload
from .policy import AdmissionState


class AdmissionError(Exception):
    def __init__(self, code: str, message: str, status: int = 409) -> None:
        self.code = code
        self.status = status
        super().__init__(message)


class ErrorSchema(Schema):
    code: str
    message: str
    retryable: bool = False


class AdmissionView(Schema):
    state: AdmissionState
    reason: str | None = None
    request_id: UUID | None = None
    expires_at: datetime | None = None


class AdmissionUser(ModelSchema):
    profile_avatar_type: ProfileAvatarTypeEnum

    class Meta:
        model = User
        fields = ["slug", "name", "profile_avatar_seed", "profile_image"]


class Entry(Schema):
    user: AdmissionUser
    request_id: UUID
    reason: Literal["requires_reapproval"] | None = None
    requested_at: datetime | None = None
    expires_at: datetime | None = None


class AdmissionSnapshot(Schema):
    approval_required: bool
    waiting: list[Entry]
    permanently_declined: list[Entry]
    admitted: list[str]
    capacity: int


class AdmissionJoinRequest(Schema):
    model_config = ConfigDict(extra="forbid")

    restart_after: UUID | None = None


class JoinResponse(Schema):
    token: str
    is_already_present: bool
    admission: AdmissionView


class DecisionInput(Schema):
    decision: Literal["approve", "decline", "permanently_decline"]


class SettingsInput(Schema):
    approval_required: bool


class AllowInput(Schema):
    request_id: UUID


class SyncInput(Schema):
    identity: str | None = None


class KeeperInput(Schema):
    identity: str


class EnforcementResult(Schema):
    enforcement: Literal["applied", "not_connected"]


class RemovalResponse(RemoveParticipantPayload, EnforcementResult):
    pass
