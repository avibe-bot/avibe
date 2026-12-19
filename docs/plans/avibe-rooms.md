# Avibe card rooms

An Owner's question and optional answer stay on a Bot card without a fork, second store or Web reply debt. Use the existing IM Harness delivery, steering, queue and `reply` claim in the permanent Session. The shared transcript remains visible as for IM. No prompt wording or schema change.

## Contract

All `/api/rooms` methods and `room.message` delivery require an explicit Owner. Remote access requires the Owner's own login (Owner role, `owner` access source and a subject), not a delegated Owner role. Local Owner access is unchanged.

Both `enabled` and `rooms.enabled` in `experimental.session-whiteboard` must be literal true to post or send. Every available visible Bot then offers `reply` from its next Turn; otherwise only an IM binding enables it. A running Turn keeps its tools. Actual sends always recheck the live binding.

- `GET /capability?session_id=…`: `room_available` with `bot` or `reason`.
- `POST /{id}/messages` with `{text, bot?}`: existing `<session_id>.<message_id>` in that Bot Session, 1–256 native-id characters. Bind `routing.bot_handles` as a singleton on first use. Text only, 30,000 characters each way. Returns `room` (`avibe::channel::<id>`) and opaque `message_id`. At 200 open rooms per Bot a new one gets 409 `room_limit`.
- `DELETE /{id}` closes permanently, moving the disabled binding to `avibe::closed::<id>`. History and close work while off.
- `GET /{id}/messages?after=…&limit=50` (max 200): capability and chronological messages. Start at the first question's stored Session position; scan up to 200 Deliveries and 1,000 context rows forward. While `has_more`, pass `next_after` even after an empty page. `truncated` flags a partial window. Refetch on Owner-only `room.message` hints.
- `GET /summary`: counts and first-answer wait seconds (median, nearest-rank p90, max) over the first window for the 20 most recently posted/closed rooms. This on-demand read scans the room settings. Only known terminal silence counts. A successful targeted reply answers its parent; untargeted replies cover earlier pending questions approximately.

Verify admission, rendering, gate transitions, cursor isolation and history cost with the real Delivery and tool fixtures. Older builds cannot interpret these bindings; avoid saving IM settings there on rollback.
