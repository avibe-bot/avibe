# avault — Rust custody core for Avibe Vaults (Avibe-side integration)

**Status:** P0→P2 implemented & merged (2026-06-28); agent-consumer integration + protected-tier browser sandbox remain — see §15. The custody core lives in its own repo:
[`avibe-bot/avault`](https://github.com/avibe-bot/avault) (Rust). The **authoritative full
design** is `avault/docs/DESIGN.md` (mirrored from this document). **This doc now tracks the
Avibe side** — how the Python daemon integrates avault — and stays in sync with the repo.
**Owners:** Vaults workstream
**Related:** #631 (Vaults P0), #632 (the "base avibe on vt" proposal that prompted this), `docs/plans/vaults.md`, `docs/plans/vaults-grant-delivery-refactor.md`, `docs/plans/vaults-p2-signer.md`

## Connected 1Password accounts (external sources)

A browser seals a service-account token to avault, bound to a home-issued
one-use challenge and a new source id. Only a bound Owner may connect, replace or
forget it. See avault DESIGN §10.1a and Appendix C. The only reusable credential
Avibe stores for a source is its machine-sealed **source envelope**, behind the
existing data-query fence. It never becomes a local value envelope. The verified
binary's keyless `source helper` reports capability, the sibling basename and
full digest; a version alone is insufficient. Python transports the sibling;
only avault verifies it for launch and starts it. The Unix resident path has no
one-shot fallback. The release pin and browser changes ship independently.

**Windows service contract.** A command job cannot own the shared session. The
controller service owns startup, retirement and the lifetime pipe; the UI server
and CLI are separate processes. Keep the one-use protected challenge receiver
only in service memory. Never persist it or return it to the browser. Windows
sources require the user-DPAPI envelope scheme in both layers. A failed open
leaves the existing source intact. Ordinary local secret custody is unchanged.

- Serialize starts with retirement per source. Revalidate the current sealed
  source before ensuring a session. Launch through the verified one-shot binary
  with only the lifetime read handle. Track process exit, not just a PID, and
  end sessions on disconnect, replacement, shutdown, reset or generation change.
  Never replace a busy executable in place.
- Commands perform their own authorized run, fetch or TOTP exchange. Never relay
  a command, its output or a field through the service. For a Windows source run
  use `source exchange --run-stdio` with the private request reader and result
  writer from avault Appendix C. Preserve the caller's stdin, stdout and stderr
  for the command. Never retry the old form on refusal: piped input can itself
  be valid control JSON. Reject any source-to-file plan before dispatch.
- Count every start and use frame once, including errors and single-use sessions.
  Only pre-admission busy is retriable. A successful short TOTP read returns a
  boundary, not a code; wait cancellably outside the service and reconnect once
  after revalidation. Never replay an uncertain delivery.
- Check the staged pair, challenge consumption, cancellation, accounting and
  lifecycle with synthetic fixtures and hosted Windows processes. The installed
  service, credential binding, fault and real provider checks are separate from
  the build and must precede enabling a signed managed pair.

- Keep one Standard policy/ACL and global name per reference in `vault_secrets`.
  Preserve names across title edits; tombstone missing ids, including fields.
  Never use a title to redirect a name or transfer an authorization. Search
  locally first. Keep matching local secrets ahead of shared entries even for
  an exact title; labels and group names are untrusted display metadata. Use
  normalized letters, the first website (omit `www.` for naming only), then
  the category to assign names.
  A copy can appear before removal: apply the approval floor on first sight.
- Keep automatic variables derived from shared fields under `ONEPW_` except
  for the seven known `--env-from` labels. Preserve explicit selections and
  the default name for a tag. Local records use the ordinary expansion.
- Exchange only projected metadata. List without waiting on the network; probe on
  page open (coalesced), explicit refresh or unknown-name lookup. Load fields
  on demand. No polling. Only avault proves freshness and holds values. Account
  for reported HTTP requests even on failure. Never log upstream error text.
- Resolve references through the existing delivery, approval and use audit paths;
  never through reveal, local value edits, export, signing or tier conversion.
  Reject the entire file selection (`inject`) before field lookup, output probe,
  approval or grant reservation. Do not send a source `deliver.inject` frame.
  Standard one-shots authorize run, fetch and CLI TOTP locally; only a Protected
  input needs a resident grant id. Only CLI TOTP may issue a source code.
  Exclude code fields from bulk selectors, not explicit approval membership.
  Browser TOTP refuses references before loading fields. A mixed delivery must
  distinguish a missing Protected grant from a source failure. Only `busy`
  proves refusal before admission; wait 2 then 4 seconds before giving up.
  `memory_limit` and provider errors never replay a request. The first pin
  of a build containing a source helper requires the matching staging rules.
- Check with a fake socket peer: owner/session and nonce checks, replacement
  atomicity, incremental sync and tombstones, restricted projections, grants,
  selected field ids, sanitized errors and counting. Verify migration round trip,
  older installs, staged upgrade and rollback without a real account or keychain.

## Runtime credentials (separate from User Vault)

[Runtime credential custody](2026-12-07-config-credentials-in-avault.md) specifies the `avault:system-secret:aad:v1` domain introduced by avault#59. Only these operations return the local service's own `sys.*` credentials. User Vault delivery, grants, and signing never accept these envelopes or return reusable secrets. The system store publishes one immutable envelope per field and generation under `state/vault/system`, not in SQLite. Config projections read references and masked hints without opening the envelopes.

Live writes and post-readiness background migration require `avault >= 0.1.15` (the runtime credential floor in `vibe/api.py`) and are enabled on Linux, Windows, and healthy Aqua GUI macOS sessions (`macos_login_session_state() == "healthy"`). Remote Access (`remote.vibe_cloud`) cutover remains excluded from automatic migration per Phase 0 results so remote reachability never depends on macOS Keychain availability; a Remote Access reference remains evidence of configuration, not authority to admit a request or change Web Push grants.

## Mail identity (separate consuming principal)

A letter is not a Vault secret. The local Avibe mail service is the sole consuming principal for `avault mail provision|attest|seal|open`, first released in `avault 0.1.21`. These mail-only verbs use private pipes for one-shot requests and responses, never the resident `avault agent` socket. `open` returns plaintext only to that service, and only for a correctly signed letter addressed to the authenticated slot. Agents and User Vault callers cannot request the opener through Avibe. A Bot sees a letter only after admission, through a separately authorized mailbox read.

File attachments require `avault 0.1.22` for `avault mail seal-piece|open-piece`. The same mail service alone sends and receives up to 16 MiB of plaintext per piece through one-shot binary pipes. Neither operation is exposed to Agents or User Vault callers. Letters without files still work with `0.1.21`.

Avibe installs the managed pin under `~/.local/bin/avault-versions/<version>/` and selects that executable in `agents.avault.cli_path`. The first source-capable pin, `0.1.23`, requires the sibling-aware staging verifier above. On macOS and Linux avault identifies the helper; on Windows the archive contains only `avault.exe`. The source floor does not raise the minimum for local secrets. Activation uses the existing resident generation check: retire a stale resident and its Protected grants, not Standard approvals or a resident already on the new binary.

For offline rollback leave `0.1.22` in its versioned folder and the legacy `0.1.21` at `~/.local/bin/avault` untouched. Older Avibe skips a configured executable of unknown digest without running it, and finds the previous verified installation. Each launch requires the running Avibe's own digest check.

Neither `sys.*` operations nor User Vault delivery, grants or signing accept mail slots, letters or attachment pieces. Avibe stores the sealed slot and public metadata in `state/mail-key.json`; private keys stay in `avault`. There is no Python crypto fallback. The machine-rooted OS-account boundary and its same-UID limits apply. See `avault/docs/DESIGN.md` §10.3 and Appendix C for the `avault:mail:*:v1` slot domains and wire contract.

---

> Standard-tier HD wallets use the additive avault#49 import/sign contract:
> `keypair import --type hd-seed --format raw-seed --blind-box`, a typed seed
> envelope plus 20 public account sets, and signing `derivation:{chain,account}`.
> See `vault-hd-wallets.md` for the Avibe model, per-account approval binding,
> version floor (0.1.11), rollback behavior, and validation. Python receives
> neither BIP39 words nor seed plaintext. Protected HD and release/pin changes
> are separate work.

> Current implementation note: grant and delivery work should follow
> `vaults-grant-delivery-refactor.md`, which supersedes the older group /
> scope-typed grant model with tag selectors, skill tags, first-class
> `grant_id`, and unified resident-agent delivery for mixed standard/protected
> runs.

> Avibe-side integration surface to build (P1): route `storage/vault_crypto.py`'s value path
> through the `avault` CLI; `ensure_avault_installed` in `vibe runtime prepare`;
> `resolve_cli_path("avault")` + a Settings · Dependencies card; keep the `vault_secrets`
> schema as the metadata source of truth. The crypto/store/signer themselves live in the
> avault repo — see its `docs/DESIGN.md`.

---

## 0. TL;DR

Build **`avault`** — a small, hardened **Rust** key-custody core under the `avibe-bot` org — and make it the only component in Avibe that holds custody or mail private keys, or performs Vault or mail cryptography. We write it fresh (we do **not** fork `vt`), but we borrow `vt`'s proven ideas: a pure crypto core (`derive_dek` / AEAD-with-AAD / `Zeroizing`) and the "agent-as-DEK-broker" release protocol.

For **User Vault**, Avibe (Python) handles metadata and orchestration. It relays ciphertext and sealed blobs ("blind boxes"); `avault` never returns User Vault plaintext or custody keys. Three separate local consumers receive only their own data: `system unseal` returns `sys.*` runtime credentials to the Avibe service, `browser-channel` returns ephemeral Noise session keys to the Avibe service, and `avault mail open` and `open-piece` return verified letter and attachment bytes to the Avibe mail service. None of them accepts User Vault records.

`avault` integrates the same way `askill` does: a dependency that `vibe runtime prepare` ensures, resolved by verified discovery, surfaced in Settings · Dependencies.

Two **trust roots**, chosen per secret:

- **Standard tier (machine-rooted):** the root key lives on the machine (hardware keystore where available, `file+mlock` fallback). Headless use is allowed. Protects at-rest/disk-theft and keeps values out of the LLM, but does **not** survive a compromised machine.
- **Protected tier (human-rooted):** the root (VMK) is wrapped by a factor only the user can supply in the browser (passkey-PRF or password). The machine alone cannot decrypt. **No headless use.** Survives a compromised machine.

---

## 1. Background & motivation

### 1.1 Where Vaults P0 (#631) stands

P0 ships the **standard tier** in Python:

- Envelope encryption in `storage/vault_crypto.py`: a random per-secret DEK encrypts the value (AES-256-GCM); the DEK is wrapped under a 32-byte **machine key** at `~/.avibe/state/vault/machine.key` (mode 0600).
- Short-lived CLI processes (`vibe vault list/run/fetch/request/export/inject/key`) do direct-DB + direct-crypto; no daemon. The old agent-facing `vibe vault set` plaintext-create command has been removed; create now enters through browser-side sealed/blind-box payloads.
- Delivery modes: `run` (child env) and `fetch` (brokered HTTP); `export`/`inject` are help-only.
- The core invariant: **the model handles secret _names_; the platform handles secret _values_.** `$<NAME>` dynamic-ask wakes the agent with a name only; `vault_secrets` is denylisted in `data query`.

P0 is correct for what it is, and it should ship as-is. This document is about **P1+**.

### 1.2 The gaps P0 leaves open

1. **In-memory key hygiene (Python).** The machine key is an immutable `bytes`: it cannot be zeroized, it is copied into OpenSSL (a copy we do not control), and it is exposed to swap / coredump / ptrace with no `mlock` / `PR_SET_DUMPABLE` guard. This is a structural limit of Python's object model (immutability + GC + interning), not a patchable code smell.
2. **The protected tier needs a factor not on the machine.** P0 leans on a browser passkey, which is unavailable in headless / native / IM-only contexts.
3. **The signing oracle is unbuilt.** Keypair signing (ETH-first) has a design seam (`SignerProvider`) but no implementation.

### 1.3 Why a Rust custody core

For classic memory safety (no UAF/overflow) Python is already fine. The decisive difference is **secret-in-memory hygiene**: deterministic destruction, controlled copies, zeroization, page-locking, constant-time comparison. Python's object model structurally cannot deliver these; Rust can (`zeroize`, `subtle`, `mlock`).

The danger of weak hygiene scales with **how long a secret lives × how often it is reused × whether it is a key**:

- A **long-lived master key** held in Python is catastrophic — one key, alive for the whole daemon lifetime, unlocking every secret, un-zeroizable, GC-copied, swappable.
- A **transient single value** crossing one request handler is a different magnitude — bounded, single-secret, single-request.

The fix is therefore **not** "make sure no byte ever touches Python" (an absolutist claim that is impossible to fully honor and not the real issue). The fix for User Vault is: **Python never holds custody keys, performs decryption, or keeps reusable secret state.** That is fully achievable, and it is what `avault` guarantees.

### 1.4 Why a fresh project, not a fork of `vt`

`vt` (≈6.7k LOC Rust) is an excellent reference and validates our design, but it is built for a different principal:

- Its **principal is a human at a Mac**; ours is an **autonomous agent**.
- Its **custody surface is macOS-only** (`server_macos/` is ≈54% of the codebase: Keychain, Secure Enclave/Touch ID, the 1.8k-LOC SSH-agent that also embeds its `AuthCache`, FIDO2). Only the ≈1.1k-LOC pure core (`derive_dek`, AEAD+AAD, the v2 envelope, `Zeroizing`) is cross-platform and directly reusable.
- Its trust anchor is **Touch ID**; ours must be **browser passkey/password + a cross-platform machine store**.
- Its signer is **SSH-agent (Ed25519/RSA/ECDSA)**; we need **secp256k1 (ETH)**.

Forking it means inheriting the macOS shell we would rip out, while still rebuilding the cross-platform custody we actually need. Writing fresh lets us own a clean core shaped to our model and borrow `vt`'s ≈1.1k-LOC of proven crypto ideas directly. (See Appendix A.)

---

## 2. Goals & non-goals

**Goals**

- One hardened Rust component is the sole holder of custody and mail private keys, and the sole Vault and mail crypto engine.
- For User Vault, Python never holds custody keys, decrypts values or keeps reusable secret state.
- Cross-platform (macOS / Linux / headless), local-first.
- Two explicit trust roots selectable per secret.
- Integrate as a `vibe runtime prepare` dependency, mirroring `askill`.
- An ETH-first signer with a path to hardware/external signers.

**Non-goals (now)**

- Replacing the P0 Python standard-tier path before P1 lands. P0 ships first.
- Third-party signing custody (MPC providers, WalletConnect) and plaintext value import from external sources — deferred.
- A general multi-backend custody abstraction. We commit to one core (`avault`) behind the seam Vaults already designed; we do not build a plugin framework.

---

## 3. The fundamental law

> **Headless autonomous use ⟺ the decryption capability lives on the machine.**

If a secret must be usable by an unattended agent, the machine must be able to decrypt it without a human present — which means the key (or a path to it) is on the machine. You cannot have both "no human needed" and "key not on the machine." There is **no perfectly safe place** for a key that must support headless use; the honest answer is to **tier secrets by value** and pick the trust root per secret.

(Moving the root to a remote KMS/HSM only relocates the problem: the machine still holds a bootstrap credential to call it, and it breaks local-first. Noted as an escape hatch, not the default.)

---

## 4. The two trust roots (tiers)

### 4.1 Standard tier — machine-rooted

- **Where the key lives:** the OS hardware keystore where available — macOS Keychain/Secure Enclave, Linux TPM — with `file+mlock` (0600) as the headless fallback.
- **How it decrypts:** `avault` asks the keystore to release/use the master key. With a hardware element, the unwrap can happen inside the element and the raw key never leaves it.
- **Headless:** yes. This is the point of the tier.
- **What it protects:** at-rest encryption (a stolen disk/backup is useless); other processes (with a hardware store + ACL); swap/coredump; and values never enter the LLM, transcript, or Python's persistent state.
- **What it does _not_ protect:** a machine compromised under your own UID. An attacker running as you can, while you are present/unlocked, coerce a decryption. Hardware keystores make the key **non-extractable**, but **use can still be coerced while unlocked.** The real boundary here is the OS account + the hardware element, not cryptography.
- **Use it for:** API keys an agent uses headlessly.

### 4.2 Protected tier — human-rooted

- **Where the key lives:** the machine stores only the **wrapped VMK** (`wrapped_vmk`). The machine alone cannot unwrap it.
- **How it decrypts:** only in the browser, with the user's factor.
  - **Password:** `scrypt(password, salt)` → KEK → unwrap VMK locally (WebCrypto).
  - **Passkey:** WebAuthn **PRF extension** → the authenticator (Touch ID / security key) returns a stable per-credential secret → unwrap VMK. Without the physical authenticator + the user gesture, the VMK cannot be derived.
- **Headless:** no. Each use requires a live browser unlock ceremony.
- **What it protects:** disk/backup theft, **and a compromised machine** (the attacker cannot produce the passkey gesture).
- **Cost:** no unattended use.
- **Use it for:** signing keys and crown-jewel secrets.

| | Standard (machine-rooted) | Protected (human-rooted) |
|---|---|---|
| Root key at rest | master key in hardware keystore / `file+mlock` | only `wrapped_vmk`; machine can't open it |
| Unlock factor | none (OS account + hardware element) | passkey-PRF or password, **in browser** |
| Headless use | ✅ yes | ❌ no |
| Survives stolen disk | ✅ | ✅ |
| Survives compromised machine | ❌ | ✅ |
| User Vault plaintext in Python | **never** (blind-box create) | **never** |
| Typical secret | API keys | signing keys, crown jewels |

---

## 5. The blind-box boundary

`avault` holds a keypair; its **public key** is known to the browser. The rule:

> `avault` holds an **X25519** keypair; its public key is published to the browser via the daemon. Sensitive User Vault input crossing the machine boundary is **sealed to that public key with HPKE** (RFC 9180 — DHKEM-X25519-HKDF-SHA256 / AES-256-GCM), producing an opaque envelope `{enc, ct‖tag}`. Only `avault` can open the box. **User Vault verbs return ciphertext, delivery results, exit codes or signatures, never plaintext or custody keys.** (Protected-tier callers must **pin / attest** `avault`'s public key — see §11.4.)

On these User Vault paths Python relays only blind boxes and ciphertext. Neither `system unseal` nor `mail open` can open a User Vault blind box.

### 5.1 What Python holds on each path

| Path | Source does | Python holds | `avault` does |
|---|---|---|---|
| Standard create | seals the value to `avault`'s pubkey | a blind box | open → re-wrap under machine key → returns **ciphertext** to store |
| Protected create | encrypts under VMK in the browser | ciphertext | not involved |
| Standard deliver | — | the DB ciphertext | unwrap with machine key → inject → returns **exit code** |
| Protected deliver | passkey unlock → releases the per-record **DEK**, sealed to `avault` | a blind box | open → decrypt DB ciphertext → deliver → returns **result** |

In every row Python holds only ciphertext or a blind box. Standard create no longer
accepts a plaintext POST in Avibe; browser blind-box create is the product boundary.

---

## 6. Components & responsibilities

The diagram and table cover **User Vault** only. The separate `sys.*`, browser-channel, and mail consumers are described above.

```
┌────────────┐   blind box / signature   ┌──────────────────────┐
│  Browser   │ ───────────────────────►  │  Avibe daemon (Py)    │
│ (factor,   │ ◄───────────────────────  │  metadata + relay     │
│  unlock,   │   avault pubkey, ciphertext└──────────┬───────────┘
│  signing)  │                                       │ blind box / ciphertext
└────────────┘                                       │ (never plaintext/keys)
                                                      ▼
                              ┌────────────────────────────────────┐
                              │  avault (Rust)                      │
                              │  • avault-core: AEAD+AAD, derive/   │
                              │    wrap DEK, Zeroizing              │
                              │  • avault-store: master/VMK store   │
                              │  • CLI (one-shot) + agent (resident)│
                              └───────┬───────────────┬─────────────┘
                                      │               │
                              master/VMK store     child process
                              (keychain/SE/TPM/      (env / file / HTTP egress)
                               file+mlock)
```

| | `avault` (Rust) | Avibe daemon (Python) |
|---|---|---|
| Key material | machine key / VMK / DEKs / its own keypair | **never holds any** |
| Crypto | seal, open, sign, release-DEK | **never performs any** |
| Storage | cross-platform master/VMK store | `vault_secrets` DB: ciphertext columns + all metadata |
| Metadata / orchestration | none | groups, tags, links, audit, requests, REST/UI, `$<NAME>`, IM approval cards, scope-grant bookkeeping |
| Delivery | run (child env) / fetch (HTTP egress) / inject (file) | initiates only; never touches plaintext |

The DB (`vault_secrets` and friends) stays Python-owned and is the source of truth for **metadata**. `avault` never touches SQLite; Python passes it ciphertext blobs and gets back ciphertext or results.

---

## 7. End-to-end flows

Running example: secret **`OPENAI_API_KEY`** (standard tier); task: over Slack you tell the agent "run `sync.py`," which needs the key.

Through-line legend: 🔓 plaintext · 📦 blind box (sealed to `avault`) · 🔒 ciphertext · 🗝️ key material.

### 7.1 Create

**Standard tier (blind-box variant, recommended):**

1. Browser collects name + value; 🔓 plaintext is in the browser only.
2. Browser **seals the value to `avault`'s pubkey** → 📦; `POST /api/vault/secrets` carries the blind box.
3. Daemon relays 📦 to `avault` (it cannot open it).
4. `avault`: open 📦 → read master key from store → fresh DEK → AES-256-GCM encrypt (random nonce, **AAD = `name + scheme + version`**) → wrap DEK under master key → zeroize plaintext + DEK → return 🔒 `{ciphertext, nonce, wrap_meta}`.
5. Daemon writes the row to `vault_secrets` (ciphertext, wrap_meta, `protection=standard`, audit `created`). 🔒 only; no plaintext, no key, and no value-derived data is stored or surfaced in metadata.

**Agent-generated Standard variant (avault >=0.1.14):** `vibe vault generate`
uses the authenticated local control channel to a service-owned worker. avault's
`generate-secret --name <record> --type password|hex|base64` creates and seals the
random value entirely inside Rust; Python receives only the existing `Sealed`
envelope. The service can add only a new static Standard secret or an explicit
new field, never replace a value, generate Protected material, or handle a
keypair. It prechecks the target and repeats the checks under a short commit
reservation; generated provenance and audit commit atomically with the record.
There is no Agent-process custody or offline generation fallback. Passwords
use the same 8–100 range as user generation; all recipes require 0.1.14, not
just short passwords. With 0.1.13, new Avibe returns `avault_upgrade_required`
with `minimum_version: 0.1.14` before generation, storage or audit. Older Avibe
keeps its shipped 12-character Agent floor and 0.1.13 capability behavior even
after a binary-only update. See
`2026-11-14-vault-agent-generate.md` for recipe, attribution and concurrency
contracts. Browser blind-box creation remains unchanged.

**Protected tier:** step 2 is the **browser encrypting under the VMK** (it unlocks the VMK with the passkey/password first, or uses an existing VMK session) and the POST body is already 🔒. Python never sees plaintext at all.

### 7.2 Authorize

The agent (a child process of the daemon) knows it needs the **name** `OPENAI_API_KEY`, not the value.

1. Agent invokes the use, e.g. `vibe vault run --env OPENAI_API_KEY -- python sync.py` — it passes the **name**.
2. Daemon checks for an active **grant** covering this secret / session / not expired.
   - **Hit (within TTL):** skip approval, go to §7.3.
   - **Miss:** the daemon pushes an **ApprovalCard** to the current session surface (Web chat card / IM interactive message):

     ```
     🔐 Agent wants to use a secret
     Session: #sync-task  (Claude Code)
     Secret:  OPENAI_API_KEY        ← name only, never the value
     For:     python sync.py        ← the exact command
     Egress:  local child process (no network)
     [✅ Approve once] [⏱️ 15 min · this session] [📦 group · 15 min] [🚫 Deny]
     ```
3. **Only the user, in the browser/IM, can approve.** Neither the agent nor the daemon can self-grant.
4. On approval the daemon records a **grant** `{scope_type, scope_ref, session_id, expires_at}`. Within the TTL the same session reusing the same scope is not re-prompted; a different session / secret / expiry re-prompts.

Honest boundary: this protects the value from entering the LLM context / transcript / Python, and lets the user **see the exact command** the agent will run. It is not a defense against a fully compromised agent the user blindly approves; the human-reviewed command is that line of defense.

### 7.3 Decrypt & deliver

**Standard tier:**

1. Grant active. Daemon reads the row's 🔒 ciphertext + wrap_meta from the DB and hands them to `avault` with "deliver via run, command = `python sync.py`."
2. `avault`: read master key → unwrap DEK → AES-GCM decrypt + verify AAD → 🔓 plaintext in a `Zeroizing` buffer.
3. `avault` **forks `python sync.py`** with `OPENAI_API_KEY=<plaintext>` in the child's environment, waits, then zeroizes plaintext + DEK.
4. Daemon receives only the **exit code** and writes a value-free `delivered` audit row.

🔓 plaintext lived only in `avault`'s memory (wiped) and in `sync.py`'s environment. It never entered Python, the LLM context, or Slack.

**`fetch` variant:** `avault` makes the HTTP request itself, attaching the secret at egress (header/bearer/query), and returns only the response body. The value never reaches a child env or Python.

**Protected tier (DEK blind-box):** see §8.2 — the browser releases the per-record **DEK** sealed to `avault`; `avault` decrypts the DB ciphertext and delivers; the value materializes only inside `avault` for that one approved use.

---

## 8. Signing & the protected tier specifics

The pivotal distinction:

> A secret **value** (API key) is itself secret and must reach a machine-side consumer. A **signature** is public — so you never need to move the private key. **Sign where the key is unlocked.**

### 8.1 What the browser produces — a key, not a value

On a protected unlock the browser releases the **per-record DEK** (scoped to the grant), **not** the plaintext value and **not** the VMK:

- Browser pipeline: factor → KEK → unwrap **VMK** → unwrap the secret's `wrapped_dek` → **DEK (32 bytes)**. It never needs the bulk ciphertext.
- Releasing the per-record DEK (least privilege) — not the VMK — means `avault` can decrypt exactly the approved secret(s), not everything.
- Keeping the value out of the browser JS heap is deliberate; the value should materialize in `avault`, not in the browser.

### 8.2 Delivering a protected value

Browser seals the DEK to `avault`'s pubkey → 📦 → daemon relays → `avault` opens, decrypts the DB ciphertext with the DEK, and delivers. For a scope grant, the browser releases the scope's DEK-set; `avault` caches it for the TTL (resident agent, §12). The value materializes only inside `avault`.

### 8.3 ETH signing — sign in the browser

For a high-value (protected) ETH key, **sign in the browser** with `@noble/curves` secp256k1 (same `@noble` family we already use for `@noble/hashes` scrypt):

- Browser unlocks the private key, signs the tx/message locally, and returns **only the signature** (public, non-secret) through the daemon.
- The private key **never reaches `avault`, Python, or the machine.** Strongest posture; cost is no headless signing.

Honest constraints:

- **secp256k1 is not supported by Secure Enclave / passkeys (all P-256).** So an ETH key is a **software key gated by a hardware factor** (passkey provides the unlock gesture; the key itself runs in browser JS via `@noble`). Putting the private key in hardware requires a **hardware wallet (Ledger / WalletConnect)** — the `external` `SignerProvider`, deferred.
- Browser JS heap holds the key briefly; typed `Uint8Array` can be wiped after use (better than Python's immutable `bytes`), and the exposure is one operation while the user is present.

### 8.4 If you want unattended signing

Set the ETH key to the **standard tier** and have **`avault` sign** with a machine-rooted key (`avault` gains a secp256k1 signer). Weaker (the machine can sign while you are away) but enables automation. Choose the tier by the signing key's value.

This maps onto the `SignerProvider` ladder: **local** (protected = browser-sign / standard = `avault`-sign) → **external** (hardware wallet, strongest, deferred) → **mpc** (deferred).

Unifying principle:

> **Value → browser releases the DEK; `avault` decrypts & delivers (value materializes in `avault`).**
> **Signature → sign at the unlock point (browser); return only the signature (the private key never moves).**

### 8.5 Signing contract hardening (2026-11)

The current sign API distinguishes raw `schnorr-secp256k1-bip340` (internal P)
from `schnorr-secp256k1-bip341-keypath` (BIP86 output Q, empty script tree).
Existing keys and addresses do not change. Standard results are verified against
pinned public metadata, using Q for key-path signing; the new scheme requires a
valid compressed pinned P. Legacy records without a pin retain only the old
schemes with strict encoding, range and low-S checks. Never fall back to raw
BIP340 when an older avault does not support key-path signing.

Protected signing occurs in the separately deployed `vault-sandbox` runtime,
not the parent application's crypto helper. The signed operation context's
`release` binds persisted name, scheme, digest, pinned publicKey and complete
signingContext. The sandbox must verify that binding before authorization and
again before key use. `avault-agent-operation:v1` plus a real LF is the required
domain for agent-operation preimages; arbitrary text is not a transaction
context. Protected Bitcoin transaction signing remains unsupported and must
not be approximated with blind digest signing.

See [Taproot signing change contract and acceptance](vault-taproot-signing.md)
for cross-repository dependencies, canonical JSON, rollout order and the
isolated Bitcoin Core acceptance runner. Neither the managed avault release pin
nor the sandbox integrity pin is changed by this integration.

---

### 8.6 Public verification for the Model Hub engine channel

The Model Hub engine channel (`model-hub-engine-channel.md`) is the first use
of avault that involves none of the user's secrets. Avibe downloads a signed
index of engine releases and has to decide whether a key it ships signed those
bytes. It asks avault, so Avibe gains no crypto stack of its own.

**Client side: avault's keyless `verify`, 0.1.10 or later.** Avibe computes
`SHA256("avibe:model-hub-engine-channel:v1\n" || payload)` over the exact
payload bytes it downloaded, takes the public key from the roots shipped in
Avibe, and runs `avault verify` with the fixed scheme `ecdsa-secp256k1-der`.
The index can choose none of the three: not the key, not the algorithm, not
the digest. Only exit status 0 together with `{"valid": true}` counts. Exit 1,
exit 70, a timeout, unreadable output, or a missing or older binary all mean
the index is not trusted.

This call does not go through Avibe's general avault caller. That caller
exists for operations that load the master key: it selects a store and records
Keychain authorization state from the result. `verify` reads no key, so the
channel's caller selects no store, sends no passphrase line, drops `AVAULT_*`
from the child's environment, and never installs or upgrades avault. It finds
the binary through Avibe's existing read-only path lookup and runs two short,
bounded processes: `version`, then `verify`. Verification works the same on a
machine that has no Vault and never creates one.

**Publisher side: `sign` with a dedicated key.** The release signer holds one
secp256k1 key for the channel, sealed by avault on the signer host. It is not
a wallet key and signs nothing else. The publication script commits the exact
payload to a ledger on that host, then sends avault the digest above and
receives a DER signature; the key never leaves avault, and neither the script
nor any Agent sees it. The ledger holds no secret. Before anything is
published, the script checks the new envelope exactly as a client would,
against the shipped root, so a signer holding any other key produces nothing
publishable.

**Key creation is not possible with avault 0.1.10.** Its `keypair generate`
and `keypair import` accept only `ed25519`. Creating the channel key inside
avault needs the later avault release that adds secp256k1 generation
(avault#47, not yet merged or released):

```text
avault keypair generate --name NAME --curve secp256k1
{"envelope": {"ciphertext": "...", "nonce": "...", "wrap_meta": "..."},
 "curve": "secp256k1",
 "public_key": "<66 lowercase hex characters: compressed SEC1>"}
```

That output is the sealed envelope the signer keeps and the public key Avibe
ships as a root; no private key or seed is printed. It is a requirement on the
signer only. Installed clients keep needing nothing beyond `verify` in 0.1.10,
and Avibe's managed avault pin does not move for it. Generating the key
outside avault and importing it is not the intended path.

No channel key exists today, and Avibe ships no root, so the channel is off.
Creating the key and commissioning the signer are owner-held operations
(`docs/release.md`, Model Hub engine channel).

## 9. Authorization & grants

- **ApprovalCard** (§7.2) is rendered on the current session's surface (Web chat / IM). It shows the agent/session, the secret **name**, the exact command/host, the requested scope, and TTL options. It never shows the value.
- **Scope-typed grants:** `{scope_type ∈ {secret, group, …}, scope_ref, session_id, expires_at}`. Recorded by the daemon; suppress re-prompts within the TTL.
- **DEK cache (resident agent, P2):** after the first release, `avault` caches the unwrapped DEK-set for the grant TTL. Repeated uses in the window don't re-hit the store or re-prompt. The daemon proves it is the authorized caller via `SO_PEERCRED` (peer credential on the socket) — not a shared token. On expiry the cache is cleared and zeroized.

Generalized from `vt`'s `AuthCache` rigor: strict TTL with **no** sliding refresh, idempotent grants, PID-reuse defense, lock-clears-the-cache — but re-keyed from `{TTY/app}` to `{scope_type, scope_ref, session_id}` and fed by the UI/IM approval path alongside (or instead of) a biometric one.

---

## 10. Envelope & crypto

- **Keep the P0 `wrap_meta` column shape** (`{scheme, wrapped_dek, dek_nonce}`): storing `wrapped_dek` gives **cheap master rotation** (re-wrap DEKs without touching ciphertext) and does not break the P0 DB. We do **not** adopt `vt`'s pure-derive model (`derive_dek(master, salt)` with nothing stored), which forces a full re-encrypt on every master rotation. The hygiene win comes from Rust owning the key + crypto, which is orthogonal to the envelope shape.
- **Borrow from `vt`:** AES-256-GCM with **AAD binding `name + scheme + version`** (so ciphertext can't be transplanted between records), HKDF-based DEK derivation where applicable, decrypt results in `Zeroizing`, constant-time compare (`subtle`).
- **Protected tier:** VMK wrapped by N factor-copies (password via scrypt; passkey-PRF copies added browser-side), each secret's DEK wrapped by the VMK — the format already prototyped in `storage/vault_protected.py` and `ui/src/lib/vaultCrypto.ts`, now produced/consumed across the browser ↔ `avault` boundary.

---

## 11. Memory hygiene — why Rust, and the honest residuals

### 11.1 Why Python can't

- `bytes`/`str` are **immutable** → no in-place overwrite; you wait for GC and can't verify erasure.
- GC may **move/copy** objects; small strings may be **interned**.
- Passing into the crypto lib makes an **OpenSSL C-side copy** Python doesn't manage.
- No `mlock` → pages can **swap** to disk; no `PR_SET_DUMPABLE=0` → **coredump/ptrace** can read it.

For a **long-lived master key** every one of these is exposed for the whole daemon lifetime. That is the structural problem.

### 11.2 Why Rust can

`Zeroizing<…>` buffers wiped on deterministic `Drop`; constant-time comparison (`subtle`); `mlock` + `PR_SET_DUMPABLE(0)` on the key pages; tight control over copies. `avault` holds keys for the minimum window and wipes them.

### 11.3 Removed residual on standard-create

The older plan allowed standard-create to accept a transient plaintext POST and
pipe it into `avault`. That path has been removed from Avibe. Standard create now
requires the browser to seal a blind box to `avault`'s public key; text and
file-backed secrets are both read and sealed in the browser. If the payload
contains a plaintext `value` field, the API rejects it before invoking `avault`.

### 11.4 The other honest caveat — pubkey integrity

The blind box assumes the browser gets `avault`'s **genuine** public key. A fully compromised daemon could substitute its own key when relaying. For the **standard tier** the daemon is in-boundary (not in the threat model). For the **protected tier** (where a compromised daemon _is_ in scope), `avault`'s pubkey must be **pinned / attested** (TOFU + pin, or shown to the user) — an explicit control, called out, not buried.

---

## 12. Integration model — like `askill`

`askill` is the precedent: a required local dependency that `vibe runtime prepare` ensures (`ensure_askill_installed`), resolved via `resolve_cli_path("askill")`, reported by `askill_status()`, surfaced in **Settings · Dependencies**, with a managed auto-reconcile loop.

`avault` mirrors the **touchpoints** exactly:

- `vibe runtime prepare` → `ensure_avault_installed` (idempotent; skipped under `--offline`).
- `resolve_cli_path("avault")` on `PATH`; config `agents.avault.cli_path`.
- `avault_status()` → installed / version / path, shown as a Settings · Dependencies card.

**Distribution — recommend the Show-Runtime model over `askill`'s `curl | sh`.** A custody binary is version-sensitive (client/agent must match; `vt`'s own README warns about lockstep upgrades). So ship **per-platform prebuilt `avault` binaries bundled in the wheel + a manifest, version-locked to the avibe release** (exactly how Show Runtime ships its `*.tgz`), rather than a floating `curl | sh`. The integration touchpoint stays identical; the distribution is safer.

**Two run modes (same binary):**

1. **CLI one-shot (P1):** the daemon spawns `avault seal/open/...`; it reads the master key, uses it, wipes it on `Drop`, exits. The common path is `askill`-shaped, and the per-op window already gets Rust hygiene.
2. **Resident agent (P2):** `avault agent` listens on a unix socket, holds the grant DEK-set for the TTL, and is the signing oracle. The daemon authorizes via `SO_PEERCRED`. Only grant-caching and signing pay this cost.

**Ingest without Python reading plaintext:** the browser uses the blind box (§7.1).
The old agent-facing CLI `set` ingest path has been removed instead of being kept
as an fd-forwarding special case.

---

## 13. Cross-platform key stores

`avault-store` selects the strongest local store available:

- **P1:** `file + mlock` (0600) — works headless, on Linux, and on macOS. Universal baseline.
- **Later, as factors / stronger roots:** macOS **Keychain / Secure Enclave**, Linux **TPM** (seal/unseal, optional PCR/auth binding), cloud **KMS** KEK. These raise standard-tier strength (non-extractable keys) and can serve as protected-tier factors on the machine for the no-browser case.

This is an internal store selection inside `avault`, not an Avibe-level plugin layer.

### 13.1 macOS Keychain authorization (avault 0.1.8+)

Keychain lets a binary read the master-key item only after the user approves that
binary's code identity. Developer ID releases (identifier `bot.avibe.avault`, Team
`68B2SQ6YK3`) share one designated requirement, so a user approves once; a key an
ad-hoc release created needs that approval once after the upgrade. avault never
prompts from a background call: it reports `keychain_authorization_required` (one-shot
exit 77, agent frame `code`), and only `avault key authorize` may show the dialog
(avault `docs/DESIGN.md`, "Keychain authorization"). Avibe's side:

- **Detection.** Every capturing one-shot verb loads the master key first, so exit 77
  there is the contract; older avault exits 70 for every failure. Resident-agent
  frames map `code` the same way. Both fail before avault decrypts anything, so they
  raise a pre-handoff `AvaultAuthorizationRequiredError`: one-shot grants are
  released, and a claimed standard sign request returns to pending so the user can
  approve it again. One-shot `deliver run` exits with its child's status, so a 77
  there is reported as authorization required only when a fresh `pubkey` check
  (0.1.8+ only) agrees, and even then it stays fail-closed: the check cannot prove
  that no child ran, for example when the Keychain locked during a run.
- **One error.** The Vault API and the `vibe vault` CLI report
  `avault_authorization_required`; the CLI hint tells an Agent to ask the user and
  not retry or run avault itself.
- **Outside the desktop session.** When the user has a desktop session and the
  process runs in another audit session (`outside_gui_session`, for example a
  service restarted over SSH), avault reports the same refusal and the dialog
  cannot appear there. The refusal keeps its delivery accounting but is reported
  as `outside_gui_session` with a restart from the Mac's desktop, and is not
  recorded as an authorization the user owes. `avault key authorize` from such a
  process reports `no_gui_session`.
- **Shared record.** `vibe/avault_authorization.py` keeps one "authorization
  required" record under the state directory for every process; any successful
  master-key read clears it. The Vault page, Settings → Dependencies
  (`authorization_required`), and Doctor read it and offer the action.
- **Explicit action only.** The Web "Authorize avault" button (instance managers)
  and `vibe vault key authorize` (refused inside an Agent session) run `avault key
  authorize` once; concurrent Web requests in one process join one attempt, and
  avault's own gate shares one dialog across processes. Pollers, retries, Doctor
  repair, and Agent tools never authorize. A failed attempt is reported by avault's
  exit status plus this process's own login session (`no_gui_session`), never by
  parsing avault's text.
- **Proactive check.** After `install_avault` replaces a binary on macOS with 0.1.8+
  and resets the resident agent, one silent `pubkey` sets or clears the record, so
  the UI offers the action before a real request fails. Like a first Vault use, it
  creates the master key when none exists.

---

## 14. Project shape

- **Repo:** `avibe-bot/avault` (name provisional — see §16).
- **Cargo workspace:**

  ```
  avault/
  ├─ crates/
  │  ├─ avault-core/    # pure crypto: AEAD+AAD, derive/wrap DEK, envelope, Zeroizing. No I/O, no platform deps. Unit-tested, auditable.
  │  ├─ avault-store/   # cross-platform master/VMK store: file+mlock (P1) → keychain/SE/TPM/KMS
  │  └─ avault-cli/     # the `avault` binary: one-shot ops + the resident agent
  └─ ...
  ```

- `avault-core` is the auditable heart; it borrows `vt`'s proven crypto shapes and has no platform or I/O dependencies.

---

## 15. Roadmap

> **Implementation status — 2026-06-28.** P0→P2 are implemented and merged. What
> remains is the *consumer-facing* surface (how an agent asks for and receives a
> secret in a normal turn) and the protected tier's browser sandbox — see §15.1.

| Phase | Scope | State |
|---|---|---|
| **P0** | Python standard tier: DB + envelope + delivery + `$<NAME>` (#631) | **superseded** — Python value-crypto removed; all paths route through avault |
| **P1** | `avault-core` + CLI + `file+mlock` store; Rust takes standard-tier seal/open; blind-box create; `vibe runtime prepare` ensure + Dependencies card | **merged** |
| **P1.1** | complete the deliver surface (`deliver fetch` / `inject`) | **merged** |
| **P2** | resident agent (`SO_PEERCRED`/`LOCAL_PEERCRED` socket) + scope-grant DEK cache + secp256k1 signer (ECDSA-recoverable + DER + Schnorr-BIP340) + `file+passphrase` store + operation-bound blind-box AAD; protected delivery through the agent; browser crypto library; Vaults UI (hub, create form, active-access control center) | **merged** — avault #10, browser #674, Python #673, delivery #677, UI #678 + #685 |

### 15.1 Remaining after P2 (open items for the owner)

Established by an audit of merged code on 2026-06-28 — deliberately *not* in P2:

1. **Agent-facing consumer surface — the real usability gap.** The deliver primitives exist in Python (`deliver run`/`fetch`/`inject` via the avault CLI + resident agent), but there is no routed/agent-facing surface to *discover* vaults/scopes and *request* a secret within a normal turn, and the request→approval→grant flow has no in-chat producer yet. Net effect: the grant/request management UI is in place but stays empty until this lands. **Open decision:** the consumer-surface shape — an askill-shaped CLI the agent calls (recommended), vs HTTP endpoints, vs the resident-agent socket directly.
2. **In-chat approval card (design ①②).** The approve flow is multi-branch — access→grant (scope picker; standard tier works today) vs per-use sign (`grantable=False`) vs protected (browser sandbox, next version). Needs a UX pass on where the card lives (chat vs hub) before building.
3. **Keypair creation in the UI.** `create_secret` takes a caller-sealed envelope; generating a signing key needs a browser keygen+seal flow (the crypto lib exists).
4. **Deny-request endpoint.** None yet; pending requests only auto-expire via `expires_at`.
5. **Protected tier end-to-end → next version.** Browser signing sandbox (cross-origin iframe isolation), WalletConnect-first + local iframe fallback, with all protected-tier crypto (sign *and* non-sign) unified in the sandbox.
6. **Tags as loadable bundles** (group stays single-select) → next increment: `--env-tag` + `tag:` grant scope.

**Dropped (decided 2026-06-28):** a per-secret **ETH/BTC chain badge** — keypairs are chain-agnostic secp256k1; the chain is fixed by the signature *scheme* at sign time, not a secret attribute. The "Signing" badge is the correct representation.

---

## 16. Decisions — settled (2026-06-25)

All settled; the authoritative record is **`avault/docs/DESIGN.md` §16**. Summary:

1. **Name** → `avault`.
2. **Envelope** → `wrapped_dek` (random per-record DEK wrapped under master/VMK; cheap rotation, unified standard+protected envelope; protected adds N `wrapped_vmk` factor-copies — password/passkey/device/recovery, any one unlocks).
3. **Distribution** → real manifest-pinned release pipeline (Show-Runtime model), stub-first, `macos-arm64` + `linux-x64`, macOS signing as a sub-task.
4. **P1 scope** → standard-tier CLI core (this doc's Avibe-side wiring + the avault crypto/store/CLI). Agent / grants / signing / protected tier → P2.
5. **Protected-tier pubkey trust** → deferred to P2; lean attest, interim pin.
6. **Transport** → CLI is the conservative default (P1); resident agent (P2) is a hardened tradeoff for grant-cache + signing.
7. **No-hardware store** → add `file + passphrase` (P2): passphrase-wrapped master, unlock once at startup; defends at-rest, not the running machine.

---

## 17. Honest residuals (collected)

- **Standard-create transient plaintext** — removed from Avibe; standard create
  requires browser blind-box payloads (§11.3).
- **`avault` pubkey distribution integrity** — in-boundary for standard; needs pin/attest for protected (§11.4).
- **Standard tier ≠ machine-compromise resistance** — it is at-rest + use-gating + no-LLM-exposure, not "safe if the box is owned" (§4.1).
- **Browser JS hygiene** is best-effort (wipeable typed arrays, non-extractable WebCrypto keys), not a secure enclave; exposure is one operation while the user is present (§8.3).
- **secp256k1 is not hardware-backed** on Apple SE / passkeys — software key + hardware unlock factor; true hardware custody needs an external wallet (§8.3).

---

## 18. Concrete P1 rework of #631 (Avibe-side)

*Added 2026-06-25 after mapping the P0 consumer surface against avault's P1 CLI. This is the build plan for routing Vaults value-crypto through `avault` and retiring the Python crypto path.*

### 18.1 The consumer surface (what touches plaintext today)

Every standard-tier crypto call lives in two modules — and **the long-lived daemon only ever _seals_ (on create); all _decryption_ happens in short-lived `vibe vault …` CLI processes.** That shape matters: the daemon is almost clean already.

| Path | Code | Crypto today | Plaintext destination |
|---|---|---|---|
| Create (REST) | `vibe/api.py:create_vault_secret` → browser blind-box → `avault seal --blind-box` → `vault_service.create_secret` | blind-box seal (avault) | avault subprocess only |
| Create (CLI) | removed from the agent-facing CLI | — | — |
| Rotate | `vault_service.rotate_secret` → `seal_standard` | seal | — (unused in P0) |
| Run | `cmd_vault_run` → `resolve` → `subprocess.Popen(env=…)` | open ×N | child env (1 child, N vars) |
| Export | `cmd_vault_export` → `resolve` → stdout | open ×N | shell (`eval $(…)`) |
| Inject | `cmd_vault_inject` → `resolve` → `_write_private_file` | open ×N | 0600 config file (dotenv/json/yaml/toml) |
| Fetch | `cmd_vault_fetch` → `open_secret_value` → `httpx` | open ×1 | outbound HTTP header/query |
| Key export/import | `cmd_vault_key_*` → `export/import_machine_key` | machine-key wrap | passphrase-wrapped blob |

`machine.key` is read **only** through `vault_crypto`; no other module reads it. REST has **no decrypt endpoint** (list/create/delete/audit only). `is_valid_secret_name` is pure — it stays in Python.

### 18.2 Why this can't be a thin reroute on avault-as-built

Two facts collide:

1. **avault `seal` binds AAD = `name‖scheme‖version`; Python `open_standard` uses no AAD.** avault can read old no-AAD P0 blobs (its `open` has a no-AAD fallback), but **Python cannot read avault's new AAD blobs.** So the moment `create/set` routes to `avault seal`, every new secret is AAD-bound — and any *open* path still on Python breaks for those secrets.
2. **avault's P1 CLI delivery surface is incomplete for Avibe's needs:** `deliver run` is **single-secret → single child env var** (verified: `parse_deliver_run_options` takes one `--name`/`--env`, one envelope); `deliver fetch` and `deliver inject` are explicit **P2 stubs** (`bail!("…P2 stub…")`); there is no `export`/stdout mode.

Together: you **cannot partially migrate**. Routing `seal` to avault forces *all* opens to avault (AAD), but avault can't yet cover multi-secret `run`, `fetch`, `export`, or `inject`. **So the Avibe rework is gated on an avault `P1.1` that completes the delivery surface.**

### 18.3 Prerequisite — avault P1.1 (complete the deliver surface)

In the avault repo, before the Avibe rework:

- **Multi-secret `deliver run`:** accept N `(name, env, envelope)` tuples (envelopes as a JSON array on stdin) → decrypt all → spawn **one** child with all env vars → exit code. (`run --env A --env B` needs one child with both.)
- **`deliver fetch`:** perform the brokered HTTP request in Rust (egress with the secret in header/bearer/query), return only the response (status + body). Add a small blocking HTTP client (`ureq` + `rustls`) **to `avault-cli` only**; `avault-core` stays pure.
- **`deliver export`:** write `export NAME=value` lines to **inherited stdout** (value reaches the user's shell, never Avibe — Avibe execs avault with stdout inherited, does not capture).
- **`deliver inject`:** render a 0600 file — dotenv + json natively (serde_json already present); yaml/toml may defer to P2.

All keep the invariant: plaintext flows only *into* avault; out comes an exit code / response / a written delivery target — never a value returned to Python.

### 18.4 The Avibe rework (after P1.1)

- **`vault_service.create_secret` / `rotate_secret`** → create receives an already
  sealed browser blind box and spawns `avault seal --blind-box`; protected create
  receives a browser-sealed envelope. No Avibe product endpoint accepts a
  plaintext `value` field for create.
- **`cmd_vault_run`** → `avault deliver run` (multi-secret); envelopes from the DB on stdin. Drop `resolve()` + `Popen` here.
- **`cmd_vault_export` / `cmd_vault_inject`** → `avault deliver export|inject`.
- **`cmd_vault_fetch`** → `avault deliver fetch` (policy/host-allowlist check stays in Python *before* the call).
- **`cmd_vault_key_export|import`** → `avault key export|import`.
- **Delete** `seal_standard` / `open_standard` / `get_machine_key` / `export/import_machine_key` from `vault_crypto.py` (keep `is_valid_secret_name` and the `Sealed` shape for DB I/O). `resolve` / `open_secret_value` become DB-row readers that hand envelopes to avault, not decryptors.
- **No data migration:** avault reads old P0 (no-AAD fallback) and new (AAD) blobs alike; existing secrets keep working untouched. Optional lazy re-seal-to-AAD on next rotate.
- **Audit / usage / policy / DB / `$<NAME>` / approval** — unchanged, Python-owned. `record_deliveries` / `record_proxy_use` still fire after avault returns success.

End state: **Python performs no cryptography and never reads `machine.key`.** avault owns the key and all value crypto.

### 18.5 Mechanics

- Resolve the binary via the already-plumbed `_resolve_avault_cli_path()` (commit e7d235f6) / `agents.avault.cli_path`.
- Control args via argv; **values + envelopes via stdin**; results via **stdout JSON** / exit code. Keep blobs out of argv (no `ps` leak).
- Map avault non-zero exits → the existing `VaultServiceError` family so REST/CLI error behavior is preserved.
- Hermetic tests (isolated `VIBE_REMOTE_HOME`, never real `~/.avibe`): a real built `avault` on PATH drives end-to-end seal→deliver round-trips, incl. reading a pre-seeded P0 (no-AAD) blob; unit tests stub the subprocess.

### 18.6 The one decision

- **(A) All-in (recommended):** land avault P1.1 (§18.3), then migrate every path (§18.4). Clean final form, AAD everywhere, Python crypto fully gone, no mixed-reader fragility, no data migration. Cost: avault P1.1 first (notably an HTTP client in `avault-cli` for `fetch`).
- **(B) No-AAD wire-compat (incremental):** make avault P1 `seal` write **P0-identical no-AAD** blobs (a `--p0-compat` mode) so avault and Python interoperate on the same blobs; migrate command-by-command; add AAD + retire Python in P2. Cheaper to start, but defers AAD (anti-transplant) and runs a two-reader window.

**Decided: (A) all-in — 2026-06-25.** Land avault P1.1 (§18.3) first, then migrate every path (§18.4); Python crypto is removed entirely. This pulls `deliver fetch`/`inject` forward from P2 (§15) into the P1.1 prerequisite. Sequence: PR#1 (core) merge → PR#2 (CI) merge → avault P1.1 (complete deliver surface) → avibe #631 rework.

---

## Appendix A — relationship to `vt`

**Borrow (the ≈1.1k-LOC pure core ideas):** `AesGcmCrypto`, `derive_dek` (HKDF), the AEAD-with-AAD discipline, the v2 envelope + **DEK-release** protocol, `AuthCache`'s rigor (as our grant cache), and the zeroize discipline throughout.

**Don't inherit (the ≈3.6k-LOC macOS shell):** the Keychain-only store, the SSH-agent user surface, FIDO2 enrollment, TOTP, the remote-sudo PAM path, the `VT_AUTH` shared-token channel, and the legacy `vt://mac` format.

**Build fresh for us:** cross-platform store (`file+mlock` → keychain/SE/TPM/KMS), per-record standard/protected policy, `SO_PEERCRED` daemon authorization, scope-typed grants fed by UI/IM approval, the `name+scheme+version` AAD aligned to our columns, a secp256k1 signer, and the browser-sign path for protected ETH keys.

Net: `vt` proves the model and donates the crypto shapes; `avault` is the clean, cross-platform, agent-shaped custody core those shapes belong in.

---

## Appendix B — cryptographic primitives (review reference)

Concrete, implementation-ready values for every step.

| Step | Primitive / parameters |
|---|---|
| Symmetric AEAD | AES-256-GCM · 96-bit nonce · 128-bit tag |
| DEK / master / VMK | 256-bit, CSPRNG |
| DEK wrap | AES-256-GCM key-wrap (under master key or VMK) |
| AAD binding | `name ‖ scheme ‖ version` |
| Blind-box sealing | HPKE (RFC 9180) · DHKEM-X25519-HKDF-SHA256 · AES-256-GCM → `{enc, ct‖tag}` |
| Password KDF | scrypt `N=2^15, r=8, p=1` → 256-bit KEK |
| Passkey factor | WebAuthn PRF extension (CTAP2 `hmac-secret`) → 32 B → KEK |
| Signing | ECDSA / secp256k1 · EIP-155 / EIP-1559 · keccak256 digest |
| Browser libs | `@noble/curves`, `@noble/hashes`, WebCrypto |
| Rust libs | `aes-gcm`, `hkdf`, `hpke`, `x25519-dalek`, `k256`, `zeroize`, `subtle` |
| Resident-agent auth | `SO_PEERCRED` (Linux) / `LOCAL_PEERCRED` (macOS) on the unix socket |
| Memory hardening | `mlock(2)` · `prctl(PR_SET_DUMPABLE, 0)` · `madvise(MADV_DONTDUMP)` |
| At-rest storage | SQLite, base64 text columns (`ciphertext` / `nonce` / `wrap_meta`) |

These are starting recommendations, not frozen choices — items #2 (envelope) and #5 (pubkey trust) in §16 may still move them.

---

## Appendix C — avault interface & transport

### Minimal interface

For **User Vault** there is no `decrypt → plaintext` verb. A value may be delivered or used to sign, but `avault` never returns it or its custody keys to the caller. The runtime credential and mail interfaces are separate from the verbs below.

| Verb | Input | Output | Purpose |
|---|---|---|---|
| `pubkey` | — | X25519 public key + fingerprint | one-shot `pubkey` supports blind-box create; protected DEK release uses the resident agent's ephemeral `pubkey` frame |
| `seal` | blind box (the value) + name/scheme | envelope `{ciphertext, nonce, wrap_meta}` | standard-tier create: open box → wrap DEK under master → return ciphertext (never plaintext) |
| `generate-secret` (Avibe requires >=0.1.14) | record name + validated password/hex/base64 recipe | existing Sealed envelope only | generate and seal a new Standard static record inside avault; no plaintext input or output |
| `deliver` | envelope + mode (`run` / `fetch` / `inject`) | exit code / response body | one-shot standard-tier delivery uses the master key; protected delivery uses resident-agent grants, never inline DEK boxes |
| `sign` | key envelope + digest/tx | signature (public) | one-shot standard-tier signing; protected signing uses resident-agent grants or browser-local signing |
| `key export` / `key import` | passphrase (stdin) | encrypted backup / ok | back up, migrate, restore the master key |

The resident agent (P2) adds `grant` / `release`: cache a scope's DEK-set for a TTL so repeated uses in-window skip re-unlock. Standard-tier signing of an ETH key is `sign`; protected-tier ETH signing happens entirely in the browser and never reaches this interface.

### Blind-box AAD contract

Browser blind boxes use HPKE Base mode with DHKEM-X25519-HKDF-SHA256, HKDF-SHA256, AES-256-GCM. The JSON scheme is `hpke-x25519-hkdfsha256-aes256gcm-v1`; HPKE `info` is `avault:blind-box:v1`. The HPKE AAD is operation-bound bytes:

```text
"avault:blind-box:aad:v1"
  || field(purpose)
  || field(name)
  || field("machine-aesgcm-v1")
  || field(0x01)
  || field(scope_type or "")
  || field(scope_ref or "")
  || field(sign_scheme or "")
  || field(digest or "")
  || field(approval_nonce or "")
  || field(approval_expires_at_unix_be or "")
  || field(operation_hash or "")
```

`field(x)` is `uint32_be(len(x)) || x`; strings are UTF-8; signing digests and operation hashes are raw 32-byte values. Protected DEK blind boxes require approval metadata and are accepted only by the resident agent; one-shot CLI paths reject inline `dek_blindbox` / `approval` fields. Agent grants authenticate `scope_type` and `scope_ref` directly in AAD and bind the grant TTL in `operation_hash`: agent delivery uses `"agent-deliver"`, name, `ttl_secs_u64_be`; agent signing uses `"agent-sign"`, scheme, raw digest, `ttl_secs_u64_be`. The shared byte vectors live in `tests/vectors/p2_core_crypto.json` in the avault repo and are mirrored into the browser tests.

### Transport

**Neither transport returns User Vault plaintext or custody keys.** The local Avibe service can receive its own `sys.*` credentials via CLI `system unseal` or resident `system.unseal`. Only the local Avibe mail service receives opened letter bytes, via one-shot `avault mail open` on private pipes.

- **P1 — CLI subprocess (askill-shaped).** Avibe spawns the `avault` binary. Control args via argv/JSON; **bulk blobs (blind boxes, ciphertext) via stdin** (kept out of argv so they don't show in `ps`); results via **stdout JSON**. The `run` child inherits stdio. One-shot: use the key, zeroize, exit.
- **P2 — resident agent (unix socket).** `avault agent` listens on `~/.avibe/run/avault.sock` (0600) and exchanges **length-prefixed JSON frames**. Authorization is **`SO_PEERCRED` (Linux) / `LOCAL_PEERCRED` (macOS)**: `avault` reads the connecting peer's uid/pid to confirm it is the same-user Avibe daemon — **no shared token**, so no decrypt-authorizing secret is re-introduced into Python. The agent is resident so it can hold the grant DEK-cache and act as the signing oracle (keys held across calls).

### Where avault's own keys live (esp. Linux without a Keychain)

- **The blind-box X25519 receiver keypair is ephemeral and in-memory.** It is only used to open blind boxes, so it is generated at agent start (or per CLI invocation) and **never written to disk**. The public key is published on demand; the protected tier pins/attests the *current* public key (re-pin on agent restart). This leaves **only the master key** needing durable secure storage.
- **Master-key store on Linux (strongest available wins):**
  - **TPM 2.0** (present on most Linux hosts) — seal the master key to the TPM; the wrapping key never leaves the chip, optionally bound to PCRs/policy. This is the Linux analog of Keychain/Secure Enclave.
  - **systemd-creds / kernel keyring** — unseal at service start (via TPM or a host key) into non-swappable kernel memory; good for headless services.
  - **`file (0600) + mlock`** (the no-hardware floor) — owned by the service user, kept out of swap and coredumps.
- **Honest floor:** with no hardware root and no operator factor, the master key's at-rest protection reduces to the **OS user account** (the fundamental law again). `file+mlock` is plaintext-at-rest: it resists other users / remote / a stolen disk (with full-disk encryption), but not an attacker already running as your uid. Optional hardening: wrap the master key under a **boot-time passphrase KEK** or a **cloud KMS KEK** (stronger at rest, at the cost of headless start or a network + bootstrap credential). And note: the **protected tier stores nothing decryptable on the box at all** — for high-value secrets, that side-steps the Linux at-rest question entirely.

### Authentication — who may call avault

- **Other users / remote: refused.** The socket is `0600`, owned by the service user; `avault` checks the kernel-supplied peer **uid** (`SO_PEERCRED`/`LOCAL_PEERCRED`, unforgeable) and accepts only its own uid. There is no network listener. The P1 CLI is `fork`/`exec`-ed directly by the daemon, so there is no "someone else connects" surface at all.
- **Another program running as the *same* user: can call avault — by design.** The standard tier's boundary *is* the OS account: an attacker already running as your uid can read the `file+mlock` master key, `ptrace` the daemon, etc. — so refusing same-uid callers would be security theater.
- **Why same-uid is still acceptable — three backstops + one root answer:**
  1. **Narrow User Vault interface** — even for same-uid callers, neither `system unseal` nor `mail open` accepts User Vault ciphertext.
  2. **Full audit** — every call is recorded.
  3. **Hardware non-extractability** — with TPM/SE the key can't be exfiltrated; an attacker can at most *coerce a use* (which is audited), not steal the key.
  4. **Root answer = the protected tier** — `avault` has no VMK and cannot decrypt without a browser-released DEK, so for high-value secrets "who can call avault" stops mattering; the cryptography enforces it.
