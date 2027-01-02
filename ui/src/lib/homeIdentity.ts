import type { SessionInfo } from './sessionInfo';

/**
 * Home + person identity for client-side pending work (H3).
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
 *     waits strictly for a live ``GET /api/session`` with
 *     ``authorization_state === 'current'`` (or direct loopback ``remote: false``
 *     with ``author_id === 'local'`` — never a LAN setup host). Confirmed
 *     remote identity is invalidated on resume/reconnect/account-change and
 *     rechecked immediately before any body leaves.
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
 * mark. In version 1 (Product ruling), unmarked work retains its previous
 * behavior so nobody loses an unsaved draft at the update, while NEVER being
 * adopted or stamped with the current home/person in storage or request headers.
 * The second half adds quarantine/adoption here without rewriting any store.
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

/**
 * Derive a live, authoritative ``HomeIdentity`` from a fresh ``GET /api/session``
 * response. Returns null for revoked, unavailable, unauthenticated, or setup-LAN
 * responses, and for remote current sessions missing ``home_mark`` or ``author_id``.
 */
export function homeIdentityFromSession(session: SessionInfo | null | undefined): HomeIdentity | null {
  if (!session) return null;
  if (!session.remote) {
    // Only direct loopback (author_id === 'local') is local; setup LAN hosts have author_id === null.
    if (session.author_id !== 'local') return null;
    const mark = typeof session.home_mark === 'string' && session.home_mark.trim()
      ? session.home_mark.trim()
      : LOCAL_HOME_MARK;
    return { homeMark: mark, principal: 'local' };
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
// True ONLY after a live GET /api/session answered current/loopback (even if an
// older server/test omitted home_mark). Never true while provisional or resuming.
let liveSessionConfirmed = false;
// Set once a live /api/session reports remote: true so loopback-proxied tests
// keep enforcing the remote gate even if a document lacked the meta tag.
let observedRemoteSession = false;
// First remote homeMark this already-open document bound to (or its served meta).
// If a live /api/session later answers a DIFFERENT remote homeMark in the same
// document, this document belongs to the old home and is permanently sealed for
// sending until a fresh reload loads the new home's document.
let boundRemoteHomeMark: string | null = null;
let documentHomeMismatched = false;
let confirmedEpoch = 0;
const confirmedListeners = new Set<(next: HomeIdentity | null) => void>();

export function isDocumentHomeMismatched(): boolean {
  return documentHomeMismatched;
}

const LOOPBACK_HOSTNAMES = new Set(['127.0.0.1', 'localhost', '::1', '[::1]', '']);

/**
 * True whenever this document is operating in a remote (or non-loopback)
 * context where sending pending work must wait strictly for a live current
 * ``/api/session``. At ``127.0.0.1`` loopback with no remote mark/session,
 * nothing changes.
 */
export function isRemoteHostContext(): boolean {
  const docMark = readDocumentHomeMark();
  if (docMark && docMark !== LOCAL_HOME_MARK) return true;
  if (confirmedIdentity && confirmedIdentity.homeMark !== LOCAL_HOME_MARK) return true;
  if (observedRemoteSession) return true;
  if (typeof window !== 'undefined') {
    const hostname = (window.location?.hostname ?? '').toLowerCase();
    if (!LOOPBACK_HOSTNAMES.has(hostname)) return true;
  }
  return false;
}

// Work items permanently stopped in the current home after a server origin-mismatch refusal.
let quarantinedForHomeMark: string | null = null;
const quarantinedWorkKeys = new Set<string>();
let invalidationGeneration = 0;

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
  if (normalized && normalized.homeMark !== quarantinedForHomeMark) {
    quarantinedForHomeMark = normalized.homeMark;
    quarantinedWorkKeys.clear();
  }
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
  if (session?.remote) observedRemoteSession = true;
  const identity = homeIdentityFromSession(session);
  if (identity && identity.homeMark !== LOCAL_HOME_MARK) {
    const docMark = readDocumentHomeMark();
    if (
      documentHomeMismatched
      || (docMark && docMark !== LOCAL_HOME_MARK && identity.homeMark !== docMark)
      || (boundRemoteHomeMark !== null && identity.homeMark !== boundRemoteHomeMark)
    ) {
      // Already-open document of Home A just heard Home B answer: permanently
      // seal this document so stale React state/Composer timers can never
      // re-label or send Home A's text to Home B.
      documentHomeMismatched = true;
      setConfirmedHomeIdentity(null, { liveSession: false });
      return null;
    }
    if (
      expectedInvalidationGeneration !== undefined
      && expectedInvalidationGeneration !== invalidationGeneration
    ) {
      // A newer invalidation occurred while this /api/session read was in flight:
      // never re-enable sending confirmation from a stale pre-invalidation read.
      return null;
    }
    if (boundRemoteHomeMark === null) {
      boundRemoteHomeMark = identity.homeMark;
    }
  } else if (
    expectedInvalidationGeneration !== undefined
    && expectedInvalidationGeneration !== invalidationGeneration
  ) {
    return null;
  }
  const isCurrent = Boolean(
    !documentHomeMismatched
    && session
    && (
      (!session.remote && session.author_id === 'local')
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
 *    and ``principal`` (never relabelled).
 *  - Unmarked work: allowed ONLY while ``unmarkedWorkDisposition()`` is
 *    ``'legacy-passthrough'`` AND a live current session is confirmed (never
 *    sent while unauthenticated/provisional/revalidating), and sent with NO
 *    origin headers (both headers absent).
 */
export function canSendWorkForOrigin(
  origin: HomeIdentity | null,
  workQuarantineKey?: string,
): boolean {
  if (workQuarantineKey && isWorkQuarantinedInHome(workQuarantineKey)) return false;
  if (origin !== null) {
    // Marked work ALWAYS requires a live confirmed identity matching BOTH homeMark and principal.
    if (!liveSessionConfirmed) return false;
    return sameHomeIdentity(confirmedIdentity, origin);
  }
  // Unmarked pre-update work: never sent if quarantined; on remote/non-loopback
  // hosts still requires a live current session before any body may leave.
  if (unmarkedWorkDisposition() !== 'legacy-passthrough') return false;
  if (isRemoteHostContext() && !liveSessionConfirmed) return false;
  return true;
}

/**
 * Wire headers from the work item's OWN stored provenance (never from the
 * current session). Both headers are sent together for marked remote work, and
 * both are omitted for unmarked legacy work or loopback ``127.0.0.1``.
 */
export function originHeadersFor(origin: HomeIdentity | null | undefined): Record<string, string> {
  if (!origin || !isValidHomeIdentity(origin)) return {};
  if (origin.homeMark === LOCAL_HOME_MARK) return {};
  return {
    [ORIGIN_INSTANCE_HEADER]: origin.homeMark,
    [ORIGIN_PRINCIPAL_HEADER]: origin.principal,
  };
}

export function isOriginMismatchRejection(status: number, code?: string | null): boolean {
  if (status !== 403 && status !== 409) return false;
  if (typeof code !== 'string') return false;
  const lowered = code.trim().toLowerCase();
  if (!lowered || !lowered.includes('mismatch')) return false;
  return (
    lowered.includes('origin')
    || lowered.includes('home')
    || lowered.includes('instance')
    || lowered.includes('principal')
  );
}

export function quarantineRefusedWork(key: string): void {
  if (!key) return;
  if (confirmedIdentity) quarantinedForHomeMark = confirmedIdentity.homeMark;
  quarantinedWorkKeys.add(key);
}

// Single-flight live /api/session revalidator registered by workbenchEvents so
// explicit user actions (Send, New Chat, Upload) during a brief reload/resume
// revalidation wait for live confirmation instead of failing spuriously.
let sessionRevalidator: (() => Promise<HomeIdentity | null>) | null = null;
let pendingRevalidation: Promise<HomeIdentity | null> | null = null;

export function registerLiveSessionRevalidator(
  fn: (() => Promise<HomeIdentity | null>) | null,
): void {
  sessionRevalidator = fn;
}

export async function ensureConfirmedHomeIdentity(): Promise<HomeIdentity | null> {
  if (documentHomeMismatched) return null;
  if (liveSessionConfirmed || !isRemoteHostContext()) return confirmedIdentity;
  if (!sessionRevalidator) return null;
  if (!pendingRevalidation) {
    pendingRevalidation = sessionRevalidator()
      .catch(() => null)
      .finally(() => {
        pendingRevalidation = null;
      });
  }
  await pendingRevalidation;
  return documentHomeMismatched ? null : confirmedIdentity;
}

export function isWorkQuarantinedInHome(key: string): boolean {
  if (!key) return false;
  if (confirmedIdentity && quarantinedForHomeMark !== null && confirmedIdentity.homeMark !== quarantinedForHomeMark) {
    return false;
  }
  return quarantinedWorkKeys.has(key);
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
