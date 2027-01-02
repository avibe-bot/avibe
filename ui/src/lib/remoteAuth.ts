import { isRetiredAddressResponse, noteRetiredAddressResponse } from './addressRetired';
import { clearLocalSnapshots, forgetLocalSnapshots } from './localSnapshots';
import { forgetBootSession } from './bootSession';
import { wipeLocalStore } from './localStore';
import { isNativeShell, reportNativePageReloadReason } from './native';
import { isIosDevice, isStandalonePwa } from './platform';
import { leadsItself, noteSignedIn, SIGNED_OUT_PATH, signedOutHere } from './signedOutHere';

export const REMOTE_AUTH_REQUIRED_EVENT = 'avibe.remote-auth-required';
export const REMOTE_AUTH_STATE_EVENT = 'avibe.remote-auth-state';
const REMOTE_LOGIN_PATH = '/auth/login';
/** The longest a login redirect waits for the local message store's wipe. */
const LOGIN_WIPE_WAIT_MS = 1500;
const SETUP_CHECK_BYPASS_PATHS = new Set([
  '/settings/diagnostics',
  '/settings/diagnostics/logs',
  '/admin/logs',
  '/admin/settings/diagnostics',
]);
// Routes that own their setup state. Unlike the diagnostics bypass above, the
// guard checks login, authorization and setup as usual and only declines to
// redirect them to the wizard: the desktop pet shows "finish setting up in
// Avibe" instead of a pet-sized wizard.
const SETUP_REDIRECT_EXEMPT_PATHS = new Set(['/pet']);

type PwaContext = {
  ios: boolean;
  standalone: boolean;
  nativeShell?: boolean;
};

type RemoteSession =
  | { remote: false }
  | {
      remote: true;
      authenticated: boolean;
      authorization_state?: 'current' | 'revoked' | 'unavailable';
    };

export type RemoteAuthorizationState =
  | 'current'
  | 'changed'
  | 'login_required'
  | 'revoked'
  | 'unavailable';

const AUTHORIZATION_RETRY_DELAYS_MS = [1_000, 2_000, 4_000, 8_000, 15_000] as const;
let authorizationRetryIndex = 0;
let authorizationRetryTimer: number | null = null;
let authorizationProbeRunning = false;
let redirectingForRemoteAuth = false;

export function shouldDeferRemoteAuthRedirect(
  context: PwaContext = {
    ios: isIosDevice(),
    standalone: isStandalonePwa(),
    nativeShell: isNativeShell(),
  },
): boolean {
  return context.ios && context.standalone && !context.nativeShell;
}

export function remoteLoginPath(target: string): string {
  const next = target.startsWith('/') && !target.startsWith('//') ? target : '/';
  return `${REMOTE_LOGIN_PATH}?next=${encodeURIComponent(next)}`;
}

/** Where a page goes by itself once its session has ended: to the sign-in, but not for somebody who signed out here. */
export const pathAfterSession = (target: string): string => (signedOutHere() ? SIGNED_OUT_PATH : remoteLoginPath(target));

export function isSetupCheckBypassed(path: string): boolean {
  return SETUP_CHECK_BYPASS_PATHS.has(path);
}

export function isSetupRedirectExempt(path: string): boolean {
  return SETUP_REDIRECT_EXEMPT_PATHS.has(path);
}

export async function checkRemoteAuthForPath<Session extends RemoteSession>(
  path: string,
  getSession: () => Promise<Session>,
): Promise<{ session: Session; loginRequired: boolean; checkSetup: boolean }> {
  const session = await getSession();
  if (session.remote && session.authenticated) noteSignedIn();
  return {
    session,
    loginRequired: session.remote && !session.authenticated,
    checkSetup: !isSetupCheckBypassed(path),
  };
}

export function deferRemoteAuthRedirect(): boolean {
  if (!shouldDeferRemoteAuthRedirect() || typeof window === 'undefined') return false;
  window.dispatchEvent(new Event(REMOTE_AUTH_REQUIRED_EVENT));
  return true;
}

function dispatchRemoteAuthorizationState(state: RemoteAuthorizationState): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, { detail: { state } }));
}

function clearAuthorizationRetry(): void {
  if (authorizationRetryTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(authorizationRetryTimer);
  }
  authorizationRetryTimer = null;
  authorizationRetryIndex = 0;
}

function scheduleAuthorizationProbe(immediate = false): void {
  if (typeof window === 'undefined' || authorizationProbeRunning) return;
  if (authorizationRetryTimer !== null) {
    if (!immediate) return;
    window.clearTimeout(authorizationRetryTimer);
    authorizationRetryTimer = null;
  }
  const delay = immediate
    ? 0
    : AUTHORIZATION_RETRY_DELAYS_MS[
        Math.min(authorizationRetryIndex, AUTHORIZATION_RETRY_DELAYS_MS.length - 1)
      ];
  authorizationRetryIndex += 1;
  authorizationRetryTimer = window.setTimeout(() => {
    authorizationRetryTimer = null;
    void probeRemoteAuthorization();
  }, delay);
}

async function probeRemoteAuthorization(): Promise<void> {
  if (authorizationProbeRunning) return;
  authorizationProbeRunning = true;
  let nextState: RemoteAuthorizationState = 'unavailable';
  try {
    const response = await fetch('/api/session', {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (isRetiredAddressResponse(response)) {
      // Not a sign-out: the address itself is retired, and that path clears more.
      noteRetiredAddressResponse();
      return;
    }
    const session = await response.json().catch(() => null) as {
      remote?: boolean;
      authenticated?: boolean;
      authorization_state?: 'current' | 'revoked' | 'unavailable';
    } | null;
    if (session?.remote === false || session?.authorization_state === 'current') {
      nextState = 'current';
    } else if (session?.authorization_state === 'revoked') {
      nextState = 'revoked';
    } else if (session?.remote === true && session.authenticated === false) {
      nextState = 'login_required';
    }
  } catch {
    // Keep the default unavailable state. Reporting after the running flag is
    // cleared lets the reporter arm the next bounded retry.
  } finally {
    authorizationProbeRunning = false;
  }
  reportRemoteAuthorizationState(nextState);
}

export function reportRemoteAuthorizationState(state: RemoteAuthorizationState): void {
  // The next cold start must wait for the server instead of booting from an
  // outcome the server has just contradicted.
  if (state === 'login_required' || state === 'revoked') forgetBootSession();
  if (state === 'login_required') {
    // The reader's session ended. Phase 1 cannot recheck what they may see when
    // they sign back in, so their stored history goes (local-sync-store.md D7),
    // before the redirect can unload the page. The wait is bounded: the wipe
    // marks itself pending first, so one the page does not outlive is finished
    // at the next open.
    const wiped = wipeLocalStore();
    clearAuthorizationRetry();
    dispatchRemoteAuthorizationState(state);
    void Promise.race([wiped, new Promise((resolve) => setTimeout(resolve, LOGIN_WIPE_WAIT_MS))])
      .finally(beginRemoteAuthRecovery);
    return;
  }
  // What this reader may see is no longer what the snapshots were taken under. A
  // revoked reader also stops storing until it is authorized again.
  if (state === 'revoked') void forgetLocalSnapshots();
  if (state === 'changed') void clearLocalSnapshots();
  if (state === 'revoked') {
    clearAuthorizationRetry();
    dispatchRemoteAuthorizationState(state);
    return;
  }
  if (state === 'current') {
    clearAuthorizationRetry();
    dispatchRemoteAuthorizationState(state);
    return;
  }
  dispatchRemoteAuthorizationState(state);
  scheduleAuthorizationProbe(state === 'changed');
}

function beginRemoteAuthRecovery(): void {
  if (redirectingForRemoteAuth || typeof window === 'undefined' || leadsItself()) return;
  // iOS Home-Screen OAuth must remain user-initiated or it opens a browser
  // sheet that strands the PWA. The AuthGuard owns that explicit action.
  if (deferRemoteAuthRedirect()) return;

  redirectingForRemoteAuth = true;
  const target = window.location.pathname + window.location.search;
  reportNativePageReloadReason('login_redirect');
  window.location.assign(pathAfterSession(target));
}
