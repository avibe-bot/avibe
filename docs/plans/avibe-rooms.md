# Avibe rooms on decision cards

A question belongs to one card, not a new Session. Reuse the IM Harness input,
steering/FIFO and `reply` claim on the visible Bot's permanent Session. No IM
adapter, new transcript, fallback answer, direct-reply obligation or migration.
The existing shared Bot transcript still includes the question, even for a Viewer.

## Contract

All `/api/rooms` requests require an explicit instance Owner. Only literal `true`
at both `enabled` and `rooms.enabled` in `experimental.session-whiteboard` enables
admission, tool offer and sends. That setting is managed separately. Read history
and closing remain available when off. A closed room cannot be reopened or rebound.

- `GET /capability?session_id=…`: `room_available` with `bot` or `reason`.
- `POST /{id}/messages` with `{text, bot?}` creates on first use. `id` is
  `<session_id>.<message_id>` (one native id, 1–256 ASCII letters, digits or
  `_.@+~-`); the message must belong to that Bot Session. Only that Bot can be
  named. Text only, up to 30,000 characters in either direction. Returns `room`
  (`avibe::channel::<id>`) and `message_id` (`rmsg_…`). Store `routing.bot_handles`
  as a singleton, out of IM Settings. At 200 open rooms per Bot, new rooms get
  409 `room_limit`. `DELETE /{id}` moves the disabled binding to `avibe::closed::<id>`;
  each Turn checks only this Bot's open card keys. Public addresses never change.
- `GET /{id}/messages?after=…&limit=50` (max 200): capability and chronological
  `messages` (`id`, `direction`, `text`, `created_at`, optional `sender`,
  `in_reply_to`, inbound `state`), `has_more`, `truncated`. Use the last id as
  cursor; refetch on Owner-only `room.message` (`room`, `message_id`, `direction`).
- `GET /summary`: per-room and pooled counts and seconds to first reply. A
  question is `delivered` until `answered` by an explicit reply or the first
  untargeted reply after it. Only unanswered questions in terminal Turns count
  as ended without an answer. Silence isn't failure. Median averages the middle
  pair; p90 is nearest-rank. Empty samples have null times.

Reads cover up to 200 latest inbound reservations per room and the last 1,000
context-bearing Session messages. Older questions outside the reply window are
excluded rather than counted as silent. Summary covers 20 most recently posted
or closed rooms. `truncated` marks a partial window, not another page. IDs encode
server time; outbound IDs include a context-sequence hint, verified against the
actual claim. No backfill: the old version cannot interpret the new binding on
rollback; avoid saving IM settings on old builds while retaining these rooms.

Verify with Delivery, tool-call and authorization fixtures, existing IM tests,
5,000 Session rows for projection and 100 vs 10,000 closed cards for Turn cost.
