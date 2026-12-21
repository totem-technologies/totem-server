from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from ninja import Field, Schema


class MessagingErrorSchema(Schema):
    detail: str | list[dict[str, object]]


class MessageSchema(Schema):
    id: str
    conversation_id: str
    sender_id: str
    text: str
    sent_at: datetime
    client_message_id: UUID
    session_slug: str | None = None

    @staticmethod
    def resolve_id(obj: Any) -> str:
        if hasattr(obj, "public_id"):
            return str(obj.public_id)
        return obj["id"] if isinstance(obj, dict) else str(obj.id)

    @staticmethod
    def resolve_conversation_id(obj: Any) -> str:
        if hasattr(obj, "conversation"):
            return str(obj.conversation.public_id)
        return obj["conversation_id"] if isinstance(obj, dict) else str(obj.conversation_id)

    @staticmethod
    def resolve_sender_id(obj: Any) -> str:
        if hasattr(obj, "sender"):
            return obj.sender.slug
        return obj["sender_id"] if isinstance(obj, dict) else obj.sender_id

    @staticmethod
    def resolve_sent_at(obj: Any) -> datetime:
        return (
            obj.date_created
            if hasattr(obj, "date_created")
            else obj["sent_at"]
            if isinstance(obj, dict)
            else obj.sent_at
        )


class MessagePageSchema(Schema):
    count: int
    items: list[MessageSchema]


class PeerSchema(Schema):
    name: str
    slug: str
    profile_avatar_seed: UUID
    profile_image: str | None

    @staticmethod
    def resolve_profile_image(obj: Any) -> str | None:
        if isinstance(obj, dict):
            return obj.get("profile_image")
        return obj.profile_image.url if obj.profile_image else None


class ConversationSummarySchema(Schema):
    id: str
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


class SendMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID
    session_slug: str | None = None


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
