import type { TFunction } from 'i18next';
import type { WorkbenchMessage } from '../context/ApiContext';
import { chatRowKind } from './chatRowKind';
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

/** Maximum `seen_revisions` entries sent on a single mark-read request (wire-agreed.md). */
export const MAX_SEEN_REVISIONS_PER_REQUEST = 20;

/** Coalesce window for standalone `seen_revisions` mark-read calls so a burst is one request. */
export const SEEN_REVISIONS_COALESCE_MS = 1_000;

/**
 * The revision this device HELD at the click (never "what the owner saw").
 * Sent in `metadata.held_revision` on typed composer sends and quick-reply taps.
 */
export interface HeldRevision {
  message_id: string;
  revision: number;
}

/** Validate a persisted or wire `{ message_id, revision }` held-revision object. */
export function parseHeldRevision(value: unknown): HeldRevision | null {
  if (!value || typeof value !== 'object') return null;
  const candidate = value as Partial<HeldRevision>;
  if (
    typeof candidate.message_id !== 'string' ||
    candidate.message_id.length === 0 ||
    typeof candidate.revision !== 'number' ||
    !Number.isSafeInteger(candidate.revision) ||
    candidate.revision <= 0
  ) {
    return null;
  }
  return { message_id: candidate.message_id, revision: candidate.revision };
}

/** Build the held-revision witness for a specific drawn message, or null when omitted. */
export function heldRevisionForMessage(
  message: Pick<WorkbenchMessage, 'id' | 'revision'> | null | undefined,
  reviseLatestEnabled: boolean,
): HeldRevision | null {
  if (!reviseLatestEnabled || !message || !message.id) return null;
  const rev = revisionOf(message);
  if (rev === null || !Number.isSafeInteger(rev) || rev <= 0) return null;
  return { message_id: message.id, revision: rev };
}

/**
 * Held-revision witness for a typed composer send: the newest Bot/agent message
 * in the loaded window (including a withdrawn one), taken at the click.
 * Omitted when the switch is off, when the loaded window is historical (tail not
 * loaded), or when that newest Bot message carries no revision.
 */
export function latestHeldBotRevision(
  messages: readonly WorkbenchMessage[],
  options: {
    reviseLatestEnabled: boolean;
    historicalWindow: boolean;
  },
): HeldRevision | null {
  if (!options.reviseLatestEnabled || options.historicalWindow) return null;
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const row = messages[i];
    if (chatRowKind(row).kind === 'agent') {
      return heldRevisionForMessage(row, true);
    }
  }
  return null;
}

/**
 * Choose a persisted `until_message_id` bound for a standalone `seen_revisions`
 * POST `/api/sessions/<id>/mark-read` that cannot mark any unread agent message
 * in `messages` (or any unseen tail message beyond it) as read.
 *
 * Server contract (`storage/messages_service.py::_mark_session_read_filters`):
 * - Omitting `until_message_id` or passing an unknown id (`anchor is None`)
 *   falls back to marking the ENTIRE session read.
 * - Passing a real persisted message id `B` restricts `mark_session_read` to
 *   `author = 'agent' AND read_at IS NULL AND (order, id) <= (order(B), B)`.
 *
 * Picks the earliest persisted already-read agent message before the first
 * unread agent row (proving the server prefix `<= B` is already read), or a
 * leading persisted non-agent message when `!hasOlder` (start of history).
 * Returns `null` when no safe bound exists, telling the caller to wait for an
 * ordinary mark-read instead of sending an unsafe standalone request.
 */
export function safeSeenRevisionsUntilMessageId(
  messages: readonly WorkbenchMessage[],
  options: {
    pendingIds?: ReadonlySet<string>;
    hasOlder?: boolean;
  } = {},
): string | null {
  const { pendingIds, hasOlder = false } = options;
  let firstNonAgentId: string | null = null;
  for (const row of messages) {
    if (pendingIds?.has(row.id) || row.projection === 'claimed_delivery') continue;
    if (!row.id) continue;
    if (row.author === 'agent') {
      if (row.read_at == null || row.read_at === '') {
        return !hasOlder ? firstNonAgentId : null;
      }
      return row.id;
    }
    firstNonAgentId ??= row.id;
  }
  return !hasOlder ? firstNonAgentId : null;
}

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

const RECONCILE_METADATA_KEYS = [
  'source_kind',
  'source_actor',
  'vault_request_type',
  'vault_request_status',
] as const;

function mergeReconcileMetadata(
  existing: WorkbenchMessage,
  incoming: WorkbenchMessage,
): WorkbenchMessage {
  const existingMetadata = existing.metadata ?? {};
  const incomingMetadata = incoming.metadata ?? {};
  const metadata = { ...existingMetadata };
  let changed = false;
  for (const key of RECONCILE_METADATA_KEYS) {
    const value = incomingMetadata[key];
    if (value !== undefined && value !== null && value !== existingMetadata[key]) {
      metadata[key] = value;
      changed = true;
    }
  }
  return changed ? { ...existing, metadata } : existing;
}

/** Fill late-arriving read-side provenance fields onto an existing row without altering other fields. */
export function patchReadProvenance(
  existing: WorkbenchMessage,
  incoming: WorkbenchMessage,
): WorkbenchMessage {
  if (
    (existing.source_session_id == null && incoming.source_session_id != null) ||
    (existing.author_name == null && incoming.author_name != null) ||
    (existing.author_id == null && incoming.author_id != null) ||
    RECONCILE_METADATA_KEYS.some((key) => {
      const value = incoming.metadata?.[key];
      return value !== undefined && value !== null && value !== existing.metadata?.[key];
    })
  ) {
    const patchedMessage = {
      ...existing,
      ...(existing.source_session_id == null && incoming.source_session_id != null
        ? {
            source_session_id: incoming.source_session_id,
            source_session_title: incoming.source_session_title,
            source_session_agent_name: incoming.source_session_agent_name,
          }
        : {}),
      ...(existing.author_name == null && incoming.author_name != null
        ? { author_name: incoming.author_name }
        : {}),
      ...(existing.author_id == null && incoming.author_id != null
        ? { author_id: incoming.author_id }
        : {}),
    };
    return mergeReconcileMetadata(patchedMessage, incoming);
  }
  return existing;
}

/** Preserve already-resolved read-side provenance when a newer revision row replaces an existing row. */
export function preserveProvenanceOnReplacement(
  existing: WorkbenchMessage,
  replacement: WorkbenchMessage,
): WorkbenchMessage {
  const existingMetadata = existing.metadata ?? {};
  const replacementMetadata = replacement.metadata ?? {};
  let metadata = replacementMetadata;
  let metadataChanged = false;
  for (const key of RECONCILE_METADATA_KEYS) {
    if (
      (replacementMetadata[key] === undefined || replacementMetadata[key] === null) &&
      existingMetadata[key] !== undefined &&
      existingMetadata[key] !== null
    ) {
      if (!metadataChanged) {
        metadata = { ...replacementMetadata };
        metadataChanged = true;
      }
      metadata[key] = existingMetadata[key];
    }
  }
  const keepSourceSession =
    replacement.source_session_id == null && existing.source_session_id != null;
  const keepAuthorName = replacement.author_name == null && existing.author_name != null;
  const keepAuthorId = replacement.author_id == null && existing.author_id != null;
  if (!keepSourceSession && !keepAuthorName && !keepAuthorId && !metadataChanged) {
    return replacement;
  }
  return {
    ...replacement,
    ...(keepSourceSession
      ? {
          source_session_id: existing.source_session_id,
          source_session_title: existing.source_session_title,
          source_session_agent_name: existing.source_session_agent_name,
        }
      : {}),
    ...(keepAuthorName ? { author_name: existing.author_name } : {}),
    ...(keepAuthorId ? { author_id: existing.author_id } : {}),
    ...(metadataChanged ? { metadata } : {}),
  };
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
 *   1. add `quick_reply_chosen` when `held` has none (`""` counts as a typed answer),
 *   2. fill a null/empty `read_at`,
 *   3. raise `seen_revision`,
 *   4. clear `revising` (never set it).
 * - If either row lacks a numeric `revision`, there is no revision fence.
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
  // Any string (including `""` for a typed answer per core/message_answers.py) counts as answered.
  const addQuickReplyChosen =
    typeof heldContent.quick_reply_chosen !== 'string' &&
    typeof incContent.quick_reply_chosen === 'string';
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
 * the read-path revision rule (`mergeReadRow`), including late provenance patching.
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
    const merged = mergeReadRow(heldRow, row, {
      patchProvenance: patchReadProvenance,
      preserveOnReplace: preserveProvenanceOnReplacement,
    });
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
 * Purely apply any buffered unheld live rewrites whose ids are present in `current`.
 * Never mutates `pending` so React StrictMode double-invocations of state updaters
 * stay idempotent; at an equal revision, merges what the read brought onto the buffered
 * row via `mergeReadRow(buffered, current[i])`.
 */
export function drainPendingUnheldRevisions(
  current: WorkbenchMessage[],
  pending: ReadonlyMap<string, WorkbenchMessage>,
): WorkbenchMessage[] {
  if (pending.size === 0 || current.length === 0) return current;
  let next: WorkbenchMessage[] | null = null;
  for (let i = 0; i < current.length; i += 1) {
    const buffered = pending.get(current[i].id);
    if (!buffered) continue;
    const merged = mergeReadRow(buffered, current[i], {
      patchProvenance: patchReadProvenance,
      preserveOnReplace: preserveProvenanceOnReplacement,
    });
    if (merged !== current[i]) {
      next ??= current.slice();
      next[i] = merged;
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

export interface SeenRevisionsBatch {
  entries: ShownRevisionEntry[];
  /** Call once the mark-read request settles; `true` marks them acknowledged for this visit. */
  finish: (succeeded: boolean) => void;
}

/**
 * Per-visit tracker (reset when ChatPage unmounts or the session changes):
 * - Memos `messageId@revision -> boolean` so a since-line that was due when this
 *   visit first rendered that revision stays visible for the rest of the visit
 *   even after `seen_revision` catches up from a later fetch, and a watched-land
 *   revision stays suppressed (`false`) for the visit.
 * - Tracks shown, in-flight, and acknowledged revisions per message so each
 *   newly shown revision not yet covered by `row.seen_revision` is reported via
 *   `POST /api/sessions/<id>/mark-read` (`seen_revisions`) at most once per visit.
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
   * Returns true if `shownRevisions` was raised for this message.
   */
  noteWatchedLand: (messageId: string, revision: number) => boolean;
  /** Record that `(messageId, revision)` has been on screen. Returns true if newly raised. */
  markRevisionShown: (messageId: string, revision: number) => boolean;
  /** Snapshot of revisions counted as shown during this visit (highest per message). */
  getShownRevisions: () => ShownRevisionEntry[];
  /** True when at least one shown revision is unsent and not yet covered by its row's `seen_revision`. */
  hasUnsentSeenRevisions: (
    messages: readonly Pick<WorkbenchMessage, 'id' | 'seen_revision'>[],
  ) => boolean;
  /** Claim up to `limit` unsent shown revisions for an outgoing mark-read request. */
  takeUnsentSeenRevisions: (
    messages: readonly Pick<WorkbenchMessage, 'id' | 'seen_revision'>[],
    limit?: number,
  ) => SeenRevisionsBatch;
}

export function createVisitRevisionTracker(): VisitRevisionTracker {
  const sinceMemo = new Map<string, boolean>();
  const shownRevisions = new Map<string, number>();
  const acknowledgedRevisions = new Map<string, number>();
  const inFlightRevisions = new Map<string, number>();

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

  const noteWatchedLand = (messageId: string, revision: number): boolean => {
    if (!messageId || !Number.isFinite(revision) || revision <= 1) return false;
    sinceMemo.set(revisionMemoKey(messageId, revision), false);
    return markRevisionShown(messageId, revision);
  };

  const getShownRevisions = (): ShownRevisionEntry[] =>
    Array.from(shownRevisions, ([message_id, revision]) => ({ message_id, revision }));

  const collectUnsent = (
    messages: readonly Pick<WorkbenchMessage, 'id' | 'seen_revision'>[],
    limit: number,
  ): ShownRevisionEntry[] => {
    if (shownRevisions.size === 0 || limit <= 0) return [];
    const seenById = new Map<string, number>();
    for (const row of messages) {
      if (typeof row.seen_revision === 'number' && Number.isFinite(row.seen_revision)) {
        seenById.set(row.id, row.seen_revision);
      }
    }
    const entries: ShownRevisionEntry[] = [];
    for (const [message_id, revision] of shownRevisions) {
      if ((acknowledgedRevisions.get(message_id) ?? 0) >= revision) continue;
      if ((inFlightRevisions.get(message_id) ?? 0) >= revision) continue;
      if ((seenById.get(message_id) ?? 0) >= revision) continue;
      entries.push({ message_id, revision });
      if (entries.length >= limit) break;
    }
    return entries;
  };

  const hasUnsentSeenRevisions: VisitRevisionTracker['hasUnsentSeenRevisions'] = (messages) =>
    collectUnsent(messages, 1).length > 0;

  const takeUnsentSeenRevisions: VisitRevisionTracker['takeUnsentSeenRevisions'] = (
    messages,
    limit = MAX_SEEN_REVISIONS_PER_REQUEST,
  ) => {
    const entries = collectUnsent(messages, limit);
    if (entries.length === 0) {
      return { entries, finish: () => undefined };
    }
    for (const { message_id, revision } of entries) {
      inFlightRevisions.set(message_id, revision);
    }
    let settled = false;
    return {
      entries,
      finish: (succeeded: boolean) => {
        if (settled) return;
        settled = true;
        for (const { message_id, revision } of entries) {
          if (inFlightRevisions.get(message_id) === revision) {
            inFlightRevisions.delete(message_id);
          }
          if (succeeded) {
            const prevAck = acknowledgedRevisions.get(message_id) ?? 0;
            if (revision > prevAck) acknowledgedRevisions.set(message_id, revision);
          }
        }
      },
    };
  };

  return {
    peekSinceLine,
    latchSinceLine,
    noteWatchedLand,
    markRevisionShown,
    getShownRevisions,
    hasUnsentSeenRevisions,
    takeUnsentSeenRevisions,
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
