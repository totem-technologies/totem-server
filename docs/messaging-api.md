# Messaging API

The mobile REST API provides private one-to-one Keeper–participant conversations. PostgreSQL is authoritative; Firebase notifications are generic, scheduled refresh hints. Routes are rooted at `/api/mobile/protected/messages`.

## Endpoints

- `GET /conversations?limit=20&offset=0`: inbox page ordered by latest activity. Returns `items`, `next_offset`, and `total_unread_count`. Each item includes its conversation `id`, `peer`, nested `last_message`, `latest_activity_at`, `unread_count`, and `can_send`.
- `POST /conversations` with `{"recipient_slug":"..."}`: resolve or create an eligible private conversation.
- `GET /conversations/{id}`: conversation summary.
- `GET /conversations/{id}/messages?limit=30&before_id=...` or `after_id=...`: bounded history using message database IDs as stable boundaries. `before_id` and `after_id` are mutually exclusive. The newest page is returned when neither is supplied.
- `POST /conversations/{id}/messages` with `{"text":"...","client_message_id":"<uuid>"}`: persist one message. New sends return 201; exact retries return 200. Reusing the same key with different content or conversation returns 409.
- `POST /conversations/{id}/read` with `{"message_id":"..."}`: mark incoming messages through that message as read; later messages remain unread.
- `GET /recipients?search=...&limit=20&offset=0`: paginated eligible contacts, including the relevant session title/date used to group empty-inbox recommendations.
- `GET /sessions/{session_slug}/participants?search=...&limit=30&offset=0`: eligible session participants. The Keeper authorized for that session receives the fields used by the participant profile dialog: email, join date, attended session count, and actual feedback count.
- `POST /sessions/{session_slug}/messages` with `{"text":"...","client_request_id":"<uuid>","recipient_slugs":[...]}`: atomically send one private message per explicitly selected eligible participant and return `sent_count`. The audience is limited to 100 recipients.

All list endpoints paginate in the database. Empty conversations do not appear in the inbox. Private data is not cacheable; only conversation members may read or send. Messaging is unavailable through administrator impersonation. Recipient discovery and bulk sends validate the same session-based eligibility, and unrelated users are never exposed as recommendations.

## Retries, unread state, and notifications

The client must reuse the same UUID and unchanged request content when retrying. Direct request keys are unique per sender and conversation. Bulk uses the same request UUID for each selected recipient's message; an exact retry is recognized from those messages. Persisted messages, not a separate request ledger, are the idempotency record.

Unread counts are derived from incoming messages with `read_at IS NULL`. Read acknowledgements identify the last message actually viewed. Message history uses message IDs for older/newer boundaries; no custom cursor or sequence is required.

Sends only persist messages. The scheduled messaging task runs every minute, claims bounded batches of unread incoming messages, and coalesces notifications to at most one per recipient per minute. The generic payload is `{"type":"message_received"}` with copy such as “You have new messages.” It contains no message text, sender details, or session topic. Push delivery is best-effort; refresh REST data when receiving or opening the notification.

Send rate limits count persisted messages in the preceding minute and include bulk sends. HTTP 429 responses include `Retry-After`. Inaccessible conversations and sessions are masked as 404; invalid selections return 422 and conflicting retries return 409.
