// Direct-to-avibe.bot fetch for the workbench, using a short-lived user token
// brokered by the local backend (GET /api/cloud/token). This lets big payloads
// (voice audio, and future cloud features) go straight to avibe.bot instead of
// relaying through the user's machine over the Cloudflare tunnel.
//
// Lifecycle (see the Show Page sequence diagram):
//  - prewarm: primeCloudToken() at app load → a token is in hand before first use
//  - refresh-ahead: re-mint at ~half the remaining lifetime, and on focus/online,
//    so the token is always warm when the user acts (never a mint on the hot path)
//  - single-flight: concurrent callers share one /api/cloud/token request
//  - 401 safety net: re-mint once + retry (rare; covers revoke / clock skew);
//    refresh failure is final because the request body was already submitted
//  - fallback: before any cloud request, throws CloudUnavailableError when no
//    token can be obtained so callers may use the local relay instead
import { apiFetch } from './apiFetch';
import { subscribeLocalSnapshotPrincipal } from './localSnapshots';
import { onPageReactivated } from './pageActivity';
import { subscribeVoiceConsent, VOICE_CONSENT_REQUIRED_EVENT, voiceSendAllowed } from './voiceConsent';

export type CloudToken = {
  token: string;
  baseUrl: string;
  expiresAt: number;
  /** Optional cloud features avibe.bot declared when it minted this token. */
  capabilities: readonly string[];
};

export type AvibeWebSocket = WebSocket;

export type AvibeWebSocketConnection = {
  socket: AvibeWebSocket;
  /** Capabilities of the token this socket authenticated with, so a caller
   *  gates optional protocol fields on the backend that will parse them. */
  capabilities: readonly string[];
  /** The socket's handshake failed. A browser cannot tell a refused token from a failed
   *  network there, so the token it carried is dropped and a new one minted once: the next
   *  socket or request never rides a token avibe.bot may have refused. */
  invalidate?: () => void;
};

export type AvibeFetchAttemptEvent =
  | { phase: 'started'; attempt: number }
  | { phase: 'response'; attempt: number; status: number; elapsedMs: number };

export type AvibeFetchRequestInit = RequestInit & {
  onAttempt?: (event: AvibeFetchAttemptEvent) => void;
  /** Builds the body for the token an attempt carries (in place of `body`), so optional fields
   *  follow the capabilities of the backend that will parse them, a re-minted token's included. */
  bodyFor?: (capabilities: readonly string[]) => BodyInit;
  /** Rechecked synchronously right before token mint/refresh and before each cloud upload attempt. */
  originGuard?: () => boolean;
};

export class CloudUnavailableError extends Error {
  readonly uploadStarted: boolean;

  constructor(
    message = 'cloud_unavailable',
    options: { uploadStarted?: boolean } = {},
  ) {
    super(message);
    this.name = 'CloudUnavailableError';
    this.uploadStarted = options.uploadStarted ?? false;
  }
}

// Treat a token as expired this many ms early so a request never rides one that
// lapses mid-flight.
const EXPIRY_SKEW_MS = 30_000;
// Floor for the background refresh delay so a near-expired token doesn't busy-loop.
const MIN_REFRESH_DELAY_MS = 30_000;
// Token minting is a local control-plane request. Bound the shared request
// independently so one hung prewarm cannot poison every later caller.
export const CLOUD_TOKEN_MINT_TIMEOUT_MS = 4_000;
// Idle connections to avibe.bot are closed by iOS/NAT after ~30 s in the
// background; refresh `<link rel="preconnect">` on foreground return or
// touch-down once this much time has passed since the last preconnect hint.
export const CLOUD_PRECONNECT_REFRESH_IDLE_MS = 30_000;

let current: CloudToken | null = null;
let inflight: Promise<CloudToken | null> | null = null;
let refreshTimer: ReturnType<typeof setTimeout> | null = null;
let listenersBound = false;
// Bumped when the held token is dropped, so a mint already on its way is not kept.
let generation = 0;
const preconnectedLinks = new Map<string, HTMLLinkElement>();
const preconnectedAt = new Map<string, number>();

const removePreconnectNode = (node: HTMLLinkElement): boolean => {
  if (typeof node.remove === 'function') {
    node.remove();
    return true;
  }
  const parent = node.parentNode as { removeChild?: (child: Node) => Node } | null;
  if (parent && typeof parent.removeChild === 'function') {
    parent.removeChild(node);
    return true;
  }
  return false;
};

const preconnectCloudOrigin = (baseUrl: string, refreshIfStale = false): void => {
  if (typeof document === 'undefined' || !document.head) return;
  let origin: string;
  try {
    const parsed = new URL(baseUrl);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return;
    origin = parsed.origin;
  } catch {
    return;
  }
  const now = Date.now();
  const cached = preconnectedLinks.get(origin);
  if (cached?.isConnected && cached.parentNode === document.head) {
    const ageMs = now - (preconnectedAt.get(origin) ?? 0);
    if (!refreshIfStale || ageMs < CLOUD_PRECONNECT_REFRESH_IDLE_MS) return;
    if (!removePreconnectNode(cached)) return;
    preconnectedLinks.delete(origin);
  } else if (!cached) {
    for (const node of document.head.querySelectorAll<HTMLLinkElement>('link[rel="preconnect"]')) {
      if (node.getAttribute('href') === origin) {
        preconnectedLinks.set(origin, node);
        preconnectedAt.set(origin, now);
        return;
      }
    }
  }
  const link = document.createElement('link');
  link.rel = 'preconnect';
  link.href = origin;
  document.head.appendChild(link);
  preconnectedLinks.set(origin, link);
  preconnectedAt.set(origin, now);
};


const isFresh = (token: CloudToken | null): token is CloudToken =>
  !!token && token.expiresAt * 1000 - Date.now() > EXPIRY_SKEW_MS;

const scheduleRefresh = (token: CloudToken): void => {
  if (refreshTimer != null) clearTimeout(refreshTimer);
  const remainingMs = token.expiresAt * 1000 - Date.now();
  if (remainingMs <= 0) return;
  const delay = Math.max(MIN_REFRESH_DELAY_MS, Math.floor(remainingMs / 2));
  refreshTimer = setTimeout(() => {
    void mint().catch(() => undefined);
  }, delay);
};

const bindActivityListeners = (): void => {
  if (listenersBound || typeof window === 'undefined') return;
  listenersBound = true;
  // Background tabs (and iOS WKWebView after background return, where `document.hasFocus()` can
  // stay false until the first tap) do not fire timers or `onPageReactivated` reliably. Top up an
  // expired token and refresh a stale preconnect hint on visibility/pageshow/online so cold-start
  // voice takes find both token and TLS warm before hold recognition completes.
  const topUp = (): void => {
    if (!voiceSendAllowed()) return;
    if (!isFresh(current)) {
      void mint().catch(() => undefined);
      return;
    }
    preconnectCloudOrigin(current.baseUrl, true);
  };
  const onVisibilityChange = (): void => {
    if (typeof document !== 'undefined' && document.visibilityState === 'visible') topUp();
  };
  onPageReactivated(topUp);
  if (typeof window.addEventListener === 'function') {
    window.addEventListener('online', topUp);
    window.addEventListener('pageshow', topUp);
  }
  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }
};

// Single-flight: concurrent callers share one in-flight /api/cloud/token request.
const mint = (): Promise<CloudToken | null> => {
  if (inflight) return inflight;
  const mintGeneration = generation;
  inflight = (async () => {
    const controller = new AbortController();
    const timeoutError = new DOMException('cloud token mint timed out', 'TimeoutError');
    let timeout: ReturnType<typeof setTimeout> | null = null;
    const deadline = new Promise<never>((_resolve, reject) => {
      timeout = globalThis.setTimeout(() => {
        controller.abort(timeoutError);
        reject(timeoutError);
      }, CLOUD_TOKEN_MINT_TIMEOUT_MS);
    });
    try {
      const res = await Promise.race([
        apiFetch('/api/cloud/token', { signal: controller.signal, unanswered: 'fail' }),
        deadline,
      ]);
      if (!res.ok) {
        current = null;
        if (res.status === 403 && typeof window !== 'undefined') {
          const body = (await res.json().catch(() => null)) as { error?: unknown } | null;
          if (body?.error === 'voice_consent_required') {
            window.dispatchEvent(new Event(VOICE_CONSENT_REQUIRED_EVENT));
          }
        }
        return null;
      }
      const data = (await res.json().catch(() => null)) as
        | { token?: unknown; base_url?: unknown; expires_at?: unknown; capabilities?: unknown }
        | null;
      if (
        !data ||
        typeof data.token !== 'string' ||
        typeof data.base_url !== 'string' ||
        typeof data.expires_at !== 'number'
      ) {
        current = null;
        return null;
      }
      // Dropped while it was on its way (lib/voiceConsent: the account said no).
      if (mintGeneration !== generation) return null;
      current = {
        token: data.token,
        baseUrl: data.base_url,
        expiresAt: data.expires_at,
        // Older local servers omit the field: no optional cloud features.
        capabilities: Array.isArray(data.capabilities)
          ? data.capabilities.filter((value): value is string => typeof value === 'string')
          : [],
      };
      preconnectCloudOrigin(current.baseUrl, true);
      scheduleRefresh(current);
      bindActivityListeners();
      return current;
    } finally {
      if (timeout != null) globalThis.clearTimeout(timeout);
      inflight = null;
    }
  })();
  return inflight;
};

// Nothing goes to avibe.bot's voice routes once this account said no (lib/voiceConsent).
const ensureToken = (): Promise<CloudToken | null> => {
  if (!voiceSendAllowed()) return Promise.resolve(null);
  return isFresh(current) ? Promise.resolve(current) : mint();
};

export const openAvibeWebSocket = async (
  path: string,
  subprotocol: string,
  signal?: AbortSignal,
): Promise<AvibeWebSocketConnection> => {
  let token: CloudToken | null;
  try {
    token = await waitForSignal(ensureToken(), signal);
  } catch (error) {
    if (signal?.aborted) throw signal.reason ?? error;
    throw new CloudUnavailableError();
  }
  if (!token) throw new CloudUnavailableError();

  const websocketBaseUrl = token.baseUrl.replace(/^http/i, 'ws');
  const socket = new WebSocket(
    `${websocketBaseUrl}${path}`,
    `${subprotocol}.${token.token}`,
  );
  if (signal) {
    const abort = () => socket.close(1000, 'aborted');
    if (signal.aborted) abort();
    else signal.addEventListener('abort', abort, { once: true });
    socket.addEventListener('close', () => signal.removeEventListener('abort', abort), { once: true });
  }
  const used = token;
  return {
    socket,
    capabilities: token.capabilities,
    invalidate: () => {
      if (current !== used) return;
      current = null;
      void mint().catch(() => undefined);
    },
  };
};

const waitForSignal = <Value>(promise: Promise<Value>, signal?: AbortSignal): Promise<Value> => {
  if (!signal) return promise;
  if (signal.aborted) {
    return Promise.reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
  }
  return new Promise<Value>((resolve, reject) => {
    const onAbort = () => {
      reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
    };
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
};

// The token only reaches avibe.bot's voice routes. It goes when this account takes back its yes
// (here or, through the event stream, on another device) and when the reader changes.
subscribeVoiceConsent(() => {
  if (!voiceSendAllowed()) forgetCloudToken();
});
subscribeLocalSnapshotPrincipal(() => forgetCloudToken());

/** Drop the held token and its refresh: this account no longer allows voice input, or the
 *  reader changed. The next use mints again, which the instance refuses without a yes. */
export const forgetCloudToken = (): void => {
  generation += 1;
  current = null;
  preconnectedAt.clear();
  if (refreshTimer != null) clearTimeout(refreshTimer);
  refreshTimer = null;
};

// Prewarm at app load, foreground return, or touch-down (fire-and-forget): keep
// a fresh token and a recent TLS preconnect hint in hand before recording starts.
export const primeCloudToken = (): void => {
  if (!voiceSendAllowed()) return;
  bindActivityListeners();
  if (isFresh(current)) {
    preconnectCloudOrigin(current.baseUrl, true);
    return;
  }
  void mint().catch(() => undefined);
};

// Fetch a path on the avibe.bot cloud surface with the short-lived user token.
// Throws CloudUnavailableError when no token can be obtained; on a 401 it
// re-mints once and retries without making post-upload fallback look safe.
export const avibeFetch = async (
  path: string,
  init: AvibeFetchRequestInit = {},
): Promise<Response> => {
  const { onAttempt, bodyFor, originGuard, ...requestInit } = init;
  const assertOrigin = (): void => {
    if (originGuard && !originGuard()) {
      throw new DOMException('origin mismatch', 'AbortError');
    }
  };
  assertOrigin();
  let token: CloudToken | null;
  try {
    token = await waitForSignal(
      ensureToken(),
      requestInit.signal ?? undefined,
    );
  } catch (error) {
    if (requestInit.signal?.aborted) throw requestInit.signal.reason ?? error;
    throw new CloudUnavailableError();
  }
  assertOrigin();
  if (!token) throw new CloudUnavailableError();

  const notifyAttempt = (event: AvibeFetchAttemptEvent): void => {
    try {
      onAttempt?.(event);
    } catch {
      // Request instrumentation cannot change the cloud request behavior.
    }
  };
  const send = async (active: CloudToken, attempt: number): Promise<Response> => {
    assertOrigin();
    const headers = new Headers(requestInit.headers ?? {});
    headers.set('Authorization', `Bearer ${active.token}`);
    notifyAttempt({ phase: 'started', attempt });
    const startedAt = Date.now();
    const response = await fetch(
      `${active.baseUrl}${path}`,
      { ...requestInit, ...(bodyFor ? { body: bodyFor(active.capabilities) } : {}), headers },
    );
    notifyAttempt({
      phase: 'response',
      attempt,
      status: response.status,
      elapsedMs: Date.now() - startedAt,
    });
    return response;
  };

  const res = await send(token, 1);
  if (res.status !== 401) return res;

  // Token rejected (revoked / clock skew / server restart) — re-mint once.
  assertOrigin();
  current = null;
  try {
    token = await waitForSignal(mint(), requestInit.signal ?? undefined);
  } catch (error) {
    if (requestInit.signal?.aborted) throw requestInit.signal.reason ?? error;
    throw new CloudUnavailableError('cloud_refresh_unavailable', { uploadStarted: true });
  }
  assertOrigin();
  if (!token) {
    throw new CloudUnavailableError('cloud_refresh_unavailable', { uploadStarted: true });
  }
  return send(token, 2);
};
