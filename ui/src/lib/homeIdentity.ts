import type { SessionInfo } from './sessionInfo';

/**
 * Home + person identity for client-side pending work.
 *  - Showing before `/api/session` settles requires matching `<meta name="avibe-home-mark">`
 *    and boot-record owner (early veto only, never permission to send).
 *  - Sending requires a live `/api/session` confirming the same home and person.
 */
export type HomeIdentity = { homeMark: string; principal: string };

export const LOCAL_HOME_MARK = 'local';
export const HOME_MARK_META_NAME = 'avibe-home-mark';
export const ORIGIN_INSTANCE_HEADER = 'X-Avibe-Origin-Instance';
export const ORIGIN_PRINCIPAL_HEADER = 'X-Avibe-Origin-Principal';
/** Internal marker stripped in apiFetch: work is an unedited pre-mark record. */
export const UNMARKED_RECORD_HEADER = 'X-Avibe-Unmarked-Record';
export const HOME_REVALIDATION_WAIT_TIMEOUT_MS = 12_000;

const OWNER_SEP = '\u0000';
const LOOPBACK_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '::1', '[::1]', '']);

export function readDocumentHomeMark(): string | null {
  if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return null;
  return document.querySelector(`meta[name="${HOME_MARK_META_NAME}"]`)?.getAttribute('content')?.trim() || null;
}

export function isValidHomeIdentity(value: unknown): value is HomeIdentity {
  if (!value || typeof value !== 'object') return false;
  const c = value as Partial<HomeIdentity>;
  return typeof c.homeMark === 'string' && c.homeMark.length > 0 && typeof c.principal === 'string' && c.principal.length > 0;
}

export function sameHomeIdentity(a: HomeIdentity | null | undefined, b: HomeIdentity | null | undefined): boolean {
  return Boolean(a && b && a.homeMark === b.homeMark && a.principal === b.principal);
}

export function ownerKeyOf(identity: HomeIdentity): string {
  return `${identity.homeMark}${OWNER_SEP}${identity.principal}`;
}

export function parseOwnerKey(raw: string | null | undefined): HomeIdentity | null {
  if (typeof raw !== 'string') return null;
  const idx = raw.indexOf(OWNER_SEP);
  if (idx <= 0 || idx === raw.length - 1) return null;
  return { homeMark: raw.slice(0, idx), principal: raw.slice(idx + 1) };
}

export function isSameReaderOwner(prev: string | null | undefined, next: string | null | undefined): boolean {
  if (!prev || !next) return false;
  if (prev === next) return true;
  const p = parseOwnerKey(prev);
  const n = parseOwnerKey(next);
  if (!p && n) return prev === n.principal;
  if (p && !n) return p.principal === next;
  return false;
}

export function homeIdentityFromSession(session: SessionInfo | null | undefined): HomeIdentity | null {
  if (!session) return null;
  if (!session.remote) {
    if (!session.capabilities?.can_chat) return null;
    const homeMark = typeof session.home_mark === 'string' && session.home_mark.trim() ? session.home_mark.trim() : LOCAL_HOME_MARK;
    const principal = typeof session.author_id === 'string' && session.author_id.trim() ? session.author_id.trim() : 'local';
    return { homeMark, principal };
  }
  if (!session.authenticated || session.authorization_state !== 'current') return null;
  const homeMark = typeof session.home_mark === 'string' ? session.home_mark.trim() : '';
  const principal = typeof session.author_id === 'string' ? session.author_id.trim() : '';
  return homeMark && principal ? { homeMark, principal } : null;
}

let confirmedIdentity: HomeIdentity | null = null;
let displayedHomeIdentity: HomeIdentity | null = null;
let liveSessionConfirmed = false;
let observedRemoteSession = false;
let observedLocalSession = false;
let boundRemoteHomeMark: string | null = null;
let documentHomeMismatched = false;
let confirmedEpoch = 0;
let invalidationGeneration = 0;
const confirmedListeners = new Set<(next: HomeIdentity | null) => void>();
const sessionReadGenerations = new WeakMap<object, number>();

export function tagSessionInvalidationGeneration(session: SessionInfo, generation: number): void {
  if (session && typeof session === 'object') sessionReadGenerations.set(session, generation);
}

export function getSessionInvalidationGeneration(session: SessionInfo | null | undefined): number | undefined {
  return session && typeof session === 'object' ? sessionReadGenerations.get(session) : undefined;
}

export const isDocumentHomeMismatched = (): boolean => documentHomeMismatched;
export const getConfirmedHomeIdentity = (): HomeIdentity | null => confirmedIdentity;
export const isLiveSessionConfirmed = (): boolean => liveSessionConfirmed;
export const getConfirmedHomeIdentityEpoch = (): number => confirmedEpoch;
export const getHomeInvalidationGeneration = (): number => invalidationGeneration;
export const hasDocumentBeenAnswered = (): boolean => confirmedEpoch > 0;
export const setDisplayedHomeIdentity = (identity: HomeIdentity | null): void => { displayedHomeIdentity = identity; };

export function noteReplayedLocalSession(): void {
  if (!observedRemoteSession) observedLocalSession = true;
}

export function isRemoteHostContext(): boolean {
  const docMark = readDocumentHomeMark();
  if (docMark && docMark !== LOCAL_HOME_MARK) return true;
  if (confirmedIdentity && confirmedIdentity.homeMark !== LOCAL_HOME_MARK) return true;
  if (observedRemoteSession) return true;
  if (observedLocalSession) return false;
  if (typeof window !== 'undefined') {
    if (!LOOPBACK_HOSTNAMES.has((window.location?.hostname ?? '').toLowerCase())) return true;
  }
  return false;
}

export function setConfirmedHomeIdentity(next: HomeIdentity | null, options?: { liveSession?: boolean }): void {
  const normalized = next && isValidHomeIdentity(next) ? { homeMark: next.homeMark, principal: next.principal } : null;
  const nextLive = normalized !== null ? true : options?.liveSession === true;
  if (nextLive === liveSessionConfirmed && ((normalized === null && confirmedIdentity === null) || sameHomeIdentity(normalized, confirmedIdentity))) {
    return;
  }
  confirmedIdentity = normalized;
  liveSessionConfirmed = nextLive;
  confirmedEpoch += 1;
  for (const listener of [...confirmedListeners]) {
    try { listener(confirmedIdentity); } catch { /* isolate listener errors */ }
  }
}

export function recordLiveAuthSession(
  session: SessionInfo | null | undefined,
  expectedInvalidationGeneration?: number,
): HomeIdentity | null {
  const taggedGen = expectedInvalidationGeneration ?? getSessionInvalidationGeneration(session);
  if (session?.remote) {
    observedRemoteSession = true;
    observedLocalSession = false;
  } else if (session && !session.remote && session.capabilities?.can_chat) {
    observedLocalSession = true;
  }
  const identity = homeIdentityFromSession(session);
  if (identity && identity.homeMark !== LOCAL_HOME_MARK) {
    const docMark = readDocumentHomeMark();
    if (
      documentHomeMismatched
      || (docMark && docMark !== LOCAL_HOME_MARK && identity.homeMark !== docMark)
      || (boundRemoteHomeMark !== null && identity.homeMark !== boundRemoteHomeMark)
    ) {
      documentHomeMismatched = true;
      setConfirmedHomeIdentity(null, { liveSession: false });
      return null;
    }
    if (taggedGen !== undefined && taggedGen !== invalidationGeneration) return null;
    if (boundRemoteHomeMark === null) boundRemoteHomeMark = identity.homeMark;
  } else if (taggedGen !== undefined && taggedGen !== invalidationGeneration) {
    return null;
  }
  const isCurrent = Boolean(
    !documentHomeMismatched
    && session
    && ((!session.remote && session.capabilities?.can_chat) || (session.remote && session.authenticated && session.authorization_state === 'current')),
  );
  setConfirmedHomeIdentity(documentHomeMismatched ? null : identity, { liveSession: isCurrent });
  return documentHomeMismatched ? null : identity;
}

export function invalidateConfirmedHomeIdentity(): void {
  invalidationGeneration += 1;
  setConfirmedHomeIdentity(null, { liveSession: false });
}

export function subscribeConfirmedHomeIdentity(listener: (next: HomeIdentity | null) => void): () => void {
  confirmedListeners.add(listener);
  return () => { confirmedListeners.delete(listener); };
}

export function canSendWorkForOrigin(origin: HomeIdentity | null): boolean {
  if (documentHomeMismatched) return false;
  if (origin !== null) {
    if (origin.homeMark === LOCAL_HOME_MARK && !isRemoteHostContext()) {
      return !confirmedIdentity || sameHomeIdentity(confirmedIdentity, origin);
    }
    return liveSessionConfirmed && sameHomeIdentity(confirmedIdentity, origin);
  }
  return !isRemoteHostContext() || liveSessionConfirmed;
}

export function originHeadersFor(origin: HomeIdentity | null | undefined): Record<string, string> {
  if (!origin || !isValidHomeIdentity(origin) || origin.homeMark === LOCAL_HOME_MARK) return {};
  return { [ORIGIN_INSTANCE_HEADER]: origin.homeMark, [ORIGIN_PRINCIPAL_HEADER]: origin.principal };
}

let sessionRevalidator: (() => Promise<HomeIdentity | null>) | null = null;
let pendingRevalidation: Promise<HomeIdentity | null> | null = null;

export function registerLiveSessionRevalidator(fn: (() => Promise<HomeIdentity | null>) | null): void {
  sessionRevalidator = fn;
  pendingRevalidation = null;
}

export async function ensureConfirmedHomeIdentity(
  signal?: AbortSignal,
  timeoutMs: number = HOME_REVALIDATION_WAIT_TIMEOUT_MS,
): Promise<HomeIdentity | null> {
  if (documentHomeMismatched || signal?.aborted) return null;
  if (liveSessionConfirmed) return confirmedIdentity;
  if (!sessionRevalidator && !isRemoteHostContext()) return confirmedIdentity;

  const boundedTimeoutMs = Math.max(0, timeoutMs);
  let flight: Promise<HomeIdentity | null> | null = null;
  if (sessionRevalidator) {
    if (!pendingRevalidation) {
      const started = sessionRevalidator()
        .catch(() => null)
        .finally(() => { if (pendingRevalidation === started) pendingRevalidation = null; });
      pendingRevalidation = started;
    }
    flight = pendingRevalidation;
  }
  if (boundedTimeoutMs === 0) {
    return documentHomeMismatched || signal?.aborted || !liveSessionConfirmed ? null : confirmedIdentity;
  }

  await new Promise<void>((resolve) => {
    let settled = false;
    let timedOut = false;
    const finish = () => {
      if (settled) return;
      settled = true;
      stop();
      clearTimeout(timer);
      signal?.removeEventListener('abort', finish);
      if (timedOut && flight && pendingRevalidation === flight) pendingRevalidation = null;
      resolve();
    };
    const stop = subscribeConfirmedHomeIdentity(() => {
      if (liveSessionConfirmed || documentHomeMismatched) finish();
    });
    const timer = setTimeout(() => { timedOut = true; finish(); }, boundedTimeoutMs);
    signal?.addEventListener('abort', finish, { once: true });
    if (flight) void flight.finally(finish);
    if (liveSessionConfirmed || documentHomeMismatched || signal?.aborted) finish();
  });
  return documentHomeMismatched || signal?.aborted || !liveSessionConfirmed ? null : confirmedIdentity;
}

export function needsHomeRevalidationWait(): boolean {
  return !documentHomeMismatched && !liveSessionConfirmed && isRemoteHostContext();
}

export function resolveWorkSendOriginSync(options?: {
  capturedOrigin?: HomeIdentity | null;
}): { allowed: boolean; origin: HomeIdentity | null; headers: Record<string, string> } {
  const effectiveOrigin = options?.capturedOrigin !== undefined
    ? options.capturedOrigin
    : (displayedHomeIdentity ?? getConfirmedHomeIdentity());
  const allowed = canSendWorkForOrigin(effectiveOrigin);
  return { allowed, origin: effectiveOrigin, headers: allowed ? originHeadersFor(effectiveOrigin) : {} };
}

export async function prepareWorkSendOrigin(options?: {
  capturedOrigin?: HomeIdentity | null;
  signal?: AbortSignal;
  timeoutMs?: number;
}): Promise<{ allowed: boolean; origin: HomeIdentity | null; headers: Record<string, string> }> {
  const explicit = options?.capturedOrigin;
  const initialOrigin = explicit !== undefined ? explicit : (displayedHomeIdentity ?? getConfirmedHomeIdentity());
  if (needsHomeRevalidationWait()) await ensureConfirmedHomeIdentity(options?.signal, options?.timeoutMs);
  if (options?.signal?.aborted) return { allowed: false, origin: initialOrigin ?? null, headers: {} };
  const effectiveOrigin = explicit !== undefined ? explicit : (initialOrigin ?? getConfirmedHomeIdentity());
  const allowed = canSendWorkForOrigin(effectiveOrigin);
  return { allowed, origin: effectiveOrigin, headers: allowed ? originHeadersFor(effectiveOrigin) : {} };
}

function attachRemoteResumeInvalidation(): void {
  if (typeof document === 'undefined' || typeof window === 'undefined' || typeof document.addEventListener !== 'function') return;
  const invalidateIfRemote = () => {
    if (confirmedIdentity && confirmedIdentity.homeMark !== LOCAL_HOME_MARK) invalidateConfirmedHomeIdentity();
  };
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') invalidateIfRemote();
  }, { capture: true });
  window.addEventListener('online', invalidateIfRemote, { capture: true });
  window.addEventListener('pageshow', (e) => {
    if ((e as PageTransitionEvent).persisted) invalidateIfRemote();
  }, { capture: true });
}

attachRemoteResumeInvalidation();
