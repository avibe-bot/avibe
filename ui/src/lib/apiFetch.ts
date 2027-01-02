import i18n from 'i18next';
import { appLanguageFor, LANGUAGE_CHOICE_KEY, type AppLanguage } from '../i18n/options';
import { isRetiredAddressResponse, noteRetiredAddressResponse } from './addressRetired';
import {
  canSendWorkForOrigin,
  getHomeInvalidationGeneration,
  isDocumentHomeMismatched,
  isLiveSessionConfirmed,
  ORIGIN_INSTANCE_HEADER,
  ORIGIN_PRINCIPAL_HEADER,
  getConfirmedHomeIdentity,
  LOCAL_HOME_MARK,
  UNMARKED_RECORD_HEADER,
} from './homeIdentity';
import { buildInFlightGetKey, invalidateInFlightGets, runSingleFlightGet } from './inFlightGets';
import { reportRemoteAuthorizationState } from './remoteAuth';
import { inputTerminalHint } from './inputSource';
import { pageRequestsReleased } from './pageConnections';
import { PAGE_REPORT_HEADER, takePageReport } from './pageReport';
import { untilAnswered } from './unansweredReads';

const CSRF_COOKIE_NAME = 'vibe_csrf_token';
const CSRF_HEADER_NAME = 'X-Vibe-CSRF-Token';
const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);
const REMOTE_AUTH_RECOVERY_ERRORS = new Set([
  'remote_access_login_required',
  'remote_access_authorization_refresh_required',
]);
const REMOTE_AUTH_REVOKED_ERROR = 'remote_access_revoked';
const REMOTE_AUTH_UNAVAILABLE_ERROR = 'remote_access_authorization_unavailable';

let csrfTokenPromise: Promise<string> | null = null;
// Preserve owned-deadline identity across the operation boundary without
// adding a new public error type to the callers' failure taxonomy.
const deadlineAbortReasons = new WeakSet<object>();

export const isApiFetchDeadlineAbort = (error: unknown): boolean =>
  typeof error === 'object' && error !== null && deadlineAbortReasons.has(error);

type DeadlineSignalHandle = {
  signal: AbortSignal;
  isOwnDeadline(reason: unknown): boolean;
  dispose(): void;
};

function readCookie(name: string): string | null {
  if (typeof document === 'undefined') {
    return null;
  }

  const prefix = `${name}=`;
  for (const part of document.cookie.split(';')) {
    const trimmed = part.trim();
    if (trimmed.startsWith(prefix)) {
      return decodeURIComponent(trimmed.slice(prefix.length));
    }
  }
  return null;
}

async function fetchCsrfToken(): Promise<string> {
  const response = await fetch('/api/csrf-token', {
    credentials: 'same-origin',
  });
  if (!response.ok) {
    throw new Error(`Failed to fetch CSRF token (${response.status})`);
  }
  const payload = await response.json();
  const token = typeof payload?.csrf_token === 'string' ? payload.csrf_token : '';
  if (!token) {
    throw new Error('Missing CSRF token in response');
  }
  return token;
}

const startCsrfTokenFetch = (): Promise<string> => {
  const pending = fetchCsrfToken();
  csrfTokenPromise = pending;
  void pending.then(
    () => {
      if (csrfTokenPromise === pending) csrfTokenPromise = null;
    },
    () => {
      if (csrfTokenPromise === pending) csrfTokenPromise = null;
    },
  );
  return pending;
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

async function acquireCsrfToken(signal?: AbortSignal): Promise<string> {
  if (!csrfTokenPromise) {
    startCsrfTokenFetch();
  }
  const pending = csrfTokenPromise!;
  try {
    return await waitForSignal(pending, signal);
  } catch (error) {
    // A deadline-bound caller must be able to retry even if the shared fetch
    // ignores cancellation. Other callers already waiting on it remain intact.
    if (signal?.aborted && csrfTokenPromise === pending) {
      csrfTokenPromise = null;
    }
    throw error;
  }
}

export async function ensureCsrfToken(signal?: AbortSignal): Promise<string> {
  const existing = readCookie(CSRF_COOKIE_NAME);
  if (existing) {
    return existing;
  }

  return acquireCsrfToken(signal);
}

async function refreshRejectedCsrfToken(
  signal?: AbortSignal,
): Promise<string> {
  const current = readCookie(CSRF_COOKIE_NAME);
  // This is a double-submit token, not server-side session state. A 403 means
  // the request's header and shared browser cookie crossed; rotating a present
  // cookie here only creates another race with other tabs.
  if (current) return current;

  const fetched = await acquireCsrfToken(signal);
  return readCookie(CSRF_COOKIE_NAME) || fetched;
}

async function isInvalidCsrfResponse(response: Response): Promise<boolean> {
  if (response.status !== 403) return false;
  try {
    const payload = await response.json();
    return payload?.message === 'Forbidden: invalid csrf token';
  } catch {
    return false;
  }
}

function canReplayRequest(input: RequestInfo | URL, body: BodyInit | null | undefined): boolean {
  if (typeof Request !== 'undefined' && input instanceof Request) return false;
  return !(typeof ReadableStream !== 'undefined' && body instanceof ReadableStream);
}

const signalWithDeadline = (
  callerSignal: AbortSignal | undefined,
  deadlineMs: number,
): DeadlineSignalHandle => {
  if (!Number.isFinite(deadlineMs) || deadlineMs <= 0) {
    throw new TypeError('withApiDeadline deadlineMs must be a positive finite number');
  }
  if (callerSignal?.aborted) {
    return {
      signal: callerSignal,
      isOwnDeadline: () => false,
      dispose: () => undefined,
    };
  }

  const deadlineReason = new DOMException(
    `Request exceeded its ${deadlineMs}ms deadline`,
    'TimeoutError',
  );
  const controller = new AbortController();
  // One signal owns the race: AbortController retains the first reason. The
  // winning source disposes both its timer and the caller listener at once.
  const abort = (reason: unknown) => {
    dispose();
    controller.abort(reason);
  };
  const abortFromCaller = () => abort(
    callerSignal?.reason ?? new DOMException('request aborted', 'AbortError'),
  );
  const deadlineTimer = globalThis.setTimeout(() => abort(deadlineReason), deadlineMs);
  const dispose = () => {
    globalThis.clearTimeout(deadlineTimer);
    callerSignal?.removeEventListener('abort', abortFromCaller);
  };
  callerSignal?.addEventListener('abort', abortFromCaller, { once: true });
  return {
    signal: controller.signal,
    isOwnDeadline: (reason) => reason === deadlineReason,
    dispose,
  };
};

export async function withApiDeadline<T>(
  deadlineMs: number,
  callerSignal: AbortSignal | undefined,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  if (callerSignal?.aborted) {
    throw callerSignal.reason ?? new DOMException('request aborted', 'AbortError');
  }
  const deadline = signalWithDeadline(callerSignal, deadlineMs);
  try {
    // The caller defines the complete operation. One wall-clock deadline must
    // cover every phase inside it rather than restarting at inner fetches.
    return await run(deadline.signal);
  } catch (error) {
    // WebKit rejects fetch/body reads with a fresh AbortError rather than the
    // reason supplied to abort(). The composed signal records which owner won.
    // Do not turn an unrelated operation failure after cancellation into a timeout.
    if (typeof error === 'object' && error !== null && deadline.isOwnDeadline(deadline.signal.reason)
      && (error === deadline.signal.reason || (error instanceof DOMException && error.name === 'AbortError'))) {
      deadlineAbortReasons.add(error);
    }
    throw error;
  } finally {
    deadline.dispose();
  }
}

/** A read of this page's own `/api/session`, given as a path or a URL. */
function isOwnSessionRead(input: RequestInfo | URL): boolean {
  if (typeof window === 'undefined' || input instanceof Request) return false;
  try {
    const url = new URL(String(input), window.location.href);
    return url.origin === window.location.origin && url.pathname === '/api/session';
  } catch {
    return false;
  }
}

async function attachOwnSessionPageReport(
  input: RequestInfo | URL,
  fetchInit: RequestInit,
  headers: Headers,
  signal?: AbortSignal,
): Promise<void> {
  // Why the page has not moved onto the App's direct path (lib/pageReport)
  // rides the page's own session read and no other request. With it that
  // read is same-origin by contract: the instance always answers it itself,
  // and a redirect to another origin, which never gave this page an answer
  // it could use, is now an error instead of carrying the header along.
  if (fetchInit.mode !== undefined || !isOwnSessionRead(input)) return;
  // The word is taken when the read can leave, not when it was asked for:
  // a session read made during a return's hold (lib/native) then says how
  // long that hold was. The request itself waits for the same holds.
  await pageRequestsReleased();
  if (signal?.aborted) {
    throw signal.reason ?? new DOMException('request aborted', 'AbortError');
  }
  const report = takePageReport();
  if (report !== null) {
    headers.set(PAGE_REPORT_HEADER, report);
    fetchInit.mode = 'same-origin';
  }
}

function activeAppLanguage(): AppLanguage | null {
  const live = i18n.resolvedLanguage || i18n.language;
  if (typeof live === 'string' && live.trim()) {
    return appLanguageFor(live.trim());
  }
  try {
    const stored = typeof window !== 'undefined' ? window.localStorage?.getItem(LANGUAGE_CHOICE_KEY) : null;
    if (stored && stored.trim()) return appLanguageFor(stored.trim());
  } catch {
    // Restricted storage or minimal test stub: keep the browser default Accept-Language.
  }
  return null;
}

function forwardsAppLanguage(method: string, requestPath: string): boolean {
  if (method === 'POST') {
    return (
      /^\/api\/sessions(?:\/[^/]+\/messages|\/[^/]+\/queue\/[^/]+\/send-now)?$/.test(requestPath)
      || requestPath === '/api/instance-address/change'
    );
  }
  return method === 'PUT' && requestPath === '/api/permissions/authorized-users';
}

function isPendingWorkMutation(method: string, requestPath: string): boolean {
  if (method === 'PUT') return /^\/api\/sessions\/[^/]+\/draft$/.test(requestPath);
  if (method === 'POST') {
    return (
      requestPath === '/api/asr/transcribe'
      || requestPath === '/api/sessions'
      || /^\/api\/sessions\/[^/]+\/(?:messages|attachments)$/.test(requestPath)
    );
  }
  return false;
}

/**
 * Recheck originating home+person synchronously at the actual fetch/replay
 * boundary (after async CSRF token acquisition or CSRF-403 refresh) so a
 * home/account switch while awaiting CSRF can never send a stale body.
 */
function originGateRefusal(
  method: string,
  requestPath: string,
  headers: Headers,
  unmarkedRecord: boolean,
): Response | null {
  if (!MUTATING_METHODS.has(method)) return null;
  const originInstance = headers.get(ORIGIN_INSTANCE_HEADER)?.trim() ?? '';
  const originPrincipal = headers.get(ORIGIN_PRINCIPAL_HEADER)?.trim() ?? '';
  if (originInstance || originPrincipal) {
    if (
      !originInstance
      || !originPrincipal
      || !canSendWorkForOrigin({ homeMark: originInstance, principal: originPrincipal })
    ) {
      // Distinguish a transient local revalidation pause (resuming tab waiting
      // on live /api/session) from an actual home/person mismatch so callers
      // never permanently quarantine work on a transient pause.
      const transientPause =
        Boolean(originInstance && originPrincipal)
        && !isLiveSessionConfirmed()
        && !isDocumentHomeMismatched();
      return new Response(
        JSON.stringify({ ok: false, code: transientPause ? 'origin_revalidation_paused' : 'origin_mismatch' }),
        { status: 409, headers: { 'Content-Type': 'application/json' } },
      );
    }
    return null;
  }
  const live = getConfirmedHomeIdentity();
  const markedHome = live !== null && live.homeMark !== LOCAL_HOME_MARK;
  if (isPendingWorkMutation(method, requestPath) && ((markedHome && !unmarkedRecord) || !canSendWorkForOrigin(null))) {
    const transientPause = !isLiveSessionConfirmed() && !isDocumentHomeMismatched();
    return new Response(
      JSON.stringify({ ok: false, code: transientPause ? 'origin_revalidation_paused' : 'origin_mismatch' }),
      { status: 409, headers: { 'Content-Type': 'application/json' } },
    );
  }
  return null;
}

export type ApiFetchInit = RequestInit & {
  /** `fail`: this read rejects when nobody answers it, instead of waiting for an answer. For callers to whom just that
   *  is the news, or who ask again by themselves. */
  unanswered?: 'fail';
  /** The read got no answer and goes on waiting for one. Called once. */
  onUnanswered?: () => void;
};

/** A read of this instance that waits for its answer (`lib/unansweredReads`). */
function waitsForAnswer(input: RequestInfo | URL, init: RequestInit, unanswered: 'fail' | undefined): input is string | URL {
  if (unanswered === 'fail' || typeof window === 'undefined' || (typeof Request !== 'undefined' && input instanceof Request)) return false;
  if ((init.method || 'GET').toUpperCase() !== 'GET' || init.body != null || init.keepalive) return false;
  // Who the reader is, is what the guard and the event stream ask to learn whether anybody is there at all.
  if (isOwnSessionRead(input)) return false;
  try {
    return new URL(String(input), window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

/**
 * A request of this page to its instance. A read nobody answers waits quietly until somebody does, or until its
 * `signal` is aborted: it rejects for no lost line. An answer that refuses is an answer. A write is sent once.
 */
export async function apiFetch(
  input: RequestInfo | URL,
  { unanswered, onUnanswered, ...init }: ApiFetchInit = {},
): Promise<Response> {
  if (!waitsForAnswer(input, init, unanswered)) return sendOnce(input, init);
  return untilAnswered(() => sendOnce(input, init), (signal) => sendOnce(input, { ...init, signal }), {
    key: buildInFlightGetKey(input, init, new Headers(init.headers)),
    signal: init.signal ?? undefined,
    onUnanswered,
    // The guard shows what Avibe does while it starts.
    startingUpIsAnswer: new URL(String(input), window.location.href).pathname === '/api/config',
  });
}

async function sendOnce(
  input: RequestInfo | URL,
  init: RequestInit,
): Promise<Response> {
  const method = (init.method || 'GET').toUpperCase();
  const nextInit: RequestInit = { ...init };
  const headers = new Headers(init.headers || {});
  const requestUrl = input instanceof Request ? input.url : String(input);
  const requestPath = requestUrl.split('?', 1)[0];
  if (method === 'POST' && /^\/api\/sessions\/[^/]+\/messages$/.test(requestPath)) {
    headers.set('X-Avibe-Input-Source', inputTerminalHint());
  }
  if (!headers.has('Accept-Language') && forwardsAppLanguage(method, requestPath)) {
    const language = activeAppLanguage();
    if (language) headers.set('Accept-Language', language);
  }

  // Be explicit about wanting JSON so endpoints that double as SPA
  // mountpoints (e.g. /agents) keep returning JSON for programmatic
  // callers regardless of how the runtime guesses the default Accept.
  if (!headers.has('Accept')) {
    headers.set('Accept', 'application/json');
  }

  // Honor explicit cache-bypass reads (`no-store`/`reload`), Request objects,
  // keepalive beacons, and non-GET requests without joining another in-flight GET.
  const isDeduplicableGet =
    method === 'GET'
    && !(typeof Request !== 'undefined' && input instanceof Request)
    && init.body == null
    && !init.keepalive
    && init.cache !== 'no-store'
    && init.cache !== 'reload';

  if (isDeduplicableGet) {
    const baseKey = buildInFlightGetKey(input as string | URL, nextInit, headers);
    // Partition own `/api/session` single-flight dedupe by invalidation
    // generation so a post-invalidation read never joins an older in-flight
    // request and tags a delayed pre-invalidation response as fresh.
    const key = isOwnSessionRead(input)
      ? `${baseKey}\n__homeGen=${getHomeInvalidationGeneration()}`
      : baseKey;
    return runSingleFlightGet(key, input as string | URL, init.signal ?? undefined, async (sharedSignal) => {
      const requestHeaders = new Headers(headers);
      const fetchInit: RequestInit = { ...nextInit, headers: requestHeaders };
      if (sharedSignal) {
        fetchInit.signal = sharedSignal;
      } else {
        delete fetchInit.signal;
      }

      if (fetchInit.mode === undefined && isOwnSessionRead(input)) {
        await attachOwnSessionPageReport(input, fetchInit, requestHeaders, sharedSignal);
      }

      const response = await fetch(input, fetchInit);
      if (isRetiredAddressResponse(response)) noteRetiredAddressResponse();
      if (response.status === 401 || response.status === 403 || response.status === 503) {
        void maybeReportRemoteAuthorizationResponse(response.clone());
      }
      return response;
    });
  }

  const isMutating = MUTATING_METHODS.has(method);
  const unmarkedRecord = headers.has(UNMARKED_RECORD_HEADER);
  if (unmarkedRecord) headers.delete(UNMARKED_RECORD_HEADER);
  const earlyRefusal = originGateRefusal(method, requestPath, headers, unmarkedRecord);
  if (earlyRefusal) return earlyRefusal;
  let csrfToken = '';
  if (isMutating) {
    // Any GET started after a mutation begins must not join a pre-mutation GET.
    invalidateInFlightGets();
    csrfToken = await ensureCsrfToken(init.signal ?? undefined);
    headers.set(CSRF_HEADER_NAME, csrfToken);
  }

  if (method === 'GET' && nextInit.mode === undefined && isOwnSessionRead(input)) {
    await attachOwnSessionPageReport(input, nextInit, headers, init.signal ?? undefined);
  }

  nextInit.headers = headers;
  const preFetchRefusal = originGateRefusal(method, requestPath, headers, unmarkedRecord);
  if (preFetchRefusal) return preFetchRefusal;
  let response: Response;
  if (isMutating) {
    // Evict synchronously as soon as the mutation settles or rejects/aborts,
    // before any CSRF body inspection, so post-mutation GETs never join a stale GET.
    try {
      response = await fetch(input, nextInit);
    } finally {
      invalidateInFlightGets();
    }
  } else {
    response = await fetch(input, nextInit);
  }
  // The CSRF guard rejects before the endpoint runs, so this exact response is
  // safe to replay once. It covers a cookie/header race or a stale page without
  // turning arbitrary 403s or non-replayable request streams into retries.
  if (
    csrfToken
    && canReplayRequest(input, init.body)
    && await isInvalidCsrfResponse(response.clone())
  ) {
    const recoveredToken = await refreshRejectedCsrfToken(init.signal ?? undefined);
    // Cookies are shared across tabs while the acquisition promise is not.
    // Read once more at the replay boundary in case another tab won the race.
    csrfToken = readCookie(CSRF_COOKIE_NAME) || recoveredToken;
    headers.set(CSRF_HEADER_NAME, csrfToken);
    const replayRefusal = originGateRefusal(method, requestPath, headers, unmarkedRecord);
    if (replayRefusal) return replayRefusal;
    try {
      response = await fetch(input, { ...nextInit, headers });
    } finally {
      invalidateInFlightGets();
    }
  }
  // Global remote-access auth recovery. The AuthGuard validates the session
  // once and then stops re-running on ordinary navigation (so it doesn't
  // re-mount the shell on every sidebar click). If the Avibe Cloud cookie
  // expires after that, no component re-checks auth — but the server starts
  // answering /api/* with a remote login/authorization-refresh 401. Detect it
  // here and trigger the same full-page login redirect the guard uses, so the
  // user lands on the login flow instead of a wall of silently-failing fetches.
  // This address is no longer this Avibe's: the page clears itself and leaves
  // (docs/plans/instance-address-change.md D3).
  if (isRetiredAddressResponse(response)) noteRetiredAddressResponse();
  if (response.status === 401 || response.status === 403 || response.status === 503) {
    void maybeReportRemoteAuthorizationResponse(response.clone());
  }
  return response;
}

async function maybeReportRemoteAuthorizationResponse(response: Response): Promise<void> {
  if (typeof window === 'undefined') return;
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    // Non-JSON 401 — not the remote-access signal; let the caller handle it.
    return;
  }
  const error = (payload as { error?: string } | null)?.error;
  if (!error) return;
  if (REMOTE_AUTH_RECOVERY_ERRORS.has(error)) {
    reportRemoteAuthorizationState('login_required');
  } else if (error === REMOTE_AUTH_REVOKED_ERROR) {
    reportRemoteAuthorizationState('revoked');
  } else if (error === REMOTE_AUTH_UNAVAILABLE_ERROR) {
    reportRemoteAuthorizationState('unavailable');
  }
}

export async function recoverRemoteAuthFromSessionProbe(response: Response): Promise<void> {
  if (!response.ok) return;
  let payload: unknown;
  try {
    payload = await response.json();
  } catch {
    return;
  }
  const session = payload as {
    remote?: boolean;
    authenticated?: boolean;
    authorization_state?: 'current' | 'revoked' | 'unavailable';
  } | null;
  if (session?.authorization_state === 'revoked') {
    reportRemoteAuthorizationState('revoked');
    return;
  }
  if (session?.authorization_state === 'unavailable') {
    reportRemoteAuthorizationState('unavailable');
    return;
  }
  if (session?.authorization_state === 'current') {
    reportRemoteAuthorizationState('current');
    return;
  }
  // The instance answers an ended session with `authenticated: false` alone; a
  // page whose only reads are this probe and the stream (the setup wizard)
  // must take the same sign-in path as a page whose reads get a 401.
  if (session?.remote === true && session.authenticated === false) {
    reportRemoteAuthorizationState('login_required');
  }
}
