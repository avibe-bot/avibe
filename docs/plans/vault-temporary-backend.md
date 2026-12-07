# Temporary Vault backend contract

## Boundary

- `vibe vault request NAME --temp [MINUTES]`: integer 5–1440, default 15 when the option has no value. The one-time form's deadline is unchanged. Pending request metadata has `temporary` and `temporary_minutes`.
- `POST /api/vault/secrets` fulfills by `provision_request_id`. A temporary request forces static Standard before sealing. The row has its own `expires_at` starting at save and does not store tags or links. Its default and extra fields use the existing Standard browser blind boxes.
- Metadata edits and file/reveal delivery are refused. Run and fetch verify identity/deadline before avault handoff. On expiry they refuse with `secret_expired` and commit deletion separately from the aborted delivery. A sweep runs in the existing Vault callback scans, including startup reconciliation. An expired row deleted by the sweep has a value-free audit entry, so an authorized caller still gets `secret_expired` until the name is reused.
- `vibe vault release NAME` takes its Session from the same invocation context as `withdraw`, not an argument; only the matching requesting Session may release. Owner delete is unchanged. History records the name, creation time, deletion time, reason, and completed uses, not the envelope. Deleting a Vault row cannot recall an already-delivered value or remove independently made backups.

## Verification

- Use the hermetic Vault test engine for bounds, forced custody, fields, expiry at run/fetch, restart sweep recovery, edits/inject, release, name reuse and the predecessor's SQL view. Assert the expiry index is used on the periodic path.
- Verify migration after the SQLite opener prerequisite. Verify the HTTP route and CLI on an isolated installed Incus build with a synthetic value, using the real browser blind-box helper and a five-minute clock without overrides.
- Require exact-head Codex, CI and independent Gemini 4 security review. No Skill copy in this PR.
