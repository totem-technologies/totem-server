from datetime import datetime
from enum import Enum

from ninja import Field, Schema


class FCMFIDRegisterSchema(Schema):
    fid: str = Field(min_length=1, max_length=512)


class FCMFIDResponseSchema(Schema):
    fid: str
    active: bool
    created_at: datetime


class NotificationType(str, Enum):
    SESSION_STARTING = "session_starting"
    SESSION_ADVERTISEMENT = "session_advertisement"
    MISSED_SESSION = "missed_session"


class SessionNotificationPayload(Schema):
    type: NotificationType
    space_slug: str
    session_slug: str
