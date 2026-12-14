# OpenCode 2.x Scope, Caller Attribution, and Plugin Readiness Fixes (`#5452` Repair PR 1)

## Goal

Fix three verified P0 safety and scoping defects from the post-merge adversarial review of `#5452`:

1. **F1 — Directory scoping & canonical path verification**:
   - Send explicit `body.location.directory` on OpenCode 2.x `POST /api/session` so new sessions and tools run in the requested project directory instead of the `opencode serve` daemon CWD.
   - Verify canonical (`os.path.realpath`) returned paths against requested paths for `/api/location`, `create_session`, `get_session` (including rejecting legacy mismatched sessions before edits), and `fork_session` (verifying source before mutating and verifying the returned fork).
   - Remove the fabricated `or directory` fallback in `direct_picker_get("/path", ...)` and canonicalize reported `/api/location` paths.
   - Canonicalize served directory tracking in `server.py` (`ensure_directory_ready` / `has_served_directory`) so symlinked workspaces match `Path.resolve()`.

2. **F2 — Remote caller attribution for child tools & restored bindings**:
   - Fix `v2_plugin.js` to resolve child session parentage via the real OpenCode 2.x plugin API `ctx.session.get({ sessionID })` (instead of nonexistent `ctx.client.session.get`).
   - Enforce exact `generation_id` matching with no untagged or cross-generation fallback, never cache lookup errors, and fail closed in `shell.hook("create.before")` when reliable caller attribution cannot be proven.
   - Pass exact `generation_id` when binding and renewing restored polls in `agent.py` (including rebinding after generation replacement).

3. **F4 — Managed V2 plugin readiness enforcement**:
   - Enforce managed V2 plugin readiness (`ensure_plugin_ready`) before model dispatch (`_send_prompt`, covering `prompt_async`, `send_message`, live turns, and restored steer) and before managed Direct auxiliary options (`vibe/api.py:opencode_options_async`), failing closed on missing/failed setup without redundant HTTP round-trips on already-ready directories.

## What Must Keep Working

- OpenCode 1.x behavior and tests remain unchanged.
- `opencode_options_async` persisted Model Hub projection (`model_hub_mode == "hub"`) remains unchanged.
- Controller and Web event loops stay non-blocking (disk readiness checks and caller-context binding writes stay off-loop via `asyncio.to_thread`).
- No cross-session/cross-generation fallback, no replay, and no credential leakage.
- Distinct file ownership from PR 2 (`poll_loop.py` / restore classification) and PR 3 (`picker_inventory.py` / provider/auth/catalog).

## Owned Boundaries

- `modules/agents/opencode/v2_plugin.js`
- `modules/agents/opencode/v2_client.py` (directory verification, plugin readiness, session create/get/fork, prompt dispatch, `/path` picker read)
- `modules/agents/opencode/server.py` (canonical served directory recording/lookup)
- `modules/agents/opencode/agent.py` (restored caller-context `generation_id` binding & renewal)
- `vibe/api.py` (`opencode_options_async` Direct V2 plugin readiness gate)
- `tests/test_opencode_v2_scope_safety.py` (and updating the invalid `ctx.client` mock in `tests/test_opencode_v2_client.py`)

## Validation Plan

- [x] Reproduce F1, F2, F4 failures before edits on `cb5ecd723` against real OpenCode `2.0.32`.
- [x] Dedicated automated regression suite `tests/test_opencode_v2_scope_safety.py` covering F1, F2, F4 plus isolated real `1.19.6` & `2.0.32` verification.
- [x] Existing OpenCode / UI API / caller-context / fork / steering pytest suites pass.
- [x] `ruff check` passes on all changed Python files.
- [ ] PR opened against `master`, exact-head Codex review passes with 0 unresolved threads, all CI checks (including UI Browser Main-Flow Smoke) pass.
