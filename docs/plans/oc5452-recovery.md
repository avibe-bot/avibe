# PR #5452 Recovery — PR 2 Change Contract (F3 & F6)

## Scope

This PR addresses two defects identified in post-landing review of #5452 while keeping OpenCode 1.x compatibility, shared controller responsiveness, isolation, and zero replay:

1. **F3 — Restored-poll ownership and bounded settlement when the original OpenCode generation is lost**
   - **Owning files**: `modules/agents/opencode/agent.py` (restore classification & registration), `modules/agents/opencode/poll_loop.py` (read-only offline settlement helpers).
   - **Invariants**:
     - Distinguish a still-owned adopted live generation from a replacement generation acquired after the original generation exited.
     - A replacement generation without active execution evidence (`busy`/`retry`) is read-only evidence only: never rewrite durable `opencode_generation_id`, never call `mark_run_active`, never bind `_session_generations` or expose steer targets (`_steering_states`), never call `session_turns.restore_running`, and never replay the prompt.
     - If the replacement cannot read status/messages (`status_unknown` / `verification_unknown`), defer without mutating ownership or retiring the poll.
     - If read-only evidence proves the turn was never written, reconcile the missing start attempt and retire the poll.
     - If read-only evidence proves the turn completed while offline (terminal assistant reply or error, no in-progress assistant, no post-assistant user steer), deliver the terminal result exactly once, record continuity evidence, clean up ack, and retire the poll.
     - If read-only evidence shows an unfinished/interrupted turn (written user input, in-progress assistant, `tool-calls` step without final reply, or post-assistant user steer) on an idle replacement, emit a clear bounded terminal failure without replaying, terminalize the durable turn if applicable, clean up ack, and retire the poll.
     - On a still-owned adopted live generation (or replacement with active execution evidence), preserve live polling, steering, and explicit stop semantics with no false idle; ensure an idle adopted process with written user input and no terminal assistant still enters bounded idle reconciliation instead of hanging forever.
     - Preserve V1 compatibility and existing pre-generation legacy poll semantics.

2. **F6 — Central V2 tool part name normalization**
   - **Owning file**: `modules/agents/opencode/v2_client.py` (`_normalize_v2_parts` only).
   - **Invariants**:
     - Normalize OpenCode 2.x tool parts (`type == "tool"`) so `part["tool"]` is populated from `part["name"]` when `part["tool"]` is missing or blank, while preserving existing `part["tool"]` values and keeping `part["name"]` intact.
     - Apply regardless of whether `part["state"]` is present as a dict, so live polling (`poll_loop.py`), restored polling `ToolActivity` streaming (`poll_loop.py`), and the disabled `question` tool guard (`_has_pending_question_tool` in `agent.py`) all observe the real tool name centrally.
     - Preserve OpenCode 1.x behavior unchanged.

## Non-Goals / Out of Scope

- Caller context binding (including `generation_id` propagation on restored bind), session directory scoping, plugin readiness, and V2 plugin fixes belong to PR 1.
- Provider catalog, auth/OAuth, picker proof, CLI health, and settings fixes belong to PR 3.

## Validation Evidence

- Repro-first verification for F3 (dead original generation + written user attempt + idle replacement) and F6 (real OpenCode 2.0.32 `shell` tool part + `question` guard).
- Boundary unit tests covering:
  - F3: dead vs live controller/process, offline completed (reply & error, single delivery), offline interrupted (user-only, tool-calls, in-progress, post-assistant steer), replacement with unknown status (deferred), live adopted process (busy = no false idle, idle unfinished = bounded settlement), restart vs explicit stop, force-stop rebind without execution evidence, V1 and V2 compatibility.
  - F6: `_normalize_v2_parts` with `name` -> `tool` (with and without `state`), preserving explicit `tool`, live and restored `OpenCodePollLoop` tool formatting/streaming, `_has_pending_question_tool` guard, and real OpenCode 2.0.32 integration.
- Existing OpenCode test suite and `ruff check` on changed Python files.

---

## Round 2 Recovery — PR 1 Change Contract (F1 A + B + C)

### Scope

Fixes dead-generation OpenCode V2 steer reconciliation when the original generation exited and an idle replacement generation is used for read-only settlement:

- **Owning files**:
  - `modules/agents/opencode/v2_client.py`: narrow V2 pending inbox read (`list_pending_inbox_items`), exact item matcher (`match_pending_inbox_item_id`), and exact-ID delete (`cancel_pending_inbox_item` -> `DELETE /api/session/:sessionID/inbox/:inboxID`).
  - `modules/agents/opencode/agent.py`: dead-generation V2 steer reconciliation & inbox cleanup inside `session_lock` with idle re-verification.
  - `core/session_turns.py`: off-loop, turn-indexed `accepted_steer_attempt_ids_for_turn_async` helper to identify already-accepted steers belonging specifically to the restoring Turn.
  - `tests/test_opencode_v2_recovery_f3_f6.py`: realistic boundary regressions for F1 A, B, C, unknown/malformed/error evidence, busy race, already-accepted inbox steers, unrelated inbox item preservation, and V1 non-regression.

### Invariants

1. **Original gone + replacement verified idle inside `session_lock` only**:
   - Re-verify `get_session_status` is idle inside `session_lock` before reading/cancelling inbox or returning negative evidence. If busy/retry or status check fails, defer without mutating inbox or returning `NOT_ACTIVE`.
   - Preserve V1 (`PROTOCOL_V1`) semantics unchanged.
2. **Direction A — Complete negative evidence vs unknown/error**:
   - Only when V2 `list_pending_inbox_items` succeeds with a well-formed list (and `find_pending_attempt` does not report a match) AND the attempt is absent from complete post-baseline `/message` history, return `SteerOutcome.NOT_ACTIVE` so `_finish_steer` moves the unreceived delivery to `queued` (never accepted twice, never wedged in `reconciling_steer`).
   - On HTTP error, 404, timeout, or malformed `/inbox` payload, return `SteerOutcome.UNKNOWN` and defer (no blind replay).
3. **Direction B — Exact-ID V2 `/inbox` cancellation without touching unrelated items**:
   - For an unresolved steer found unconsumed in `/inbox`: call `DELETE /api/session/:sessionID/inbox/:inboxID` for that exact ID only, then verify via `/inbox` and `/message` that it is neither still pending nor consumed. Only on verified cancellation return `SteerOutcome.NOT_ACTIVE` -> `queued`.
   - For an already-accepted steer belonging specifically to `logical_turn_id` (queried via `accepted_steer_attempt_ids_for_turn_async`) still pending in `/inbox`: cancel that exact `inboxID` so it cannot contaminate the next Turn, do NOT re-queue/replay it, and force the Turn to settle as interrupted (never falsely completed with a pre-steer reply).
4. **Direction C — Unanswered inbox steer blocks false `completed`**:
   - If any accepted steer for `logical_turn_id` remains pending/unanswered in `/inbox` (whether already accepted before restart or uncancelled during reconciliation), `last_completed_is_terminal` is forced `False` so the pre-steer reply is never falsely emitted as completing the Turn.
5. **No direct native DB writes, no new FSM, no sync IO on the controller event loop**.

---

## Round 3 Follow-Up — PR #5490 Post-Merge Review Fixes

### Scope

Addresses all four items from PR #5490 review comment `#7720913629` without new DB schema:

1. **Crash-safe recoverable disposition for cancelled accepted steers** (`storage/message_deliveries.py`, `core/session_turns.py`, `modules/agents/opencode/agent.py`, `vibe/i18n/{en,zh}.json`):
   - Before `DELETE /api/session/:sid/inbox/:id` on an already-accepted steer, persist an idempotent `steer_inbox_cancellation` event (`disposition="pending_delete"`, `turn_id`, `attempt_id`, `inbox_id`, `message_id`, `recoverable_text` from `messages`) in `message_deliveries.delivery_history_json` off-loop.
   - After verified deletion (or on retry after a crash when `pending_delete` exists and the attempt is absent from `/message` and `/inbox`), finalize `disposition="undelivered_cancelled"` (never blindly resend) and emit an explicit localized user-visible notice (`error.opencodeCancelledPendingSteer`) rather than the generic empty-response error. If consumption raced deletion, finalize `disposition="consumed"` and defer stale classification.
2. **Dead writer protocol proof independent of replacement generation** (`modules/agents/opencode/agent.py`):
   - Persist `opencode_protocol` on `processing_indicator` when starting a turn.
   - During read-only restore, enable V2 negative-evidence / accepted-inbox logic only when V2 write format is positively proved (`opencode_protocol == "v2"`, or `opencode_protocol` absent AND `start_attempt_found == True` on a V2 replacement with no V1 continuity checkpoint). V1-written or unknown-writer turns restored on a V2 replacement never use V2 negative evidence, preserving completed replies and preventing replay.
3. **Strict HTTP/envelope/pagination/status validation** (`modules/agents/opencode/v2_client.py`):
   - Require HTTP `200` on `list_pending_inbox_items`, `list_messages`, and `get_session_status`.
   - Reject missing/unsafe item IDs in `list_pending_inbox_items` and missing/non-string item IDs in `list_messages`.
   - Reject malformed or repeated `cursor.next` in `list_messages`.
   - Reject missing/non-dict `data` or invalid session status types in `get_session_status` (only return `None` when `data` is a validated dict not containing `session_id`).
4. **Safe `inbox_id` path segment validation** (`modules/agents/opencode/v2_client.py`):
   - `match_pending_inbox_item_id` never fabricates `expected_id` when a metadata-matched item lacks a valid `id` (raises `ValueError`).
   - `cancel_pending_inbox_item` validates `inbox_id` as a single safe path segment before issuing `DELETE`.
5. **Malformed 2xx `prompt_async` steer acknowledgement (#5452 item 4)** (`modules/agents/opencode/v2_client.py`):
   - `_send_prompt(..., as_prompt_async=True)` ignores 2xx response bodies (`ignore_2xx_body=True`) so non-JSON 2xx replies are treated as accepted instead of raising and replaying the steer.
6. **Missing-start retirement refusal & V1 user-only protection (#5484 item 1)** (`modules/agents/opencode/agent.py`):
   - `_retire_missing_restored_poll` preserves the poll when `reconcile_start_attempt_not_written` returns `False` on a non-terminal Turn.
   - Require writer-format proof before classifying a start as missing (preventing V1 user-only turns on V2 replacements from being classed as missing) and re-verify status, inbox, and history inside `session_lock` before retiring a missing start.
7. **Inbox-only start cancellation (#5490 item 3) & V1 dead-generation steer recovery (#5490 item 4)** (`modules/agents/opencode/agent.py`):
   - Inbox-only starts on dead+idle V2 cancel the exact start inbox item and requeue via `reconcile_start_attempt_not_written` when unaccepted (or emit the explicit resend notice if already accepted).
   - Dead+idle V1-on-V1 restores re-read post-baseline `/message` inside `session_lock` and settle provably unwritten steers via `NOT_ACTIVE -> queued` without stalling the Session.
8. **Explicit Stop supervision & native abort ownership (#5486)** (`modules/agents/opencode/agent.py`):
   - Explicit Stop cancels the bound request and emits `STOPPED` only after native `abort_session` succeeds; declined/failed interrupts return `refused`, keeping polling, generation binding, and retryable identity intact. Natural completion winning the race stays authoritative without appending `STOPPED`, and failed V2 continuity snapshot reads do not block abort.

