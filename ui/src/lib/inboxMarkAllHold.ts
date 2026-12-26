// Pure projection and state transitions for "Mark all read" with a 6-second Undo hold.
//
// The server cannot take a mark-read back, so WorkbenchInboxProvider holds the writes
// until the toast leaves (or the user navigates away inside the app):
//   - Displayed counts drop to 0 immediately for every held conversation.
//   - Server news that still says the same unread count does not bring counts back.
//   - When the server lowers a held conversation's count (read elsewhere), `cleared`
//     lowers with it (and 0 drops the entry), so a subsequent reply (3 -> 0 -> 1)
//     immediately shows as unread and is never hidden.
//   - A new reply during the hold (server count strictly above `cleared`) displays
//     `serverCount - cleared` on top and sets `newReplyArrived = true`.
//   - On commit, loaded sessions send `untilMessageId` (`preview_message_id` at the
//     tap) so the server never marks new replies read; unloaded sessions (no message
//     id) skip writing if a new reply arrived, and write without `until` otherwise.

export type HeldMarkAllEntry = {
  /** Unread count hidden by this hold; lowers when the server lowers the count. */
  cleared: number;
  /** `preview_message_id` observed at the tap; undefined when the row was not loaded. */
  untilMessageId?: string;
  /** True once the server reported a count strictly higher than `cleared` during the hold. */
  newReplyArrived: boolean;
};

export type HeldMarkAll = {
  token: number;
  entries: ReadonlyMap<string, HeldMarkAllEntry>;
};

export type HeldCommitItem = {
  sessionId: string;
  untilMessageId?: string;
  /** Number of unread messages this hold cleared (for bounded in-flight projection). */
  cleared: number;
};

/**
 * Start a new hold or join an active one (a second tap on "Mark all read" after new
 * replies arrived). Returns null when nothing is visibly unread to clear.
 */
export function startOrJoinMarkAllHold(
  current: HeldMarkAll | null,
  nextToken: number,
  serverUnread: Readonly<Record<string, number>>,
  previewMessageIds: ReadonlyMap<string, string | undefined>,
  pendingReads?: ReadonlyMap<string, number | null>,
): HeldMarkAll | null {
  const entries = new Map<string, HeldMarkAllEntry>(current ? current.entries : undefined);
  let addedOrRaised = false;

  for (const [sessionId, rawCount] of Object.entries(serverUnread)) {
    const serverCount = rawCount || 0;
    if (serverCount <= 0) continue;
    if (pendingReads?.has(sessionId) && pendingReads.get(sessionId) === null) continue;
    const existing = entries.get(sessionId);
    if (existing) {
      if (serverCount > existing.cleared) {
        entries.set(sessionId, {
          cleared: serverCount,
          untilMessageId: previewMessageIds.get(sessionId),
          newReplyArrived: false,
        });
        addedOrRaised = true;
      }
      continue;
    }
    entries.set(sessionId, {
      cleared: serverCount,
      untilMessageId: previewMessageIds.get(sessionId),
      newReplyArrived: false,
    });
    addedOrRaised = true;
  }

  if (!addedOrRaised) return null;
  return { token: nextToken, entries };
}

/**
 * Reconcile an active hold against the latest authoritative server unread counts.
 * Only counts decide whether something is new (never `last_activity_at`).
 */
export function reconcileHoldWithServer(
  hold: HeldMarkAll | null,
  serverUnread: Readonly<Record<string, number>>,
): HeldMarkAll | null {
  if (!hold) return null;
  let changed = false;
  const nextEntries = new Map<string, HeldMarkAllEntry>();

  for (const [sessionId, entry] of hold.entries) {
    const serverCount = serverUnread[sessionId] ?? 0;
    if (serverCount <= 0) {
      changed = true;
      continue;
    }
    if (serverCount < entry.cleared) {
      changed = true;
      nextEntries.set(sessionId, { ...entry, cleared: serverCount });
      continue;
    }
    if (serverCount > entry.cleared && !entry.newReplyArrived) {
      changed = true;
      nextEntries.set(sessionId, { ...entry, newReplyArrived: true });
      continue;
    }
    nextEntries.set(sessionId, entry);
  }

  if (nextEntries.size === 0) return null;
  return changed ? { token: hold.token, entries: nextEntries } : hold;
}

/**
 * Drop one session from an active hold (e.g. a direct single-session `markRead`
 * took over). Returns null if no held entries remain.
 */
export function dropFromHold(hold: HeldMarkAll | null, sessionId: string): HeldMarkAll | null {
  if (!hold || !hold.entries.has(sessionId)) return hold;
  if (hold.entries.size === 1) return null;
  const nextEntries = new Map(hold.entries);
  nextEntries.delete(sessionId);
  return { token: hold.token, entries: nextEntries };
}

/**
 * Project the displayed unread map from the server's counts, active single-session
 * in-flight mark-reads (`null` = unbounded clear to 0; `number` = bounded cleared count),
 * and an optional mark-all hold.
 */
export function projectDisplayedUnread(
  serverUnread: Readonly<Record<string, number>>,
  hold: HeldMarkAll | null,
  pendingReads?: ReadonlyMap<string, number | null>,
): Record<string, number> {
  const next: Record<string, number> = {};
  for (const [sessionId, rawCount] of Object.entries(serverUnread)) {
    const serverCount = rawCount || 0;
    if (serverCount <= 0) continue;
    const held = hold?.entries.get(sessionId);
    if (pendingReads?.has(sessionId)) {
      const pendingCleared = pendingReads.get(sessionId);
      if (pendingCleared === null || pendingCleared === undefined) continue;
      const cleared = held ? Math.max(pendingCleared, held.cleared) : pendingCleared;
      const remaining = serverCount - cleared;
      if (remaining > 0) next[sessionId] = remaining;
      continue;
    }
    if (held) {
      const visible = serverCount - held.cleared;
      if (visible > 0) next[sessionId] = visible;
      continue;
    }
    next[sessionId] = serverCount;
  }
  return next;
}

/**
 * Decide which held sessions to write on commit and with which `untilMessageId`.
 * Unloaded sessions (no `preview_message_id`) that received a new reply during the
 * hold are skipped so an unbounded mark-read never marks the new reply read.
 */
export function collectHeldCommits(hold: HeldMarkAll | null): HeldCommitItem[] {
  if (!hold) return [];
  const items: HeldCommitItem[] = [];
  for (const [sessionId, entry] of hold.entries) {
    if (entry.newReplyArrived && !entry.untilMessageId) continue;
    items.push({ sessionId, untilMessageId: entry.untilMessageId, cleared: entry.cleared });
  }
  return items;
}
