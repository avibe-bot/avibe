import type { TFunction } from 'i18next';
import type { WorkbenchMessage } from '../context/ApiContext';
import { chatRowKind } from './chatRowKind';
import type { Stands } from './reactions';
import { formatLocalDayOrClockTime } from './relativeTime';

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
 * The revision this surface held when the user began to answer (never "what the
 * owner saw"): at Send for typed replies, kept voice takes, and Pet submits; at
 * the press for composer hold-to-talk; on the drawn row for quick-reply taps.
 * Sent in `metadata.held_revision`.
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
 * Held-revision witness for a surface that shows messages (chat composer typed
 * sends, hold-to-talk press capture, kept voice take Send clicks, and Pet
 * submits): the newest Bot/agent message in the loaded window (including a
 * withdrawn one). Omitted when the switch is off, when the loaded window is
 * historical (tail not loaded), or when that newest Bot message carries no
 * revision.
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
 * The versions this surface held of the other Bot messages since the person's last word: the partner may have changed
 * each of them. `answered` is the one `held_revision` names.
 */
export function otherHeldRevisions(messages: readonly WorkbenchMessage[], answered: HeldRevision | null): HeldRevision[] {
  const held: HeldRevision[] = [];
  for (let i = messages.length - 1; i >= 0 && held.length < MAX_SEEN_REVISIONS_PER_REQUEST; i -= 1) {
    const row = messages[i];
    if (row.author === 'user') break;
    const one = chatRowKind(row).kind === 'agent' && row.id !== answered?.message_id ? heldRevisionForMessage(row, true) : null;
    if (one) held.push(one);
  }
  return held;
}

/** Both as a send carries them. A spoken message takes them at the press: by the time its words are ready, others may stand there. */
export function heldRevisionMetadata(messages: readonly WorkbenchMessage[]): Record<string, unknown> | null {
  const newest = latestHeldBotRevision(messages, { reviseLatestEnabled: true, historicalWindow: false });
  const others = otherHeldRevisions(messages, newest);
  if (!newest && !others.length) return null;
  return { ...(newest ? { held_revision: newest } : {}), ...(others.length ? { held_revisions: others } : {}) };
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
 * - EQUAL is applied (`true`): `message.updated` also carries quick-reply writes and delivery
 *   changes at the same revision.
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

/** Words that were taken back go from every message that quotes them, also where their own row is not loaded. */
function withoutWithdrawnQuotes(current: WorkbenchMessage[], source: WorkbenchMessage): WorkbenchMessage[] {
  if (source.withdrawn !== true && !source.removed) return current;
  const quotes = (row: WorkbenchMessage) => row.quote?.message_id === source.id && row.quote.state === 'ok';
  if (!current.some(quotes)) return current;
  return current.map((row) => (
    quotes(row) ? { ...row, quote: { ...row.quote!, state: 'withdrawn', text: undefined, shown: undefined, sentences: undefined, kind: undefined, name: undefined } } : row
  ));
}

/** The quote a newer copy of a row leaves standing. Words that were taken back do not return with a copy made before. */
const quoteAfter = (held: WorkbenchMessage, next: WorkbenchMessage) => (
  held.quote?.state === 'withdrawn' && next.quote?.state === 'ok' && next.quote.message_id === held.quote.message_id
    ? held.quote
    : next.quote
);
const transcriptTimeMs = (row: WorkbenchMessage) => parseIsoTimeMs(row.delivered_at || row.created_at);
/** A partner's message only ever moves down: one that was read and says something else goes to the end. */
const placeAfter = (held: WorkbenchMessage, next: WorkbenchMessage) => (
  held.author === 'agent' && held.delivered_at && transcriptTimeMs(held) > transcriptTimeMs(next) ? held.delivered_at : next.delivered_at
);
/** The emojis by the later of two copies. Those on words go with the words they were found in: `words` is the copy whose
 *  text stays, and tells them when both have heard of the same changes. */
const reactionsAfter = (held: WorkbenchMessage, next: WorkbenchMessage, words = next): Stands => {
  const later = (next.reactions_count ?? 0) - (held.reactions_count ?? 0);
  const { reactions, marks, reactions_count } = later < 0 ? held : later > 0 ? next : { ...next, marks: words.marks };
  return { reactions, marks, reactions_count };
};
/** The sign by the later of two copies: what a Stop put back goes out anew, and that nothing came of it stays so. */
const seenAfter = (held: WorkbenchMessage, next: WorkbenchMessage) => {
  const [had, has] = [held.seen_at ?? '', next.seen_at ?? ''];
  const { seen_at, seen_waits, seen_read, seen_over } = had > has || (had === has && (held.seen_over || (next.seen_waits && !held.seen_waits))) ? held : next;
  return { seen_at, seen_waits, seen_read, seen_over };
};
const sameSign = (one: WorkbenchMessage, other: Pick<WorkbenchMessage, 'seen_at' | 'seen_waits' | 'seen_read' | 'seen_over'>) => (
  one.seen_at === other.seen_at && one.seen_waits === other.seen_waits && one.seen_read === other.seen_read && one.seen_over === other.seen_over
);
/** `next` in the place of `held`, by any road: an event, a read, a window swapped in. What was changed since that copy
 *  was made stays: words that were taken back, emojis, the sign, the place it moved to. */
export const inPlaceOf = (held: WorkbenchMessage, next: WorkbenchMessage): WorkbenchMessage => {
  const emojis = reactionsAfter(held, next);
  const delivered_at = placeAfter(held, next);
  const sign = seenAfter(held, next);
  if (quoteAfter(held, next) === next.quote && emojis.reactions_count === next.reactions_count && delivered_at === next.delivered_at
    && sameSign(next, sign)) return next;
  return { ...next, quote: quoteAfter(held, next), ...emojis, delivered_at, ...sign };
};
/** The instance's answer to a tap, unless the row has heard of a later change already. */
export const withStanding = (held: WorkbenchMessage, stands: Stands): WorkbenchMessage => (
  { ...held, ...reactionsAfter(held, { ...held, ...stands }) }
);
const movedDown = (held: WorkbenchMessage, read: WorkbenchMessage) => (
  held.author === 'agent' && Boolean(read.delivered_at) && transcriptTimeMs(read) > transcriptTimeMs(held)
);
const reactionsChanged = (held: WorkbenchMessage, read: WorkbenchMessage) => (
  JSON.stringify(reactionsAfter(held, read, held)) !== JSON.stringify(reactionsAfter(held, held))
);

const seenChanged = (held: WorkbenchMessage, read: WorkbenchMessage) => (
  JSON.stringify(seenAfter(held, read)) !== JSON.stringify(seenAfter(held, held))
);

const unansweredChanged = (held: WorkbenchMessage, read: WorkbenchMessage) => held.unanswered?.message_id !== read.unanswered?.message_id;

/** What of his own words came from a message the instance has looked up; a row without them says nothing of it. */
const passagesChanged = (held: WorkbenchMessage, read: WorkbenchMessage) => (
  Boolean(read.passages) && JSON.stringify(read.passages) !== JSON.stringify(held.passages)
);
const quoteChanged = (held: WorkbenchMessage, read: WorkbenchMessage) => (
  JSON.stringify(quoteAfter(held, read)) !== JSON.stringify(held.quote)
);

/**
 * Replace an existing message in `current` by id if it passes the revision fence.
 * Returns the SAME array reference when nothing in it changes or the update is fenced out.
 */
export function applyMessageUpdateById(
  current: WorkbenchMessage[],
  incoming: WorkbenchMessage,
): WorkbenchMessage[] {
  const index = current.findIndex((row) => row.id === incoming.id);
  if (index >= 0 && !incoming.removed && !shouldAcceptIncomingRevision(current[index], incoming)) return current;
  return replaceById(withoutWithdrawnQuotes(current, incoming), index, incoming);
}

function replaceById(current: WorkbenchMessage[], index: number, incoming: WorkbenchMessage): WorkbenchMessage[] {
  if (index < 0) return current;
  // A line about the partner that is no longer true.
  if (incoming.removed) return current.filter((row) => row.id !== incoming.id);
  const next = current.slice();
  next[index] = inPlaceOf(current[index], incoming);
  return next;
}

const RECONCILE_METADATA_KEYS = [
  'source_kind',
  'source_actor',
  'vault_request_type',
  'vault_request_status',
  'matter',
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
    seenChanged(existing, incoming) ||
    unansweredChanged(existing, incoming) ||
    quoteChanged(existing, incoming) ||
    passagesChanged(existing, incoming) ||
    reactionsChanged(existing, incoming) ||
    movedDown(existing, incoming) ||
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
      ...(seenChanged(existing, incoming) ? seenAfter(existing, incoming) : {}),
      ...(unansweredChanged(existing, incoming) ? { unanswered: incoming.unanswered } : {}),
      // Also when the read has none any more: the message it quoted left the chat.
      ...(quoteChanged(existing, incoming) ? { quote: quoteAfter(existing, incoming) } : {}),
      ...(passagesChanged(existing, incoming) ? { passages: incoming.passages } : {}),
      ...(reactionsChanged(existing, incoming) ? reactionsAfter(existing, incoming, existing) : {}),
      ...(movedDown(existing, incoming) ? { delivered_at: incoming.delivered_at } : {}),
    };
    return mergeReconcileMetadata(patchedMessage, incoming);
  }
  return existing;
}

/** Preserve already-resolved read-side provenance when a newer revision row replaces an existing row. */
export function preserveProvenanceOnReplacement(
  existing: WorkbenchMessage,
  incoming: WorkbenchMessage,
): WorkbenchMessage {
  const replacement = inPlaceOf(existing, incoming);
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
 *   3. raise `seen_revision`.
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

  if (!addQuickReplyChosen && !fillReadAt && !raiseSeenRevision) {
    return base;
  }

  return {
    ...base,
    ...(addQuickReplyChosen
      ? { content: { ...heldContent, quick_reply_chosen: incContent.quick_reply_chosen } }
      : {}),
    ...(fillReadAt ? { read_at: incoming.read_at } : {}),
    ...(raiseSeenRevision ? { seen_revision: incSeen } : {}),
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
  let guarded: Map<string, WorkbenchMessage> | null = null;
  for (const row of held) {
    if (revisionOf(row) !== null || row.quote?.state === 'withdrawn' || row.reactions_count || row.seen_at) {
      guarded ??= new Map();
      guarded.set(row.id, row);
    }
  }
  if (!guarded) return incoming;

  let changed = false;
  let moved = false;
  const fenced = incoming.map((row) => {
    const heldRow = guarded!.get(row.id);
    if (!heldRow) return row;
    const merged = mergeReadRow(heldRow, row, {
      patchProvenance: patchReadProvenance,
      preserveOnReplace: preserveProvenanceOnReplacement,
    });
    if (merged !== row) changed = true;
    if (merged.author === 'agent' && transcriptTimeMs(merged) !== transcriptTimeMs(row)) moved = true;
    return merged;
  });
  if (moved) fenced.sort((a, b) => transcriptTimeMs(a) - transcriptTimeMs(b) || (a.id < b.id ? -1 : 1));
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
 * due iff the switch is on, `revision > 1`, not withdrawn, not put back to the words he had, the owner had read
 * earlier words (`read_at` non-null AND strictly earlier than `revised_at`; or unread again, and moved to the end
 * because he had: only such a message of a partner has a `delivered_at`),
 * AND `(seen_revision ?? 0) < revision`.
 */
export function isSinceLineDue(
  message: Pick<
    WorkbenchMessage,
    'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision' | 'revision_restored' | 'author' | 'delivered_at'
  >,
  reviseLatestEnabled: boolean,
): boolean {
  if (!reviseLatestEnabled) return false;
  const rev = revisionOf(message);
  if (rev === null || rev <= 1) return false;
  if (message.withdrawn === true || message.revision_restored === true) return false;
  if (typeof message.revised_at !== 'string' || !message.revised_at) return false;
  if (typeof message.read_at === 'string' && message.read_at) {
    const readMs = parseIsoTimeMs(message.read_at);
    const revisedMs = parseIsoTimeMs(message.revised_at);
    if (!Number.isFinite(readMs) || !Number.isFinite(revisedMs) || readMs >= revisedMs) return false;
  } else if (message.author !== 'agent' || !message.delivered_at) {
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
      'id' | 'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision' | 'revision_restored' | 'author' | 'delivered_at'
    >,
    reviseLatestEnabled: boolean,
  ) => boolean;
  /** Latch the since-line decision for `messageId@revision` once rendered in this visit. */
  latchSinceLine: (
    message: Pick<
      WorkbenchMessage,
      'id' | 'revision' | 'revised_at' | 'withdrawn' | 'read_at' | 'seen_revision' | 'revision_restored' | 'author' | 'delivered_at'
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
      if (!Number.isSafeInteger(revision) || revision <= 1) continue;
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

/** Whether the words that stand there are not the first ones. A withdrawn message has no words, and one put
 *  back to what he had answered is not rewritten to him. */
export function isRewritten(
  message: Pick<WorkbenchMessage, 'revision' | 'withdrawn' | 'revision_restored'>,
): boolean {
  return (revisionOf(message) ?? 1) > 1 && message.withdrawn !== true && message.revision_restored !== true;
}

/** The stamp of a withdrawn message, after the name. */
export function formatWithdrawnStamp(
  message: Pick<WorkbenchMessage, 'revised_at'>,
  { t, now }: { t: TFunction; now?: Date },
): string {
  const time = message.revised_at ? formatLocalDayOrClockTime(message.revised_at, now) : '';
  return time && time !== '—' ? t('chat.withdrawnStamp', { time }) : t('chat.withdrawnStampNoTime');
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
