from datetime import datetime
from uuid import UUID

from ninja import Field, Schema

from totem.users.schemas import PublicUserSchema


class MessagingErrorSchema(Schema):
    detail: str | list[dict[str, object]]


class MessageSchema(Schema):
    id: str
    conversation_id: str
    sender_id: str
    text: str
    sent_at: datetime
    client_message_id: UUID
    read_at: datetime | None


class ConversationSummarySchema(Schema):
    id: str
    peer: PublicUserSchema
    last_message: MessageSchema | None
    latest_activity_at: datetime | None
    unread_count: int
    can_send: bool


class ConversationPageSchema(Schema):
    items: list[ConversationSummarySchema]
    total_unread_count: int
    next_offset: int | None


class ConversationCreateSchema(Schema):
    recipient_slug: str


class SendMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID


class MessagePageSchema(Schema):
    items: list[MessageSchema]
    has_more_older: bool
    has_more_newer: bool


class RecipientSchema(PublicUserSchema):
    recent_session_title: str | None
    recent_session_start: datetime | None


class RecipientPageSchema(Schema):
    items: list[RecipientSchema]
    next_offset: int | None


class SessionParticipantSchema(PublicUserSchema):
    email: str
    date_joined: datetime
    attended_this_session: bool
    session_count: int
    review_count: int


class SessionParticipantsPageSchema(Schema):
    items: list[SessionParticipantSchema]
    next_offset: int | None
    total_eligible_participant_count: int
    total_matching_participant_count: int


class BulkSessionMessageSchema(Schema):
    text: str = Field(min_length=1, max_length=4000)
    client_request_id: UUID
    recipient_slugs: list[str] = Field(min_length=1, max_length=100)


class BulkSessionMessageResponseSchema(Schema):
    sent_count: int


class ReadMessageSchema(Schema):
    message_id: str


class ReadStateSchema(Schema):
    unread_count: int
