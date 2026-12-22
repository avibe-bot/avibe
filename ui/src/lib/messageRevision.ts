import type { TFunction } from 'i18next';
import type { WorkbenchMessage } from '../context/ApiContext';
import { formatLocalDayOrClockTime } from './relativeTime';

/**
 * Maximum time a `revising` operation key may legitimately stay set before the
 * UI drops the in-flight indicator locally (matches wire-agreed.md #2).
 */
export const REVISING_CEILING_MS = 30_000;

/**
 * Continuous intersection duration required before a rewritten bubble's last
 * line counts as shown to the owner (avoids counting passing scrolls).
 */
export const REVISION_SHOWN_DWELL_MS = 500;

const ISO_FRACTION_RE = /\.(\d+)(?=Z$|[+-]\d{2}:?\d{2}$)/;

function parseIsoTimeMs(timestamp: string): number {
  const fraction = ISO_FRACTION_RE.exec(timestamp);
  if (!fraction) return Date.parse(timestamp);

  const millisecondDigits = fraction[1].padEnd(3, '0').slice(0, 3);
  const normalized = `${timestamp.slice(0, fraction.index)}.${millisecondDigits}${timestamp.slice(fraction.index + fraction[0].length)}`;
  const milliseconds = Date.parse(normalized);
  if (Number.isNaN(milliseconds)) return milliseconds;

  const microseconds = Number.parseInt(fraction[1].padEnd(6, '0').slice(0, 6), 10);
  return milliseconds + (microseconds % 1_000) / 1_000;
}

/** Extract a finite numeric `revision` from a message row, or `null` when absent. */
export function revisionOf(
  message: Pick<WorkbenchMessage, 'revision'> | null | undefined,
): number | null {
  const rev = message?.revision;
  return typeof rev === 'number' && Number.isFinite(rev) ? rev : null;
}

/**
 * Monotonic revision fence:
 * - An incoming row whose `revision` is strictly LOWER than the held row's is ignored (`false`).
 * - EQUAL is applied (`true`): `message.updated` also carries quick-reply writes, delivery
 *   changes, and `revising` set/clear at the same revision.
 * - A row without `revision` (either held or incoming) has no fence (`true`).
 */
export function shouldAcceptIncomingRevision(
  held: Pick<WorkbenchMessage, 'revision'> | null | undefined,
  incoming: Pick<WorkbenchMessage, 'revision'>,
): boolean {
  const heldRev = revisionOf(held);
  const incomingRev = revisionOf(incoming);
  if (heldRev === null || incomingRev === null) return true;
  return incomingRev >= heldRev;
}

/**
 * Replace an existing message in `current` by id if it passes the revision fence.
 * Returns the SAME array reference when the id is not present or the update is fenced out.
 */
export function applyMessageUpdateById(
  current: WorkbenchMessage[],
  incoming: WorkbenchMessage,
): WorkbenchMessage[] {
  const index = current.findIndex((row) => row.id === incoming.id);
  if (index < 0) return current;
  if (!shouldAcceptIncomingRevision(current[index], incoming)) return current;
  const next = current.slice();
  next[index] = incoming;
  return next;
}

/**
 * Merge rule for rows arriving from a READ (bootstrap, reconcile, paging, reload,
 * around-window) against an already-held row with the same id:
 * - Strictly higher `revision`: replaces with `incoming` (preserving any already-resolved
 *   provenance via `preserveOnReplace`).
 * - Strictly lower `revision`: ignored (returns `held`).
 * - Equal `revision`: keeps `held` (returning the exact same object reference when
 *   nothing changes so row memo and height caches hold), applying master's provenance
 *   patch if provided, and may only monotonically:
 *   1. add `quick_reply_chosen` when `held` has none,
 *   2. fill a null/empty `read_at`,
 *   3. raise `seen_revision`,
 *   4. clear `revising` (never set it).
 * - If either row lacks a numeric `revision`, there is no revision fence (`null`
 *   sentinel when `held` also lacks one, letting callers keep legacy behavior).
 */
export function mergeReadRow(
  held: WorkbenchMessage,
  incoming: WorkbenchMessage,
  options: {
    patchProvenance?: (existing: WorkbenchMessage, inc: WorkbenchMessage) => WorkbenchMessage;
    preserveOnReplace?: (existing: WorkbenchMessage, replacement: WorkbenchMessage) => WorkbenchMessage;
  } = {},
): WorkbenchMessage {
  const heldRev = revisionOf(held);
  const incRev = revisionOf(incoming);
  if (heldRev === null || incRev === null) {
    return options.preserveOnReplace ? options.preserveOnReplace(held, incoming) : incoming;
  }
  if (incRev < heldRev) return held;
  if (incRev > heldRev) {
    return options.preserveOnReplace ? options.preserveOnReplace(held, incoming) : incoming;
  }

  const base = options.patchProvenance ? options.patchProvenance(held, incoming) : held;
  const heldContent = (base.content ?? {}) as Record<string, unknown>;
  const incContent = (incoming.content ?? {}) as Record<string, unknown>;
  const addQuickReplyChosen =
    (typeof heldContent.quick_reply_chosen !== 'string' || !heldContent.quick_reply_chosen) &&
    typeof incContent.quick_reply_chosen === 'string' &&
    incContent.quick_reply_chosen.length > 0;
  const fillReadAt =
    (base.read_at == null || base.read_at === '') &&
    typeof incoming.read_at === 'string' &&
    incoming.read_at.length > 0;
  const heldSeen =
    typeof base.seen_revision === 'number' && Number.isFinite(base.seen_revision)
      ? base.seen_revision
      : null;
  const incSeen =
    typeof incoming.seen_revision === 'number' && Number.isFinite(incoming.seen_revision)
      ? incoming.seen_revision
      : null;
  const raiseSeenRevision = incSeen !== null && (heldSeen === null || incSeen > heldSeen);
  const clearRevising =
    typeof base.revising === 'string' &&
    base.revising.length > 0 &&
    (incoming.revising == null || incoming.revising === '');

  if (!addQuickReplyChosen && !fillReadAt && !raiseSeenRevision && !clearRevising) {
    return base;
  }

  return {
    ...base,
    ...(addQuickReplyChosen
      ? { content: { ...heldContent, quick_reply_chosen: incContent.quick_reply_chosen } }
      : {}),
    ...(fillReadAt ? { read_at: incoming.read_at } : {}),
    ...(raiseSeenRevision ? { seen_revision: incSeen } : {}),
    ...(clearRevising ? { revising: null } : {}),
  };
}

/**
 * Fence a replacement transcript window against rows already held in memory using
 * the read-path revision rule (`mergeReadRow`), so a slower list/reload/around read
 * can never regress a newer revision or overwrite newer live state at an equal revision.
 */
export function fenceWindowAgainstHeld(
  held: readonly WorkbenchMessage[],
  incoming: WorkbenchMessage[],
): WorkbenchMessage[] {
  if (held.length === 0 || incoming.length === 0) return incoming;
  let heldWithRevision: Map<string, WorkbenchMessage> | null = null;
  for (const row of held) {
    if (revisionOf(row) !== null) {
      heldWithRevision ??= new Map();
      heldWithRevision.set(row.id, row);
    }
  }
  if (!heldWithRevision) return incoming;

  let changed = false;
  const fenced = incoming.map((row) => {
    const heldRow = heldWithRevision!.get(row.id);
    if (!heldRow) return row;
    const merged = mergeReadRow(heldRow, row);
    if (merged !== row) changed = true;
    return merged;
  });
  return changed ? fenced : incoming;
}

/**
 * Buffer the newest live rewrite (`revision > 1`) for a row not yet present in
 * the loaded transcript window, so a slower read landing after it adopts the rewrite.
 */
export function recordPendingUnheldRevision(
  pending: Map<string, WorkbenchMessage>,
  incoming: WorkbenchMessage,
): void {
  const rev = revisionOf(incoming);
  if (rev === null || rev <= 1) return;
  const existing = pending.get(incoming.id);
  if (existing && !shouldAcceptIncomingRevision(existing, incoming)) return;
  pending.set(incoming.id, incoming);
}

/**
 * Apply any buffered unheld live rewrites whose ids are now present in `current`
 * through the live revision fence, removing drained ids from `pending`.
 */
export function drainPendingUnheldRevisions(
  current: WorkbenchMessage[],
  pending: Map<string, WorkbenchMessage>,
): WorkbenchMessage[] {
  if (pending.size === 0 || current.length === 0) return current;
  let next: WorkbenchMessage[] | null = null;
  for (let i = 0; i < current.length; i += 1) {
    const buffered = pending.get(current[i].id);
    if (!buffered) continue;
    pending.delete(current[i].id);
    if (shouldAcceptIncomingRevision(current[i], buffered)) {
      next ??= current.slice();
      next[i] = buffered;
    }
  }
  return next ?? current;
}

/**
 * Client-side rule for the "Rewritten since you last looked" line inside a bubble:
 * due iff the switch is on, `revision > 1`, not withdrawn, the owner had read
 * earlier words (`read_at` non-null AND strictly earlier than `revised_at`),
 * AND `(seen_revision ?? 0) < revision`.
 */
export function isSinceLineDue(
  message: Pick<
    WorkbenchMessage,
    'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision'
  >,
  reviseLatestEnabled: boolean,
): boolean {
  if (!reviseLatestEnabled) return false;
  const rev = revisionOf(message);
  if (rev === null || rev <= 1) return false;
  if (message.withdrawn === true) return false;
  if (typeof message.read_at !== 'string' || !message.read_at) return false;
  if (typeof message.revised_at !== 'string' || !message.revised_at) return false;

  const readMs = parseIsoTimeMs(message.read_at);
  const revisedMs = parseIsoTimeMs(message.revised_at);
  if (!Number.isFinite(readMs) || !Number.isFinite(revisedMs) || readMs >= revisedMs) {
    return false;
  }

  const seenRev =
    typeof message.seen_revision === 'number' && Number.isFinite(message.seen_revision)
      ? message.seen_revision
      : 0;
  return seenRev < rev;
}

export function revisionMemoKey(messageId: string, revision: number): string {
  return `${messageId}@${revision}`;
}

export interface ShownRevisionEntry {
  message_id: string;
  revision: number;
}

/**
 * Per-visit tracker (reset when ChatPage unmounts or the session changes):
 * - Memos `messageId@revision -> boolean` so a since-line that was due when this
 *   visit first rendered that revision stays visible for the rest of the visit
 *   even after `seen_revision` catches up from a later fetch, and a watched-land
 *   revision stays suppressed (`false`) for the visit.
 * - Tracks the highest revision counted as shown per message (in-memory stub for
 *   PR 1; PR 3 forwards these as `seen_revisions` on mark-read).
 */
export interface VisitRevisionTracker {
  /** Pure read of whether the since-line should render for this message right now. */
  peekSinceLine: (
    message: Pick<
      WorkbenchMessage,
      'id' | 'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision'
    >,
    reviseLatestEnabled: boolean,
  ) => boolean;
  /** Latch the since-line decision for `messageId@revision` once rendered in this visit. */
  latchSinceLine: (
    message: Pick<
      WorkbenchMessage,
      'id' | 'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision'
    >,
    reviseLatestEnabled: boolean,
  ) => boolean;
  /**
   * Record a rewrite that arrived live while the row's bubble was at least partly
   * in the viewport: suppresses the since-line for this revision and counts it shown.
   */
  noteWatchedLand: (messageId: string, revision: number) => void;
  /** Record that `(messageId, revision)` has been on screen. Returns true if newly raised. */
  markRevisionShown: (messageId: string, revision: number) => boolean;
  /** Snapshot of revisions counted as shown during this visit (highest per message). */
  getShownRevisions: () => ShownRevisionEntry[];
}

export function createVisitRevisionTracker(): VisitRevisionTracker {
  const sinceMemo = new Map<string, boolean>();
  const shownRevisions = new Map<string, number>();

  const markRevisionShown = (messageId: string, revision: number): boolean => {
    if (!messageId || !Number.isFinite(revision) || revision <= 1) return false;
    const prev = shownRevisions.get(messageId) ?? 0;
    if (revision <= prev) return false;
    shownRevisions.set(messageId, revision);
    return true;
  };

  const peekSinceLine: VisitRevisionTracker['peekSinceLine'] = (message, reviseLatestEnabled) => {
    if (!reviseLatestEnabled || message.withdrawn === true) return false;
    const rev = revisionOf(message);
    if (rev === null || rev <= 1) return false;
    const key = revisionMemoKey(message.id, rev);
    const latched = sinceMemo.get(key);
    if (latched !== undefined) return latched;
    return isSinceLineDue(message, true);
  };

  const latchSinceLine: VisitRevisionTracker['latchSinceLine'] = (message, reviseLatestEnabled) => {
    if (!reviseLatestEnabled || message.withdrawn === true) return false;
    const rev = revisionOf(message);
    if (rev === null || rev <= 1) return false;
    const key = revisionMemoKey(message.id, rev);
    const latched = sinceMemo.get(key);
    if (latched !== undefined) return latched;
    const due = isSinceLineDue(message, true);
    sinceMemo.set(key, due);
    return due;
  };

  const noteWatchedLand = (messageId: string, revision: number): void => {
    if (!messageId || !Number.isFinite(revision) || revision <= 1) return;
    sinceMemo.set(revisionMemoKey(messageId, revision), false);
    markRevisionShown(messageId, revision);
  };

  const getShownRevisions = (): ShownRevisionEntry[] =>
    Array.from(shownRevisions, ([message_id, revision]) => ({ message_id, revision }));

  return {
    peekSinceLine,
    latchSinceLine,
    noteWatchedLand,
    markRevisionShown,
    getShownRevisions,
  };
}

/** Format the head stamp text for an agent message under `revise_latest`, or `null` for plain revision 1. */
export function formatRevisionHeadStamp(
  message: Pick<WorkbenchMessage, 'revision' | 'revised_at' | 'withdrawn' | 'revising'>,
  options: {
    enabled: boolean;
    isRevising: boolean;
    isWithdrawn: boolean;
    t: TFunction;
    now?: Date;
  },
): string | null {
  const { enabled, isRevising, isWithdrawn, t, now } = options;
  if (!enabled) return null;

  if (isWithdrawn) {
    const stampTime = message.revised_at ? formatLocalDayOrClockTime(message.revised_at, now) : '';
    return stampTime && stampTime !== '—'
      ? t('chat.withdrawnStamp', { time: stampTime })
      : t('chat.withdrawnStampNoTime');
  }

  if (isRevising) {
    return t('chat.rewritingStamp');
  }

  const rev = revisionOf(message);
  if (rev !== null && rev > 1) {
    const stampTime = message.revised_at ? formatLocalDayOrClockTime(message.revised_at, now) : '';
    return stampTime && stampTime !== '—'
      ? t('chat.rewrittenStamp', { time: stampTime })
      : t('chat.rewrittenStampNoTime');
  }

  return null;
}

/** Whether `element` has a non-empty box that intersects `scrollContainer`'s visible rect. */
export function isElementPartlyInScrollViewport(
  element: Element | null,
  scrollContainer: Element | null,
): boolean {
  if (!element || !scrollContainer) return false;
  const elRect = element.getBoundingClientRect();
  const viewRect = scrollContainer.getBoundingClientRect();
  if (elRect.height <= 0 || elRect.width <= 0 || viewRect.height <= 0 || viewRect.width <= 0) {
    return false;
  }
  return (
    elRect.bottom > viewRect.top &&
    elRect.top < viewRect.bottom &&
    elRect.right > viewRect.left &&
    elRect.left < viewRect.right
  );
}
