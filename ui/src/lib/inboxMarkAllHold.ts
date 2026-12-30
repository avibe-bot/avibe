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
  /** True when the held count of 1 came from a manual mark-unread rather than a real unread message. */
  manualMark?: boolean;
};

export type HeldMarkAll = {
  token: number;
  entries: ReadonlyMap<string, HeldMarkAllEntry>;
  /** First-letter IDs (`letter`) held inside the same 6-second Mark-all-read hold. */
  firstLetters?: ReadonlySet<string>;
};

export type HeldCommitItem = {
  sessionId: string;
  untilMessageId?: string;
  /** Number of unread messages this hold cleared (for bounded in-flight projection). */
  cleared: number;
};

/** Active single-session pending mutation projection:
 *  - `null`: unbounded mark-read (projects to 0);
 *  - `number`: bounded mark-read with `untilMessageId` (projects to `serverCount - cleared`);
 *  - `'unread'`: mark-unread (projects to `max(serverCount, 1)`). */
export type PendingUnreadProjection = number | null | 'unread';

/**
 * Start a new hold or join an active one (a second tap on "Mark all read" after new
 * replies arrived). Returns null when nothing is visibly unread to clear.
 */
export function startOrJoinMarkAllHold(
  current: HeldMarkAll | null,
  nextToken: number,
  serverUnread: Readonly<Record<string, number>>,
  previewMessageIds: ReadonlyMap<string, string | undefined>,
  pendingReads?: ReadonlyMap<string, PendingUnreadProjection>,
  serverMarkedUnread?: ReadonlySet<string>,
  serverFirstLetters?: readonly string[],
  pendingSeenLetters?: ReadonlySet<string>,
): HeldMarkAll | null {
  const entries = new Map<string, HeldMarkAllEntry>(current ? current.entries : undefined);
  const firstLetters = new Set<string>(current?.firstLetters);
  let addedOrRaised = false;

  for (const [sessionId, rawCount] of Object.entries(serverUnread)) {
    const serverCount = rawCount || 0;
    if (serverCount <= 0) continue;
    if (pendingReads?.has(sessionId) && pendingReads.get(sessionId) === null) continue;
    const isManualMark = Boolean(serverMarkedUnread?.has(sessionId));
    const existing = entries.get(sessionId);
    if (existing) {
      if (serverCount > existing.cleared) {
        entries.set(sessionId, {
          cleared: serverCount,
          untilMessageId: previewMessageIds.get(sessionId),
          newReplyArrived: false,
          manualMark: isManualMark,
        });
        addedOrRaised = true;
      }
      continue;
    }
    entries.set(sessionId, {
      cleared: serverCount,
      untilMessageId: previewMessageIds.get(sessionId),
      newReplyArrived: false,
      manualMark: isManualMark,
    });
    addedOrRaised = true;
  }

  // Also include sessions with an in-flight mark-unread so clicking "Mark all read"
  // right after marking a read row unread hides and later clears it too.
  if (pendingReads) {
    for (const [sessionId, pending] of pendingReads) {
      if (pending !== 'unread') continue;
      const effectiveCount = Math.max(serverUnread[sessionId] ?? 0, 1);
      const existing = entries.get(sessionId);
      if (existing) {
        if (effectiveCount > existing.cleared) {
          entries.set(sessionId, {
            cleared: effectiveCount,
            untilMessageId: previewMessageIds.get(sessionId),
            newReplyArrived: false,
            manualMark: true,
          });
          addedOrRaised = true;
        }
        continue;
      }
      entries.set(sessionId, {
        cleared: effectiveCount,
        untilMessageId: previewMessageIds.get(sessionId),
        newReplyArrived: false,
        manualMark: true,
      });
      addedOrRaised = true;
    }
  }

  if (serverFirstLetters) {
    for (const letterId of serverFirstLetters) {
      if (!letterId || pendingSeenLetters?.has(letterId) || firstLetters.has(letterId)) continue;
      firstLetters.add(letterId);
      addedOrRaised = true;
    }
  }

  if (!addedOrRaised) return null;
  return {
    token: nextToken,
    entries,
    ...(firstLetters.size > 0 ? { firstLetters } : {}),
  };
}

/**
 * Reconcile an active hold against the latest authoritative server unread counts.
 * Only counts decide whether something is new (never `last_activity_at`), except that
 * when a held manual mark (`entry.manualMark`) is no longer in `serverMarkedUnread`
 * while still unread (`serverCount >= 1`), a real unread reply replaced the synthetic
 * mark and the session leaves the hold so the new reply is shown and preserved.
 */
export function reconcileHoldWithServer(
  hold: HeldMarkAll | null,
  serverUnread: Readonly<Record<string, number>>,
  pendingReads?: ReadonlyMap<string, PendingUnreadProjection>,
  serverMarkedUnread?: ReadonlySet<string>,
  serverFirstLetters?: readonly string[],
): HeldMarkAll | null {
  if (!hold) return null;
  let changed = false;
  const nextEntries = new Map<string, HeldMarkAllEntry>();

  for (const [sessionId, entry] of hold.entries) {
    const rawServer = serverUnread[sessionId] ?? 0;
    const pendingUnread = pendingReads?.get(sessionId) === 'unread';
    const serverCount = pendingUnread ? Math.max(rawServer, 1) : rawServer;
    if (serverCount <= 0) {
      changed = true;
      continue;
    }
    // A real unread reply arrived during the hold and replaced a synthetic manual mark
    // (count stays 1, but server dropped the chat from `marked_unread`). Drop from hold
    // so the new reply is immediately shown and never silently marked read on commit.
    if (entry.manualMark && !pendingUnread && serverMarkedUnread && !serverMarkedUnread.has(sessionId)) {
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

  let nextFirstLetters: Set<string> | undefined;
  if (hold.firstLetters && hold.firstLetters.size > 0) {
    if (serverFirstLetters !== undefined) {
      const liveSet = new Set(serverFirstLetters);
      nextFirstLetters = new Set<string>();
      for (const letterId of hold.firstLetters) {
        if (liveSet.has(letterId)) nextFirstLetters.add(letterId);
        else changed = true;
      }
      if (nextFirstLetters.size === 0) nextFirstLetters = undefined;
    } else {
      nextFirstLetters = new Set(hold.firstLetters);
    }
  }

  if (nextEntries.size === 0 && (!nextFirstLetters || nextFirstLetters.size === 0)) return null;
  if (!changed) return hold;
  return {
    token: hold.token,
    entries: nextEntries,
    ...(nextFirstLetters ? { firstLetters: nextFirstLetters } : {}),
  };
}

/**
 * Drop one session from an active hold (e.g. a direct single-session `markRead`
 * took over). Returns null if no held entries remain.
 */
export function dropFromHold(hold: HeldMarkAll | null, sessionId: string): HeldMarkAll | null {
  if (!hold || !hold.entries.has(sessionId)) return hold;
  const hasLetters = Boolean(hold.firstLetters && hold.firstLetters.size > 0);
  if (hold.entries.size === 1 && !hasLetters) return null;
  const nextEntries = new Map(hold.entries);
  nextEntries.delete(sessionId);
  return {
    token: hold.token,
    entries: nextEntries,
    ...(hasLetters ? { firstLetters: hold.firstLetters } : {}),
  };
}

/** Filter server first-letter rows by an active mark-all hold and in-flight seen writes. */
export function projectDisplayedFirstLetters<T extends { letter: string }>(
  serverLetters: readonly T[],
  hold: HeldMarkAll | null,
  pendingSeenLetters?: ReadonlySet<string>,
): T[] {
  if (serverLetters.length === 0) return [];
  const heldLetters = hold?.firstLetters;
  if ((!heldLetters || heldLetters.size === 0) && (!pendingSeenLetters || pendingSeenLetters.size === 0)) {
    return [...serverLetters];
  }
  return serverLetters.filter(
    (item) => !heldLetters?.has(item.letter) && !pendingSeenLetters?.has(item.letter),
  );
}

/**
 * Project the displayed unread map from the server's counts, active single-session
 * in-flight mark-read/mark-unread operations (`null` = unbounded clear to 0; `number` =
 * bounded cleared count; `'unread'` = mark-unread at least 1), and an optional mark-all hold.
 */
export function projectDisplayedUnread(
  serverUnread: Readonly<Record<string, number>>,
  hold: HeldMarkAll | null,
  pendingReads?: ReadonlyMap<string, PendingUnreadProjection>,
): Record<string, number> {
  const next: Record<string, number> = {};
  for (const [sessionId, rawCount] of Object.entries(serverUnread)) {
    const serverCount = rawCount || 0;
    if (serverCount <= 0) continue;
    const held = hold?.entries.get(sessionId);
    if (pendingReads?.has(sessionId)) {
      const pending = pendingReads.get(sessionId);
      if (pending === 'unread') {
        const effective = Math.max(serverCount, 1);
        const visible = held ? effective - held.cleared : effective;
        if (visible > 0) next[sessionId] = visible;
        continue;
      }
      if (pending === null || pending === undefined) continue;
      const cleared = held ? Math.max(pending, held.cleared) : pending;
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
  if (pendingReads) {
    for (const [sessionId, pending] of pendingReads) {
      if (pending === 'unread' && !(sessionId in next)) {
        const held = hold?.entries.get(sessionId);
        const visible = held ? 1 - held.cleared : 1;
        if (visible > 0) next[sessionId] = visible;
      }
    }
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
