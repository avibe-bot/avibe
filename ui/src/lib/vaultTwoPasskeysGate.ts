/**
 * Two-stage rollback-safe rollout gate for Two Independent Passkeys management UI.
 *
 * Stage 1 (default `false` in `3.3.0` for rollback safety to `3.2.14`, which rejects 2-key roots):
 * ships 2-copy read/unlock, on-the-spot failover (`preferredCredentialId`), `/passkey/verified` +
 * `/passkey/drifted` reporting, plain stale-tab unlock copy, Manager coarse status, and read-only
 * 2-key Settings display for vaults already upgraded — without exposing `[添加第二把]` creation,
 * per-key `[更换]`, or the one-time single-key backup banner (1-key legacy `[更换]` stays as in
 * `3.2.14`, routed through the browser on the Desktop App, along with empty-vault `Reset`).
 *
 * Stage 2 (planned for `3.3.1` / `test-app` preview / tests): set
 * `VITE_VAULT_TWO_PASSKEYS_MANAGE=true` at build time to enable `[添加第二把]` creation,
 * per-key `[更换]`, and the one-time single-key backup notice.
 * Strictly build-time only (no runtime `localStorage` or `window` toggle) so Stage 1 cannot
 * create 2-copy roots prematurely.
 */
export function isTwoPasskeysManagementEnabled(): boolean {
  return import.meta.env.VITE_VAULT_TWO_PASSKEYS_MANAGE === 'true';
}
