from datetime import datetime
from typing import Literal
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
    purpose: Literal["direct", "join_help", "space_share"] = "direct"
    space_slug: str | None = None


class PeerSchema(Schema):
    name: str
    slug: str
    profile_avatar_seed: UUID
    profile_image: str | None


class ConversationSummarySchema(Schema):
    id: str
    peer: PeerSchema
    last_message: MessageSchema | None
    latest_activity_at: datetime | None
    unread_count: int
    can_send: bool


class ConversationPageSchema(Schema):
    items: list[ConversationSummarySchema]
    total_unread_count: int
    next_cursor: str | None
    current_session_help: list[ConversationSummarySchema] = Field(default_factory=list)


class ConversationCreateSchema(Schema):
    recipient_slug: str
    session_slug: str | None = None


class SendMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID
    session_slug: str | None = None
    purpose: Literal["direct", "join_help", "space_share"] = "direct"
    space_slug: str | None = None


class MessagePageSchema(Schema):
    items: list[MessageSchema]
    has_more_older: bool
    has_more_newer: bool
    next_before_id: str | None = None
    next_after_id: str | None = None


class RecipientSchema(PeerSchema):
    recent_session_title: str | None
    recent_session_start: datetime | None
    recent_session_slug: str | None
    allowed_actions: list[Literal["message"]]


class RecipientPageSchema(Schema):
    items: list[RecipientSchema]
    next_cursor: str | None


class SessionParticipantSchema(PeerSchema):
    pass


class SessionParticipantsPageSchema(Schema):
    items: list[SessionParticipantSchema]
    next_cursor: str | None
    total_eligible_participant_count: int
    total_matching_participant_count: int


class SpaceSharePreferenceSchema(Schema):
    allow_space_updates: bool


class SpaceSharePreferenceResponseSchema(Schema):
    allow_space_updates: bool
    consented_at: datetime | None


class ReadMessageSchema(Schema):
    message_id: str


class ReadStateSchema(Schema):
    unread_count: int
