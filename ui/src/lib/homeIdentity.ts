import type { SessionInfo } from './sessionInfo';

/**
 * Home + person identity for client-side pending work.
 *
 * Two deliberately separate rules live here:
 *
 *  1. SHOWING (before live ``/api/session`` settles) is strictly narrower than
 *     before: allowed only when the served HTML carries
 *     ``<meta name="avibe-home-mark" content="...">`` matching the boot
 *     record's ``homeMark`` and the boot record's person matches the stored
 *     work's person. The document mark is ONLY an early veto — never proof of
 *     the current person and never permission to send.
 *  2. SENDING (draft PUT, voice upload, pending topic, message, attachment)
 *     waits for a live ``GET /api/session`` where this home grants chat access
 *     with its mark (remote current session, loopback, LAN owner, or declared
 *     trusted proxy). Confirmed remote identity is invalidated on
 *     resume/reconnect/account-change and rechecked immediately before any
 *     body leaves.
 */

export type HomeIdentity = {
  homeMark: string;
  principal: string;
};

export const LOCAL_HOME_MARK = 'local';
export const HOME_MARK_META_NAME = 'avibe-home-mark';
export const ORIGIN_INSTANCE_HEADER = 'X-Avibe-Origin-Instance';
export const ORIGIN_PRINCIPAL_HEADER = 'X-Avibe-Origin-Principal';

const OWNER_SEP = '\u0000';

/**
 * Single policy point governing pre-update records that carry no home/person
 * mark. Unmarked work that has not been edited retains its previous behavior
 * so existing unsaved drafts remain visible and save across the update.
 */
export type UnmarkedWorkDisposition = 'legacy-passthrough' | 'quarantine';

export function unmarkedWorkDisposition(): UnmarkedWorkDisposition {
  return 'legacy-passthrough';
}

/**
 * Read the served document's ``<meta name="avibe-home-mark">`` digest.
 * EARLY VETO ONLY: never proof of who is signed in, never permission to send.
 * Returns null when absent (old/cached document or non-remote host).
 */
export function readDocumentHomeMark(): string | null {
  if (typeof document === 'undefined' || typeof document.querySelector !== 'function') return null;
  const meta = document.querySelector(`meta[name="${HOME_MARK_META_NAME}"]`);
  const content = meta?.getAttribute('content')?.trim() ?? '';
  return content || null;
}

export function isValidHomeIdentity(value: unknown): value is HomeIdentity {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Partial<HomeIdentity>;
  return (
    typeof candidate.homeMark === 'string'
    && candidate.homeMark.length > 0
    && typeof candidate.principal === 'string'
    && candidate.principal.length > 0
  );
}

export function sameHomeIdentity(a: HomeIdentity | null | undefined, b: HomeIdentity | null | undefined): boolean {
  if (!a || !b) return false;
  return a.homeMark === b.homeMark && a.principal === b.principal;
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

/** True when ``prev`` and ``next`` represent the same person on the same home,
 *  including when a bare pre-update principal (``remote:alice``) upgrades to
 *  ``homeMark\0remote:alice`` on the first live session answer after update. */
export function isSameReaderOwner(
  prev: string | null | undefined,
  next: string | null | undefined,
): boolean {
  if (!prev || !next) return false;
  if (prev === next) return true;
  const parsedPrev = parseOwnerKey(prev);
  const parsedNext = parseOwnerKey(next);
  if (!parsedPrev && parsedNext) return prev === parsedNext.principal;
  if (parsedPrev && !parsedNext) return parsedPrev.principal === next;
  return false;
}

/**
 * Derive a live, authoritative ``HomeIdentity`` from a fresh ``GET /api/session``
 * response. Every session answer with which the home lets this caller chat
 * carries the home's mark (remote current sessions, loopback, LAN owner, and
 * declared trusted proxies alike).
 */
export function homeIdentityFromSession(session: SessionInfo | null | undefined): HomeIdentity | null {
  if (!session) return null;
  if (!session.remote) {
    if (!session.capabilities?.can_chat) return null;
    const mark = typeof session.home_mark === 'string' && session.home_mark.trim()
      ? session.home_mark.trim()
      : LOCAL_HOME_MARK;
    const principal = typeof session.author_id === 'string' && session.author_id.trim()
      ? session.author_id.trim()
      : 'local';
    return { homeMark: mark, principal };
  }
  if (!session.authenticated || session.authorization_state !== 'current') return null;
  const homeMark = typeof session.home_mark === 'string' ? session.home_mark.trim() : '';
  const principal = typeof session.author_id === 'string' ? session.author_id.trim() : '';
  if (!homeMark || !principal) return null;
  return { homeMark, principal };
}

// ---------------------------------------------------------------------------
// Confirmed live identity (for SENDING — never populated from bootSession)
// ---------------------------------------------------------------------------

let confirmedIdentity: HomeIdentity | null = null;
// True ONLY after a live GET /api/session answered with chat permission
// (even if an older server omitted home_mark). Never true while provisional or resuming.
let liveSessionConfirmed = false;
// Set once a live /api/session reports remote: true so loopback-proxied tests
// keep enforcing the remote gate even if a document lacked the meta tag.
let observedRemoteSession = false;
// Set once a live /api/session reports remote: false (loopback, LAN owner, or
// declared proxy) so non-loopback LAN addresses are not treated as remote.
let observedLocalSession = false;
// First remote homeMark this already-open document bound to (or its served meta).
// If a live /api/session later answers a DIFFERENT remote homeMark in the same
// document, this document belongs to the old home and is permanently sealed for
// sending until a fresh reload loads the new home's document.
let boundRemoteHomeMark: string | null = null;
let documentHomeMismatched = false;
let confirmedEpoch = 0;
let invalidationGeneration = 0;
const confirmedListeners = new Set<(next: HomeIdentity | null) => void>();

// Tracks which invalidation generation a SessionInfo object came from when read
// by workbenchEvents, closing the second door where InstanceAuthorizationProvider
// commits a session that was fetched before an invalidation occurred.
const sessionReadGenerations = new WeakMap<object, number>();

export function tagSessionInvalidationGeneration(session: SessionInfo, generation: number): void {
  if (session && typeof session === 'object') {
    sessionReadGenerations.set(session, generation);
  }
}

export function getSessionInvalidationGeneration(session: SessionInfo | null | undefined): number | undefined {
  if (!session || typeof session !== 'object') return undefined;
  return sessionReadGenerations.get(session);
}

export function isDocumentHomeMismatched(): boolean {
  return documentHomeMismatched;
}

const LOOPBACK_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '::1', '[::1]', '']);

/**
 * True whenever this document is operating in a remote context where sending
 * pending work must wait strictly for a live remote ``/api/session``. Loopback
 * and confirmed local-network (``remote: false``) sessions return false.
 */
export function isRemoteHostContext(): boolean {
  const docMark = readDocumentHomeMark();
  if (docMark && docMark !== LOCAL_HOME_MARK) return true;
  if (confirmedIdentity && confirmedIdentity.homeMark !== LOCAL_HOME_MARK) return true;
  if (observedRemoteSession) return true;
  if (observedLocalSession) return false;
  if (typeof window !== 'undefined') {
    const hostname = (window.location?.hostname ?? '').toLowerCase();
    if (!LOOPBACK_HOSTNAMES.has(hostname)) return true;
  }
  return false;
}

export function getConfirmedHomeIdentity(): HomeIdentity | null {
  return confirmedIdentity;
}

export function isLiveSessionConfirmed(): boolean {
  return liveSessionConfirmed;
}

export function getConfirmedHomeIdentityEpoch(): number {
  return confirmedEpoch;
}

/** Monotonic counter incremented on every invalidation (reconnect, resume,
 *  sign-out, or reader switch) so delayed pre-invalidation /api/session reads
 *  cannot re-enable sending confirmation after an invalidation boundary. */
export function getHomeInvalidationGeneration(): number {
  return invalidationGeneration;
}

export function setConfirmedHomeIdentity(
  next: HomeIdentity | null,
  options?: { liveSession?: boolean },
): void {
  const normalized = next && isValidHomeIdentity(next)
    ? { homeMark: next.homeMark, principal: next.principal }
    : null;
  const nextLive = normalized !== null ? true : options?.liveSession === true;
  if (
    nextLive === liveSessionConfirmed
    && (
      (normalized === null && confirmedIdentity === null)
      || sameHomeIdentity(normalized, confirmedIdentity)
    )
  ) {
    return;
  }
  confirmedIdentity = normalized;
  liveSessionConfirmed = nextLive;
  confirmedEpoch += 1;
  for (const listener of [...confirmedListeners]) {
    try {
      listener(confirmedIdentity);
    } catch {
      // One listener failing must never block the remaining gates.
    }
  }
}

/**
 * Record the outcome of a live ``GET /api/session`` response. Never call with a
 * provisional ``bootSession``.
 */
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
      // Already-open document of one home just heard another home answer:
      // permanently seal this document until a fresh reload.
      documentHomeMismatched = true;
      setConfirmedHomeIdentity(null, { liveSession: false });
      return null;
    }
    if (taggedGen !== undefined && taggedGen !== invalidationGeneration) {
      // A newer invalidation occurred while this /api/session read was in flight:
      // never re-enable sending confirmation from a stale pre-invalidation read.
      return null;
    }
    if (boundRemoteHomeMark === null) {
      boundRemoteHomeMark = identity.homeMark;
    }
  } else if (taggedGen !== undefined && taggedGen !== invalidationGeneration) {
    return null;
  }
  const isCurrent = Boolean(
    !documentHomeMismatched
    && session
    && (
      (!session.remote && session.capabilities?.can_chat)
      || (session.remote && session.authenticated && session.authorization_state === 'current')
    ),
  );
  setConfirmedHomeIdentity(documentHomeMismatched ? null : identity, { liveSession: isCurrent });
  return documentHomeMismatched ? null : identity;
}

/**
 * Drop the confirmed sending identity immediately (used on resume, reconnect,
 * sign-out, revocation, or account change) so no queued body can leave before
 * a fresh live ``GET /api/session`` confirms who answers now.
 */
export function invalidateConfirmedHomeIdentity(): void {
  invalidationGeneration += 1;
  setConfirmedHomeIdentity(null, { liveSession: false });
}

export function subscribeConfirmedHomeIdentity(
  listener: (next: HomeIdentity | null) => void,
): () => void {
  confirmedListeners.add(listener);
  return () => {
    confirmedListeners.delete(listener);
  };
}

/**
 * Whether a work item with stored provenance ``origin`` (or ``null`` for an
 * unmarked pre-update record) may be transmitted right now.
 *
 *  - Marked work: requires a live confirmed identity matching BOTH ``homeMark``
 *    and ``principal`` (never relabelled). For local/LAN sessions where the
 *    session is not remote and ``origin.homeMark === LOCAL_HOME_MARK``, loopback
 *    is allowed without blocking when no mismatch exists.
 *  - Unmarked work: allowed ONLY while ``unmarkedWorkDisposition()`` is
 *    ``'legacy-passthrough'`` AND (on remote hosts) a live current session is
 *    confirmed, and sent with NO origin headers.
 */
export function canSendWorkForOrigin(origin: HomeIdentity | null): boolean {
  if (documentHomeMismatched) return false;
  if (origin !== null) {
    if (origin.homeMark === LOCAL_HOME_MARK && !isRemoteHostContext()) {
      return !confirmedIdentity || sameHomeIdentity(confirmedIdentity, origin);
    }
    if (!liveSessionConfirmed) return false;
    return sameHomeIdentity(confirmedIdentity, origin);
  }
  if (unmarkedWorkDisposition() !== 'legacy-passthrough') return false;
  if (isRemoteHostContext() && !liveSessionConfirmed) return false;
  return true;
}

/**
 * Wire headers from the work item's OWN stored provenance (never from the
 * current session). Both headers are sent together for marked remote work, and
 * both are omitted for unmarked legacy work or local/LAN sessions.
 */
export function originHeadersFor(origin: HomeIdentity | null | undefined): Record<string, string> {
  if (!origin || !isValidHomeIdentity(origin)) return {};
  if (origin.homeMark === LOCAL_HOME_MARK) return {};
  return {
    [ORIGIN_INSTANCE_HEADER]: origin.homeMark,
    [ORIGIN_PRINCIPAL_HEADER]: origin.principal,
  };
}

// Single-flight live /api/session revalidator registered by workbenchEvents so
// explicit user actions (Send, New Chat, Upload, Retry, Dictation) during a
// brief reload/resume revalidation wait for live confirmation instead of failing.
let sessionRevalidator: (() => Promise<HomeIdentity | null>) | null = null;
let pendingRevalidation: Promise<HomeIdentity | null> | null = null;

/** Maximum time an interactive send waits for a live `/api/session` answer
 *  before giving up so a hung request on a dead connection cannot stall forever. */
export const HOME_REVALIDATION_WAIT_TIMEOUT_MS = 12_000;

export function registerLiveSessionRevalidator(
  fn: (() => Promise<HomeIdentity | null>) | null,
): void {
  sessionRevalidator = fn;
  pendingRevalidation = null;
}

/** Wait for whichever live `/api/session` confirmation arrives first (either
 *  the triggered revalidator or any other live read on the page), bounded by
 *  ``timeoutMs`` and ``signal`` so a hung connection never stalls a road. */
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
        .finally(() => {
          if (pendingRevalidation === started) pendingRevalidation = null;
        });
      pendingRevalidation = started;
    }
    flight = pendingRevalidation;
  }

  if (boundedTimeoutMs === 0) {
    return documentHomeMismatched || signal?.aborted || !liveSessionConfirmed
      ? null
      : confirmedIdentity;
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
      // If a hung revalidation flight outlived our wait bound, detach it so a
      // subsequent user retry on a recovered connection starts a fresh check.
      if (timedOut && flight && pendingRevalidation === flight) {
        pendingRevalidation = null;
      }
      resolve();
    };
    const stop = subscribeConfirmedHomeIdentity(() => {
      if (liveSessionConfirmed || documentHomeMismatched) finish();
    });
    const timer = setTimeout(() => {
      timedOut = true;
      finish();
    }, boundedTimeoutMs);
    signal?.addEventListener('abort', finish, { once: true });
    if (flight) {
      void flight.finally(finish);
    }
    if (liveSessionConfirmed || documentHomeMismatched || signal?.aborted) finish();
  });

  return documentHomeMismatched || signal?.aborted || !liveSessionConfirmed
    ? null
    : confirmedIdentity;
}

/** True when an interactive send needs to wait for live `/api/session` confirmation. */
export function needsHomeRevalidationWait(): boolean {
  if (documentHomeMismatched || liveSessionConfirmed) return false;
  return isRemoteHostContext();
}

/** Synchronous origin resolution for the fast path when no revalidation wait is needed. */
export function resolveWorkSendOriginSync(options?: {
  capturedOrigin?: HomeIdentity | null;
  fallbackOwnerKey?: string | null;
}): { allowed: boolean; origin: HomeIdentity | null; headers: Record<string, string> } {
  const explicit = options?.capturedOrigin;
  const parsedFallback = parseOwnerKey(options?.fallbackOwnerKey);
  const bareFallbackPrincipal =
    explicit === undefined
    && !parsedFallback
    && typeof options?.fallbackOwnerKey === 'string'
    && options.fallbackOwnerKey.trim()
      ? options.fallbackOwnerKey.trim()
      : null;
  const confirmed = getConfirmedHomeIdentity();
  if (
    bareFallbackPrincipal
    && confirmed
    && confirmed.homeMark !== LOCAL_HOME_MARK
    && confirmed.principal !== bareFallbackPrincipal
  ) {
    return { allowed: false, origin: null, headers: {} };
  }
  const effectiveOrigin = explicit !== undefined
    ? explicit
    : (parsedFallback ?? confirmed);
  const allowed = canSendWorkForOrigin(effectiveOrigin);
  return {
    allowed,
    origin: effectiveOrigin,
    headers: allowed ? originHeadersFor(effectiveOrigin) : {},
  };
}

/**
 * Unified gate for every interactive road that sends newly created work
 * (messages, new chats, retries, dictation, end-topic answers, attachments):
 * captures originating provenance before waiting, awaits live confirmation
 * when the page is currently asking who answers, then verifies the work still
 * belongs to the confirmed home and person before returning wire headers.
 */
export async function prepareWorkSendOrigin(options?: {
  capturedOrigin?: HomeIdentity | null;
  fallbackOwnerKey?: string | null;
  signal?: AbortSignal;
  timeoutMs?: number;
}): Promise<{ allowed: boolean; origin: HomeIdentity | null; headers: Record<string, string> }> {
  const explicit = options?.capturedOrigin;
  const parsedFallback = parseOwnerKey(options?.fallbackOwnerKey);
  const bareFallbackPrincipal =
    explicit === undefined
    && !parsedFallback
    && typeof options?.fallbackOwnerKey === 'string'
    && options.fallbackOwnerKey.trim()
      ? options.fallbackOwnerKey.trim()
      : null;
  const initialOrigin = explicit !== undefined
    ? explicit
    : (
      parsedFallback
      ?? getConfirmedHomeIdentity()
    );
  if (needsHomeRevalidationWait()) {
    await ensureConfirmedHomeIdentity(options?.signal, options?.timeoutMs);
  }
  if (options?.signal?.aborted) {
    return { allowed: false, origin: initialOrigin ?? null, headers: {} };
  }
  const confirmed = getConfirmedHomeIdentity();
  if (
    bareFallbackPrincipal
    && confirmed
    && confirmed.homeMark !== LOCAL_HOME_MARK
    && confirmed.principal !== bareFallbackPrincipal
  ) {
    return { allowed: false, origin: null, headers: {} };
  }
  const effectiveOrigin = explicit !== undefined
    ? explicit
    : (initialOrigin ?? confirmed);
  const allowed = canSendWorkForOrigin(effectiveOrigin);
  return {
    allowed,
    origin: effectiveOrigin,
    headers: allowed ? originHeadersFor(effectiveOrigin) : {},
  };
}

// Capture-phase invalidation on remote tab resume / network reconnect so no
// bubble-phase component listener (PendingVoiceTakes, Composer, workbenchEvents)
// can send a body before a fresh live GET /api/session reconfirms who answers.
function attachRemoteResumeInvalidation(): void {
  if (
    typeof document === 'undefined'
    || typeof window === 'undefined'
    || typeof document.addEventListener !== 'function'
    || typeof window.addEventListener !== 'function'
  ) {
    return;
  }
  const invalidateIfRemote = () => {
    if (confirmedIdentity && confirmedIdentity.homeMark !== LOCAL_HOME_MARK) {
      invalidateConfirmedHomeIdentity();
    }
  };
  document.addEventListener(
    'visibilitychange',
    () => {
      if (document.visibilityState === 'visible') invalidateIfRemote();
    },
    { capture: true },
  );
  window.addEventListener('online', invalidateIfRemote, { capture: true });
  window.addEventListener(
    'pageshow',
    (event) => {
      if ((event as PageTransitionEvent).persisted) invalidateIfRemote();
    },
    { capture: true },
  );
}

attachRemoteResumeInvalidation();
