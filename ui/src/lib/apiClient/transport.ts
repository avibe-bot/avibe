import type { TFunction } from 'i18next';
import {
  archivedConflictSessionId,
  isBareCode,
  parseServerLocalizedRejection,
  selectApiErrorFields,
} from '../../context/apiErrorParse';
import { apiFetch } from '../apiFetch';
import { FilesApiError, SILENT_FOLDER_ERROR_CODES, fileBrowserErrorMessage } from '../filesApi';
import { invalidateInFlightGets } from '../inFlightGets';
import {
  beginLocalStoreRead,
  forgetLocalStoreSession,
  type LocalStoreTicket,
} from '../localStore';

/**
 * How long a cached Inbox read is shared. A cached answer's request went out
 * less than this long before it was handed over, so `now - INBOX_READ_CACHE_TTL_MS`
 * is a time its map is at least as recent as.
 */
export const INBOX_READ_CACHE_TTL_MS = 1500;
export const CONFIG_CACHE_TTL_MS = 30_000;

export type ApiJsonPayload = Awaited<ReturnType<Response['json']>>;

export type ApiShowToast = (
  message: string,
  type?: 'error',
) => void;

// Error thrown by the JSON helpers below when a request fails. Carries the
// HTTP status and the server's machine-readable ``error`` code (when the body
// includes one) so callers can branch on *why* a request failed instead of
// only seeing a human string. The AuthGuard relies on this to tell a policy
// block (e.g. ``remote_access_host_mismatch``) apart from an unconfigured
// instance.
export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  readonly body: Record<string, unknown> | null;
  constructor(message: string, status: number, code: string | null, body: Record<string, unknown> | null = null) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.body = body;
  }
}

export type ReadCacheEntry = {
  expiresAt: number;
  promise: Promise<unknown>;
  startedAt: number;
  /** The local message store's ticket for this read, taken as it went out. */
  localStoreTicket?: LocalStoreTicket;
};

export type ApiTransportDeps = {
  showToast: ApiShowToast;
  tRef: { readonly current: TFunction };
};

export type ApiRequestOptions = {
  clearCache?: boolean;
  handleError?: boolean;
  /** Reject as always, without a toast: the caller says it in its own place. */
  quiet?: boolean;
  expectedCodes?: readonly string[];
  /** Where the answer gives no reason a person can read, only a name of the program or nothing: the key of the
   *  sentence the toast shows instead, or null for none. */
  unnamed?: (status: number) => 'chat.queue.sendFailed' | null;
};

export type ApiGetOptions = {
  /** ``false`` neither announces a refusal nor rejects: the ERROR BODY is returned as the answer, for a caller that
   *  reads ``ok`` or ``code`` itself. A list read that way looks empty when it failed; use ``quiet`` for it. */
  handleError?: boolean;
  /** Reject as always, without a toast: the caller says it in its own place. */
  quiet?: boolean;
  expectedCodes?: readonly string[];
  signal?: AbortSignal;
  /** The read got no answer and goes on waiting for one (`apiFetch`). */
  onUnanswered?: () => void;
  /** Reject when nobody answers, instead of waiting for an answer (`apiFetch`). */
  unanswered?: 'fail';
};

export type ApiCachedGetOptions = {
  cache?: boolean;
  handleError?: boolean;
  quiet?: boolean;
  unanswered?: 'fail';
  /** Not called for a read another caller has out already. */
  onUnanswered?: () => void;
};

export type ApiTransport = {
  showToast: ApiShowToast;
  tRef: { readonly current: TFunction };
  setClearSessionDraftCaches: (fn: (sessionId: string) => void) => void;
  handleApiError: (
    res: Response,
    path: string,
    opts?: { expectedCodes?: readonly string[]; quiet?: boolean },
  ) => Promise<never>;
  getJson: <T = ApiJsonPayload>(path: string, opts?: ApiGetOptions) => Promise<T>;
  readShowPageJson: <T = ApiJsonPayload>(path: string) => Promise<T>;
  readHarnessDefinitionJson: <T>(
    path: string,
    opts?: { handleError?: boolean },
  ) => Promise<T>;
  getCachedJson: <T = ApiJsonPayload>(
    path: string,
    ttlMs?: number,
    opts?: ApiCachedGetOptions,
  ) => Promise<T>;
  requestJson: <T = ApiJsonPayload>(
    path: string,
    init: RequestInit,
    errorPath?: string,
    opts?: ApiRequestOptions,
  ) => Promise<{ res: Response; payloadJson: T }>;
  postJson: <T = ApiJsonPayload>(
    path: string,
    payload: unknown,
    opts?: Omit<ApiRequestOptions, 'clearCache'> & { headers?: Record<string, string> },
  ) => Promise<T>;
  deleteJson: <T = ApiJsonPayload>(
    path: string,
    payload?: unknown,
    opts?: { handleError?: boolean; expectedCodes?: readonly string[] },
  ) => Promise<T>;
  patchJson: <T = ApiJsonPayload>(
    path: string,
    payload: unknown,
    opts?: { handleError?: boolean; expectedCodes?: readonly string[] },
  ) => Promise<T>;
  forgetRefusedSession: (sessionId: string, error: unknown) => void;
  localStoreTicketFor: (
    sessionId: string,
    path: string,
    startedAt: number,
    cached: boolean,
  ) => LocalStoreTicket | null;
  clearReadCache: () => void;
  clearReadCacheMatching: (predicate: (path: string) => boolean) => void;
  clearSessionReadCache: (
    sessionId: string,
    scope?: 'session' | 'session-and-projects' | 'all',
  ) => void;
  deleteReadCacheKey: (path: string) => void;
  onSessionArchived: (handler: (sessionId: string) => void) => () => void;
  convergeSessionArchived: (sessionId: string) => void;
  onConfigChanged: (handler: (config: unknown) => void) => () => void;
  convergeConfig: (config: unknown) => void;
};

export function createApiTransport(deps: ApiTransportDeps): ApiTransport {
  const { showToast, tRef } = deps;
  const readCache = new Map<string, ReadCacheEntry>();
  const sessionArchivedHandlers = new Set<(sessionId: string) => void>();
  const configChangedHandlers = new Set<(config: unknown) => void>();
  let clearSessionDraftCachesFn: (sessionId: string) => void = () => {};

  const setClearSessionDraftCaches = (fn: (sessionId: string) => void) => {
    clearSessionDraftCachesFn = fn;
  };

  const convergeSessionArchived = (sessionId: string) => {
    clearSessionDraftCachesFn(sessionId);
    void forgetLocalStoreSession(sessionId);
    for (const handler of Array.from(sessionArchivedHandlers)) {
      try {
        handler(sessionId);
      } catch (err) {
        console.error('[API] session-archived subscriber failed', err);
      }
    }
  };

  const onSessionArchived = (handler: (sessionId: string) => void) => {
    sessionArchivedHandlers.add(handler);
    return () => {
      sessionArchivedHandlers.delete(handler);
    };
  };

  const onConfigChanged = (handler: (config: unknown) => void) => {
    configChangedHandlers.add(handler);
    return () => {
      configChangedHandlers.delete(handler);
    };
  };

  const convergeConfig = (config: unknown) => {
    for (const handler of Array.from(configChangedHandlers)) {
      try {
        handler(config);
      } catch (err) {
        console.error('[API] config-changed subscriber failed', err);
      }
    }
  };

  const handleApiError = async (
    res: Response,
    path: string,
    { expectedCodes, quiet = false, unnamed }: Pick<ApiRequestOptions, 'expectedCodes' | 'quiet' | 'unnamed'> = {},
  ): Promise<never> => {
    // Whether the answer holds a reason a person can read.
    let named = false;
    let errorMessage = `Request failed: ${path} (${res.status})`;
    let errorCode: string | null = null;
    let errorBody: Record<string, unknown> | null = null;

    try {
      const data = await res.json();
      if (data && typeof data === 'object' && !Array.isArray(data)) {
        errorBody = data as Record<string, unknown>;
      }
      const localized = parseServerLocalizedRejection(data);
      if (localized) {
        errorCode = localized.code;
        errorMessage = localized.message;
        named = true;
      } else {
        const parsed = selectApiErrorFields(data, errorMessage);
        if (parsed) {
          const unread = errorMessage;
          // Localize by code, falling back to the server-provided message so we never render a
          // key like ``errors.[object Object]``.
          errorCode = parsed.code;
          if (parsed.code && SILENT_FOLDER_ERROR_CODES.has(parsed.code)) {
            const onMacos = Boolean((data as { error?: { on_macos?: unknown } } | undefined)?.error?.on_macos === true);
            errorMessage = fileBrowserErrorMessage(
              new FilesApiError(parsed.code, parsed.fallback, onMacos),
              tRef.current,
              parsed.fallback,
            );
          } else if (parsed.code === 'archive_unavailable') {
            const ids = (data as { affected_session_ids?: unknown } | undefined)?.affected_session_ids;
            const count = Array.isArray(ids) ? ids.length : 1;
            errorMessage = count > 1
              ? tRef.current('errors.archive_unavailable_many', { count, defaultValue: parsed.fallback })
              : tRef.current('errors.archive_unavailable', { defaultValue: parsed.fallback });
          } else {
            errorMessage = parsed.code
              ? tRef.current(`errors.${parsed.code}`, { defaultValue: parsed.fallback })
              : parsed.fallback;
          }
          named = errorMessage !== unread && !isBareCode(errorMessage);
        }
      }
    } catch {
      // Response is not JSON, use status text
      errorMessage = `${path}: ${res.statusText || 'Unknown error'} (${res.status})`;
    }

    // A code the caller declared EXPECTED is an answer, not a failure: it still
    // rejects, so no caller can mistake an error body for data, but it is neither
    // announced to the user nor logged as an error. Declared per call site, applied
    // here, so "expected" cannot mean two different things in two helpers.
    if (!(errorCode !== null && expectedCodes?.includes(errorCode))) {
      // Log error details to console
      console.error(`[API Error] ${path}`, {
        status: res.status,
        statusText: res.statusText,
        error: errorMessage,
      });

      // Show toast to user
      if (!quiet && (named || !unnamed)) showToast(errorMessage, 'error');
      else if (!quiet) {
        const key = unnamed?.(res.status);
        if (key) showToast(tRef.current(key), 'error');
      }
    }

    // Archive is TERMINAL, so this particular refusal is not a failure to retry
    // but a state change the client missed (a backgrounded/offline tab can drop
    // the archive SSE). Announce it once, from the one place every JSON helper
    // funnels its errors through, so any subscriber converges no matter WHICH
    // session-scoped write tripped it. Best-effort and non-throwing: a subscriber
    // must never change whether/what this handler throws.
    const archivedSessionId = archivedConflictSessionId(errorCode, path);
    if (archivedSessionId) {
      convergeSessionArchived(archivedSessionId);
    }

    throw new ApiError(errorMessage, res.status, errorCode, errorBody);
  };

  const getJson = async <T = ApiJsonPayload>(
    path: string,
    { handleError = true, quiet = false, expectedCodes, signal, onUnanswered, unanswered }: ApiGetOptions = {},
  ): Promise<T> => {
    const res = await (signal || onUnanswered || unanswered
      ? apiFetch(path, { ...(signal ? { signal } : {}), ...(onUnanswered ? { onUnanswered } : {}), ...(unanswered ? { unanswered } : {}) })
      : apiFetch(path));
    if (!res.ok && (handleError || quiet)) {
      await handleApiError(res, path, { expectedCodes, quiet });
    }
    return res.json() as Promise<T>;
  };

  // Absence is data for a GET of ONE session's Show Page, never an incident: the share
  // panel opens on sessions that have no page yet and renders that as an empty link.
  // The property is owned here instead of declared per call site because the panel fires
  // several of these reads at once — one of them forgetting is a toast the user sees for
  // the normal case, and the reader cannot tell which of the parallel reads produced it.
  // Mutations stay off this path deliberately: pinning or re-skinning a page that does
  // not exist IS a fault worth announcing. So is the POST-shaped access-settings read,
  // which only mounts once an access read has already proven the page exists, so an
  // absent page there means it vanished mid-session rather than never existed.
  const readShowPageJson = <T = ApiJsonPayload>(path: string): Promise<T> =>
    getJson<T>(path, { expectedCodes: ['show_page_not_found'] });

  // Single-definition Harness GET (task / watch): 404 ``not_found`` is an expected
  // domain answer (definition deleted), never a global toast; and on silent background
  // polls (``handleError: false``) non-2xx responses still reject with ``ApiError``
  // (carrying ``status``) so callers distinguish genuine 404 absence from transient
  // 401/500/503 blips instead of flipping a live trigger to absent.
  const readHarnessDefinitionJson = async <T,>(
    path: string,
    opts?: { handleError?: boolean },
  ): Promise<T> => {
    const res = await apiFetch(path);
    if (!res.ok) {
      if (opts?.handleError === false) {
        let errorMessage = `Request failed: ${path} (${res.status})`;
        let errorCode: string | null = null;
        let errorBody: Record<string, unknown> | null = null;
        try {
          const data = await res.json();
          if (data && typeof data === 'object' && !Array.isArray(data)) {
            errorBody = data as Record<string, unknown>;
          }
          const parsed = selectApiErrorFields(data, errorMessage);
          if (parsed) {
            errorCode = parsed.code;
            errorMessage = parsed.fallback;
          }
        } catch {
          errorMessage = `${path}: ${res.statusText || 'Unknown error'} (${res.status})`;
        }
        throw new ApiError(errorMessage, res.status, errorCode, errorBody);
      }
      await handleApiError(res, path, { expectedCodes: ['not_found'] });
    }
    return res.json() as Promise<T>;
  };

  const getCachedJson = <T = ApiJsonPayload>(
    path: string,
    ttlMs = 1500,
    opts?: ApiCachedGetOptions,
  ): Promise<T> => {
    // Best-effort and quiet callers bypass the shared read cache so a
    // silently-failing request can't hand its suppressed-error promise to a
    // toast-enabled caller hitting the same path.
    if (opts?.cache === false || opts?.handleError === false || opts?.quiet) {
      return getJson<T>(path, { handleError: opts?.handleError, quiet: opts?.quiet, unanswered: opts?.unanswered, onUnanswered: opts?.onUnanswered });
    }
    const now = Date.now();
    const cached = readCache.get(path);
    if (cached && cached.expiresAt > now) {
      return cached.promise as Promise<T>;
    }

    const promise = (opts?.unanswered || opts?.onUnanswered
      ? getJson<T>(path, { unanswered: opts.unanswered, onUnanswered: opts.onUnanswered })
      : getJson<T>(path)).catch((err) => {
      readCache.delete(path);
      throw err;
    });
    readCache.set(path, { expiresAt: now + ttlMs, promise, startedAt: now });
    return promise;
  };

  // When the request behind a read of ``path`` went out: a shared cached read
  // started before the caller asked, and the local message store orders what it
  // writes by when each answer was read (lib/localStore, P1).
  // The server refused this reader the session, or it is gone: an answer, unlike
  // a network failure, so the stored history goes (local-sync-store.md 6.2).
  const forgetRefusedSession = (sessionId: string, error: unknown) => {
    if (error instanceof ApiError && (error.status === 403 || error.status === 404)) {
      void forgetLocalStoreSession(sessionId);
    }
  };

  // The local message store's ticket for a read of ``path``. A shared cached
  // read went out before this caller asked: every caller of it shares the
  // ticket taken when it went out, so a wipe or forget since then voids its
  // answer for all of them. A cached read that went out with no ticket (some
  // other caller made it) has no fences to show, and is not written.
  const localStoreTicketFor = (
    sessionId: string,
    path: string,
    startedAt: number,
    cached: boolean,
  ): LocalStoreTicket | null => {
    if (!cached) return beginLocalStoreRead(sessionId, startedAt);
    const entry = readCache.get(path);
    if (!entry || entry.expiresAt <= Date.now()) return null;
    if (!entry.localStoreTicket) {
      // Only the caller that just sent the request may take its ticket. Today
      // these paths are read through the cache by no other caller; one added
      // later without a ticket is not written rather than written unfenced.
      if (entry.startedAt < startedAt) return null;
      entry.localStoreTicket = beginLocalStoreRead(sessionId, entry.startedAt);
    }
    return entry.localStoreTicket;
  };

  const clearReadCache = () => {
    readCache.clear();
    invalidateInFlightGets();
  };

  const clearReadCacheMatching = (predicate: (path: string) => boolean) => {
    for (const path of readCache.keys()) {
      if (predicate(path)) {
        readCache.delete(path);
      }
    }
    invalidateInFlightGets((path) => predicate(path));
  };

  const clearSessionReadCache = (
    sessionId: string,
    scope: 'session' | 'session-and-projects' | 'all' = 'all',
  ) => {
    const encoded = encodeURIComponent(sessionId);
    const sessionPrefix = `/api/sessions/${encoded}`;
    if (scope === 'session') {
      clearReadCacheMatching((path) =>
        path === sessionPrefix ||
        path.startsWith(`${sessionPrefix}/`),
      );
      return;
    }
    if (scope === 'session-and-projects') {
      clearReadCacheMatching((path) =>
        path === sessionPrefix ||
        path.startsWith(`${sessionPrefix}/`) ||
        path.startsWith('/api/sessions?') ||
        path === '/api/sessions' ||
        path.startsWith('/api/workbench/projects-bootstrap'),
      );
      return;
    }
    clearReadCacheMatching((path) =>
      path === sessionPrefix ||
      path.startsWith(`${sessionPrefix}/`) ||
      path.startsWith('/api/sessions?') ||
      path === '/api/sessions' ||
      path.startsWith('/api/archived-chats') ||
      path.startsWith('/api/workbench/projects-bootstrap') ||
      path.startsWith('/api/inbox?') ||
      path === '/api/inbox',
    );
  };

  const deleteReadCacheKey = (path: string) => {
    readCache.delete(path);
  };

  const requestJson = async <T = ApiJsonPayload>(
    path: string,
    init: RequestInit,
    errorPath = path,
    {
      clearCache = true,
      handleError = true,
      quiet = false,
      expectedCodes,
      unnamed,
    }: ApiRequestOptions = {},
  ): Promise<{ res: Response; payloadJson: T }> => {
    const res = await apiFetch(path, init);
    if (!res.ok && (handleError || quiet)) {
      await handleApiError(res, errorPath, { expectedCodes, quiet, unnamed });
    }
    const payloadJson = (await res.json().catch(() => ({}))) as T;
    if (res.ok && clearCache) {
      clearReadCache();
    }
    return { res, payloadJson };
  };

  const postJson = async <T = ApiJsonPayload>(
    path: string,
    payload: unknown,
    opts?: Omit<ApiRequestOptions, 'clearCache'> & { headers?: Record<string, string> },
  ): Promise<T> => {
    const { payloadJson } = await requestJson<T>(
      path,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...(opts?.headers ?? {}) },
        body: JSON.stringify(payload),
      },
      path,
      opts,
    );
    return payloadJson;
  };

  // DELETE wrapper that routes 4xx/5xx through ``handleApiError`` so the
  // global toast and console-error surface stay consistent with
  // ``getJson``/``postJson``. New mutating helpers should route through
  // requestJson/postJson/patchJson/deleteJson so successful mutations always
  // invalidate reusable GET promises.
  const deleteJson = async <T = ApiJsonPayload>(
    path: string,
    payload?: unknown,
    opts?: { handleError?: boolean; expectedCodes?: readonly string[] },
  ): Promise<T> => {
    const { payloadJson } = await requestJson<T>(
      path,
      {
        method: 'DELETE',
        ...(payload === undefined
          ? {}
          : {
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify(payload),
            }),
      },
      path,
      opts,
    );
    return payloadJson;
  };

  const patchJson = async <T = ApiJsonPayload>(
    path: string,
    payload: unknown,
    opts?: { handleError?: boolean; expectedCodes?: readonly string[] },
  ): Promise<T> => {
    const { payloadJson } = await requestJson<T>(
      path,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
      path,
      opts,
    );
    return payloadJson;
  };

  return {
    showToast,
    tRef,
    setClearSessionDraftCaches,
    handleApiError,
    getJson,
    readShowPageJson,
    readHarnessDefinitionJson,
    getCachedJson,
    requestJson,
    postJson,
    deleteJson,
    patchJson,
    forgetRefusedSession,
    localStoreTicketFor,
    clearReadCache,
    clearReadCacheMatching,
    clearSessionReadCache,
    deleteReadCacheKey,
    onSessionArchived,
    convergeSessionArchived,
    onConfigChanged,
    convergeConfig,
  };
}
