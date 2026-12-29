/**
 * Two-stage rollback-safe rollout gate for Two Independent Passkeys management UI.
 *
 * Stage 2 (default `true`): enables `[添加第二把]` creation, per-key `[更换]`, and the
 * one-time single-key backup notice.
 *
 * Stage 1 rollback / tests: set `VITE_VAULT_TWO_PASSKEYS_MANAGE=false` at build time to keep
 * 2-copy read/unlock, on-the-spot failover (`preferredCredentialId`), `/passkey/verified` +
 * `/passkey/drifted` reporting, plain stale-tab unlock copy, and Manager coarse status without
 * exposing `[添加第二把]` creation or the one-time single-key backup banner.
 * Strictly build-time only (no runtime `localStorage` or `window` toggle).
 */
export function isTwoPasskeysManagementEnabled(): boolean {
  return import.meta.env.VITE_VAULT_TWO_PASSKEYS_MANAGE !== 'false';
}
