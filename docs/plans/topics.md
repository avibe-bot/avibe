# Topics Contract (T1: Store, HTTP API, Event, CLI)

## Overview & Switches

A topic (`top_<ulid>`) is an owner-to-Bot room anchored by its own store record, binding scope `avibe::channel::top_<ulid>` in `scope_settings` (`routing.bot_handles = [handle]`) to one Bot's permanent Session while keeping topic history separate from `messages`.

- **No creation cap**: creating a topic is never refused for a count limit. Paginated reads use `limit` default `50`, max `200`.
- **Lifecycle**: topics are archived/reopened, never deleted; message history is append-only (`seq` dense from `1`).
- **Titles**: `title_source: "auto"` takes the first line of the opening message (trimmed, word-bounded, <= 40 chars; `"New topic"` if the first line is blank). Renaming sets `title_source: "user"` (non-empty single-line text, <= 200 chars).
- **Switch** (`state_meta`, default off, `storage/rooms_setting.py`): use `set_topics_enabled` for `experimental.topics`. When off, topic reads/writes fail with `topics_disabled`.
- **Limit**: legacy topics and partner speech by send are mutually exclusive. Turn off legacy topics before marking any partner. To go back, clear every partner's mark and let marked Turns finish. Direct SQL bypasses the refusal; if the settings conflict, legacy topics stay unavailable. This restriction does not apply to `experimental.topic-list`.

## Store Shapes & Transactions (T1a)

Additive migration `20261221_0136` adds `topics` and `topic_messages` without changing `messages`.

- **`topics`**: keyed by `top_<ulid>`; stores title/`title_source`, `bot_handles_json` (JSON list `[handle]`), `state` (`"open"` | `"archived"`), timestamps (`created_at`, `updated_at`, `last_message_at`, nullable `archived_at`), `last_message_seq`, `message_count`, `read_seq`, and nullable `last_preview_json` (`{"direction", "text" (<=120 chars), "at"}`). `unread` counts outbound messages with `seq > read_seq`.
- **`topic_messages`**: keyed by `(topic_id, seq)` with unique `id` (`rmsg_...`); stores `direction` (`"in"` | `"out"`), `sender_kind` (`"owner"` | `"bot"`), nullable `sender_handle`, `text`, `content_json` (`"{}"`), nullable `in_reply_to`, nullable `delivery_id`, nullable globally unique `receipt_key`, and `created_at`.
- **Transactions**: inbound owner posts bind `scope_settings` on the first message (never recreating a removed binding), admit input via `admit_room_input(..., owner_topic=True)`, and append `topic_messages` in one write transaction. Outbound Bot replies append inside `core/im_reply.py`'s claim write transaction via `record_bot_reply`, deduplicated by the globally unique reply key `<topic_id>:<response_id>:<reply path>` (`core/topics.py` prefixes `topic_id:`). Controller wake runs only after the commit.

## Wire Shapes

Optional fields are omitted when absent (never emitted as empty strings or `null` unless explicitly typed nullable).

- **`Topic`**: `{"id": "top_...", "title": "...", "title_source": "auto"|"user", "bot": "<handle>", "room": "avibe::channel::top_...", "state": "open"|"archived", "created_at": "<iso>", "last_message_at": "<iso>", "preview": {"direction": "in"|"out", "text": "<=120 chars>", "at": "<iso>"}|null, "unread": int, "message_count": int}`
- **`Message`**: `{"id": "rmsg_...", "seq": int, "direction": "in"|"out", "sender": {"kind": "owner"|"bot", "handle"?: "<handle>", "name": "<name>"}, "text": "...", "created_at": "<iso>", "in_reply_to"?: "rmsg_...", "content": {}}` (`sender.handle` present only for `"bot"`; `in_reply_to` present only when set).
- **`Dispatch`**: `{"session_id": "<bot_session_id>", "user_message_id": "<delivery_id>"}`

## HTTP API Contract

### Authority & Headers

All `/api/topics*` routes enforce `401`/`403` owner authority (`HttpAuthorizationPolicy("owner")` and `require_room_owner`): unauthenticated requests get `401`; non-owners and remotely delegated owners (even with the `owner` role) are denied with `403`. Only direct instance owners are admitted. Success responses set `Cache-Control: private, no-store`.

### Endpoints

| Method & Path | Request | Success (`200`) |
| --- | --- | --- |
| `GET /api/topics/capability` | — | `{"topics_available": true}` or `{"topics_available": false, "reason": "topics_disabled"\|"topics_unavailable"}` (`reason` omitted when `true`) |
| `GET /api/topics` | Query: optional `state=open\|archived` (default `open`), `bot=<handle>`, `limit=50` (1..200), `cursor=<token>` | `{"topics": [Topic], "next_cursor": "<last_message_at>/<id>"\|null}` (ordered by `last_message_at DESC, id DESC`) |
| `POST /api/topics` | JSON: `{"bot": "<handle>", "text": "<text>"}` | `{"topic": Topic, "message": Message}` (wakes controller after commit) |
| `POST /api/topics/{id}/messages` | JSON: `{"text": "<text>"}` | `{"message": Message, "dispatch": Dispatch}` (wakes controller after commit) |
| `GET /api/topics/{id}/messages` | Query: optional `limit=50` (1..200), mutually exclusive `before=<seq>` or `after=<seq>` | `{"topic": Topic, "messages": [Message], "has_more_before": bool, "has_more_after": bool, "next_before": int\|null, "next_after": int\|null}` (ascending; no cursor = tail; `next_before`/`next_after` are `null` when exhausted) |
| `PATCH /api/topics/{id}` | JSON: optional `title`, `state` (`"open"\|"archived"`) | `{"topic": Topic}` |
| `POST /api/topics/{id}/read` | JSON: `{"seq": int}` | `{"topic": Topic}` (monotonically advances `read_seq` up to `min(last_message_seq, seq)`) |

`GET /api/topics/capability` returns HTTP `200` with `topics_available: false` and `reason: "topics_disabled"` (switch off) or `"topics_unavailable"` (missing tables). `POST /api/topics` and `POST /api/topics/{id}/messages` return HTTP `200` and wake the controller after commit.

### Error Codes

Non-auth HTTP errors return `{"code": "<code>"}`:

| HTTP Status | Codes |
| --- | --- |
| `409` | `topics_disabled`, `topics_unavailable`, `bot_unavailable`, `not_bound`, `topic_archived` |
| `404` | `topic_not_found`, `unknown_bot` |
| `400` | `invalid_message`, `invalid_cursor`, `invalid_limit`, `invalid_state`, `invalid_title`, `invalid_request` |

If a `POST /api/topics` or `POST /api/topics/{id}/messages` commit succeeds but the post-commit controller wake fails with `409 bot_unavailable`, the error response also includes `saved: true`, `topic_id`, and `message_id` (`{"code": "bot_unavailable", "saved": true, "topic_id": "top_...", "message_id": "rmsg_..."}`) so callers do not resend.

## Shared-Bus Event

- **Name**: `topic.updated`
- **Payload**: `{"topic_id": "top_...", "seq": int, "direction": "in"|"out"}`
- **Rules**: emitted only for inbound owner messages and outbound Bot replies (not rename, archive/unarchive, or mark-read). Refetch hint only; delivered to owner subscribers only.

## CLI Contract (`vibe topic`)

- **Boundary**: owner-only outside Agent Sessions (`owner_only` inside a Session); service-only over the private control channel, no offline SQLite fallback.
- **Parser (`vibe/topic_cli.py`)**: `add_topic_parser` + `render_response`; `allow_abbrev=False` everywhere; `--json` on every leaf; positional `ID` maps to `args.id`.

```text
vibe topic list [--state open|archived] [--bot HANDLE] [--limit N] [--cursor TOKEN] [--json]
vibe topic show ID [--limit N] [--before SEQ | --after SEQ] [--json]
vibe topic new --bot HANDLE --text TEXT [--json]
vibe topic send ID --text TEXT [--json]
vibe topic rename ID --title TITLE [--json]
vibe topic archive ID [--json]
vibe topic unarchive ID [--json]
vibe topic read ID --seq N [--json]
```

Defaults: `--state open`, `--limit 50` (1..200). `show` does not mark messages read; `read` is monotonic.

- **Success (`--json`)**: `{"schema_version": 1, "ok": true, "kind": "topic.<verb>", ...}` plus HTTP result fields. `topic.new` also includes `dispatch` (same shape as `send`), and human output prints both `topic_id` and `bot_session_id`.
- **Errors (`--json`)**: `{"schema_version": 1, "ok": false, "kind": "error", "code": "<code>", "error": "<message>", ...}`. CLI-only codes: `service_unavailable`, `owner_only`, `execution_unknown` (plus `task_command_failed` on transport/control errors).
- **Post-commit `bot_unavailable`**: includes `saved: true`, `topic_id`, and `message_id`; human and JSON error text tells the owner the message was saved and not to resend, pointing to `vibe topic show <topic_id>`.
- **Uncertain calls & safety**: `execution_unknown` and `task_command_failed` direct the caller to inspect state before retrying on mutations (read-only `list`/`show` may be repeated). Human output escapes `Cc`/`Cf`/`Zl`/`Zp` characters.
