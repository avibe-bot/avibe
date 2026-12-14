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
