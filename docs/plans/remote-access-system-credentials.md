# Remote Access system credentials

avault keeps the tunnel token, the instance secret and the session secret. `config.json` holds references only.

## The form

- The envelopes are in `state/vault/system/remote.vibe_cloud/`, sealed under **a key file of their own**, `state/vault/remote-access/machine.key`, written by avault with owner-only access (mode 0600; an owner-only ACL on Windows). Avibe opens them with avault's one-shot command and `--store file`. They never ask the macOS Keychain or a TPM, so the login session does not matter. The resident agent and the User Vault keep the host's default store.
- What the key file protects: a copy of `config.json` opens nothing. A copy of the whole Avibe folder has the key as well.
- The session credential is a document `{v, signing_key, filing_key, filing_key_verifies_until}`, or one secret for both uses. `signing_key` signs sign-ins, OAuth handshakes and private Show Page visits. `filing_key` is the name this pairing's devices, notifications, mail and Health data are filed under, and never changes with the signing key. Until `filing_key_verifies_until`, a sign-in signed with `filing_key` is still verified. Pairing, reset and rotation replace the document as a whole.
- `state/vault/remote-access/binding.json` is the last good `remote_access` section: addresses and references. It follows every save and is removed when the binding is.

## The move

- After a start the service has confirmed, it seals all three credentials of a plaintext binding in one transaction, or none. It draws a new signing key; the old session secret stays as the filing key and verifies sign-ins for 30 more days, the time after which an unused sign-in ends anyway.
- It waits while a pairing, a reset or a restart is under way, and needs no login session. Without avault it stays as it is and is tried again.
- The release before this one reads the form, so going back one version keeps Remote Access, sign-ins and linked devices.

## Rules

- Never copy a resolved value to settings, diagnostics or a new identity format. A change in storage alone must not change a cookie, binding, journal, mail scope or push receipt.
- Unseal before writer locks, pin only matching immutable generations inside them, and defer while custody is unavailable.
- Only verified damage admits local repair. What this version cannot read pauses Remote Access and is tried again; it is never called damage.
- **A settings file that cannot be read does not take Remote Access with it.** Readers take the section from `binding.json`; nothing overwrites the damaged file, and saves stay refused until it is repaired.
- A restart first opens the credentials as the next start will, and is refused if it cannot.
- Keep `/ready` unchanged; report incidents through `/api/health`.

No change to the User Vault, the avault protocol or hosted custody.
