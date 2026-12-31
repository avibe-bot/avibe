/**
 * Rollout gates for Two Independent Passkeys UI.
 *
 * Default in `3.3.0` (`add` enabled, 2-key replace/revoke disabled):
 * - Opens `[添加第二把]` (`isTwoPasskeysAddEnabled() === true`) with the rollback warning
 *   explaining that adding a second passkey prevents rolling back to `3.2.14`. Adding only
 *   appends copy #2 (`minCopies = 2`) and never modifies or deletes the first passkey.
 * - Keeps 1-key legacy `[更换]` unchanged (routed through the browser on the Desktop App) and
 *   keeps 2-key per-key `[更换]` / revoke / take-away shut (`isTwoPasskeysManagementEnabled() === false`),
 *   so 2-key Settings stay read-only and the first passkey always keeps opening.
 * - Setting `VITE_VAULT_TWO_PASSKEYS_MANAGE=false` disables BOTH add and 2-key management
 *   (full Stage-1 rollback mode). Setting `VITE_VAULT_TWO_PASSKEYS_ADD=false` disables add only.
 * - Setting `VITE_VAULT_TWO_PASSKEYS_MANAGE=true` enables full Stage-2 management (per-key
 *   replace/revoke and direct banner launch).
 *
 * Strictly build-time only (no runtime `localStorage` or `window` toggle).
 */
export function isTwoPasskeysAddEnabled(): boolean {
  return (
    import.meta.env.VITE_VAULT_TWO_PASSKEYS_MANAGE !== 'false'
    && import.meta.env.VITE_VAULT_TWO_PASSKEYS_ADD !== 'false'
  );
}

export function isTwoPasskeysManagementEnabled(): boolean {
  return import.meta.env.VITE_VAULT_TWO_PASSKEYS_MANAGE === 'true';
}
