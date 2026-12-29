/**
 * Two-stage rollback-safe rollout gate for Two Independent Passkeys management UI.
 *
 * Stage 1 (default `false` in production builds): ships 2-copy read/unlock, on-the-spot failover
 * (`preferredCredentialId`), `/passkey/verified` + `/passkey/drifted` reporting, plain stale-tab
 * unlock copy, and Manager coarse status — without exposing `[添加第二把]` creation or the
 * one-time single-key backup banner until Stage 1 is the rollback floor.
 *
 * Stage 2 / `test-app` preview: set `VITE_VAULT_TWO_PASSKEYS_MANAGE=true` at build time.
 * Strictly build-time only (no runtime `localStorage` or `window` toggle) so Stage 1 cannot
 * create 2-copy roots prematurely.
 */
export function isTwoPasskeysManagementEnabled(): boolean {
  return import.meta.env.VITE_VAULT_TWO_PASSKEYS_MANAGE === 'true';
}
