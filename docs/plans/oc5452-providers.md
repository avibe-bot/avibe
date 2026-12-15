# PR 3 Change Contract: OpenCode 2.x Providers, Auth, Readiness & Picker Proof

Scope: Independent repair PR against `master` (`cb5ecd723`) addressing adversarial review findings **F5, F7, F8, F9, F10** from landed PR #5452.

## Intended Behavior & Invariants

1. **F10 — Scoped V2 Credential Cleanup & Atomic Provider Auth Saves/Deletes (`vibe/api.py`, `vibe/opencode_config.py`)**
   - Unrelated active V2 credentials and inactive (`active=0`) V2 credentials in `opencode.db` never trigger live OpenCode lease/cleanup when saving or deleting another provider's static API key or base URL, even when OpenCode is disabled or offline.
   - Alias providers declaring `integrationID` in `opencode.json` still consult the target integration's active V2 credentials and preserve `OpenCodeSharedIntegrationError` protection.
   - [#5452 items 2 and 3](https://github.com/avibe-bot/avibe/pull/5452#issuecomment-7721490293) and [#5487](https://github.com/avibe-bot/avibe/pull/5487#issuecomment-7721492875) correct the original cleanup order. Both Settings save paths acquire any required native lease, validate and publish the complete provider configuration in one atomic write, then retire the conflicting login. A failed write keeps the previous login. If cleanup cannot be confirmed, report the partial result and keep the committed settings because revocation may already have succeeded. Never restore a stale snapshot over a concurrent edit.
   - OpenCode 2.0.32 sends a same-ID native credential ahead of `settings.apiKey`. When replacing a key and changing or clearing the stored URL together, refuse that conflict before any catalog request, write or restart. Disconnect the provider first, then retry. URL-only edits, static-only edits, unchanged destinations and aliases without their own native login keep their existing behavior. The shared Settings preview hides keys under eight characters and displays at most eight prefix characters and four trailing characters.
   - Verify failed persistence and successful retry with `AUTH-SETUP-944`. The Settings tests cover mixed V1/V2 writes, failed cleanup, unchanged config and credentials on refusal, and short or late-dash keys. Two loopback endpoints on 1.19.6 and 2.0.32 check which key actually reaches each destination, including after a cold start.
   - `delete_opencode_provider_auth_async` (and `delete_opencode_custom_provider_async`) abort before removing `opencode.json` entries or clearing `default_provider` whenever required native auth cleanup fails (except `shared_integration` when removing an alias's own static key).

2. **F5 — OpenCode 2.x CLI Version Recognition & Native Auth Classification (`vibe/cli_health.py`, `modules/agents/opencode/v2_client.py`, `vibe/api.py`)**
   - `cli_version("opencode", ...)` accepts real `opencode v2.0.32` (optional leading `v` before semver) while preserving 1.x bare semver, `dev`, `local`, and `INFO ` prefix handling and rejecting non-version output.
   - `read_v2_credential_metadata_sync` projects only non-secret `auth_type` (`json_extract(value, '$.type')` when `value` column exists and is valid JSON; never reads credential secrets into Python).
   - `get_backend_connection("opencode")` distinguishes V2 native API keys (`auth_type in {"key", "api"}` or empty `connector_id`/`method_id` as written by real 2.0.32 `/connect/key`) as `"api_key"` vs OAuth credentials as `"subscription"`.

3. **F7 — Provider/Integration Catalog Reconciliation & Hub Isolation (`modules/agents/opencode/v2_client.py`)**
   - `_fetch_provider_catalog` warms `/api/model` before `/api/provider` and, for `get_providers()`, merges unconnected integrations from `/api/integration` so fresh Direct Settings surfaces all connectible providers (233+ integrations) instead of only `['opencode']`.
   - `get_providers()` filters out active Model Hub runtime provider IDs (`avibe-*`) via `_public_opencode_catalog` (and filters `connections`) so private Hub transport providers never leak into user-facing provider lists while native `/api/integration` entries and live connection state remain visible.
   - `_list_v2_provider_integrations()` supplements `/api/provider` with `/api/config` provider `integrationID` declarations and `/api/integration` canonical IDs so `_resolve_integration_id` preserves alias-to-integration mappings and shared-credential protection even when Hub mode removes native providers from `/api/provider`.

4. **F8 — Direct Picker Proof for V2 Profiles & Both Config Namespaces (`modules/agents/opencode/v2_client.py`, `modules/agents/opencode/picker_inventory.py`)**
   - `_fetch_provider_catalog` does not mark the built-in unauthenticated public `"opencode"` provider (`activation == "enabled"`, `settings.apiKey == "public"`, no `/api/integration` connection) as `connected=True`, while preserving `connected=True` when `opencode` is actually authenticated.
   - `picker_inventory` supports both V1 (`provider.<id>.options` / `npm`) and V2 (`providers.<id>.settings` / `package`) config namespaces through strict allowlist validation and canonical normalization, rejecting files that mix both namespaces ambiguously, and accepts V2 `/api/config` normalized `providers` on V2 servers without relaxing identity, plugin, or credential checks.
   - Out of scope (owned by PR 1): `direct_picker_get("/path")` and directory/served-path canonicalization (`has_served_directory` symlink handling).

5. **F9 — Forward Declared OAuth Prompt Answers (`modules/agents/opencode/v2_client.py`)**
   - `start_provider_oauth` forwards `prompt_answers` in the verified OpenCode 2.0.32 `POST /api/integration/{id}/connect/oauth` request shape (`{"methodID": ..., "answer": {...}}`), filtered to declared form keys when the method advertises a `form` schema, without leaking credentials or bypassing OAuth validation.

## Affected Boundaries & Non-Changes

- **Owned files**: `vibe/cli_health.py`, `vibe/api.py` (providers/auth/readiness), `vibe/opencode_config.py` (if needed), `modules/agents/opencode/v2_client.py` (catalog/auth/metadata), `modules/agents/opencode/picker_inventory.py`, focused tests, `tests/scenarios/auth_setup/`.
- **Explicitly untouched (other lanes)**: `modules/agents/opencode/v2_plugin.js`, `direct_picker_get("/path")` and served-path canonicalization, `opencode_options_async` readiness (PR 1); restoration/poll loop (PR 2).
- **Invariants preserved**: 1.x compatibility, off-loop SQLite/file I/O, no secret extraction or logging, no unscoped fallbacks.

## Validation Plan

- Pre-fix reproduction and post-fix verification against real isolated `opencode v2.0.32` under `sandbox-exec` (denying non-loopback network and real home writes) with synthetic fixtures.
- Focused unit/regression tests at owning boundaries in dedicated test file(s) (`tests/test_opencode_v2_providers_auth.py`) plus `tests/scenarios/auth_setup/` coverage.
- Existing OpenCode, picker inventory, auth setup, and native writer custody test suites + `ruff check` on all changed Python files.
