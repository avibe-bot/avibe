import { LOCAL_HOME_MARK, noteReplayedLocalSession, readDocumentHomeMark } from './homeIdentity';
import { getSafeLocalStorage } from './safeStorage';
import { normalizeSessionInfo, type SessionInfo } from './sessionInfo';

// The route guard's last successful outcome, so a cold start can render the
// shell at once and re-validate in the background instead of waiting on
// ``/api/session`` (and, for owners, ``/api/config``) first
// (docs/plans/web-ui-local-cache.md section 4.5).
//
// It is only ever an outcome the server confirmed in full: a signed-in reader
// whose authorization was current and, when setup applies, an instance whose
// setup is complete. It is used only until the session itself expires (the
// server reports ``session_expires_at``; a remote session without it is not
// replayed, a local one for 12 hours), and any other
// answer from the server deletes it, as do sign-out, revocation, and a
// login-required signal.
//
// localStorage, not IndexedDB: the guard reads it in its first render, so the
// read must be synchronous. It is per origin, so per instance.

const BOOT_SESSION_KEY = 'avibe.boot-session.v1';
// Shared by every tab of the origin and advanced by every forget. A guard check
// captures it when it starts; if anything voided the record meanwhile, in this
// tab or another (sign-out, revocation, login required, any gate outcome), the
// check's answer predates that and is not recorded.
const BOOT_SESSION_GENERATION_KEY = 'avibe.boot-session.generation.v1';

/** How long a local (loopback) outcome is trusted. It has no credential that
 *  could expire first; this only bounds how stale its capabilities can be. A
 *  remote outcome is bounded by its own ``session_expires_at`` instead. */
export const BOOT_SESSION_MAX_AGE_MS = 12 * 60 * 60 * 1000;
/** Never trust an outcome longer than the longest a remote session can live
 *  (docs/plans/remote-session-lifetime.md: a 90-day absolute cap), whatever an
 *  old record claims. */
export const BOOT_SESSION_HARD_MAX_AGE_MS = 90 * 24 * 60 * 60 * 1000;

// ``generation`` is the one the producing check captured. A record whose
// generation is no longer current was voided after (or while) it was written:
// another tab can forget between this tab's generation check and its write.
// ``version: 3`` carries the home's fixed-label digest (``homeMark``) so a
// document from another Avibe (or without a home mark) vetoes showing before
// first paint. ``version: 2`` is an unmarked pre-update record (not replayed on remote).
type BootSessionRecord =
  | { version: 3; savedAt: number; generation: number; homeMark: string; session: unknown }
  | { version: 2; savedAt: number; generation: number; session: unknown };

// Set when sign-out begins. A guard check that started before it may still
// answer ``ready`` while the logout request is out; it must not re-record the
// reader who is leaving. Sign-out ends in a reload, which resets this.
let recordingBlocked = false;

const isReadyOutcome = (session: SessionInfo): boolean =>
  !session.remote || (session.authenticated && session.authorization_state === 'current');

/** The last confirmed outcome, or null when there is none, it is too old, it
 *  belongs to another home (vetoed by the served document's ``avibe-home-mark``
 *  meta tag), or it does not describe a reader the guard would let in.
 *
 *  EARLY VETO ONLY: a matching document mark narrows what may be shown while
 *  ``/api/session`` is in flight; it never proves who is signed in and never
 *  authorizes sending any pending work. */
export function readBootSession(now = Date.now()): SessionInfo | null {
  const store = getSafeLocalStorage();
  if (!store) return null;
  try {
    const raw = store.getItem(BOOT_SESSION_KEY);
    if (!raw) return null;
    const record = JSON.parse(raw) as Partial<BootSessionRecord> & { homeMark?: unknown };
    if ((record.version !== 3 && record.version !== 2) || typeof record.savedAt !== 'number') return null;
    if (record.generation !== bootSessionGeneration()) return null;
    const age = now - record.savedAt;
    if (!(age >= 0 && age < BOOT_SESSION_HARD_MAX_AGE_MS)) return null;
    const session = normalizeSessionInfo(record.session);
    if (!isReadyOutcome(session)) return null;

    const docMark = readDocumentHomeMark();
    if (record.version === 3) {
      if (typeof record.homeMark !== 'string' || !record.homeMark) return null;
      if (session.remote) {
        // Remote showing before live /api/session requires the served document's
        // home mark AND the boot record's person to match; missing/mismatched mark -> show nothing.
        if (!session.authenticated || session.authorization_state !== 'current') return null;
        if (!docMark || docMark !== record.homeMark) return null;
        if (session.home_mark !== docMark || !session.author_id) return null;
      } else if (docMark && docMark !== LOCAL_HOME_MARK) {
        return null;
      }
    } else if (session.remote) {
      // Written before the mark: nobody can say whose page it is. Wait for the answer, once.
      return null;
    }
    if (!session.remote) noteReplayedLocalSession();

    // A remote session is replayed only until its credential expires, and only
    // the server knows that: without a reported ``session_expires_at`` (an
    // instance from before it) nothing bounds the cookie's remaining life, so
    // the record is not replayed at all. A local session has no credential to
    // outlive; it gets the fixed window.
    const expiresAt = session.remote
      ? (session.authenticated && session.authorization_state === 'current'
        && session.session_expires_at !== undefined
        ? session.session_expires_at * 1000
        : null)
      : record.savedAt + BOOT_SESSION_MAX_AGE_MS;
    return expiresAt !== null && now < expiresAt ? session : null;
  } catch {
    return null;
  }
}

/** The generation a guard check captures when it starts, so its answer can be
 *  refused if the record was voided anywhere meanwhile. */
export function bootSessionGeneration(): number {
  try {
    const raw = getSafeLocalStorage()?.getItem(BOOT_SESSION_GENERATION_KEY) ?? null;
    const value = raw === null ? 0 : Number(raw);
    return Number.isFinite(value) ? value : 0;
  } catch {
    return 0;
  }
}

/** Remember an outcome the server just confirmed. ``generation`` is the value
 *  of ``bootSessionGeneration()`` when the check that produced it started. */
export function recordBootSession(
  session: SessionInfo,
  now = Date.now(),
  generation = bootSessionGeneration(),
): void {
  const store = getSafeLocalStorage();
  if (!store || recordingBlocked || !isReadyOutcome(session)) return;
  if (generation !== bootSessionGeneration()) return;
  try {
    const mark = !session.remote
      ? (session.author_id === 'local' ? (session.home_mark || LOCAL_HOME_MARK) : null)
      : (session.authenticated && session.authorization_state === 'current' ? (session.home_mark ?? null) : null);
    const record: BootSessionRecord = mark
      ? { version: 3, savedAt: now, generation, homeMark: mark, session }
      : { version: 2, savedAt: now, generation, session };
    store.setItem(BOOT_SESSION_KEY, JSON.stringify(record));
  } catch {
    // Best-effort: without it the next cold start simply waits for the server.
  }
}

/** Sign-out: forget the outcome and refuse to record another one in this
 *  document, whatever a check already in flight answers. */
export function blockBootSessionRecording(): void {
  recordingBlocked = true;
  forgetBootSession();
}

/** Sign-out has settled (whether or not the request succeeded): forget again.
 *  A check another tab started after the first forget but before the server
 *  dropped the cookie captured that generation, and must not record the
 *  leaving reader once it answers. */
export function settleSignOutBootSession(): void {
  forgetBootSession();
}

/** For the phone app, before the first render: whether this document keeps its
 *  shell while the instance cannot be reached, which it does only in the App's
 *  shell and behind a replayable outcome (AuthGuard's ``behindReplay``). The App
 *  may show this page from its own cache; it uncovers it only when this says
 *  so, since without a replayable outcome an unreachable instance sends the
 *  Web UI to its setup fallback (ios/README.md). */
export function declareReplayedShell(
  nativeShell: boolean,
  root: HTMLElement = document.documentElement,
  now = Date.now(),
): void {
  if (nativeShell && readBootSession(now)) {
    root.dataset.avibeReplayedShell = '1';
  } else {
    delete root.dataset.avibeReplayedShell;
  }
}

/** Forget it, and void every check in flight in any tab: the next cold start
 *  waits for the server again. */
export function forgetBootSession(): void {
  const store = getSafeLocalStorage();
  if (!store) return;
  // Independently, and the record first: a full storage can refuse the
  // generation write, and that must not leave the record behind.
  try {
    store.removeItem(BOOT_SESSION_KEY);
  } catch {
    // Nothing more to do for the record.
  }
  try {
    store.setItem(BOOT_SESSION_GENERATION_KEY, String(bootSessionGeneration() + 1));
  } catch {
    // Without the bump a check in flight could still record; the record is gone.
  }
}
