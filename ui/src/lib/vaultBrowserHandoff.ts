import { useSyncExternalStore } from 'react';

import {
  canRunDesktopVaultPasskey, desktopVaultPages, desktopVaultPasskeyQuestion, isDesktopShell,
  type DesktopVaultPasskeyWord,
} from './desktopShell';
import { openLinkInNewContext } from './pwaNavigation';
import { noteVaultHandoff } from './vaultHandoffReturn';
import { getProtectedVaultCopies } from './vaultPasskeys';

/**
 * Why this document hands protected-vault passkey steps to the user's browser, or null when it
 * runs them itself.
 *
 * - `desktop`: a desktop shell without the passkey capability. Its web view offers WebAuthn only
 *   to apps associated with the sandbox, and it sends every new window to the system browser, so
 *   the sandbox's top-level authorization window never reaches its opener.
 * - `fallback`: a shell with the capability, where a passkey step already failed in the app during
 *   this page's life (see {@link recordVaultPasskeyOutcome}).
 *
 * Either way setup, unlock, protected approvals, and reveals run in the same Workbench opened in
 * the browser. This decides what the page offers, never what is allowed: the sandbox enforces.
 */
export type VaultPasskeyHandoff = 'desktop' | 'fallback';

// In memory for the page's life, never stored. What makes a step fail in the app (the shell
// refusing the window, the system not offering this app the passkey, a passkey without PRF) does
// not change while the page is open, so another in-app try could only fail again. A reload or a
// relaunch tries the app again, by which time the system may have fetched the association (it does
// so after first launch) or a fixed shell may be running; a stored flag would keep the user in
// the browser after the cause is gone, with nothing in the app to undo it.
let fallbackReason: 'prf' | 'other' | null = null;
// Some failures in the app look exactly like a user's cancel. A system refusal before any passkey
// sheet reaches the sandbox as the same `NotAllowedError` a cancel does, so it reports
// `passkey_cancelled` (the protected seed-phrase window reports both as `authorization_cancelled`).
// One such cancel is respected; a second in a row with no passkey step succeeding in between offers
// the browser rather than loop. A reserved window that is still open when pairing fails is never a
// user cancel and switches to the browser on the first occurrence (see `immediateFallback`).
let cancelsInARow = 0;
const CANCELS_BEFORE_BROWSER = 2;
// An app that serves the sandbox itself remembers, on this Mac, with which of the vault's passkeys a
// step has worked in it. While the vault has these, a later refusal is no reason to go to the browser,
// which would load the sandbox from the network. Any change of them (a new one may live only in a
// browser) brings the offer back, as does a passkey without PRF; someone whose passkey only the browser
// has never gets here.
const WORKED_IN_APP_KEY = 'avibe.vault.passkeyWorkedInApp';
function vaultPasskeyIds(): string | null {
  const ids = getProtectedVaultCopies().map((copy) => copy.credentialId);
  return ids.length && ids.every(Boolean) ? [...ids].sort().join(' ') : null;
}
function workedInApp(): boolean {
  try {
    const ids = desktopVaultPages() && vaultPasskeyIds();
    return !!ids && window.localStorage.getItem(WORKED_IN_APP_KEY) === ids;
  } catch {
    return false;
  }
}
function rememberWorkedInApp(): void {
  try {
    const ids = desktopVaultPages() && vaultPasskeyIds();
    if (ids) window.localStorage.setItem(WORKED_IN_APP_KEY, ids);
  } catch {
    // Without storage the browser stays on offer, as before.
  }
}
// The failure that moved the page, so only the attempt it ended says so (see `isVaultPasskeyFallback`).
const movedBy = new WeakSet<object>();
const listeners = new Set<() => void>();

export function vaultPasskeyHandoff(): VaultPasskeyHandoff | null {
  if (!isDesktopShell()) return null;
  if (!canRunDesktopVaultPasskey()) return 'desktop';
  return fallbackReason ? 'fallback' : null;
}

/** Whether this document must hand protected-vault passkey steps to the user's browser. */
export function vaultPasskeyNeedsBrowser(): boolean {
  return vaultPasskeyHandoff() !== null;
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/**
 * {@link vaultPasskeyHandoff}, re-rendering when an in-app failure switches to the browser, so a
 * surface already on screen never offers a step that can only fail again.
 */
export function useVaultPasskeyHandoff(): VaultPasskeyHandoff | null {
  return useSyncExternalStore(subscribe, vaultPasskeyHandoff, () => null);
}

export function useVaultPasskeyPrfFallback(): boolean {
  return useSyncExternalStore(subscribe, () => vaultPasskeyHandoff() === 'fallback' && fallbackReason === 'prf', () => false);
}

// The user ended the step: a passkey prompt or the sandbox window dismissed, or the attempt
// superseded. `passkey_cancelled` is counted separately (see `cancelsInARow`).
const CANCELLED = new Set([
  'authorization_cancelled', 'authorization_window_closed', 'setup_window_closed', 'vault_operation_aborted', 'sandbox_reset',
]);
// The same answer would come back in a browser: the request or its context is stale or invalid,
// this Avibe and the pinned sandbox disagree, or the vault itself is in a state the user must change.
const NOT_WHERE_IT_RUNS = new Set([
  'sandbox_integrity_failed', 'sandbox_unreachable', 'sandbox_offline', 'sandbox_build_mismatch', 'sandbox_capability_mismatch', 'build_hash_mismatch',
  'passkey_not_configured', 'passkey_multiple_not_supported', 'parent_value_seal_disabled',
  'passkey_wrong_credential', 'passkey_uv_missing', 'passkey_prf_mismatch',
  'policy_downgrade_unavailable', 'protected_hd_unavailable', 'standard_upgrade_unavailable', 'passkey_rotate_unavailable', 'sandbox_curve_unsupported',
  'standard_upgrade_verify_failed', 'standard_upgrade_authorization_failed',
  'sandbox_not_visible',
  // The app serves the sandbox itself and could not: that is the app's to mend.
  'sandbox_app_unavailable', 'sandbox_app_outdated',
  'sandbox_browser_required', 'sandbox_entry_unavailable', 'sandbox_browser_unavailable',
]);
const notWhereItRuns = (code: string): boolean =>
  NOT_WHERE_IT_RUNS.has(code) || code.startsWith('invalid_') || code.startsWith('context_')
  || code.startsWith('policy_context_') || code.startsWith('standard_upgrade_context_')
  || code.startsWith('upgrade_') || code.startsWith('rotation_') || code.endsWith('_invalid');

/**
 * The vault sandbox client reports how each passkey-bearing step ended (`null` for success). In a
 * shell that runs these steps itself, any failure other than the user cancelling switches this
 * page to the browser hand-off: the window could not be opened, the passkey was not offered, or
 * the ceremony errored. Elsewhere it does nothing. `cancelMayBeFailure`: the client knows this
 * step reports an in-app failure as the cancel it ended with, so that cancel counts like
 * `passkey_cancelled` (see `cancelsInARow`). `immediateFallback`: the client proved the failure
 * cannot be a user cancel (for example, a reserved window still sitting open on `authorization_window_closed`),
 * so it switches to the browser on the first occurrence. `staysInApp`: the app asked the Mac and it did
 * not say `confirmed` (see {@link macOnPasskeyFailure}). Returns true when this step caused the handoff.
 */
export function recordVaultPasskeyOutcome(
  error: unknown,
  cancelMayBeFailure = false,
  immediateFallback = false,
  staysInApp = false,
): boolean {
  if (!canRunDesktopVaultPasskey() || fallbackReason) return false;
  if (error == null) {
    cancelsInARow = 0;
    rememberWorkedInApp();
    return false;
  }
  const code = typeof error === 'object' && 'code' in error && typeof error.code === 'string' ? error.code : 'sandbox_error';
  if (notWhereItRuns(code)) return false;
  if (!immediateFallback) {
    if (code === 'passkey_cancelled' || cancelMayBeFailure) {
      cancelsInARow += 1;
      if (cancelsInARow < CANCELS_BEFORE_BROWSER) return false;
    } else if (CANCELLED.has(code)) {
      return false;
    }
  }
  if (code !== 'passkey_prf_unavailable' && (staysInApp || workedInApp())) return false;
  fallbackReason = code === 'passkey_prf_unavailable' ? 'prf' : 'other';
  if (typeof error === 'object') movedBy.add(error);
  for (const listener of [...listeners]) listener();
  return true;
}

/**
 * What the Mac says about the app when a passkey step failed in a way that may be its refusal; null where
 * the app cannot ask, or the failure says by itself that it is none. A Mac that has not confirmed the app
 * ends every step like a cancel. That passes by itself and says nothing about the passkey, so the step
 * stays in the app and says so. Only `confirmed` leaves the browser on offer: the passkey may live there.
 */
export async function macOnPasskeyFailure(
  error: unknown,
  cancelMayBeFailure = false,
  immediateFallback = false,
): Promise<DesktopVaultPasskeyWord | null> {
  const ask = desktopVaultPasskeyQuestion();
  const code = typeof error === 'object' && error !== null && 'code' in error ? String(error.code) : 'sandbox_error';
  // Without PRF the passkey itself has answered in the app.
  if (!ask || fallbackReason || code === 'passkey_prf_unavailable' || notWhereItRuns(code)) return null;
  if (!immediateFallback && !cancelMayBeFailure && CANCELLED.has(code)) return null;
  return ask();
}

/**
 * Whether passkey steps keep ending as a cancel although the app keeps them. The system may be
 * refusing without ever showing its sheet, so calling it a cancel once more would explain nothing.
 */
export function passkeyKeepsBeingRefused(): boolean {
  return cancelsInARow >= CANCELS_BEFORE_BROWSER && !fallbackReason;
}

/**
 * Why there is no secure window when the click opened none. A browser may have blocked it, which the
 * user can change there; an app that serves the sandbox itself and keeps the step has no such setting.
 */
export function refusedWindowReason(): 'popup_blocked' | 'app_unavailable' {
  return desktopVaultPages() && !vaultPasskeyHandoff() ? 'app_unavailable' : 'popup_blocked';
}

/**
 * Whether `error` ended a passkey step because this page moved to the browser hand-off: it is the
 * failure that moved it, or the refusal of a step that would have started here afterwards. The
 * surface's hand-off note then says what happened, so the raw error is not shown beside it. Any
 * other error, including one from a step that never asks for the passkey, is still the surface's.
 */
export function isVaultPasskeyFallback(error: unknown): boolean {
  if (!fallbackReason || typeof error !== 'object' || error === null) return false;
  return movedBy.has(error) || ('code' in error && error.code === 'sandbox_browser_required');
}

/**
 * A Vaults step the desktop app hands to the browser, where the Vaults page resumes it at the point
 * the user left and stops at the first click the step needs (a passkey prompt or the sandbox window
 * only starts from one). What identifies the step travels, and so does a choice of the Protected
 * tier; the draft stays behind, and above all a secret value never appears in a URL.
 */
export type VaultBrowserStep =
  /** Review or answer a pending request; `startProtected` reopens a provision answer on Protected. */
  | { kind: 'request'; requestId: string; startProtected?: boolean }
  /** Add a new protected secret, fixed to `name` when an agent asked for it by name. */
  | { kind: 'add'; name?: string }
  /** Open the `.env` multi-field import dialog in the browser. */
  | { kind: 'import' }
  /** Replace fields of an existing protected secret. */
  | { kind: 'edit'; secretName: string }
  /** Show a protected secret's value. */
  | { kind: 'reveal'; secretName: string; field?: string }
  /** Open the one-way Standard -> Protected confirmation dialog (waits for explicit click). */
  | { kind: 'upgrade'; secretName: string }
  /** Open Protected Vault Settings to change the Vault passkey in the browser. */
  | { kind: 'passkey-change' }
  /** Open Protected Vault Settings to add a second Vault passkey in the browser. */
  | { kind: 'passkey-add' };

// `request_id` is also the deep link Avibe sends to IM (`vault_request_url`). `from` and `session`
// mark a step the desktop app handed off, and the conversation it was handed off from.
const STEP_PARAMS = ['request_id', 'protection', 'add', 'import', 'name', 'edit', 'reveal', 'upgrade', 'passkey_change', 'passkey_add', 'field', 'from', 'session'];

// What the desktop shell's `avibe://session/<id>` link accepts (`runtime-host/src/deep_link.rs`).
const DEEP_LINK_ID = /^[A-Za-z0-9._-]{1,128}$/;
const validSessionId = (id: string | null | undefined): id is string =>
  id != null && DEEP_LINK_ID.test(id) && id !== '.' && id !== '..';

/** The conversation the desktop app shows, which the browser tab can link back to. */
function currentChatSession(): string | null {
  const match = /^\/chat\/([^/]+)/.exec(window.location.pathname);
  const id = match?.[1];
  return validSessionId(id) ? id : null;
}

/** Opens Vaults in the user's browser on `step`. */
export function openVaultsInBrowser(step: VaultBrowserStep): void {
  const url = new URL('/vaults', window.location.origin);
  const params =
    step.kind === 'request'
      ? { request_id: step.requestId, ...(step.startProtected ? { protection: 'protected' } : {}) }
      : step.kind === 'add'
        ? { add: 'protected', ...(step.name ? { name: step.name } : {}) }
        : step.kind === 'import'
          ? { import: 'protected' }
          : step.kind === 'edit'
          ? { edit: step.secretName }
          : step.kind === 'upgrade'
            ? { upgrade: step.secretName }
            : step.kind === 'passkey-change'
              ? { passkey_change: '1' }
              : step.kind === 'passkey-add'
                ? { passkey_add: '1' }
                : { reveal: step.secretName, ...(step.field ? { field: step.field } : {}) };
  for (const [key, value] of Object.entries(params)) url.searchParams.set(key, value);
  url.searchParams.set('from', 'desktop');
  const session = currentChatSession();
  if (session) url.searchParams.set('session', session);
  noteVaultHandoff(step);
  openLinkInNewContext(url.toString());
}

/** A step the desktop app handed to this browser tab, and the conversation to link back to. */
export type DesktopVaultHandoff = { step: VaultBrowserStep; session: string | null };

/** The desktop hand-off a Vaults URL carries; an IM link or a plain visit carries none. */
export function readDesktopVaultHandoff(params: URLSearchParams): DesktopVaultHandoff | null {
  if (params.get('from') !== 'desktop') return null;
  const step = readVaultBrowserStep(params);
  if (!step) return null;
  const session = params.get('session');
  return { step, session: validSessionId(session) ? session : null };
}

/** The step a Vaults URL carries, whether the desktop app handed it off or IM linked to a request. */
export function readVaultBrowserStep(params: URLSearchParams): VaultBrowserStep | null {
  const requestId = params.get('request_id')?.trim();
  if (requestId) return { kind: 'request', requestId, startProtected: params.get('protection') === 'protected' };
  if (params.get('add') === 'protected') return { kind: 'add', name: params.get('name')?.trim() || undefined };
  if (params.get('import') === 'protected') return { kind: 'import' };
  const editName = params.get('edit')?.trim();
  if (editName) return { kind: 'edit', secretName: editName };
  const upgradeName = params.get('upgrade')?.trim();
  if (upgradeName) return { kind: 'upgrade', secretName: upgradeName };
  if (params.get('passkey_change') === '1') return { kind: 'passkey-change' };
  if (params.get('passkey_add') === '1') return { kind: 'passkey-add' };
  const secretName = params.get('reveal')?.trim();
  const field = params.get('field')?.trim();
  return secretName ? { kind: 'reveal', secretName, ...(field ? { field } : {}) } : null;
}

/** `params` without a step, so a step resumed once doesn't resume again on reload. */
export function withoutVaultBrowserStep(params: URLSearchParams): URLSearchParams {
  const next = new URLSearchParams(params);
  for (const key of STEP_PARAMS) next.delete(key);
  return next;
}
