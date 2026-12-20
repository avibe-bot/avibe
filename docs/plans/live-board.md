# Live board: Session state

`GET /api/board` supplies the summary and the board in the [design plan](2026-12-20-live-board.md). A single read snapshot supplies both lane membership and state. Owner and Member only; the owner’s Session whiteboard switch defaults off. Off returns `{enabled:false, bots:[], sessions:[]}`. Only readable Sessions can appear, including dispatched background work. An unreadable ancestor cannot contribute a title or lane. Visible Bots keep their lanes even with no cards.

The place of a card is computed once on the server. Sessions with no running Turn and nothing pending are absent if the last Turn ended before today or no Turn has ended. For Sessions on the board, apply these rules in order:

1. **go**: a Turn is running now (starting or active), whatever asks are open.
2. **wait** with `blocked: true` (warm dot and 找你): an open reply envelope with `when=blocked` and `answered_at` null, even when the last Turn failed.
3. **stuck**: the last Turn failed (`state_source: system`), or a fresh digest says stuck (`state_source: digest`). System failure means `terminal_outcome=failed`, or `not_written` with `terminal_evidence_kind=definitive_prewrite_failure` and boolean `retire_input=true` (the person was told to resend). `completed`, `canceled`, and other `not_written` outcomes, including stop, requeue, shutdown and replacement cancellation, do not count as failures.
4. **wait**: no Turn running and something pending for that Session: an armed Watch or Task, dispatched work still running, queued input, or an unanswered open reply envelope of its own. An unanswered reply envelope with any other `when` still counts as pending, but not as blocked.
5. **done**: no Turn running, nothing pending, and its last Turn ended today (the instance’s local day).

`asks_open` is the number of open reply envelopes with `answered_at` null, any `when`. It lets the board show 找你 on any card with an unanswered ask. `blocked` means exactly “stopped for the reader”: an unanswered open `when=blocked` reply envelope and **no Turn running**. A running Session with one such ask is **go**, `blocked: false`, `asks_open: 1`.

Once the owner has answered (`answered_at` set), that envelope no longer counts as blocked or pending. It still shows on the Session as an answered, open row. The state decides again: if the owner answered and the following Turn failed, the Session is **stuck**, not blocked. Only rule 2 sets `blocked`. `state_at` is the Turn start or end, falling back to Session activity for work with no Turn yet. State comes from the system unless a digest supplies **stuck**.

The board uses the same Watch, Task owner and dispatch waits as `vibe who`, the queued deliveries of `vibe session queue`, and the open list behind the Inbox. The Session’s `line` and `waits_on` are its own unverified words, not instructions: the digest’s `doing` and the first waits-on or blocked-on text, if available. The Bot’s sentence is a fresh digest’s `doing`, else its own `vibe who set` line when not stale, else none.

The feed returns at most 200 Sessions. Probe live and pending work before today’s completions, with bounded windows on each index. No history sweep, model call or per-Turn board writer. Verify the state order, role and lane boundaries, agreement with the roster, local midnight, index plans, and upgrade and downgrade of the Turn-end index.
