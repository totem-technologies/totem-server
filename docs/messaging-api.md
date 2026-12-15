# Messaging API

Private 1:1 Keeper–participant messaging is asynchronous. PostgreSQL is authoritative; Firebase is a best-effort hint to refresh from REST. All routes below use the mobile JWT or Django session authentication and are rooted at `/api/mobile/protected/messages`.

## Screen-to-endpoint map

| Client screen/action | Endpoint(s) |
|---|---|
| Messages tab / inbox | `GET /conversations` |
| Empty inbox recommendations / new message | `GET /recipients` |
| Open an existing thread | `GET /conversations/{conversation_id}`, then `GET /conversations/{conversation_id}/messages` |
| Start an empty thread | `POST /conversations` |
| Populated or empty thread, send and read | `GET/POST /conversations/{conversation_id}/messages`, `POST /conversations/{conversation_id}/read` |
| Participant or Keeper recipient picker | `GET /recipients` |
| Session participant list / compose audience | `GET /sessions/{session_slug}/participants` |
| Participant profile dialog | `GET /sessions/{session_slug}/participants/{user_slug}` |
| Send to selected participants or all listed participants | `POST /sessions/{session_slug}/messages` |
| Messages Sent confirmation | `sent_count` from the bulk-send response |

Recipient and participant results are server-authorized and paginated. Flutter should use the returned `can_send` capability, not infer permissions from role caches or `is_staff`. The current policy grants session audience management to the Space author, not a temporary `Room.keeper` reassigned for a live session.

## Endpoints and schemas

- `GET /conversations?limit=20&cursor=...&search=...` returns `ConversationPageSchema`: `items`, `next_cursor`, `total_unread_count`. Inbox limit is 1–50 (default 20), ordered by latest activity descending with a stable tie-breaker. Search is peer-name search. The total is for all currently visible conversations, not the page or search result.
- `POST /conversations` accepts `{"recipient_slug":"..."}` and returns `ConversationSummarySchema`. It resolves the canonical private conversation or creates an empty one for an eligible pair. Empty conversations are omitted from inbox pages and do not notify.
- `GET /conversations/{conversation_id}` returns `ConversationSummarySchema`.
- `GET /conversations/{conversation_id}/messages?limit=30` returns the newest page (limit 1–100, default 30), in ascending `sequence` order.
- `GET /conversations/{conversation_id}/messages?before=N&limit=30` returns the immediately older page, still ascending.
- `GET /conversations/{conversation_id}/messages?after=N&limit=30` returns the earliest messages after N, ascending. `before` and `after` are mutually exclusive; zero is a valid `after` marker. Responses contain `items`, `has_more_older`, `has_more_newer`, and `next_after_sequence`.
- `POST /conversations/{conversation_id}/messages` accepts `{"body":"...","client_message_id":"<uuid>"}` and returns `MessageSchema`. The body must be nonblank and at most 4,000 characters. A newly created message returns 201; an idempotent replay returns 200.
- `POST /conversations/{conversation_id}/read` accepts `{"up_to_sequence":N}` and returns `{"read_through_sequence":N,"unread_count":N}`. The marker is monotonic and must not exceed a message sequence in that conversation.
- `GET /recipients?search=...&limit=20&cursor=...` returns eligible `RecipientPageSchema` (`items`, `next_cursor`). Limit is 1–50 (default 20); the cursor is opaque and scoped to the caller, role, and search.
- `GET /sessions/{session_slug}/participants?audience=attendees|joined&search=...&limit=30&cursor=...` returns a `SessionParticipantsPageSchema` with a page, cursor, and exact eligible/matching counts. Limit is 1–100 (default 30).
- `GET /sessions/{session_slug}/participants/{user_slug}?audience=attendees|joined` returns the authorized participant profile, including email.
- `POST /sessions/{session_slug}/messages` accepts `BulkSessionMessageSchema`: `body`, `client_request_id`, `audience`, and explicit `recipient_slugs` (1–100). It returns `{"sent_count":N}`. Every recipient receives a separate private conversation message.

A summary has `id`, peer (`slug`, `name`, `avatar_type`, `avatar_seed`, `avatar_url`), `latest_message_preview`, `latest_message_sender_slug`, `latest_activity_at`, `unread_count`, `latest_message_sequence`, `read_through_sequence`, and `can_send`. A message has `id`, `conversation_id`, `sender_slug`, `client_message_id`, `sequence`, `body`, and `created_at`. List/page schemas expose `next_cursor` and explicit pagination flags as applicable.

## Pagination, polling, and unread state

Inbox and recipient cursors are opaque; persist them only for lazy page loading and restart pagination when search changes. There is no inbox replication cursor or `/sync` endpoint. Refresh the first inbox page when the app foregrounds, after opening/reading a thread, and when an FCM hint arrives. `total_unread_count` is computed from visible per-conversation unread counters.

For thread history, store `next_after_sequence` from the last returned message. Use `after=<stored sequence>` for incremental polling. Advance it only to the last sequence actually returned; when the delta is empty, preserve it. Older-history requests using `before` never change this forward marker. `has_more_newer` means another forward page remains; continue with the last returned sequence until it is false. `has_more_older` indicates older history remains.

Example initial empty thread: `POST /conversations` gives a real conversation ID and sequence 0; `GET .../messages?after=0` returns no items and `next_after_sequence: 0`. After another message is sent, repeat `after=0` to receive sequence 1. The same rule works when an older page is loaded: keep the forward marker separate.

Unread state is per conversation and per member. Mark read only through the greatest sequence the user actually viewed. The response is authoritative for that conversation; reload the inbox page for aggregate unread state.

## Idempotency and errors

For direct sends, keep the same `client_message_id` and identical conversation/body when retrying after a timeout. The persisted message is returned without duplication; reusing that UUID with different content or a different conversation returns `409 idempotency_conflict`. The response/history `client_message_id` reconciles optimistic sends.

For bulk sends, keep `client_request_id`, body, audience and the exact recipient slug selection unchanged on retry. Successful retries return the original `sent_count`, even if the session audience later changes. A new request validates every selected slug against the current audience atomically. Duplicate, missing, newly ineligible or over-limit selections are rejected without partial sends. The request limit is 100 recipients; “all” means explicitly selecting all current audience slugs, so it is supported only when that audience fits this limit. Do not silently split one user action into independent requests.

Stable error `detail` codes include:

- `invalid_cursor`, `invalid_pagination`, `invalid_read_marker`, `invalid_message`, `invalid_request`
- `idempotency_conflict`, `audience_changed`, `invalid_recipient_selection`, `audience_limit_exceeded`
- `rate_limited` (HTTP 429)

Unknown or inaccessible conversations/sessions are masked as 404. Authentication failures are 401. Request validation uses 422 and may return structured validation details rather than a single error string. Rate-limited operations return `Retry-After` in seconds. Poll/read throttles use the configured local cache and are best-effort across processes; persistent send/create limits are database-backed and shared.

## Recommended client sequence

1. `GET /conversations` to render the inbox and unread total. For an empty inbox or recipient picker, page through `GET /recipients`.
2. Select a recipient and `POST /conversations` to get the canonical conversation ID (do not create a client-side ID). Open with `GET /conversations/{id}` and `GET /conversations/{id}/messages`.
3. Render a new message optimistically with a client UUID; `POST /conversations/{id}/messages`. On timeout, retry the exact body and UUID. Also reconcile any message returned by `after` polling using `client_message_id`.
4. Poll `GET .../messages?after=<persisted next_after_sequence>`. On an empty page retain the marker; on a nonempty page advance to the last received sequence. FCM is only a prompt to do this REST refresh.
5. After the visible thread is read, `POST /conversations/{id}/read` with the highest visible sequence, then refresh the first inbox page.
6. For session compose, page `GET /sessions/{slug}/participants`, choose `attendees` or `joined`, and collect explicit slugs. Submit one `POST /sessions/{slug}/messages` with one stable `client_request_id`. Display the returned `sent_count`.

## Firebase

`MessageNotificationPayload` is registered through the existing mobile OpenAPI webhook convention and has this data shape:

```json
{"type":"message_received","conversation_id":"<id>","message_id":"<id>"}
```

Notification copy is always title `Totem`, body `You have a new message.` No message text, email, session topic, or recipient list is sent. Delivery occurs after commit using active FIDs currently owned by the recipient. A lost notification is harmless; REST inbox/history polling is authoritative. Reassigned installations are protected against stale delivery results when conditionally updating/deactivating a device.

Responses contain private messaging data and use no-store/private caching. Existing conversations remain visible to their active members after ordinary relationship changes; the summary's `can_send` describes current send permission. Room bans are session-specific: they can affect whether a session establishes a new relationship but are not a global direct-message ban. Product confirmation is still needed on whether a room ban should ever restrict direct messaging. Deactivated accounts are omitted from inbox visibility; their stored unread counters are not silently cleared.
