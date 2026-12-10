# System Credentials in Avibe Vault (`config.json` & Model Hub Migration)

**Status:** Implemented (Phase 1–3c + Phase 0 empirical macOS proof & Incus 7-stage regression completed 2026-12-09)
**Related:** `avibe-bot/avibe#4696`, `avault/docs/DESIGN.md`, `docs/plans/avault-custody-core.md`, `docs/plans/config-cross-process-write-serialization.md`  
**Repositories:** `avibe-bot/avault` (custody contract), `avibe-bot/avibe` (store, config, migration, degraded UX)  
**Target release:** Post-3.2.12 (single complete external release; not split across compatibility-only releases)

---

## 1. Problem, Scope, and Non-Goals

Avibe currently persists runtime credentials as plaintext in `~/.avibe/config/config.json` (mode `0600`, written via `V2Config.save` / `update_config_fields` in `config/v2_config.py`) and Model Hub API keys as plaintext JSON files in the engine state directory (`vibe/model_hub_runtime/state.py`). Because Agent Sessions run shell commands as the same OS user as the Avibe service, a single `cat` or `grep` exposes tokens, and plaintext lands verbatim in config backups, diffs, and diagnostic copies.

### 1.1 Hard availability invariant (governs every decision below)

> **Service usability and remote reachability outrank credential-store state. Startup, restart, and automatic updates must never fail or lock the user out of their instance.**

Any migration or custody choice that can pause remote access unattended, break automatic update rollback, or stall boot beyond budget is rejected by design.

### 1.2 Secret-bearing fields in scope

| Config / state area | Secret fields | Consumer mode | Remote-lockout / unattended constraint |
| --- | --- | --- | --- |
| `SlackConfig` (`config/v2_config.py`) | `bot_token`, `app_token`, `signing_secret` | In-process SDK | Must survive unattended overnight auto-update |
| `DiscordConfig` | `bot_token` | In-process SDK | Must survive unattended overnight auto-update |
| `TelegramConfig` | `bot_token`, `webhook_secret_token` | In-process SDK | Must survive unattended overnight auto-update |
| `LarkConfig` | `app_secret` | In-process SDK | Must survive unattended overnight auto-update |
| `WeChatConfig` | `bot_token` | In-process SDK | Must survive unattended overnight auto-update |
| `GatewayConfig` | `workspace_token`, `client_secret` | In-process client | Must survive unattended restart |
| `ClaudeConfig` / `CodexConfig` / `AntigravityConfig` | `api_key` | Child CLI env (or in-process handoff) | Must survive unattended restart |
| `VibeCloudRemoteAccessConfig` | `tunnel_token`, `instance_secret`, `session_secret` | `tunnel_token`: child `cloudflared` env; `instance_secret` / `session_secret`: in-process service & UI server | **Hard lockout boundary (§5.1):** must never enter a locked/paused state unattended |
| Model Hub runtime (`vibe/model_hub_runtime/`) | Source API keys in `credentials/<credential_ref>.json` | Model Hub runtime | Owner-approved Path 1: seal durable source keys on eligible hosts. Non-search keys still appear in the running engine’s private `0600` `config.yaml`; unlink it on confirmed stop (§7). |

### 1.3 Goals

1. Move plaintext runtime credentials out of `config.json` (and Model Hub engine credential files) into `avault`-backed custody, leaving only opaque references (`*_ref`, `*_generation`) and masked display values (`*_masked`) in config.
2. Reuse `avault` custody completely (same binary, master-key store, envelope crypto, resident agent, and Keychain authorization contract) with zero parallel cryptography in Python.
3. Strictly isolate Avibe system credentials from User Vault secrets across the three agreed layers (cryptographic AAD, physical storage, and config/API surface) so users never see or manage internal credentials in their Vault.
4. Store every credential field as its own independent envelope under structured groups so future splitting, rotation, multi-account IM, or per-platform cleanup never touches unrelated secrets.
5. Guarantee zero-bricking upgrades and automatic rollback safety: never migrate on the startup path or during the post-update rollback window; verify macOS unattended behavior empirically before migrating remote-access or unattended IM credentials.

### 1.4 Honest threat boundary and layer restraint

- **Protects against:** plaintext at rest in `config.json` and engine credential files; accidental `cat`/`grep`/diff/backup/transcript exposure; leakage into User Vault UI, `vibe vault list`, `$NAME` requests, `vibe data query`, or Agent grants.
- **Does not protect against:** a deliberately adversarial process running with full shell access under the same OS UID while the machine-rooted standard-tier store is unlocked (see `avault/docs/DESIGN.md` §3–4.1). Stronger isolation requires a separate OS service user or hardware-enforced per-binary ACLs, which are out of scope here.
- **Restraint rule:** Do **not** add extra security/isolation layers beyond the three layers in §3. Under a same-UID threat model, every additional mechanism must explicitly answer "who else does this stop?" before it is accepted.

---

## 2. Security & Architectural Model

### 2.1 Avibe Service as an `avault` principal

`avault` remains the sole holder of key material and the sole cryptography engine. Python's boundary depends on whose secret is handled:

- **User Vault secrets:** Python is an **orchestrator**. It stores metadata and sealed envelopes, passes blind boxes and envelopes to `avault`, and **never receives user secret plaintext**.
- **Avibe system credentials:** The Avibe runtime (`core/controller.py`, `vibe/ui_server.py`, `vibe/remote_access.py`) is an **authorized end-user (principal)** of its own system credentials — equivalent to a child process receiving an injected secret from `avault deliver run`.

This preserves `avault`'s custody boundary:

1. Python **never holds the master key**, **never performs cryptography**, and **never decrypts any User Vault secret**.
2. Plaintext system credentials live only transiently in the consuming process's memory, never touch `config.json`, never appear in `/api/config` responses, and are redacted from logs.
3. Credentials consumed solely by child subprocesses (such as `cloudflared`'s `TUNNEL_TOKEN` when migrated) prefer direct child env injection where practical so plaintext stays out of Python memory.

### 2.2 Complete custody reuse

System credentials reuse 100% of `avault`'s existing custody stack:

- Same binary resolved via `_resolve_avault_cli_path()` and updated automatically with Avibe via `ensure_avault_installed`.
- Same standard-tier machine master key (`--store auto`: macOS Keychain -> Linux TPM2 -> `0600` file + `mlock` floor).
- Same AES-256-GCM envelope encryption with a random per-secret DEK wrapped under the machine master key and zeroized in Rust.
- Same resident `avault agent` Unix socket (`vibe/avault_agent.py`) and one-time macOS Keychain authorization state (`vibe/avault_authorization.py`).

---

## 3. Grouping, Granularity, and Three-Layer Isolation

### 3.1 Fine-grained per-field modeling (no monolithic blobs)

Each credential field is sealed into its **own independent envelope** (unique random DEK, unique nonce, unique AAD). Credentials are never packed into a shared JSON blob. Rotating, deleting, or splitting a single platform or field never touches or re-encrypts any other credential.

### 3.2 Hierarchical key naming

Every system credential key follows a fixed, validated grammar:

```text
sys.<domain>.<provider>.<instance>.<field>
```

Allowed characters per segment: `[a-z0-9_-]+`, exactly 5 dot-separated segments, always starting with `sys.`.

| Group (`<domain>.<provider>`) | Instance | Key (`*_ref` value) |
| --- | --- | --- |
| `im.slack` | `default` | `sys.im.slack.default.bot_token`<br>`sys.im.slack.default.app_token`<br>`sys.im.slack.default.signing_secret` |
| `im.discord` | `default` | `sys.im.discord.default.bot_token` |
| `im.telegram` | `default` | `sys.im.telegram.default.bot_token`<br>`sys.im.telegram.default.webhook_secret_token` |
| `im.lark` | `default` | `sys.im.lark.default.app_secret` |
| `im.wechat` | `default` | `sys.im.wechat.default.bot_token` |
| `gateway.relay` | `default` | `sys.gateway.relay.default.workspace_token`<br>`sys.gateway.relay.default.client_secret` |
| `agent.claude` | `default` | `sys.agent.claude.default.api_key` |
| `agent.codex` | `default` | `sys.agent.codex.default.api_key` |
| `agent.antigravity` | `default` | `sys.agent.antigravity.default.api_key` |
| `remote.vibe_cloud` | `default` | `sys.remote.vibe_cloud.default.tunnel_token`<br>`sys.remote.vibe_cloud.default.instance_secret`<br>`sys.remote.vibe_cloud.default.session_secret` *(gated by §5.1)* |
| `model_hub.source` | `<credential_ref>` | `sys.model_hub.source.<credential_ref>.api_key` |

Future multi-account IM support (e.g., multiple Slack workspaces) replaces `default` with `<account_id>` with zero migration of existing keys.

### 3.3 Layer 1 — Cryptographic isolation (`avault` AAD domain separation)

User Vault envelopes in `avault-core` authenticate with `p1_aad` (`name || scheme || version_byte`) or `protected_record_aad` (`{"domain":"avault:protected-record:aad:v2",...}`).

System credential envelopes authenticate with a **distinct canonical JSON AAD**:

```json
{"domain":"avault:system-secret:aad:v1","key":"sys.im.slack.default.bot_token","scheme":"machine-aesgcm-v1","version":1}
```

Invariants enforced inside `avault`:

1. `system seal` and `system unseal` reject any key that does not match `sys.<domain>.<provider>.<instance>.<field>`.
2. `system unseal` authenticates **only** with `avault:system-secret:aad:v1` (no empty-AAD fallback, no P1 user AAD fallback).
3. User Vault delivery verbs (`deliver run`, `deliver fetch`, `deliver inject`, `sign`) never accept `avault:system-secret:aad:v1` envelopes.

Even if ciphertext bytes are copied between stores, AES-GCM authentication prevents cross-domain decryption.

### 3.4 Layer 2 — Physical storage isolation (outside `vault_secrets`)

System credential envelopes are **never** inserted into `vibe.db`'s `vault_secrets` table (`storage/models.py`). They live in a dedicated directory under the Vault state tree, with **generation-stamped immutable filenames**:

```text
~/.avibe/state/vault/system/
  im.slack/
    default.bot_token.<gen_hex>.envelope.json        (0600)
    default.app_token.<gen_hex>.envelope.json        (0600)
  model_hub.source/
    src_abc123.api_key.<gen_hex>.envelope.json       (0600)
  ...
```

Directory mode is `0700`; every file is `0600`, written atomically via `<name>.<pid>.<rand>.tmp` -> `fsync` -> `os.replace`, and **never mutated in place** once written.

Envelope file schema:

```json
{
  "schema_version": 1,
  "key": "sys.im.slack.default.bot_token",
  "generation": "9f3c2a1b4e8d7c6a",
  "envelope": {
    "v": 1,
    "domain": "system",
    "scheme": "machine-aesgcm-v1",
    "ciphertext": "<base64>",
    "nonce": "<base64>",
    "wrap_meta": "{\"v\":1,\"scheme\":\"machine-aesgcm-v1\",\"wrapped_dek\":\"...\",\"dek_nonce\":\"...\"}"
  },
  "updated_at": "2026-12-07T14:45:00Z"
}
```

**Why separate immutable per-secret files beat `vibe.db` rows:**

1. **Isolation by construction:** `storage/vault_service.py`, Web Vault pages, `vibe vault list`, `$NAME` requests, `vault_grants`, and `vibe data query` never touch this directory.
2. **Boot-order and recovery decoupling:** `main.py` calls `load_config()` before `prepare_sqlite_state()`, and `vibe/ui_server.py` / `vibe remote pair` run in separate processes that must stay functional even while `vibe.db` is under repair or disk-full refusal.
3. **Race-free cross-process replacement (§5.3):** Immutable generation-stamped files cannot be overwritten in place by a concurrent writer or unlinked prematurely by an older unpair transaction.

### 3.5 Layer 3 — `config.json` schema and zero-decrypt passive reads

For each migrated field `<field>` (e.g. `bot_token`), its dataclass adds three persisted sidecar fields:

- `<field>_ref: Optional[str] = None` — the `sys.*` key.
- `<field>_generation: Optional[str] = None` — opaque hex ID matching the active immutable envelope file (`<instance>.<field>.<generation>.envelope.json`).
- `<field>_masked: Optional[str] = None` — display-only masked hint (never raw plaintext).

**Critical compatibility invariants (`config/v2_config.py`, `vibe/api.py`):**

1. **Persisted-shape compatibility:** `V2Config.from_payload()` accepts legacy plaintext-only configs, migrated ref-only configs, and partially migrated configs.
2. **Zero-decrypt passive reads:** `V2Config.load()`, `/api/config`, `is_runtime_paired()`, `platform_has_credentials()`, `configured_platforms()`, and `setup_state()` **never invoke `avault` or decrypt**:
   - `VibeCloudRemoteAccessConfig.is_runtime_paired()` treats non-empty `instance_secret_ref` (with `instance_secret_generation`) **or** non-empty `instance_secret` as paired.
   - `platform_has_credentials(platform)` treats non-empty `<required_token>_ref` **or** non-empty `<required_token>` as configured so a temporarily unavailable Vault never bounces an existing installation back into setup.
   - `_agent_payload()` and `_project_secret_fields()` in `vibe/api.py` compute `has_<field>` from `bool(plaintext or ref)` and surface `<field>_masked`.
3. **Validation timing:** Format checks (`SlackConfig.validate()`, `DiscordConfig.validate()`, `TelegramConfig.validate()`) run on raw plaintext **at write time before sealing** and when legacy plaintext is still present; they accept empty plaintext when `<field>_ref` and `<field>_generation` are set and syntactically valid.

---

## 4. `avault` Custody Contract (Minimal Additive Surface)

Requires bumping `avault` past the pinned `0.1.14` (`AVAULT_SYSTEM_SECRETS_MIN_VERSION`, e.g. `0.1.15`). Both `avault/docs/DESIGN.md` and `avibe/docs/plans/avault-custody-core.md` must be updated in lockstep.

### 4.1 One-shot CLI verbs (stdin/stdout, never argv)

```text
avault [--store auto|keychain|tpm|file|file-passphrase] system seal --key <sys.*>
  stdin:  raw secret bytes (bounded by MAX_STDIN_SECRET_BYTES)
  stdout: JSON envelope object ("domain": "system", "key": "<sys.*>", ...)
  exit:   0 on success; 77 on keychain_authorization_required; 70 on other error

avault [--store auto|keychain|tpm|file|file-passphrase] system unseal --key <sys.*>
  stdin:  JSON envelope object
  stdout: raw plaintext bytes
  exit:   0 on success; 77 on keychain_authorization_required; 70 on other error
```

### 4.2 Resident `avault agent` socket RPCs (batched startup unseal)

To stay well within the **<= 10s total startup latency budget**, service startup performs **one single batched `system.unseal` call** over the resident `avault agent` Unix socket instead of spawning per-secret subprocesses:

- **`system.seal`**:
  - Request: `{"type": "system.seal", "key": "sys.im.slack.default.bot_token", "plaintext_b64": "<b64>"}`
  - Response: `{"ok": true, "result": {"key": "...", "envelope": {...}}}`
- **`system.unseal` (batched)**:
  - Request: `{"type": "system.unseal", "items": [{"key": "sys...", "envelope": {...}}, ...]}`
  - Response: `{"ok": true, "result": {"items": [{"key": "sys...", "ok": true, "plaintext_b64": "<b64>"}, {"key": "sys...", "ok": false, "code": "corrupt_envelope", "error": "..."}]}}`
  - **Per-item results** ensure one corrupt envelope never breaks unrelated platforms in the same batch.
  - Master-key-level failures (such as `keychain_authorization_required`) return frame-level `"ok": false, "code": "keychain_authorization_required"`.

### 4.3 Socket peer authorization

Because `core/controller.py`, `vibe/ui_server.py`, and `vibe remote pair` are separate processes under the same OS UID, `avault agent` keeps its existing kernel `authorize_same_uid_peer` check (`avault-store/src/lib.rs`) with no on-disk shared token file.

---

## 5. Phase 0 Gate, Post-Readiness Migration, and Serialized Transactions

### 5.1 Phase 0 Empirical Gate — Remote Access & Unattended macOS Proof (Mandatory Before Implementation Cutover)

Most operators reach their Avibe instance exclusively over Remote Access (`vibe_cloud`). If `tunnel_token`, `instance_secret`, or `session_secret` ever enters a paused state waiting on a macOS Keychain dialog (or fails in `outside_gui_session`), the user is **locked out** and cannot even see the UI prompt or click Authorize. Likewise, an overnight auto-update that pauses IM bots until a human clicks a button is an update failure.

Therefore, **whether and when macOS Keychain prompts must be measured, never assumed.**

**Observed macOS incident evidence (motivation for this gate):** A read-only audit of ~1 month of retained service logs on a real macOS installation (2026-11-09 through 2026-12-07) recorded three Keychain/session availability disruptions:
- **2026-11-07** and **2026-11-09**: two macOS login-session invalidation incidents (`outside_gui_session`), making Keychain inaccessible to background service processes until an interactive desktop restart.
- **2026-11-10**: one post-install Keychain authorization clearance (`avault_authorization` cleared only after an interactive desktop restart following an upgrade).
- Over the subsequent ~27 days of retained logs (2026-11-10 through 2026-12-07), zero further `avault_authorization_required` events occurred.

Those three real incidents prove that unattended Keychain unavailability is not merely theoretical: any credential required for remote reachability cannot rely on a Keychain-gated path without empirical proof.

Before implementing cutover for Remote Access or unattended IM credentials, run a real signed-binary test matrix on a **dedicated macOS test guest (never the owner's production Mac)** covering all six scenarios:

1. Fresh signed install
2. `vibe runtime prepare` updating `avault` to a new signed release
3. Avibe automatic update (full installer/updater path)
4. Machine reboot before desktop user login
5. Locked screen
6. `launchd` service start outside a GUI login session (`outside_gui_session`)

**Binding design gate from Phase 0 results:**

- **`remote.vibe_cloud` (`tunnel_token`, `instance_secret`, `session_secret`) is NEVER allowed to enter `paused_awaiting_vault`.**
- If Phase 0 shows **any** unattended scenario where the Keychain-backed store fails or requires interactive approval:
  - Remote Access credentials **must not depend on a Keychain-gated master key**. Either (a) system credentials use an unattended-guaranteed custody backing proven prompt-free across all 6 scenarios, or (b) `remote.vibe_cloud` remains **unmigrated** in this release and is documented plainly as "not migrated" until an unattended-safe backing exists.
- The same unattended auto-update bar applies to IM channels: an automatic update must not leave IM bots silent overnight.

**Measured Phase 0 results (2026-12-09 — isolated Tart macOS 15.7.7 Sequoia arm64 guest, official Developer ID signed & notarized `avault 0.1.14` and `0.1.15`, real `login.keychain-db`):**

| # | Scenario | Result | Empirical evidence |
| --- | --- | --- | --- |
| 1 | Fresh signed install (`0.1.15`, Aqua session) | **Pass (zero prompt)** | `system seal` / `unseal` exit `0`, master key stored in `login.keychain-db` (no `machine.key`), `unseal` `1.7 ms` |
| 2 | Signed upgrade (`0.1.14` → `0.1.15`, Aqua session) | **Pass (zero prompt)** | Same Developer ID Team ID reads `0.1.14` master key with identical fingerprint, `seal`/`unseal` exit `0`. Control 2b (ad-hoc → Developer ID `0.1.15`) accurately exited `77` |
| 3 | Avibe auto-update (`gen-1` → `gen-2` + resident `avault agent` restart, Aqua locked screen) | **Pass (zero prompt)** | Cold batched unseal of 6 credentials `621.8 ms`, warm `652.1 ms`, exact byte match, zero errors |
| 4 | Machine reboot before desktop user login (`autoLoginUser` removed, `who` shows no `console`) | **Fail (unreachable)** | `LaunchDaemon (System)` exit `70` (`item could not be found`); pre-login SSH (`Background`) exit `77` |
| 5 | Locked screen (`SACLockScreenImmediate`, `CGSSessionScreenIsLocked=Yes`) | **Conditional** | 5a default Keychain (`no-timeout`): exit `0`, zero prompt (including resident restart). 5b user-locked Keychain (`security lock-keychain`): exit `77`, recovers immediately on unlock |
| 6 | `launchd` outside GUI session (`Background` / `System`) | **Fail (unreachable)** | SSH (`Background`) exit `77`; `launchd user/501 Background` exit `77`; `LaunchDaemon (System)` exit `70` |

**Incus Linux regression proof (2026-12-09 — isolated Incus Linux arm64 container, sanitized 6 config + 4 Model Hub API-key + 2 OAuth + 3 Remote Access + 1 pre-upgrade User Vault secret, real `avault 0.1.14` → `0.1.15`):**

- `0.1.14` cold start `2.07 s` (no-op, zero `.bak`); rollback-window check before readiness leaves all plaintext untouched; post-readiness background migration seals all 6 config fields + 4 Model Hub API keys (10 envelopes), leaves 3 Remote Access + 2 OAuth untouched, strips `runtime-secrets.json` to `server_id` only, and cleans `config.yaml` on stop; `GET /api/vault/secrets` exposes zero `sys.*` items; `avault deliver` rejects system envelopes (`rc=70`); pre-upgrade `0.1.14` User Vault secret SHA-256 matches under `0.1.15`; migrated `systemctl restart` ready in `3.35 s` with 6-credential batched unseal in **`370.7 ms`** (`<= 10 s` budget); corrupted Slack envelope pauses only Slack (`needs_reentry`) and `POST /api/config` hot-recovers to `ok` without service restart.

**Binding decisions enacted from Phase 0:**

1. **`remote.vibe_cloud` (`tunnel_token`, `instance_secret`, `session_secret`) remains unmigrated in this release** (Scenarios 4, 5b, and 6 prove Keychain is unreachable outside a logged-in unlocked Aqua session; Remote Access must never lock the user out).
2. **Active IM, Agent, and Model Hub credentials enable automatic migration** on Linux, Windows, and **healthy Aqua GUI macOS sessions** (`api.macos_login_session_state() == "healthy"`). Default macOS installs (`vibe/login_autostart.py` `LimitLoadToSessionType = Aqua` and Desktop App) run inside Aqua; non-default headless/SSH/LaunchDaemon macOS processes skip automatic migration.
3. **Rollback boundary:** Automatic update rollback (during the pre-confirmation boot window) remains 100% safe because migration has not run yet. Manual downgrade *after* Model Hub migration back to pre-`#5080` builds (such as `3.2.12rc10`) is one-way for Model Hub API keys (`3.2.12rc10` already contains `#5051` for `config.json` `*_ref` reads, but predates `#5080`'s sealed Model Hub reader).

### 5.2 Migration Timing — Off the Startup Path & After Update Health Confirmation

Migration **never** runs inside `V2Config.load()`, **never** runs on the critical startup path, and **never** runs during a newly updated version's first boot before update health confirmation passes.

**Why:**

1. **Automatic update rollback safety:** Avibe's auto-updater rolls back automatically to the previous release if a new build fails health confirmation within the first few minutes. If first boot rewrote `config.json` to `*_ref`, the rolled-back older release would see empty tokens, breaking every IM channel and Remote Access with no human present to recover it.
2. **Startup latency budget:** Service boot stays fast (<= 10s total added startup time budget). On first boot after upgrade, the service starts immediately using existing plaintext with zero migration delay.

**Background migration lifecycle:**

1. Service starts normally with existing plaintext (or with a single batched `system.unseal` for already-migrated fields; log measured startup unseal duration).
2. Wait until **both** (a) service readiness is established **and** (b) post-update health confirmation has passed (past the automatic rollback window).
3. Launch an asynchronous background migration pass (only in the service instance-lock owner; idempotent no-op when zero plaintext fields remain):
   - **Preflight:** verify `avault >= AVAULT_SYSTEM_SECRETS_MIN_VERSION` (auto-updating `avault` via `ensure_avault_installed` if outdated) and run an in-memory `system.seal` -> `system.unseal` probe (`sys.internal.preflight.default.probe`, nothing written to disk). If preflight fails, log `plaintext_deferred` and exit silently — **never touch `config.json`**, retry on next cycle/restart.
   - **Per-field migration:** migrate each plaintext field through the exact same cross-process serialized transaction in §5.3.
   - **Hot switch:** subsystems continue running seamlessly with their active in-memory tokens and pick up the committed `*_ref` on subsequent reloads/restarts (or refresh in place).

### 5.3 Cross-Process Serialized Envelope + Config Transaction (Shared by Live Writes, Deletes, and Background Migration)

Locking only `update_config_fields()` leaves cross-process races (for example: unpair clears `*_ref`, concurrent pair writes a new envelope and commits `*_ref`, then the first unpair unlinks the newly committed envelope; or a failed write's rollback overwrites another writer's commit).

All mutations — **live setup/settings saves, `vibe remote pair`, unpair/delete, and background migration** — MUST use one shared protocol combining **immutable generation-stamped envelope files** with the **existing cross-process config write lock (`config.lock` used by `update_config_fields`)**:

#### Write / Replace / Background Migration (`put_and_commit`)
1. **Outside lock (no disk write yet):**
   - Validate raw plaintext format (e.g., `xoxb-` / `xapp-`).
   - Mint a fresh random `generation` (16 hex bytes).
   - Call `avault` `system.seal(key, plaintext)` and immediately verify with `system.unseal(key, envelope)` (`unsealed == plaintext`, constant-time compare), holding the verified envelope JSON in memory.
2. **Inside cross-process config write lock (`config.lock`):**
   - Re-read current `config.json` from disk.
   - **Stale-migration guard (background migration only):** verify the live field on disk still holds the exact plaintext snapshot captured before Step 1 (and has not been cleared, rotated, or migrated by a concurrent live writer). If it changed, skip this field cleanly without writing any file.
   - Record `<prev_gen>` currently referenced in `config.json` (if any).
   - Atomically publish the immutable envelope file `<instance>.<field>.<generation>.envelope.json` (mode `0600`, `tmp + fsync + os.replace`). Because both publication and Orphan GC hold `config.lock`, GC can never observe or delete an envelope before `config.json` commits its reference.
   - Atomically commit `{<field>: "", <field>_ref: key, <field>_generation: generation, <field>_masked: mask(plaintext)}` to `config.json`.
   - **On commit success (still holding lock):** leave the superseded `<prev_gen>` file untouched for the 10-minute reader grace window (reaped by Orphan GC below once unreferenced by `config.json`) so in-flight detached snapshot readers never hit `ENOENT` mid-rotation.
   - **On commit failure (still holding lock):** unlink **only** the newly published `<generation>` file — never touch `<prev_gen>`.

#### Delete / Unpair (`delete_and_commit`)
1. **Inside cross-process config write lock (`config.lock`):**
   - Re-read current `config.json` and capture `<prev_gen>`.
   - Atomically commit clearing `<field>`, `<field>_ref`, `<field>_generation`, and `<field>_masked` in `config.json`.
   - **Only after commit succeeds (still holding lock):** unlink **only** the exact `<prev_gen>` envelope file immediately so explicitly removed credentials do not linger on disk.

#### Reader Protocol (Detached Config Snapshots)
Because `V2Config.load()` returns detached snapshots across separate processes (`core/controller.py` vs `vibe/ui_server.py`), a reader resolving `(key, generation)` handles concurrent rotation or unpair without false `needs_reentry` errors:
1. Read `<instance>.<field>.<generation>.envelope.json` directly (no lock held during `avault` IPC).
2. If opening the file raises `FileNotFoundError`, reload the live field metadata from `config.json` (up to 2 bounded retries):
   - If the live config now references a newer `generation' != generation`, retry reading `generation'`.
   - If the live config cleared `*_ref` (concurrent unpair/delete), treat the credential as unset rather than `envelope_missing`.
   - Report `envelope_missing` / `needs_reentry` **only** when the file for the currently committed `generation` on disk is genuinely absent.

#### Orphan & Superseded Envelope GC
- Superseded `<prev_gen>` files from rotations and any orphaned `<generation>` files left by a crash between envelope publication and `config.json` replacement inside Step 2 are reaped by background maintenance under `config.lock`: remove any `.envelope.json` whose `mtime` exceeds the grace window (e.g. 10 minutes) and whose `generation` is not referenced by the live `config.json`. Because publication and commit occur within the same `config.lock` hold, a live writer paused in Step 1 has no file on disk to be prematurely deleted.

### 5.4 No plaintext rollback backup & one-way manual downgrade

- **Zero plaintext `.bak` files:** Migration does **not** create or retain a plaintext `config.json.pre-vault-migration.bak`. Keeping a copy of every original plaintext token next to `config.json` directly violates the goal of removing plaintext from the config directory.
- **Why no `.bak` is needed:**
  - Automatic update rollback happens *before* background migration runs, so rolled-back releases always see intact plaintext.
  - Mid-migration crashes are completely lossless under §5.3 (every state is either intact plaintext or a verified envelope + committed ref).
  - Manual downgrade *after* background migration has completed is explicitly **one-way** (stated in one line in release notes, matching Avibe's device-storage migration policy).
- **No two-release compatibility shell:** This feature ships completely in one release rather than splitting into a "read-compat only" release followed by a separate migration release.

---

## 6. Runtime Degradation, Minimal Health Model, and User Copy

### 6.1 Startup and runtime resilience invariants

1. **Web UI always boots:** Local workbench UI and Settings pages never depend on external IM tokens. Service startup never crash-loops on credential errors.
2. **Per-subsystem fault isolation:** Each IM platform, gateway, agent backend, and Model Hub source resolves only its own keys. One missing/corrupt envelope affects **only** that single integration; all other integrations and Web UI keep running.
3. **Auto-repair before bothering the user:** If the custody binary is missing or outdated, Avibe attempts silent automatic repair (`ensure_avault_installed`) first. Only if auto-repair fails does any user-facing notice appear (and per §5.1, Remote Access is never taken down behind it).
4. **Automatic hot recovery after macOS approval:** If any platform enters `needs_mac_approval`, its config/refs are never cleared. On Desktop App, the approval action triggers macOS's confirmation directly inside the app's GUI session (no Terminal required). Once approved, paused platforms resume automatically without restarting Avibe.
5. **Secret-free logs:** Structured logs record internal reason codes and `sys.*` key names only; never plaintext, base64 payloads, or ciphertext blobs.

### 6.2 Minimal external health model (3 states only)

User-facing surfaces (`/api/health`, Web, Desktop, iPhone) expose **only three states**:

1. **`ok`（正常）** — all active credentials ready (including silent `plaintext_deferred` before background migration completes, which goes to logs only).
2. **`needs_mac_approval`（等这台 Mac 确认一次）** — one or more integrations are waiting on a one-time macOS approval; lists only the affected platform IDs.
3. **`needs_reentry`（某个平台要重填）** — one or more specific integrations cannot read their stored credential and require re-entering the token; lists only the affected platform IDs.

Internal states (`plaintext_deferred`, exact error codes, per-key diagnostics) remain in structured logs only.

### 6.3 User-facing copy rules (Chinese authoritative, English paired; final approval by Owner)

**Copy rules:**
- **If the user does not need to take action, show nothing in the UI.**
- **Never mention internal components, crypto terms, CLI tools, or file paths** (no `avault`, `envelope` / `信封`, `AAD`, `vibe doctor`, or `~/.avibe/state/vault/`).
- Unified copy across Web, Desktop, and iPhone; shown **only on the affected platform's card** (no unnecessary global banners).

| Situation | UI visibility & placement | Copy (ZH authoritative / EN paired) |
| --- | --- | --- |
| Background migration deferred (e.g., component updating) | **None** (silent log only; auto-retries) | — |
| Custody dependency missing/outdated after auto-repair fails | Single concise notice on affected platform card(s) only | ZH: `本地加密组件异常，请重新安装或更新 Avibe 后重试。`<br>EN: `Local encryption component is unavailable. Reinstall or update Avibe and try again.` |
| One-time macOS approval needed (only if a platform is actually paused) | **Affected platform card only** — one sentence + one `[立即确认]` / `[Approve now]` button (Desktop triggers OS prompt directly) | ZH: `需要在运行 Avibe 的 Mac 上确认一次权限，确认后该平台会自动恢复连接。`<br>EN: `One-time permission on the Mac running Avibe is needed. This platform will reconnect automatically once approved.` |
| Unrecoverable master-key conflict or missing/corrupt platform credential | **Affected platform card only** — direct user to the only actionable fix | ZH: `这个平台的令牌读不出来了，请重新填写。`<br>EN: `Couldn't read this platform's token. Please enter it again.` |

*(Eliminated by design per §5.1: `outside_gui_session` Terminal instructions are not a UI state — unattended credentials must not rely on a Keychain prompt that cannot be shown.)*

---

## 7. Phased Delivery Plan, Rehearsal, and Acceptance Gates

Internally delivered as ordered PRs, shipped externally as **one complete post-3.2.12 release**:

### Phase 0 — Empirical macOS Keychain Proof (Pre-cutover gate)
- Execute the 6-scenario signed macOS test matrix (§5.1) on a dedicated macOS guest (never the owner's production Mac).
- Record exact pass/prompt outcomes and lock the decision on `remote.vibe_cloud` and unattended IM custody backing before writing migration code.

### Phase 1 — `avault` Custody Core (`avibe-bot/avault`)
- Implement `avault:system-secret:aad:v1` canonical AAD and strict 5-segment `sys.*` key validation in `avault-core`.
- Add `avault system seal --key` / `avault system unseal --key` CLI verbs and resident-agent `system.seal` / batched `system.unseal` RPCs (with per-item error results and exit 77 / `keychain_authorization_required` propagation).
- Unit tests proving cross-domain rejection (user ciphertext rejected by `system.unseal`; system ciphertext rejected by user `deliver`), wrong-key AAD rejection, and zeroized buffers.
- Update `avault/docs/DESIGN.md` and release `>= 0.1.15`.

### Phase 2 — `avibe` Store, Config Refs, and Live Write Paths (`avibe-bot/avibe`)
- Bump `AVAULT_SYSTEM_SECRETS_MIN_VERSION` and add `vibe/system_secrets.py` (`SystemSecretStore` implementing §5.3 generation-stamped immutable files + `config.lock` serialization + single batched startup `system.unseal`).
- Add `*_ref`, `*_generation`, and `*_masked` fields to all in-scope config sections in `config/v2_config.py`; update `is_runtime_paired()`, `platform_has_credentials()`, `validate()`, and `vibe/api.py` so passive reads never decrypt.
- Switch Web setup/settings, IM setup flows, and `vibe remote pair` (per Phase 0 gate) to write through `SystemSecretStore` without writing plaintext to `config.json`.
- Update `docs/plans/avault-custody-core.md`.

### Phase 3 — Background Migration, Degraded UX, and Model Hub Cutover (`avibe-bot/avibe`)
- Wire post-readiness / post-update-health-confirmation background migration (§5.2) + orphan GC + hot recovery.
- Implement the 3-state health projection (§6.2) and Owner-approved copy (§6.3) across Web / Desktop / iPhone.
- **Model Hub cutover (Owner-approved Path 1):**
  - On hosts eligible for live sealing, durable per-source API key records contain only metadata and the generation of `sys.model_hub.source.<credential_ref>.api_key`. The immutable envelopes live under `state/vault/system/model_hub.source/`, outside the User Vault. Legacy plaintext remains readable; the migration helper is for post-readiness, post-rollback-window use. macOS remains gated on Phase 0.
  - Each engine start generates new management and gateway credentials. Only the installation’s public `server_id` persists in `runtime-secrets.json`; the supervisor keeps the launch credentials in memory for reload.
  - **Running-engine exception:** CLIProxyAPI v8.1.12 (`1c0d1cd5`, `internal/config/config_file.go`, `internal/api/handlers/management/config_basic.go`) locks a regular config file. `PutConfigYAML` writes the submitted configuration to disk and reloads it. There is no `${ENV_VAR}` expansion or memory-only handoff. Non-search provider keys therefore remain in the private `0600` `instance_dir/config.yaml` during operation; search keys are not rendered. Confirmed stop or orphan reap removes the config, and the next start renders it afresh. An unconfirmed survivor keeps its config. Release notes must retain this exception until a separate engine-side change removes the disk requirement.

### Backend implementation notes (config credentials)

- The service's joined maintenance worker checks its lifetime lock and published readiness, then checks the restart supervisor's result. The supervisor writes its pending record before launch and its success only after the replacement service passes readiness and is claimed. An update notification is not health confirmation. The current supervisor reports failed restarts rather than reinstalling an older release; no timer is used to infer a successful update.
- Each eligible field goes through the verified generation transaction. A strict config read defers rather than creating a plaintext recovery backup. The worker also collects retired config generations after ten minutes. It does not delete unrelated backups, migrate Model Hub sources or migrate Remote Access. Automatic sealing on macOS remains disabled. Where the managed binary pin is below the system-credential minimum, no incompatible download is attempted.
- `/api/health` reads `system_credentials` from the controller's internal health response; `/health` stays a cheap Web liveness check. Only enabled IM transports actually paused by a failed read are named. If both actions are needed, approval is shown first, then remaining re-entry once the controller retries. Clearing the shared approval requirement wakes recovery on the next controller cleanup sweep; the saved platform roster is never edited by a pause.
- A Gemini-key inventory follows the immutable key generation (including when a detached reader follows a rotation) and the connection settings. A stale-checked migration of the same plaintext key binds that exact generation and endpoint to the original account fingerprint, so existing ACP turns can keep publishing without a restart. Replacing the key drops this binding.

### Verification, Rehearsal, and Merge Gates
1. **Installer-level rehearsal BEFORE final review:** Run full install, upgrade, automatic rollback simulation, reboot, and all 6 macOS scenarios on a signed macOS guest (not the owner's Mac), plus Linux local Incus upgrade regression.
2. **Measured startup latency:** Report actual before/after startup time for single batched `system.unseal`, proving compliance with the <= 10s total startup budget.
3. **Automated test invariants:**
   - Persisted-shape fixtures for released plaintext `config.json` shapes across all in-scope areas.
   - Post-migration test asserting **zero plaintext values survive** in `config.json`, **zero plaintext `.bak` files** exist in `~/.avibe/config/`, and (for the Model Hub PR) **zero provider API keys survive in plaintext** in migrated credential records and the rendered config is absent after confirmed stop (not while the engine is running).
   - Cross-process concurrency tests for §5.3: unpair vs concurrent pair, commit failure rollback vs concurrent writer, background migration vs concurrent live edit, GC running while a writer is paused between seal and lock acquisition (cannot delete an unpublished envelope or cause a dangling ref), and detached snapshot reader encountering concurrent rotation or unpair (reloads live generation / unset state without falsely flagging `needs_reentry`).
   - Automatic rollback window test: confirm migration does not fire before health confirmation completes.
   - Fault-injection tests: auto-repair on missing/old `avault`, corrupt single envelope isolating only one platform, and hot recovery after macOS approval.
   - Strict isolation tests: system secrets never appear in `get_vault_secrets()`, `vibe vault list`, `vault_secrets` table, `vibe data query`, or Agent grant flows.
4. **Release sign-off:** Credential-boundary merges require Product go + Owner walkthrough on his own instance after signed-guest rehearsal is clean.
