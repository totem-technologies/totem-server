from datetime import datetime
from typing import Literal
from uuid import UUID

from ninja import Field, Schema


class MessagingErrorSchema(Schema):
    detail: str


class PeerSummarySchema(Schema):
    slug: str
    name: str
    avatar_type: str
    avatar_seed: UUID
    avatar_url: str | None


class MessageSchema(Schema):
    id: str
    conversation_id: str
    sender_slug: str
    client_message_id: UUID
    sequence: int
    body: str
    created_at: datetime


class ConversationSummarySchema(Schema):
    id: str
    peer: PeerSummarySchema
    latest_message_preview: str | None
    latest_message_sender_slug: str | None
    latest_activity_at: datetime | None
    unread_count: int
    latest_message_sequence: int
    read_through_sequence: int
    revision: str
    can_send: bool


class ConversationPageSchema(Schema):
    items: list[ConversationSummarySchema]
    next_cursor: str | None
    total_unread_count: int
    sync_revision: str


class ConversationCreateSchema(Schema):
    recipient_slug: str


class SendMessageSchema(Schema):
    body: str = Field(min_length=1, max_length=4000)
    client_message_id: UUID


class MessagePageSchema(Schema):
    items: list[MessageSchema]
    has_more_older: bool
    has_more_newer: bool
    next_after_sequence: int | None


class RelevantSessionSchema(Schema):
    slug: str
    title: str
    start: datetime
    cancelled: bool


class RecipientSchema(PeerSummarySchema):
    role: Literal["keeper", "participant"]
    can_message: bool
    relevant_session: RelevantSessionSchema | None


class RecipientPageSchema(Schema):
    items: list[RecipientSchema]
    next_cursor: str | None
    total_count: int


class SessionParticipantSchema(PeerSummarySchema):
    registered: bool
    attended_this_session: bool
    session_count: int
    date_joined: datetime
    can_message: bool


class SessionParticipantProfileSchema(SessionParticipantSchema):
    email: str


class SessionParticipantsPageSchema(Schema):
    items: list[SessionParticipantSchema]
    next_cursor: str | None
    total_eligible_participant_count: int
    total_matching_participant_count: int
    audience_version: str


class BulkSessionMessageSchema(Schema):
    body: str = Field(min_length=1, max_length=4000)
    client_request_id: UUID
    audience_version: str = Field(min_length=1, max_length=64)
    audience: Literal["attendees", "joined"] = "attendees"
    recipient_slugs: list[str] | None = Field(default=None, max_length=100)
    all_recipients: bool = False
    excluded_recipient_slugs: list[str] = Field(default_factory=list, max_length=100)


class BulkSessionMessageResponseSchema(Schema):
    sent_count: int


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
    revision: str
