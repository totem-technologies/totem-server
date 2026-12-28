from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from ninja import Field, Schema

from totem.rooms.schemas import MAX_PROMPT_LENGTH


class EveryoneMessageRequest(Schema):
    action: Literal["send", "unsend"]
    message_id: str = Field(min_length=1, max_length=100)
    message: str | None = Field(None, max_length=MAX_PROMPT_LENGTH)


class EveryoneMessageSentPayload(Schema):
    action: Literal["send"]
    message_id: str
    message: str


class EveryoneMessageUnsentPayload(Schema):
    action: Literal["unsend"]
    message_id: str


EveryoneMessagePayload = EveryoneMessageSentPayload | EveryoneMessageUnsentPayload


class MessagingChangedPayload(Schema):
    type: Literal["messaging_changed"] = "messaging_changed"


class MessagingErrorSchema(Schema):
    detail: str | list[dict[str, object]]


class MessageSchema(Schema):
    id: str
    conversation_id: str
    sender_id: str | None
    text: str | None
    sent_at: datetime
    edited_at: datetime | None = None
    deleted_at: datetime | None = None
    client_message_id: UUID
    session_slug: str | None = None


class MessagePageSchema(Schema):
    count: int
    items: list[MessageSchema]


class PeerSchema(Schema):
    name: str
    slug: str | None
    profile_avatar_seed: UUID | None
    profile_image: str | None

    @staticmethod
    def resolve_profile_image(obj: Any) -> str | None:
        if isinstance(obj, dict):
            return obj.get("profile_image")
        if isinstance(obj, PeerSchema):
            return obj.profile_image
        return obj.profile_image.url if obj.profile_image else None


class ConversationSummarySchema(Schema):
    id: str
    history_updated_at: datetime
    peer: PeerSchema
    last_message: MessageSchema | None
    latest_activity_at: datetime | None
    is_unread: bool
    can_send: bool


class ConversationPageSchema(Schema):
    count: int
    items: list[ConversationSummarySchema]
    total_unread_count: int


class ConversationCreateSchema(Schema):
    recipient_slug: str


class EditMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)


class SendMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID
    session_slug: str | None = None


class BulkMessageRecipientSchema(Schema):
    recipient_slug: str
    client_message_id: UUID


class BulkSendMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    recipients: list[BulkMessageRecipientSchema] = Field(min_length=1, max_length=100)


class BulkMessageResponseSchema(Schema):
    items: list[MessageSchema]


class RecipientSchema(PeerSchema):
    recent_session_title: str | None
    recent_session_start: datetime | None
    recent_session_slug: str | None
    allowed_actions: list[Literal["message"]]

    @staticmethod
    def resolve_recent_session_title(obj: Any) -> str | None:
        return obj._session_title

    @staticmethod
    def resolve_recent_session_start(obj: Any) -> datetime | None:
        return obj._session_start

    @staticmethod
    def resolve_recent_session_slug(obj: Any) -> str | None:
        return obj._session_slug

    @staticmethod
    def resolve_allowed_actions(obj: Any) -> list[Literal["message"]]:
        return ["message"]


class SessionParticipantSchema(PeerSchema):
    pass


class ReadStateSchema(Schema):
    is_unread: bool
