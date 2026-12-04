from datetime import datetime
from uuid import UUID

from ninja import Field, Schema


class PeerSummarySchema(Schema):
    slug: str
    name: str
    avatar_type: str
    avatar_seed: UUID
    avatar_url: str | None


class MessageSchema(Schema):
    id: str
    sender_slug: str
    sequence: int
    body: str
    created_at: datetime


class ConversationSummarySchema(Schema):
    id: str
    peer: PeerSummarySchema
    latest_message_preview: str | None
    latest_activity_at: datetime | None
    unread_count: int
    latest_message_sequence: int
    can_send: bool


class ConversationPageSchema(Schema):
    items: list[ConversationSummarySchema]
    next_cursor: str | None
    total_unread_count: int


class ConversationCreateSchema(Schema):
    recipient_slug: str


class SendMessageSchema(Schema):
    body: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID


class MessagePageSchema(Schema):
    items: list[MessageSchema]
    before_cursor: str | None
    after_cursor: str | None


class SyncResponseSchema(Schema):
    revision: str
    server_revision: str
    changed: bool
    reset: bool
    total_unread_count: int
    conversations: list[ConversationSummarySchema]
    next_cursor: str | None


class ReadMessageSchema(Schema):
    up_to_sequence: int = Field(ge=0)


class ReadStateSchema(Schema):
    read_through_sequence: int
    unread_count: int
    total_unread_count: int
    revision: int
