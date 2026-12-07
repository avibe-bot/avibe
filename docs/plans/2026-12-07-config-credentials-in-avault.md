# System Credentials in Avibe Vault (`config.json` Migration)

**Status:** Proposed design (ready for implementation slicing)  
**Related:** `avibe-bot/avibe#4696`, `avault/docs/DESIGN.md`, `docs/plans/avault-custody-core.md`, `docs/plans/config-cross-process-write-serialization.md`  
**Repositories:** `avibe-bot/avault` (custody contract), `avibe-bot/avibe` (store, config, migration, degraded UX)

---

## 1. Problem, Scope, and Non-Goals

Avibe currently persists runtime credentials as plaintext in `~/.avibe/config/config.json` (mode `0600`, written via `V2Config.save` / `update_config_fields` in `config/v2_config.py`). Because Agent Sessions run shell commands as the same OS user as the Avibe service, a single `cat` or `grep` against `config.json` exposes every token, and plaintext values leak into config backups, diffs, and diagnostic copies.

### 1.1 Secret-bearing fields in scope (V2 config schema)

| Config section (`config/v2_config.py`) | Secret fields | Consumer mode |
| --- | --- | --- |
| `SlackConfig` | `bot_token`, `app_token`, `signing_secret` | In-process SDK |
| `DiscordConfig` | `bot_token` | In-process SDK |
| `TelegramConfig` | `bot_token`, `webhook_secret_token` | In-process SDK |
| `LarkConfig` | `app_secret` | In-process SDK |
| `WeChatConfig` | `bot_token` | In-process SDK |
| `GatewayConfig` | `workspace_token`, `client_secret` | In-process client |
| `ClaudeConfig` / `CodexConfig` / `AntigravityConfig` | `api_key` | Child CLI env (or in-process auth handoff) |
| `VibeCloudRemoteAccessConfig` | `tunnel_token`, `instance_secret`, `session_secret` | `tunnel_token`: child `cloudflared` env; `instance_secret` / `session_secret`: in-process service & UI server |

### 1.2 Goals

1. Remove all plaintext credentials above from `config.json`, keeping only opaque Vault references and masked display values (mirroring `ModelHubSourceConfig.credential_ref` / `masked_credential`).
2. Reuse `avault` custody completely (same binary, master-key store, envelope crypto, resident agent, and Keychain authorization contract) with zero parallel crypto implementation in Python.
3. Isolate Avibe system credentials strictly from user Vault secrets across cryptography, storage, UI, CLI, and Agent grant surfaces. Users never see or manage Avibe internal credentials inside their Vault.
4. Store credentials at fine-grained per-field granularity under structured groups so future splitting, rotation, multi-account IM, or per-platform cleanup requires no re-packing or re-encryption of unrelated secrets.
5. Guarantee zero-bricking upgrades for existing installations: preflight before migrating, atomic round-trip verification per field, fault-isolated runtime degradation, automatic hot recovery after authorization, and actionable user guidance for every failure mode.

### 1.3 Threat boundary and explicit non-goals

- **Protects against:** plaintext at rest in `config.json`; accidental `cat`/`grep`/diff/backup/transcript exposure; cross-contamination with User Vault listings, `$NAME` requests, `vibe data query`, or Agent grants.
- **Does not protect against:** a deliberately adversarial process running with full shell access under the same OS UID when the machine-rooted standard-tier store is unlocked (see `avault/docs/DESIGN.md` §3–4.1). Stronger isolation requires a separate OS service user or hardware-enforced per-binary ACLs, which are out of scope here.
- **Deferred follow-ups:** migrating `vibe/model_hub_runtime/state.py` engine credential files into the same `sys.model_hub.*` namespace is intentionally kept out of the initial cut to bound blast radius, though the key namespace reserves `sys.model_hub.<source_id>.api_key` for it.

---

## 2. Security & Architectural Model

### 2.1 Avibe Service as an `avault` principal

`avault` is the sole holder of key material and the sole cryptography engine. Python's role depends on whose secret is being handled:

- **User Vault secrets:** Python is an **orchestrator**. It stores metadata and sealed envelopes, passes blind boxes and envelopes to `avault`, and **never receives user secret plaintext**.
- **Avibe system credentials:** The Avibe runtime (`core/controller.py`, `vibe/ui_server.py`, `vibe/remote_access.py`) is an **authorized end-user (principal)** of those credentials — analogous to a child process receiving an injected secret from `avault deliver run`.

Allowing `avault` to unseal **system-scoped** envelopes for Avibe does not weaken the custody boundary:

1. Python still **never holds the master key**, **never performs encryption/decryption**, and **never decrypts any User Vault secret**.
2. Plaintext system tokens are held only in the consuming process's memory for the active client/request, never written back to disk, never emitted in `/api/config` responses, and redacted from logs.
3. Credentials consumed solely by a child subprocess (notably `cloudflared`'s `TUNNEL_TOKEN`, `vibe/remote_access.py`) can continue to use direct child-process environment injection (`avault deliver run` or an equivalent system-scoped env runner) when practical so plaintext does not even enter Python memory.

### 2.2 Complete custody reuse

System credentials reuse 100% of `avault`'s existing custody stack:

- Same binary resolved via `_resolve_avault_cli_path()` and managed by `vibe runtime prepare` / `ensure_avault_installed`.
- Same standard-tier machine master key (`--store auto`: macOS Keychain -> Linux TPM2 -> `0600` file + `mlock` floor).
- Same AES-256-GCM envelope encryption with a random per-secret DEK wrapped under the machine master key, zeroized in Rust.
- Same resident `avault agent` Unix socket lifecycle (`vibe/avault_agent.py`) and one-time macOS Keychain authorization state (`vibe/avault_authorization.py`).

---

## 3. Grouping, Granularity, and Three-Layer Isolation

### 3.1 Fine-grained per-field modeling (no monolithic blobs)

Each credential field is sealed into its **own independent envelope** (unique random DEK, unique nonce, unique AAD). Credentials are never packed into a shared JSON blob. Rotating, deleting, or splitting a single platform or field never touches or re-encrypts any other credential.

### 3.2 Hierarchical key naming

Every system credential key follows a fixed, validated grammar:

```text
sys.<domain>.<provider>.<instance>.<field>
```

Allowed characters per segment: `[a-z0-9_-]+`, max 5 segments, always starting with `sys.`.

| Group (`<domain>.<provider>`) | Instance | Key (`*_ref` value in `config.json`) |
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
| `remote.vibe_cloud` | `default` | `sys.remote.vibe_cloud.default.tunnel_token`<br>`sys.remote.vibe_cloud.default.instance_secret`<br>`sys.remote.vibe_cloud.default.session_secret` |
| *(reserved)* `model_hub.source` | `<source_id>` | `sys.model_hub.source.<source_id>.api_key` |

Future multi-account IM support (e.g., multiple Slack workspaces) simply replaces `default` with `<account_id>` with zero migration of existing keys.

### 3.3 Layer 1 — Cryptographic isolation (`avault` AAD domain separation)

User Vault envelopes in `avault-core` authenticate with either:
- `p1_aad`: `name || scheme || version_byte` (standard tier), or
- `protected_record_aad`: `{"domain":"avault:protected-record:aad:v2",...}` (protected tier).

System credential envelopes authenticate with a **distinct, non-overlapping canonical JSON AAD**:

```json
{"domain":"avault:system-secret:aad:v1","key":"sys.im.slack.default.bot_token","scheme":"machine-aesgcm-v1","version":1}
```

Invariants enforced inside `avault`:

1. `system seal` and `system unseal` reject any key that does not match the `sys.<domain>.<provider>.<instance>.<field>` grammar.
2. `system unseal` authenticates **only** with `avault:system-secret:aad:v1` (no legacy empty-AAD fallback, no P1 user AAD fallback).
3. User Vault delivery commands (`deliver run`, `deliver fetch`, `deliver inject`, `sign`) never accept `avault:system-secret:aad:v1` envelopes.

Even if raw ciphertext bytes are copied between the two stores, AES-GCM authentication mathematically prevents cross-domain decryption.

### 3.4 Layer 2 — Physical storage isolation (outside `vault_secrets`)

System credential envelopes are **never** inserted into `vibe.db`'s `vault_secrets` table (`storage/models.py`). Instead, Avibe stores them in a dedicated directory under the existing Vault state tree:

```text
~/.avibe/state/vault/system/
  im.slack/
    default.bot_token.envelope.json        (0600)
    default.app_token.envelope.json        (0600)
    default.signing_secret.envelope.json   (0600)
  remote.vibe_cloud/
    default.tunnel_token.envelope.json     (0600)
    default.instance_secret.envelope.json  (0600)
    default.session_secret.envelope.json   (0600)
  ...
```

Directory mode is `0700`; every envelope file is `0600` and written atomically via `<name>.<pid>.<rand>.tmp` -> `fsync` -> `os.replace`.

Each envelope file stores:

```json
{
  "schema_version": 1,
  "key": "sys.im.slack.default.bot_token",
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

**Why separate per-secret files beat storing system rows in `vibe.db`:**

1. **Isolation by construction:** `storage/vault_service.py`, Web Vault pages, `vibe vault list`, `$NAME` dynamic ask, `vault_grants`, and `vibe data query` never read this directory. A forgotten `WHERE` clause cannot leak system credentials into User Vault UI or Agent listings.
2. **Boot-order and disaster-recovery decoupling:** In `main.py`, `load_config()` runs **before** `prepare_sqlite_state()`. Moreover, `vibe/ui_server.py` and `vibe remote pair` run in separate processes and may need `session_secret`/`instance_secret` even while `vibe.db` is under repair or refused for disk-full protection.
3. **Zero cross-process write contention:** Updating `im.slack/default.bot_token` from the Web UI never locks or races with `vibe remote pair` updating `remote.vibe_cloud/default.tunnel_token`.
4. **Trivial per-field health inspection and cleanup:** Missing or corrupt envelope files can be diagnosed per group/field without decrypting anything, and unpairing or removing a platform deletes only its files.

### 3.5 Layer 3 — `config.json` schema and passive reader invariants

For each secret field `<field>` (e.g. `bot_token`), its dataclass gains two persisted sidecar fields:

- `<field>_ref: Optional[str] = None` — the `sys.*` key when sealed in Vault.
- `<field>_masked: Optional[str] = None` — display-only masked hint (e.g., `xoxb-****7a9c`, or `****` for short values <= 8 chars; never more than prefix + last 4 chars for recognized prefixes, or last 4 chars only, and empty string when unset).

**Critical compatibility invariants for `config/v2_config.py` and `vibe/api.py`:**

1. **Persisted-shape compatibility:** `V2Config.from_payload()` accepts legacy plaintext-only configs, migrated ref-only configs, and mixed configs (during partial migration). On mixed configs for the same field, non-empty plaintext takes precedence until migration clears it, or explicit write replaces both.
2. **Zero-decrypt passive reads:** Calling `V2Config.load()`, `/api/config`, `is_runtime_paired()`, `platform_has_credentials()`, `configured_platforms()`, or `setup_state()` **must never invoke `avault` or decrypt**.
   - `VibeCloudRemoteAccessConfig.is_runtime_paired()` treats non-empty `instance_secret_ref` **or** non-empty `instance_secret` (alongside `backend_url` and `instance_id`) as paired.
   - `platform_has_credentials(platform)` treats non-empty `<required_token>_ref` **or** non-empty `<required_token>` as configured so a temporarily locked Vault never bounces an existing installation back to the setup wizard.
   - `_agent_payload()` and `_project_secret_fields()` in `vibe/api.py` compute `has_<field>` from `bool(plaintext or ref)` and surface `<field>_masked` (never returning plaintext when `include_secrets=False`).
3. **Validation timing:** Format checks (`SlackConfig.validate()` checking `xoxb-`/`xapp-`, `DiscordConfig.validate()`, `TelegramConfig.validate()`) validate raw plaintext **on write before sealing** and when legacy plaintext is still present; they must allow empty plaintext when `<field>_ref` is set and syntactically valid (`sys.*`).

---

## 4. `avault` Custody Contract (Minimal Additive Surface)

Requires bumping `avault` past the current pinned `0.1.14` (`AVAULT_SYSTEM_SECRETS_MIN_VERSION`, e.g. `0.1.15`). Both `avault/docs/DESIGN.md` and `avibe/docs/plans/avault-custody-core.md` must be updated in lockstep with the contract below.

### 4.1 One-shot CLI verbs (stdin/stdout, never argv)

```text
avault [--store auto|keychain|tpm|file|file-passphrase] system seal --key <sys.*>
  stdin:  raw UTF-8/binary secret bytes (bounded by MAX_STDIN_SECRET_BYTES)
  stdout: JSON envelope object (with "domain": "system", "key": "<sys.*>", ...)
  exit:   0 on success; 77 on keychain_authorization_required; 70 on other error

avault [--store auto|keychain|tpm|file|file-passphrase] system unseal --key <sys.*>
  stdin:  JSON envelope object
  stdout: raw plaintext bytes
  exit:   0 on success; 77 on keychain_authorization_required; 70 on other error
```

### 4.2 Resident `avault agent` socket RPCs

Used by the Avibe service and UI server to avoid spawning one subprocess per secret during startup and config reload:

- **`system.seal`**:
  - Request: `{"type": "system.seal", "key": "sys.im.slack.default.bot_token", "plaintext_b64": "<b64>"}`
  - Response: `{"ok": true, "result": {"key": "...", "envelope": {...}}}`
- **`system.unseal` (batched)**:
  - Request: `{"type": "system.unseal", "items": [{"key": "sys...", "envelope": {...}}, ...]}`
  - Response: `{"ok": true, "result": {"items": [{"key": "sys...", "ok": true, "plaintext_b64": "<b64>"}, {"key": "sys...", "ok": false, "code": "corrupt_envelope", "error": "..."}]}}`
  - **Per-item error reporting** is required so one corrupted envelope file never fails the entire batch and breaks unrelated platforms.
  - Master-key-level failures (e.g. `keychain_authorization_required`) still fail the frame with `"ok": false, "code": "keychain_authorization_required"` so the caller enters global locked-vault handling cleanly.

### 4.3 Socket peer authorization

Because `core/controller.py`, `vibe/ui_server.py`, and `vibe remote pair` run as separate processes under the same OS user, `avault agent` retains its existing kernel peer-credential check (`authorize_same_uid_peer` in `avault-store/src/lib.rs`). No shared on-disk token file is added (consistent with `avault-store`'s explicit rule against shared socket tokens). If Avibe later runs the service under a dedicated OS user, `authorize_same_uid_peer` automatically enforces OS-level process isolation without changing the wire protocol.

---

## 5. Zero-Bricking Migration and Write Flows

### 5.1 Where and when migration runs

- **Never** inside passive `V2Config.load()`, CLI inspection commands, or UI read handlers.
- Executed **only** by the service startup owner in `main.py` **after** `acquire_service_instance_lock()` and `setup_logging()`, and **before** platform/tunnel connectors start.
- Completely idempotent: running migration on an already-migrated config is a fast no-op (zero `avault` calls).

### 5.2 Four-stage idempotent migration state machine

1. **Preflight (non-destructive)**
   - Scan loaded config for any non-empty plaintext secret field. If none exist, exit immediately (`state = "clean"`).
   - Verify `avault` binary exists and `_probe_avault_version(path) >= AVAULT_SYSTEM_SECRETS_MIN_VERSION`.
   - Run an **in-memory round-trip probe** (`system.seal` + `system.unseal` with a synthetic key `sys.internal.preflight.default.probe` and random nonce; nothing written to disk).
   - **If any preflight step fails** (missing binary, old version, `keychain_authorization_required`, `outside_gui_session`, store mismatch, I/O error):
     - **Abort migration without touching `config.json` or writing any envelope file.**
     - Record structured migration status (`deferred`, reason code) in memory / runtime health state.
     - **Continue starting Avibe normally using the existing plaintext values.** Migration retries automatically on the next startup.

2. **One-time pre-migration backup**
   - Before modifying `config.json` for the first time, if `~/.avibe/config/config.json.pre-vault-migration.bak` does not already exist, atomically copy the original `config.json` to that path with mode `0600`.
   - Never overwrite an existing `.pre-vault-migration.bak` on retry so the original pre-upgrade snapshot is preserved.

3. **Per-field seal, verify, and atomic write**
   - For each non-empty plaintext field:
     1. Call `avault` (`system.seal`) for its `sys.*` key.
     2. Immediately call `avault` (`system.unseal`) on the returned envelope and verify `unsealed_bytes == original_plaintext_bytes` (constant-time compare).
     3. Atomically write `~/.avibe/state/vault/system/<group>/<instance>.<field>.envelope.json` (mode `0600`, `fsync` + `os.replace`).
     4. Stage `{<field>: "" (or None), <field>_ref: key, <field>_masked: mask(plaintext)}` into the pending config patch.
   - If an individual field fails (e.g., transient I/O error), log the sanitized key name + error code and omit that field from the patch — other verified fields still succeed cleanly, and the failed field stays plaintext for next retry.

4. **Atomic config rewrite**
   - Commit the staged patch via `update_config_fields()` (under the cross-process config file lock) so concurrent non-secret edits are never lost.
   - Only fields whose envelope files were verified and persisted in Step 3 have their plaintext cleared.

### 5.3 Crash and rollback safety matrix

| Crash point | On-disk state | Behavior on next restart |
| --- | --- | --- |
| During Preflight | `config.json` untouched; no envelope files | Retries preflight; falls back to plaintext if still unavailable |
| After writing envelope file, before Step 4 commit | Envelope file exists; `config.json` still holds plaintext | Re-seals & atomically replaces envelope file, then commits Step 4 (idempotent, zero loss) |
| After Step 4 commit | Envelope file exists; `config.json` holds `*_ref` + `*_masked` | Normal Vault-backed resolution |
| User downgrades to older Avibe release | Older Avibe ignores unknown `*_ref` keys and sees empty plaintext | Does not crash; operator can restore `config.json.pre-vault-migration.bak` if intentionally rolling back across the feature boundary. Release notes document this clearly. |

### 5.4 Live write paths (Web Settings, IM setup, `vibe remote pair`, OAuth/QR login)

All mutation paths that store or rotate a secret field go through a single shared helper `SystemSecretStore.put_and_patch(...)`:

1. Validate plaintext format (e.g., `xoxb-` prefix) **before** sealing.
2. Seal via `avault` and round-trip verify.
3. Write new envelope atomically (`0600`) to `~/.avibe/state/vault/system/...` (keeping a brief in-memory rollback handle if replacing an existing file).
4. Commit `*_ref` + `*_masked` (and clear any legacy plaintext) via `update_config_fields()`.
   - If `config.json` commit fails, restore the previous envelope (or delete newly created orphan envelope) so config and store never diverge.
   - Plaintext **never** touches `config.json` on any new setup, settings edit, or pairing flow.
5. On explicit secret removal / unpairing: commit clearing `*_ref` + `*_masked` in `config.json` first, then unlink the corresponding envelope file (so a crash mid-delete never leaves a dangling ref).
6. If `avault` is unavailable during a brand-new write on an unmigrated/degraded install: fail closed with the structured error code and user guidance below rather than silently regressing back to writing plaintext (unless an explicit operator flag or pre-migration compatibility mode is active — see §6.3).

---

## 6. Runtime Degradation, Fault Isolation, and User Guidance

### 6.1 Startup and runtime resilience invariants

1. **Avibe Web UI always starts:** Local workbench UI, health endpoints, and Settings/Dependencies pages do not require external IM tokens or remote tunnel secrets. Even if `avault` is completely unreadable, the service **must not crash-loop or exit**.
2. **Per-subsystem fault isolation:** Each IM platform, gateway client, agent backend, and remote-access connector resolves only its own keys. A missing or corrupt Slack envelope transitions **only Slack** to `degraded (needs_reconfig)`; Discord, Telegram, Feishu/Lark, WeChat, Vibe Cloud, and Web UI continue operating normally.
3. **Locked Vault state + automatic hot recovery:**
   - When `system.unseal` returns `keychain_authorization_required` (exit 77 or resident-agent error code):
     - Record the shared state via `avault_authorization.record_authorization_required()` (reusing existing `~/.avibe/state/avault_authorization.json`).
     - Dependent IM platforms and remote-access tunnel enter `paused_awaiting_vault`. **Never clear `*_ref`, `*_masked`, or pairing metadata.**
   - When the user later completes authorization (via Web UI "Authorize avault" action or terminal `avault key authorize`), `avault_authorization` clears the record and notifies the controller (or a lightweight watcher detects `authorization_required() == False` / successful probe), which **automatically unseals and starts all `paused_awaiting_vault` subsystems in-place without requiring a service restart**.
4. **No secret leakage in errors or logs:** Error details and `vibe doctor` output include only stable error codes, `sys.*` key names, and sanitized `avault` stderr (`_avault_detail`), never plaintext, base64 payloads, or ciphertext blobs.

### 6.2 Structured health model

Expose a read-only `system_secrets` block in runtime status / `/api/health` (and `vibe status` / `vibe doctor`):

```json
{
  "status": "ready | plaintext_deferred | vault_locked | avault_unavailable | partially_degraded",
  "migration": {
    "pending_plaintext_count": 0,
    "last_attempt_at": "2026-12-07T14:45:00Z",
    "deferred_reason": null
  },
  "locked_reason": null,
  "degraded_items": [
    {
      "group": "im.slack",
      "key": "sys.im.slack.default.bot_token",
      "code": "envelope_missing",
      "affected_surface": "slack"
    }
  ]
}
```

### 6.3 Error codes, fallback behavior, and user guidance copy

| Failure code | When it happens | Runtime fallback | User guidance copy (EN / ZH) |
| --- | --- | --- | --- |
| `migration_deferred_avault_unavailable` | First upgrade: `avault` missing or `< MIN_VERSION`, config still plaintext | **Skip migration; keep running normally on plaintext.** Retry next start. | **Settings · Dependencies notice:**<br>EN: `Platform credentials are still stored in config.json. Update avault to enable encrypted storage automatically.` + `[Update avault]` (`vibe runtime prepare`)<br>ZH: `当前平台凭据仍以明文保存在 config.json 中。更新 avault 后将自动启用加密托管。` + `[更新 avault]` |
| `avault_unavailable` | Post-migration: `avault` missing or `< MIN_VERSION` when unsealing `*_ref` | Web UI starts normally; dependent IM platforms & remote tunnel pause (`paused_awaiting_vault`). Config untouched. | **Top banner (actionable):**<br>EN: `avault is missing or outdated. External chat channels and remote access are paused (your settings are intact). Repair avault to resume.` + `[Repair avault]` (`vibe runtime prepare --repair-avault`)<br>ZH: `加密组件 avault 缺失或版本过旧，已暂停外部聊天通道与远程访问（配置未丢失）。修复依赖后将自动恢复。` + `[修复依赖]` |
| `keychain_authorization_required` (GUI session) | macOS Keychain needs one-time approval for newly installed/re-signed `avault` | Web UI starts normally; dependent channels pause (`paused_awaiting_vault`); auto-resumes as soon as authorized. | **Top banner + Settings card:**<br>EN: `macOS Keychain needs a one-time approval so Avibe can unlock encrypted platform credentials. Channels will resume automatically once approved.` + `[Authorize now]` (or run `avault key authorize`)<br>ZH: `升级后 macOS 钥匙串需要你确认一次信任，以读取已加密的平台凭据。完成后所有通道会自动恢复。` + `[立即授权]` |
| `outside_gui_session` | macOS Keychain needs approval while service runs over SSH / headless `launchd` / locked screen | Same paused state; **no interactive button that would hang**, no retry loop. | **Status notice (CLI & Web):**<br>EN: `Avibe is running outside a macOS desktop session and cannot show the Keychain prompt. Open Terminal on the Mac desktop and run: avault key authorize. Channels will resume automatically.`<br>ZH: `当前服务运行在无桌面会话中，无法弹出钥匙串确认框。请在运行 Avibe 的 Mac 桌面打开终端执行：avault key authorize，完成后服务将自动恢复。` |
| `master_key_conflict` | `avault` `--store auto` detects mismatched file key vs Keychain/TPM key, or unreadable key store | Web UI starts normally; dependent channels pause. **Never overwrite or regenerate the master key automatically.** | **Alert banner:**<br>EN: `Avibe detected a conflict between local Vault master keys and paused encrypted credentials to prevent data loss. Run "vibe doctor" to inspect; do not delete ~/.avibe/state/vault/.`<br>ZH: `检测到本地加密主密钥存在冲突，为防止凭据丢失已暂停加载。请运行 vibe doctor 查看详情，切勿手动删除 ~/.avibe/state/vault/。` |
| `envelope_missing` / `envelope_corrupt` | Single envelope file deleted, truncated, or fails AEAD/AAD verification | **Only that platform/module** enters `needs_reconfig`; all other platforms and Web UI stay online. | **Per-platform Settings card:**<br>EN: `Encrypted credential for this integration is missing or damaged. Re-enter and save the token to reconnect (other integrations are unaffected).`<br>ZH: `该平台的加密凭据已丢失或损坏，请重新输入并保存凭据以恢复连接（不影响其他平台）。` |

---

## 7. Phased Delivery Plan and Acceptance Gates

### Phase 1 — `avault` custody core (`avibe-bot/avault`)
- Implement `avault:system-secret:aad:v1` canonical AAD and strict `sys.*` key validation in `avault-core`.
- Add `avault system seal --key` / `avault system unseal --key` CLI verbs and resident-agent `system.seal` / batched `system.unseal` RPCs (with per-item error results and exit 77 / `keychain_authorization_required` propagation).
- Unit tests proving cross-domain rejection (user ciphertext rejected by `system.unseal`; system ciphertext rejected by user `deliver`), wrong-key AAD rejection, and zeroized buffers.
- Update `avault/docs/DESIGN.md` and cut release `>= 0.1.15`.

### Phase 2 — `avibe` store, config refs, and write paths (`avibe-bot/avibe`)
- Bump `AVAULT_SYSTEM_SECRETS_MIN_VERSION` and add `vibe/system_secrets.py` (`SystemSecretStore` for atomic per-field files under `~/.avibe/state/vault/system/` + batched resolution client).
- Add `*_ref` and `*_masked` fields to all 8 config sections in `config/v2_config.py`; update `is_runtime_paired()`, `platform_has_credentials()`, `validate()`, and `vibe/api.py` projections so passive reads never decrypt.
- Switch Web setup/settings, IM setup flows, and `vibe remote pair` to write through `SystemSecretStore` (plaintext never written to `config.json`).
- Update `docs/plans/avault-custody-core.md`.

### Phase 3 — `avibe` idempotent migration, degraded UX, and verification (`avibe-bot/avibe`)
- Wire startup preflight + per-field round-trip migration + `.pre-vault-migration.bak` into `main.py` under the service instance lock.
- Wire per-subsystem fault isolation, `paused_awaiting_vault`, hot recovery on authorization completion, `/api/health` `system_secrets` projection, and Web UI / CLI banners & copy.
- Verification gates:
  - Persisted-shape load fixtures covering released `config.json` shapes with plaintext for all 8 areas.
  - Migration test asserting **zero plaintext values survive** in `config.json` after migration, while every subsystem resolves identical original bytes.
  - Fault-injection tests: missing/old `avault`, simulated exit-77 `keychain_authorization_required` (both GUI and `outside_gui_session`), crash between envelope write and config commit, corrupt single envelope isolating only one IM platform, and hot recovery after authorization clears.
  - Isolation tests: system secrets never appear in `get_vault_secrets()`, `vibe vault list`, `vault_secrets` SQLite table, `vibe data query`, or Agent grant flows.
  - Local Incus upgrade regression exercising an existing plaintext-configured installation upgrading in place and restarting unattended with all IM platforms and remote access online.
