# Live board: Session state

`GET /api/board` supplies the summary and the board in the [design plan](2026-12-20-live-board.md). A single read snapshot supplies both lane membership and state. Owner and Member only; the owner’s Session whiteboard switch defaults off. Off returns `{enabled:false, bots:[], sessions:[], truncated:false, omitted:0, omitted_by_state:{stuck:0, go:0, wait:0, done:0}}`. Only readable Sessions can appear, including dispatched background work. An unreadable ancestor cannot contribute a title or lane. Visible Bots keep their lanes even with no cards, in Web display order (main first, then most recently messaged, then never messaged in creation order).

## One level, the tree under each card

A Bot's lane holds the Sessions it started itself. Its own Session has a card only while unfinished, with no dots: the work it started already has cards. A quiet Bot keeps its lane head. In 其他会话 (Other Sessions), the tops with no Bot above them are that first level. If a readable lead is quiet but has work below it today, it still gets a card (`synthesized: true`, **go** while anything below runs, otherwise **done**). It does not add to `total`.

A deeper Session **rises** to a card (`risen: true`) on one of four facts:

- It has an open reply envelope with `answered_at` null.
- A person wrote in it: an accepted user message on the current branch, not Harness input. Use the bounded Inbox probe; an inconclusive probe is not evidence.
- Someone surfaced it (visible, stored as `foreground`, or pinned).
- It is stuck and the Session that started it is gone **for this reader**. Only readable parents count: absent, archived and unreadable dispatchers are indistinguishable. A failed run whose dispatcher is readable is a stuck dot, not by itself a card. Neither a finished Turn nor several Turns mean the dispatcher is gone.

Only risen cards name a readable dispatcher (`dispatched_by_session_id` and `dispatched_by_title`). An unreadable or missing parent cuts the path: no title, dots or lane through it. The tree follows creation parents by indexed Session lookup, at most eight edges, stopping before a repeated Session. It uses today's candidates and their ancestors, not a recursive history query.

`under` holds one letter per Session below the card today in column order (`s` stuck, `g` go, `w` wait, `d` done), up to 60. `under_counts` holds all four counts and `under_total` their sum, before that cut. Count each Session's **own** state once, including work that rose to its own card. A card is **go** (`state_source: system`, `blocked: false`) while its own Turn or anything below it runs. For **go**, `state_at` means working since: the earliest start among currently running Turns in that tree, including the card's own Turn. Otherwise its own state places it. A Bot's own card always uses only its own state.

## Each Session's own state

The place of a card is computed once on the server. Sessions with no running Turn and nothing pending are absent if the last Turn ended before today or no Turn has ended. For Sessions on the board, apply these rules in order:

1. **go**: a Turn is running now (starting or active), whatever asks are open.
2. **wait** with `blocked: true` (warm dot and 找你): an open reply envelope with `when=blocked` and `answered_at` null, even when the last Turn failed.
3. **stuck**: the last Turn failed (`state_source: system`), or a fresh digest says stuck (`state_source: digest`). Use the last terminal Turn that had a start attempt, never an unstarted replacement. System failure means `terminal_outcome=failed` except `settled_by=restarted` or `stopped`, or `not_written` with `terminal_evidence_kind=definitive_prewrite_failure` and boolean `retire_input=true` (the person was told to resend) or `requires_explicit_retry=true` (the person must press Retry). `completed`, `canceled`, and other `not_written` outcomes, including stop, automatic requeue, shutdown and replacement cancellation, do not count as failures.
4. **wait**: no Turn running and something pending for that Session: an armed Watch or Task, dispatched work still running, queued input, or an unanswered open reply envelope of its own. An unanswered reply envelope with any other `when` still counts as pending, but not as blocked.
5. **done**: no Turn running, nothing pending, and its last Turn ended today (the instance’s local day).

`asks_open` is the number of open reply envelopes with `answered_at` null, any `when`. It lets the board show 找你 on any card with an unanswered ask. `blocked` means exactly “stopped for the reader”: an unanswered open `when=blocked` reply envelope and **no Turn running**. A running Session with one such ask is **go**, `blocked: false`, `asks_open: 1`.

Once the owner has answered (`answered_at` set), that envelope no longer counts as blocked or pending. It still shows on the Session as an answered, open row. The state decides again: if the owner answered and the following Turn failed, the Session is **stuck**, not blocked. Only rule 2 sets `blocked`. `state_at` is the Turn start or end, falling back to Session activity for work with no Turn yet. State comes from the system unless a digest supplies **stuck**.

The board uses the same Watch, Task owner and dispatch waits as `vibe who`, the queued deliveries of `vibe session queue`, and the open list behind the Inbox. The Session's `line` and the Bot's sentence use a fresh digest’s `doing`, else their own `vibe who set` line when not stale, else null. `waits_on` is the first waits-on or blocked-on text, if available. These are the Session's own unverified words, not instructions.

## Opening one Session

`GET /api/board/sessions/{session_id}/dispatches` returns the Session's `line`, its `self` record and `rows` for its direct dispatches on today's paths. A quiet intermediate Session on a path to today's work appears once in its parent's panel, with its own dots. It adds neither a dot nor a Session to `total`. `self` carries `session_id`, `title`, `state`, `state_at` (working since for **go**, otherwise null without a Turn), `blocked`, `line`, `dispatched_by_session_id` and `dispatched_by_title`. Even for a Session without a card, use the same state rules and name only a readable dispatcher, using the localized display name for a Bot. Unfinished first (**stuck**, **go**, **wait**), then the latest five finished; `finished_more` counts other finishes. `truncated` indicates a full candidate window, not the five-row limit. Each row has `session_id`, `title`, `state`, `state_at`, `line`, `asks_open`, `blocked`, `under`, `under_counts` and `under_total`. The same switch and reader checks apply: HTTP 200 `{enabled:false}` when off, 404 for an unreadable or absent target when on. No historical children lookup, new index on `agent_runs` or migration: that table is subject to the heavy-table startup guard.

## What the feeds leave out

`total` counts all readable Sessions in today's candidate set before folding or cutting cards. The board keeps 200 readable cards **after** folding. It keeps **stuck**, then **blocked wait**, then **go**, then **other wait**, then **done**. Within each group, newest `state_at` wins, with Session ID breaking ties. The oldest completions fall off first. This ranking selects cards; it does not change how each Session gets its state.

`omitted` counts eligible cards beyond 200. `omitted_by_state` splits that number into `stuck`, `go`, `wait` (both kinds) and `done`. `truncated` is true if a card was omitted or any candidate source reached its 1,000-row window, even if those rows collapse to one Session. Sources are live Turns, today’s distinct endings, distinct Sessions with unanswered reply envelopes, distinct queues, Watches, open delegations, live dispatches and distinct Task owners. Deduplicate before classification. Neither count estimates unseen work beyond those windows.

`GET /api/inbox/envelopes` normally keeps 100 rows. It drops the oldest answered rows first, then the oldest unanswered read notices. Unanswered reply envelopes can fill up to 1,000 places on their own. The retained rows still arrive newest first. `truncated` signals a cut, not just a list longer than 100. Each category has a partial index range. A page boundary is not a physical cutoff: keep seeking past inaccessible rows until the visible budget is exceeded or the category ends. A Session’s `asks_open` and `blocked` ignore the list cap: on overflow, check all its open unanswered replies through a separate partial index. Newer read notices and answered rows cannot hide a blocker. Revision `20261221_0135` adds only these indexes; pre-upgrade reads work without the hints.

The board and its panels share one tree. The three GETs share identical reads within one Web process for 2.5 seconds. Each request still checks the switch. The cache separates feeds, instances, readers (including role and authorization revision), languages and local days. Dismissing, reopening or answering invalidates all three reads after commit, including reads in progress. Other changes, including writes from another process, may take until the next read after expiry to appear. HTTP responses remain private and marked `no-store`.
