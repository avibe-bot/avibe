# Remote Access system credentials

The tunnel token, the instance secret and the session secret can be kept by avault instead of in `config.json`. This release reads that form. It does not write it: `REMOTE_ACCESS_SEALING_ENABLED` is off, and an installation that has never sealed anything behaves as before.

## The form

- `config.json` holds references only. The envelopes are in `state/vault/system/remote.vibe_cloud/`.
- They are sealed under **a key file of their own**, `state/vault/remote-access/machine.key`, written by avault with owner-only access (mode 0600; an owner-only ACL on Windows). Avibe opens them with avault's one-shot command and `--store file`. They never ask the macOS Keychain or a TPM, so the login session does not matter. The resident agent and the User Vault keep the host's default store.
- The session credential is either one secret or a document `{v, signing_key, filing_key, filing_key_verifies_until}`. `signing_key` signs sign-ins, OAuth handshakes and private Show Page visits. `filing_key` is the name this pairing's devices, notifications, mail and Health data are filed under, and never changes with the signing key. Until `filing_key_verifies_until`, a sign-in signed with `filing_key` is still verified. Pairing, reset and rotation replace the document as a whole.

## Rules

- Never copy a resolved value to settings, diagnostics or a new identity format. A change in storage alone must not change a cookie, binding, journal, mail scope or push receipt.
- Unseal before writer locks, pin only matching immutable generations inside them, and defer while custody is unavailable.
- Only verified damage admits local repair. What this version cannot read pauses Remote Access and is tried again; it is never called damage.
- A restart first opens the credentials as the next start will, and is refused if it cannot.
- Keep `/ready` unchanged; report incidents through `/api/health`.

No change to the User Vault, the avault protocol or hosted custody.
