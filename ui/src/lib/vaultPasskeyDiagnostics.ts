import { apiFetch } from './apiFetch';

export type VaultPasskeyStage = 'window_open' | 'present' | 'dispatch' | 'reply' | 'handoff';
type VaultPasskeyOperation = 'setup' | 'unlock' | 'static_seal' | 'approval';

// Keep this allowlist in sync with the UI server. Sandbox errors may carry arbitrary text.
const codes = new Set([
  'authorization_cancelled', 'authorization_popup_blocked', 'authorization_window_closed',
  'authorization_window_timeout', 'passkey_cancelled', 'passkey_prf_unavailable',
  'sandbox_ready_timeout', 'sandbox_request_timeout', 'sandbox_unavailable',
  'seal_failed', 'setup_failed', 'setup_popup_blocked', 'setup_window_closed', 'setup_window_timeout', 'unlock_failed',
]);

export function reportVaultPasskeyHandoff(operation: VaultPasskeyOperation, stage: VaultPasskeyStage, errorCode?: string): void {
  const code = errorCode && codes.has(errorCode) ? errorCode : 'other';
  if (code === 'setup_popup_blocked' || code === 'authorization_popup_blocked') stage = 'window_open';
  // A sandbox report with this code counts toward handoff only when the reserved window is still
  // open. This is a pairing/presentation failure, not evidence that the native card was visible.
  if (code === 'authorization_window_closed') stage = 'present';
  void apiFetch('/api/vault/desktop-passkey-handoff', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ operation, stage, code }),
    keepalive: true,
  }).catch(() => undefined);
}
