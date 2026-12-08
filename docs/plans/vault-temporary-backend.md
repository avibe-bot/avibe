# Temporary Vault backend contract

## Boundary

- `vibe vault request NAME --temp [MINUTES]`: integer 5–1440, default 15 when the option has no value. The one-time form's deadline is unchanged. Pending request metadata has `temporary` and `temporary_minutes`.
- `POST /api/vault/secrets` fulfills by `provision_request_id`. A temporary request forces static Standard before sealing. The row has its own `expires_at` starting at save and does not store tags or links. Its default and extra fields use the existing Standard browser blind boxes.
- Metadata edits and file/reveal delivery are refused. Avibe checks identity and deadline before dispatching run/fetch; expiry refusal is `secret_expired`, and deletion commits separately from a refused delivery. The existing Vault callback scan sweeps expired material at startup and periodically. A same-OS-user process is outside the Standard tier's trust boundary; between expiry and deletion, the sealed material still exists on disk. An admitted operation may already be in flight when the deadline passes. No change to avault or its protocols.
- `vibe vault release NAME` uses the same Vault use authorization as `run` and refuses ordinary secrets. The separate owner delete flow is unchanged. Expiry/history uses value-free evidence and the original Vault use access policy. Nothing can recall an already-delivered value or remove an independent backup.

## Storage and compatibility correction

- 0109 creates a value-free, independent lifetime table with the original request ID, immutable parent secret ID and a parent representation binding. The old tables and ordinary write semantics do not change. No general trigger, partial-index DDL, compatibility-checker exemption, new epoch, or dependency. The revision's literal reentrant DDL permits replay over an unversioned head-shaped registry.
- The opaque bundle stays in the already SQL-denied `vault_secrets` table, including under earlier binaries. Its legacy default envelope columns are null, and the named-field column stores a versioned object outside the older field-array grammar. The parent reserves the live name. A changed or missing parent must not use the temporary envelope; clean up the orphan by ID without deleting a credential replaced by an older writer. Predecessor fallback can lose a temporary entry; it cannot serve or promote its sealed value. Ordinary writes must remain valid.
- Persist a separate internal temporary provision type so the predecessor's ordinary settlement never treats its card as ordinary. Keep the public projection unchanged. Bind fulfillment atomically to the exact request and saved record. Generated continuation commands carry `--provision-request-id ID`; the delivery path refuses stale bindings even when the name has been reused.

## Verification

- Use the hermetic Vault test engine for bounds, forced custody, fields, expiry at run/fetch, restart sweep recovery, edits/inject, release, name reuse and the predecessor's SQL view. Assert the expiry index is used on the periodic path.
- Verify the real migration graph (classification, pre-cut opener, fresh/unversioned replay) and ordinary compatibility using the published epoch-4 predecessor boundary. Verify normal request/save and expiry through HTTP and CLI on an isolated installed build with a synthetic browser blind box. Establish the supported fresh-instance Session before taking the five-minute wall-clock sample.
- Require exact-head Codex, CI and the independent GPT credential review on the corrective delta. No Skill or UI copy in this PR.
