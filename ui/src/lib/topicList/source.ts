import type { WorkbenchEventHandlers, WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import { errorMessage } from '@/lib/errorMessage';

import { PROJECT_SHARED, type TopicListApi } from '../apiClient/domains/topicListApi';
import { offerChatPrefetchSource } from '../chatPrefetch';
import { getLocalSnapshotEpoch, getLocalSnapshotPrincipal } from '../localSnapshots';
import { listLocalStoreSessions, type LocalStoreStoredSession } from '../localStore';
import { sessionActivityInboxAction } from '../inboxActivity';
import { STORED_PLACES, STORED_ROWS, writeStoredTopicList, type StoredTopicList, type StoredTopicPage } from './snapshot';
import {
  answerTopic,
  applyTopicList,
  applyTopicPage,
  compareTopicRows,
  dropTopic,
  EMPTY_TOPIC_STATE,
  expectTopic,
  heldRow,
  keyOf,
  moveTopic,
  noteUnreadPlace,
  paintTopicPage,
  patchTopic,
  placeOf,
  placeOfKey,
  putTopic,
  ranksAmongRows,
  ROOT,
  setGroupFlags,
  setUnreadPlaces,
  topicRowFrom,
  type TopicChange,
  type TopicState,
} from './state';
import type { MoveResult, TopicPlace, TopicRowData, TopicSearchParams, TopicSearchRow } from './types';
import type { TopicListAnswer, TopicPageAnswer } from './wire';

// The one list as the server has it: its reads, what the stream says between them,
// and moves. `WorkbenchProjectsProvider` holds the result beside its Projects and
// hands over here wherever it reads today, while the switch is on; with the switch
// off nothing in this file runs. The rules of the list itself are in `state.ts`.

/** Rows a place (root or an open Project) opens with. */
const FIRST_ROWS = STORED_ROWS;
/** Rows a "load more" brings. */
const MORE_ROWS = 30;
/** The most rows one request answers per place. */
const MOST_ROWS = 200;
// What a read has to answer is collected for this long after the last event that
// asked for it, and never longer than the second number.
const SETTLE_MS = 450;
const SETTLE_AT_MOST_MS = 1_500;
/** How long the stream may be behind what the server has answered this page. */
const ECHO_WAIT_MS = 10_000;
/** Changes kept for the answers of reads under way. A read that takes longer than
 *  this many is given up and asked again, so an open page cannot collect them. */
const KEPT_CHANGES = 500;
const STORE_DELAY_MS = 1_000;
/** Chats taken out by this page that are still known by name (``left``). */
const LEFT_KEPT = 100;

type SessionActivity = Parameters<NonNullable<WorkbenchEventHandlers['onSessionActivity']>>[0];
type InboxRow = Parameters<NonNullable<WorkbenchEventHandlers['onInboxSessionUpdated']>>[0];
type UnreadChange = Parameters<NonNullable<WorkbenchEventHandlers['onInboxUnreadChanged']>>[0];

function isAuthError(error: unknown): boolean {
  const status = (error as { status?: unknown } | null)?.status;
  return status === 401 || status === 403;
}

function topicRowFromLocalStore(stored: LocalStoreStoredSession): TopicRowData {
  const { session, lastActiveAt, canChat, latestSummaryMessage, latestPreviewMessage, summary } = stored;
  const summarySource = latestSummaryMessage ?? latestPreviewMessage;
  const sortedAt = (summarySource ? (summarySource.delivered_at || summarySource.created_at) : null)
    || lastActiveAt || session.last_active_at || session.updated_at || session.created_at;
  const base = topicRowFrom(session);
  const messageAt = summarySource ? (summarySource.delivered_at || summarySource.created_at || sortedAt) : sortedAt;
  const sentence = summary && summarySource
    ? { ...summary, message_id: summarySource.id, at: messageAt }
    : null;
  return {
    ...base,
    sorted_at: sortedAt,
    sentence,
    // Offline fallback never widens move/edit capabilities beyond what the server confirms.
    capabilities: { can_chat: canChat, can_move: false, can_edit: false },
  };
}

export interface TopicListHost {
  api(): TopicListApi;
  /** Whether anything on this page renders the list. */
  hasReader(): boolean;
  /** The Projects whose rows are shown: open in the list, or on screen by themselves;
   *  once the ones the reader left open are known. */
  openProjects(): Promise<string[]>;
  isOpen(projectId: string): boolean;
  /** Whether the page has its own map of unread messages, the Inbox's. */
  unreadKnown(): boolean;
  inTree(projectId: string): boolean;
  /** The list to draw: what the server said, and the moves to lay over it. */
  publish(state: TopicState, moves: ReadonlyMap<string, TopicPlace>): void;
  /** Take a list answer's Projects, unless one of them changed since ``begin``:
   *  the reader's own rename or reorder outranks an answer from before it. */
  projects: { begin(): unknown; accept(stamp: unknown, projects: WorkbenchProject[]): boolean };
  /** The last read of the whole list: its error, or null when it answered. */
  listRead(error: string | null): void;
}

type Move = { to: TopicPlace; confirmShared: boolean; settle: (result: MoveResult) => void };

/** ``moved``: it is what the stream said of a chat's place. */
type Kept = { at: number; change: TopicChange; counts: boolean; moved?: { id: string; to: TopicPlace } };

/** ``timer``: the stream has told another place meanwhile, and at the end of the wait
 *  the list is asked where the chat stands. */
type Echo = { to: TopicPlace; until: number; timer: ReturnType<typeof setTimeout> | null };

// Everything that belongs to one reader's list. An authorization change, a sign-out
// or another reader replaces it whole: what is still under way then holds the old
// one, finds it replaced, and changes nothing.
const freshList = () => ({
  state: EMPTY_TOPIC_STATE,
  shownMoves: new Map<string, TopicPlace>() as ReadonlyMap<string, TopicPlace>,
  moves: new Map<string, { now: Move; next: Move | null }>(),
  clock: 0,
  reads: new Set<number>(),
  kept: [] as Kept[],
  /** Moves of this page the server has answered and the stream has not told yet. */
  echoes: new Map<string, Echo>(),
  listRead: null as Promise<void> | null,
  listAgain: false,
  placeReads: new Set<string>(),
  rowReads: new Map<string, Promise<void>>(),
  /** Chats this page has taken out and counted off, until the next whole answer. */
  left: new Set<string>(),
  /** Advanced each time the rows of a place are replaced or paged on. */
  windows: new Map<string, number>(),
  // WHO SPOKE LAST. Reads overtake each other, so every answer is dated by when it
  // was asked for, and nothing older is taken over something newer: per place, by
  // the newest read that answered it from its beginning; per chat, by the newest
  // that had its row or said it has none; and by the newest read of the whole list,
  // which speaks for every chat, and for the places it brought rows of.
  placeSaid: new Map<string, number>(),
  chatSaid: new Map<string, number>(),
  listSaid: 0,
  /** What still has to be read. A row that is held is read all the same when the page
   *  has made it up from a create (``provisional``). */
  due: { list: false, rows: new Map<string, { provisional: boolean }>() },
  dueSince: null as number | null,
  dueTimer: null as ReturnType<typeof setTimeout> | null,
  storeTimer: null as ReturnType<typeof setTimeout> | null,
  /** For whom the last answer was read, and the Projects as it named them. */
  answered: null as { reader: string; epoch: number; projects: WorkbenchProject[] } | null,
  /** Whose list this is, read or still being read; null until a reader is named. */
  reader: null as string | null,
  /** The pages stored on the device that this document has not opened itself. */
  storedPages: {} as Record<string, StoredTopicPage>,
  /** True after a 401/403 refusal on the whole list: blocks offline fallback until a live read succeeds or the reader changes. */
  refused: false,
  /** Places individually refused with 401/403; cleared on a live answer or discard. */
  refusedPlaces: new Set<string>(),
  /** Row IDs appended from `localStore` while offline paging a live group: excluded from `topics:list` persistence and stripped on live re-read. */
  offlineRowIds: new Map<string, Set<string>>(),
});

export type TopicListSource = ReturnType<typeof createTopicListSource>;

export function createTopicListSource() {
  let host: TopicListHost;
  let list = freshList();

  // ── State ───────────────────────────────────────────────────────────────────
  const offerLiveTopicsForWarming = (state: TopicState) => {
    if (!state.live) return;
    const candidates: Array<{ sessionId: string; lastActivityAt: string; visibility?: string | null }> = [];
    for (const [key, group] of Object.entries(state.groups)) {
      if (!group.sessions || group.painted) continue;
      const offline = list.offlineRowIds.get(key);
      for (const row of group.sessions) {
        if (offline?.has(row.id)) continue;
        candidates.push({
          sessionId: row.id,
          lastActivityAt: row.sorted_at,
          visibility: row.visibility,
        });
      }
    }
    offerChatPrefetchSource('topics', candidates);
  };

  const show = (state: TopicState) => {
    list.state = state;
    host.publish(state, list.shownMoves);
    offerLiveTopicsForWarming(state);
    storeSoon();
  };

  /** Apply something the server's rows do not depend on (a spinner, a painted page). */
  const tell = (change: TopicChange) => {
    const next = change(list.state);
    if (next !== list.state) show(next);
  };

  /** Apply something that happened, and keep it for the reads already under way:
   *  their answers may be from before it. ``counts``: it changed how many chats a
   *  place has, which an answer may or may not have in its totals. */
  const change = (what: TopicChange, { counts = false, moved }: Partial<Pick<Kept, 'counts' | 'moved'>> = {}) => {
    const before = list.state;
    if (list.reads.size > 0) {
      if (list.kept.length >= KEPT_CHANGES) {
        list.kept = [];
        list.reads.clear();
      }
      list.clock += 1;
      list.kept.push({ at: list.clock, change: what, counts, moved });
    }
    tell(what);
    fillUp(before);
  };

  /** A place that lost rows while it has more of them is filled up again, whoever
   *  took them: the stream, a move made here, a row that is gone. */
  const fillUp = (before: TopicState) => {
    if (before === list.state) return;
    for (const [key, group] of Object.entries(list.state.groups)) {
      const had = before.groups[key]?.sessions?.length ?? 0;
      const has = group.sessions?.length ?? 0;
      if (shows(key) && group.cursor !== null && !group.painted && has < had && has < firstRows()) dueList();
    }
  };

  const beginRead = (): number => {
    list.clock += 1;
    list.reads.add(list.clock);
    return list.clock;
  };

  const endRead = (read: number) => {
    list.reads.delete(read);
    const oldest = Math.min(...list.reads);
    list.kept = list.reads.size === 0 ? [] : list.kept.filter((entry) => entry.at > oldest);
  };

  /** ``answer`` with everything that happened since its read was asked for. */
  const sinceRead = (read: number, answer: TopicChange, holds: (entry: Kept) => boolean = () => true): TopicChange => {
    const later = list.kept.filter((entry) => entry.at > read && holds(entry));
    return (state) => later.reduce((next, entry) => entry.change(next), answer(state));
  };

  /** Whether a read asked for later than ``read`` has answered already, for this place
   *  or this chat: then what ``read`` brings about it is from before that. */
  const placeOvertaken = (key: string, read: number) => Math.max(list.listSaid, list.placeSaid.get(key) ?? 0) > read;
  const chatOvertaken = (id: string, read: number) => Math.max(list.listSaid, list.chatSaid.get(id) ?? 0) > read;
  const saysOf = (read: number, key: string | null, ids: readonly string[]) => {
    if (key !== null) list.placeSaid.set(key, Math.max(read, list.placeSaid.get(key) ?? 0));
    for (const id of ids) list.chatSaid.set(id, Math.max(read, list.chatSaid.get(id) ?? 0));
  };

  const countedSince = (read: number) => list.kept.some((entry) => entry.at > read && entry.counts);

  const shows = (key: string) => key === ROOT || host.isOpen(key);
  const firstRows = () => FIRST_ROWS;
  const windowOf = (key: string) => list.windows.get(key) ?? 0;
  const windowChanged = (key: string) => list.windows.set(key, windowOf(key) + 1);
  const clearOfflineRowId = (id: string): boolean => {
    let removed = false;
    for (const [key, ids] of list.offlineRowIds) {
      if (!ids.delete(id)) continue;
      removed = true;
      if (ids.size === 0) list.offlineRowIds.delete(key);
    }
    return removed;
  };

  /** Promote an offline-appended row to live once the server speaks for it via
   *  the stream, and read its full authoritative row so capabilities/fields match. */
  const promoteOfflineRow = (id: string) => {
    if (clearOfflineRowId(id)) dueRow(id, { provisional: true });
  };

  const stripOfflineRows = (state: TopicState, keys?: Iterable<string>): TopicState => {
    const targets = keys ? [...keys] : [...list.offlineRowIds.keys()];
    let next = state;
    for (const key of targets) {
      const ids = list.offlineRowIds.get(key);
      if (!ids || ids.size === 0) continue;
      list.offlineRowIds.delete(key);
      const group = next.groups[key];
      if (!group?.sessions) continue;
      const filtered = group.sessions.filter((row) => !ids.has(row.id));
      if (filtered.length !== group.sessions.length) {
        next = {
          ...next,
          groups: {
            ...next.groups,
            [key]: { ...group, sessions: filtered },
          },
        };
      }
    }
    return next;
  };

  /** Replay intervening mutations (`at > read`) against offline fallback rows for
   *  one place, inside a scratch single-group state so no other group's totals
   *  are touched, while honoring any archive, move-out, rename, pin, or answer
   *  that landed while the read or IndexedDB lookup was awaiting. */
  const replayOfflineRows = (read: number, key: string, rows: TopicRowData[]): TopicRowData[] => {
    const filtered = rows.filter((row) => {
      if (chatOvertaken(row.id, read) || list.left.has(row.id)) return false;
      const knownPlace = placeOf(list.state, row.id);
      if (knownPlace !== undefined && keyOf(knownPlace) !== key) return false;
      return true;
    });
    if (filtered.length === 0) return [];
    const allowed = new Set(filtered.map((row) => row.id));
    const scratch: TopicState = {
      ...EMPTY_TOPIC_STATE,
      groups: {
        [key]: {
          sessions: filtered,
          loading: false,
          loadingMore: false,
          cursor: null,
          error: false,
          total: filtered.length,
        },
      },
    };
    const replayed = sinceRead(read, (state) => state)(scratch).groups[key]?.sessions ?? [];
    return replayed.filter((row) => allowed.has(row.id)).sort(compareTopicRows);
  };

  /** The length a place is read at: the one it has, painted and offline-fallback rows aside. */
  const lengthOf = (key: string) => {
    const group = list.state.groups[key];
    if (!group?.sessions || group.painted) return firstRows();
    const offline = list.offlineRowIds.get(key);
    const liveCount = offline?.size
      ? group.sessions.filter((row) => !offline.has(row.id)).length
      : group.sessions.length;
    return Math.max(firstRows(), liveCount);
  };

  // ── Reads ───────────────────────────────────────────────────────────────────

  /** Read on until a place has ``length`` rows: one request answers at most 200. */
  const lengthen = async <T extends Pick<TopicPageAnswer, 'rows' | 'next'>>(
    mine: typeof list, place: TopicPlace, page: T, length: number,
  ): Promise<T> => {
    let whole = page;
    while (mine === list && whole.next && whole.rows.length < length) {
      const more = await host.api().readTopicPage({
        place, cursor: whole.next, limit: Math.min(MOST_ROWS, length - whole.rows.length),
      });
      if (more.rows.length === 0) break;
      const have = new Set(whole.rows.map((row) => row.id));
      whole = { ...whole, rows: [...whole.rows, ...more.rows.filter((row) => !have.has(row.id))], next: more.next };
    }
    return whole;
  };

  const fillOfflinePlaces = async (
    mine: typeof list,
    read: number,
    places: readonly string[],
    currentReader: string,
    /** The server's read is over; while it still waits for its answer it ends its read itself. */
    over = true,
  ): Promise<void> => {
    try {
      const stored = await listLocalStoreSessions({ excludeBots: true });
      if (mine !== list || list.refused || getLocalSnapshotPrincipal() !== currentReader) return;
      const fallbackByPlace = new Map<string, TopicRowData[]>();
      for (const entry of stored) {
        const placeKey = keyOf(entry.session.project_id ?? null);
        const rows = fallbackByPlace.get(placeKey) ?? [];
        rows.push(topicRowFromLocalStore(entry));
        fallbackByPlace.set(placeKey, rows);
      }
      for (const key of places) {
        if (list.state.groups[key]?.sessions || list.placeReads.has(key)) continue;
        const rows = fallbackByPlace.get(key);
        const canApply = list.reads.has(read) && !placeOvertaken(key, read) && !list.refusedPlaces.has(key);
        const replayed = canApply && rows && rows.length > 0 ? replayOfflineRows(read, key, rows) : [];
        if (replayed.length > 0) {
          tell(paintTopicPage(key, { rows: replayed, more: false, total: replayed.length }));
        }
      }
    } finally {
      if (over && mine === list) endRead(read);
    }
  };

  const readListOnce = async (mine: typeof list) => {
    const open = [ROOT, ...await host.openProjects()];
    if (mine !== list) return;
    const wanted = new Map(open.map((key) => [key, lengthOf(key)]));
    for (const key of open) if (!list.state.groups[key]?.sessions) tell(setGroupFlags(key, { loading: true, error: false }));
    const windows = new Map(list.windows);
    const reader = getLocalSnapshotPrincipal();
    const epoch = getLocalSnapshotEpoch();
    // From here on this list is this reader's: what is asked for now is theirs too.
    list.reader = reader ?? list.reader;
    const stamp = host.projects.begin();
    // This read answers whatever was waiting for one.
    clearDue();
    const read = beginRead();
    let keepReadOpen = false;
    try {
      let answer: TopicListAnswer = await host.api().readTopicList(
        [...wanted].map(([key, length]) => ({ place: placeOfKey(key), length: Math.min(MOST_ROWS, length) })),
        {
          onUnanswered: () => {
            const currentReader = getLocalSnapshotPrincipal();
            if (mine === list && !list.refused && currentReader) void fillOfflinePlaces(mine, read, open, currentReader, false);
          },
        },
      );
      for (const [key, length] of wanted) {
        if (length <= MOST_ROWS || mine !== list) continue;
        if (key === ROOT) answer = { ...answer, root: await lengthen(mine, null, answer.root, length) };
        else if (answer.open[key]) answer = { ...answer, open: { ...answer.open, [key]: await lengthen(mine, key, answer.open[key], length) } };
      }
      if (mine !== list) return;
      if (!list.reads.has(read)) {
        list.listAgain = true;
        return;
      }
      // Places that were read or paged on while this read was out keep their rows, and
      // the list is read once more, with them, at the length they have now: of two
      // answers that crossed, neither is right about everything (a total, a chat that
      // stands in the other one's place).
      const since = [...list.windows].filter(([key, version]) => version !== (windows.get(key) ?? 0)).map(([key]) => key);
      if (since.length > 0) list.listAgain = true;
      const recount = countedSince(read);
      list.refused = false;
      list.refusedPlaces.clear();
      const baseState = stripOfflineRows(list.state, [...wanted.keys()].filter((key) => !since.includes(key)));
      const next = sinceRead(read, applyTopicList(answer, new Set(since)))(baseState);
      list.left.clear();
      for (const key of wanted.keys()) if (!since.includes(key)) saysOf(read, key, []);
      list.listSaid = read;
      list.chatSaid = new Map([...list.chatSaid].filter(([, said]) => said > read));
      list.answered = reader ? { reader, epoch, projects: answer.projects } : null;
      show(next);
      if (!host.projects.accept(stamp, answer.projects)) list.listAgain = true;
      host.listRead(null);
      if (recount || isStaleOnScreen()) dueList();
    } catch (error) {
      if (mine !== list) return;
      if (isAuthError(error)) {
        list.refused = true;
        list.storedPages = {};
        // Strip offline-appended rows from live groups AND drop painted groups
        // BEFORE clearing offlineRowIds, so refused offline rows never stay on
        // screen or get written into topics:list.
        tell((state) => {
          const stripped = stripOfflineRows(state);
          let changed = stripped !== state;
          const nextGroups = { ...stripped.groups };
          for (const [key, group] of Object.entries(stripped.groups)) {
            if (group.painted) {
              nextGroups[key] = { ...group, sessions: null, painted: false, loading: false, loadingMore: false, error: true };
              changed = true;
            }
          }
          return changed ? { ...stripped, groups: nextGroups } : state;
        });
        list.offlineRowIds.clear();
        for (const key of open) {
          if (!list.state.groups[key]?.sessions) tell(setGroupFlags(key, { loading: false, error: true }));
        }
        host.listRead(errorMessage(error) ?? String(error));
        return;
      }
      for (const key of open) {
        if (!list.state.groups[key]?.sessions) tell(setGroupFlags(key, { loading: false, error: true }));
      }
      host.listRead(errorMessage(error) ?? String(error));
      const currentReader = getLocalSnapshotPrincipal();
      if (!list.refused && currentReader) {
        // Run the offline `localStore` fallback without keeping `listRead`
        // active, so restored open projects can still issue their own page read
        // when only the whole-list endpoint failed.
        keepReadOpen = true;
        void fillOfflinePlaces(mine, read, open, currentReader);
      }
    } finally {
      if (mine === list && !keepReadOpen) endRead(read);
    }
  };

  /** Read the Projects, the root and every open Project, each at the length it has.
   *  One at a time; a call meanwhile is answered by one more read after it. */
  const readList = (): Promise<void> => {
    if (list.listRead) {
      list.listAgain = true;
      return list.listRead;
    }
    const mine = list;
    const run = async () => {
      do {
        mine.listAgain = false;
        await readListOnce(mine);
      } while (mine === list && mine.listAgain && host.hasReader());
      mine.listRead = null;
    };
    mine.listRead = run();
    return mine.listRead;
  };

  /** Read one place from its beginning, or its next rows. */
  const readPlace = async (key: string, { more = false }: { more?: boolean } = {}): Promise<void> => {
    const mine = list;
    if (list.placeReads.has(key) || (key !== ROOT && !host.inTree(key))) return;
    const held = list.state.groups[key];
    // A painted place is not a page the server answered, so there is nothing to
    // read on from: its first rows are read instead.
    const append = more && !held?.painted && !!held?.sessions;
    if (append && !held.cursor) return;
    const cursor = append ? held.cursor : null;
    const length = lengthOf(key);
    list.placeReads.add(key);
    tell(setGroupFlags(key, append ? { loadingMore: true } : { loading: true, error: false }));
    const read = beginRead();
    let again = false;
    /** Shows what the device has of this place; whether nothing is left to say about the read. */
    const fromDevice = async (): Promise<boolean> => {
      const currentReader = getLocalSnapshotPrincipal();
      if (!list.refused && !list.refusedPlaces.has(key) && currentReader && (key === ROOT || host.inTree(key))) {
        const stored = await listLocalStoreSessions({ projectId: placeOfKey(key), excludeBots: true });
        if (
          mine !== list
          || list.refused
          || list.refusedPlaces.has(key)
          || getLocalSnapshotPrincipal() !== currentReader
          || (key !== ROOT && !host.inTree(key))
        ) {
          return true;
        }
        const overtaken = !list.reads.has(read) || placeOvertaken(key, read)
          || (append && list.state.groups[key]?.cursor !== cursor);
        if (stored.length > 0 && !overtaken) {
          const localRows = stored.map(topicRowFromLocalStore).sort(compareTopicRows);
          const currentGroup = list.state.groups[key];
          if (!currentGroup?.sessions) {
            const replayed = replayOfflineRows(read, key, localRows);
            if (replayed.length > 0) {
              tell(paintTopicPage(key, { rows: replayed, more: false, total: replayed.length }));
              return true;
            }
          } else if (more) {
            const existingIds = new Set(currentGroup.sessions.map((row) => row.id));
            const extra = replayOfflineRows(
              read,
              key,
              localRows.filter((row) => !existingIds.has(row.id)),
            );
            if (extra.length > 0) {
              const tracked = list.offlineRowIds.get(key) ?? new Set<string>();
              for (const row of extra) tracked.add(row.id);
              list.offlineRowIds.set(key, tracked);
              const merged = [...currentGroup.sessions, ...extra].sort(compareTopicRows);
              // Keep live cursor, edge, and painted=false intact so the next Load-more
              // retries the server cursor first and the list length never collapses.
              tell((state) => ({
                ...state,
                groups: {
                  ...state.groups,
                  [key]: {
                    ...currentGroup,
                    sessions: merged,
                    total: Math.max(currentGroup.total ?? 0, merged.length),
                    loading: false,
                    loadingMore: false,
                    error: false,
                  },
                },
              }));
              return true;
            }
          }
        }
      }
      return false;
    };
    try {
      let answer = await host.api().readTopicPage({
        place: placeOfKey(key), cursor, limit: append ? MORE_ROWS : Math.min(MOST_ROWS, length),
        // The next rows come from the device, and the next "more" asks the server again; a first page waits for its answer.
      }, append ? { unanswered: 'fail' } : { onUnanswered: () => { if (mine === list && !list.state.groups[key]?.sessions) void fromDevice(); } });
      if (!append && length > MOST_ROWS) answer = await lengthen(mine, placeOfKey(key), answer, length);
      if (mine !== list || (key !== ROOT && !host.inTree(key))) return;
      // The list was read anew meanwhile, and this is from before that. If it brought
      // this place's rows they stand, and a next page is asked for again from where
      // they end; if it did not, the place is read again, now or when it is shown.
      const overtaken = placeOvertaken(key, read) || (append && list.state.groups[key]?.cursor !== cursor);
      const answered = (list.placeSaid.get(key) ?? 0) > read;
      again = !list.reads.has(read) || (overtaken && shows(key) && (append || !answered));
      if (again || overtaken) {
        tell(setGroupFlags(key, { loading: false, loadingMore: false }));
        if (!again && !answered) outdate(key);
        return;
      }
      // A newer answer has one of these chats in another place: this page is right about
      // neither that chat nor its total.
      const crossed = answer.rows.some(({ id }) =>
        (list.chatSaid.get(id) ?? 0) > read && (heldRow(list.state, id)?.key ?? key) !== key);
      const recount = crossed || countedSince(read);
      windowChanged(key);
      saysOf(read, append ? null : key, answer.rows.map((row) => row.id));
      list.refusedPlaces.delete(key);
      const baseState = stripOfflineRows(list.state, [key]);
      show(sinceRead(read, applyTopicPage(key, answer, cursor))(baseState));
      if (recount || isStaleOnScreen(key)) dueList();
    } catch (error) {
      if (mine !== list) return;
      if (isAuthError(error)) {
        const status = (error as { status?: unknown } | null)?.status;
        if (status === 401) list.refused = true;
        list.refusedPlaces.add(key);
        delete list.storedPages[key];
        // Strip offline-appended rows from this place BEFORE deleting its id set.
        tell((state) => {
          const stripped = stripOfflineRows(state, [key]);
          const group = stripped.groups[key];
          if (!group?.painted) return stripped;
          return {
            ...stripped,
            groups: {
              ...stripped.groups,
              [key]: { ...group, sessions: null, painted: false, loading: false, loadingMore: false, error: true },
            },
          };
        });
        list.offlineRowIds.delete(key);
        tell(setGroupFlags(key, append ? { loadingMore: false } : { loading: false, error: true }));
        return;
      }
      if (await fromDevice()) return;
      if (mine !== list) return;
      tell(setGroupFlags(key, append ? { loadingMore: false } : { loading: false, error: true }));
    } finally {
      if (mine === list) {
        endRead(read);
        list.placeReads.delete(key);
        if (again && host.hasReader()) void readPlace(key, { more });
      }
    }
  };

  /** Read one chat's row: it is new here, or it came into view from further down. */
  const readRow = async (id: string) => {
    const mine = list;
    const read = beginRead();
    try {
      const row = await host.api().readTopicRow(id);
      if (mine !== list) return;
      if (!list.reads.has(read)) dueRow(id);
      // Its place, or a page with the chat in it, has answered since: that is newer,
      // whether this one has a row or says there is none.
      else if (!chatOvertaken(id, read) && !(row && placeOvertaken(keyOf(row.project_id), read))) {
        clearOfflineRowId(id);
        saysOf(read, null, [id]);
        change(sinceRead(read, row ? putTopic(row) : dropTopic(id)), { counts: true });
      }
    } catch {
      // Best effort: the chat's next event, or the next read of the list, brings it.
    } finally {
      if (mine === list) {
        endRead(read);
        list.rowReads.delete(id);
      }
    }
  };

  // ── What still has to be read ───────────────────────────────────────────────
  const clearDue = () => {
    if (list.dueTimer !== null) clearTimeout(list.dueTimer);
    list.dueTimer = null;
    list.dueSince = null;
    list.due = { list: false, rows: new Map() };
  };

  const isOfflineRow = (id: string): boolean => {
    for (const ids of list.offlineRowIds.values()) if (ids.has(id)) return true;
    return false;
  };

  const readDue = () => {
    const mine = list;
    // Nobody renders the list: whoever does next reads all of it.
    if (!host.hasReader()) return clearDue();
    const rows = [...list.due.rows].filter(([id, { provisional }]) => provisional || !heldRow(list.state, id) || isOfflineRow(id));
    const whole = list.due.list || rows.length > 1;
    // An answer already under way may be from before what is due: wait for it.
    const under = list.listRead ?? (rows.length === 1 && !whole ? list.rowReads.get(rows[0][0]) : undefined);
    if (under) {
      void under.then(() => { if (mine === list && list.dueTimer === null) readDue(); });
      return;
    }
    clearDue();
    if (whole) void readList();
    else for (const [id] of rows) list.rowReads.set(id, readRow(id));
  };

  const settleDue = () => {
    if (list.dueTimer !== null) clearTimeout(list.dueTimer);
    const now = Date.now();
    list.dueSince ??= now;
    list.dueTimer = setTimeout(() => {
      list.dueTimer = null;
      readDue();
    }, Math.max(0, Math.min(SETTLE_MS, SETTLE_AT_MOST_MS - (now - list.dueSince))));
  };

  const dueList = () => {
    list.due.list = true;
    settleDue();
  };

  const dueRow = (id: string, { provisional = false }: { provisional?: boolean } = {}) => {
    list.due.rows.set(id, { provisional: provisional || !!list.due.rows.get(id)?.provisional });
    settleDue();
  };

  // ── The stream ──────────────────────────────────────────────────────────────

  /** A chat spoke. One that is held has moved already; one that is not is read only
   *  if it would now stand among the rows shown. */
  const spoke = (id: string, key: string, sortedAt: string) => {
    if (heldRow(list.state, id)) return;
    const group = list.state.groups[key];
    // The place's first rows are still being read, perhaps from before this: whether
    // the chat is among them is known when they are there (``readDue``).
    const isBeingRead = !group?.sessions && (list.listRead !== null || list.placeReads.has(key));
    // A chat that is not held is pinned only if the pinned ones go on past the rows
    // held. Then it may be one of them, and its row says so.
    const pinned = group?.edge?.pinned === true;
    if (isBeingRead || ranksAmongRows(group, { id, pinned, sorted_at: sortedAt })) isMissing(id, key);
  };

  /** A chat that belongs among the rows held of a place is not there. On screen it is
   *  read; a place that is not shown is read again when it is. */
  const isMissing = (id: string, key: string) => {
    if (shows(key)) dueRow(id);
    else outdate(key);
  };

  /** Kept like any change: an answer already under way may be from before it. */
  const outdate = (key: string) => {
    if (list.state.groups[key]) change(setGroupFlags(key, { stale: true }));
  };

  /** Whether a place on screen is known to be behind, after an answer (``answered``:
   *  for this place), and no read of it is out that would mend it. */
  const isStaleOnScreen = (answered?: string) => Object.entries(list.state.groups).some(([key, group]) =>
    group.stale && shows(key) && (key === answered || !list.placeReads.has(key)));

  const onActivity = (data: SessionActivity) => {
    const id = data.session_id;
    const before = list.state;
    // Only a chat of this list brings its place; for a Project this reader may not
    // read it is absent, which is never the root (null).
    const listed = 'project_id' in data;
    const place = data.project_id ?? null;
    const known = placeOf(before, id);
    if (data.event === 'moved') {
      const echo = list.echoes.get(id);
      if (echo && Date.now() < echo.until) {
        // The stream is still behind what the server answered this page: until it
        // tells that very move, what it says of this chat's place is older. If that
        // move is never told, this was no older word, and the list is asked.
        if (listed && echo.to === place) dropEcho(id);
        else echo.timer ??= setTimeout(() => {
          list.echoes.delete(id);
          dueList();
        }, echo.until - Date.now());
        return;
      }
      dropEcho(id);
      forgetStored(id);
      if (!listed) {
        gone(id, 'previous_project_id' in data ? data.previous_project_id : undefined);
        return;
      }
      change(moveTopic(id, { from: data.previous_project_id, to: place, scopeId: data.scope_id ?? null }), {
        counts: true, moved: { id, to: place },
      });
      promoteOfflineRow(id);
      // How many unread messages went with it is not known without its row; it matters
      // while the numbers are the answer's own.
      if (id in before.unreadPlaces && !heldRow(before, id) && !host.unreadKnown()) dueList();
      // It came from where the page holds no rows: read the one that arrived.
      if (known !== place && !heldRow(list.state, id)) isMissing(id, keyOf(place));
      return;
    }
    if (sessionActivityInboxAction(data) === 'drop') {
      forgetStored(id);
      gone(id, listed ? place : undefined);
      return;
    }
    if (data.event === 'updated') {
      const hasTitle = Object.prototype.hasOwnProperty.call(data, 'title');
      const pinned = typeof data.pinned === 'boolean' ? data.pinned : null;
      change(patchTopic(id, (row) => {
        const title = hasTitle ? data.title ?? null : row.title;
        const pin = pinned ?? row.pinned;
        return title === row.title && pin === row.pinned ? row : { ...row, title, pinned: pin };
      }));
      promoteOfflineRow(id);
      // Pinned rows come first, so one that is not held was pinned just now.
      if (pinned && listed && !heldRow(list.state, id)) isMissing(id, keyOf(place));
      return;
    }
    if (data.event === 'created' || data.event === 'restored') {
      // ``restored`` is either the server's archive-restore event or this page's
      // own marker for a chat brought back into view.
      const restored = data.event === 'restored' || Boolean(data.restored);
      if (heldRow(before, id) || !(listed || restored)) return;
      list.left.delete(id);
      if (!restored && !shows(keyOf(place))) return outdate(keyOf(place));
      if (restored && listed && !shows(keyOf(place))) outdate(keyOf(place));
      change(expectTopic(id, listed ? place : undefined));
      dueRow(id);
      return;
    }
    // Input or a Show Page event, which may be the last words of the chat, or work that nobody sees: no ``sentence``.
    if (!listed || data.sorted_at === undefined) return;
    change(answerTopic(id, { sentence: data.sentence, sortedAt: data.sorted_at }));
    promoteOfflineRow(id);
    spoke(id, keyOf(place), data.sorted_at);
  };

  /** A chat left the list, from ``place`` if the page is told. */
  const gone = (id: string, place: TopicPlace | undefined) => {
    clearOfflineRowId(id);
    const counted = placeOf(list.state, id) !== undefined || id in list.state.arriving;
    change(dropTopic(id), { counts: true });
    // Told twice, as an archive made here is, it is counted off once.
    if (counted) list.left = new Set([...list.left, id].slice(-LEFT_KEPT));
    else if (place !== undefined && !list.left.has(id)) recount(place);
  };

  /** How many chats a place has is no longer known. Only a shown place says it, and
   *  only one with more rows than it holds can have lost one it did not hold. */
  const recount = (place: TopicPlace) => {
    const key = keyOf(place);
    if (!shows(key)) outdate(key);
    else if (list.state.groups[key] && list.state.groups[key].cursor !== null) dueList();
  };

  /** An answer, a rewrite, a withdrawal, or the reader's own message. */
  const onInboxRow = (row: InboxRow) => {
    // Only a chat of this list carries a time of its own.
    if (row.sorted_at === undefined) return;
    const { session_id: id, sorted_at: sortedAt, sentence } = row;
    change(answerTopic(id, { sentence, sortedAt }));
    promoteOfflineRow(id);
    if (row.unread_count > 0) change(noteUnreadPlace(id, row.project_id));
    spoke(id, keyOf(row.project_id), sortedAt);
  };

  const onUnread = (data: UnreadChange) => {
    if (data?.unread_projects) change(setUnreadPlaces(data.unread_projects));
  };

  // ── Moves ───────────────────────────────────────────────────────────────────

  const showMoves = () => {
    list.shownMoves = new Map([...list.moves].map(([id, { now, next }]) => [id, (next ?? now).to]));
    host.publish(list.state, list.shownMoves);
  };

  const dropEcho = (id: string) => {
    const timer = list.echoes.get(id)?.timer;
    if (timer) clearTimeout(timer);
    list.echoes.delete(id);
  };

  const dropEchoes = () => {
    for (const id of [...list.echoes.keys()]) dropEcho(id);
  };

  const sendMove = async (id: string, move: Move): Promise<void> => {
    const mine = list;
    const read = beginRead();
    let result: MoveResult;
    try {
      const row = await host.api().moveSession(id, move.to, { confirmShared: move.confirmShared });
      result = 'moved';
      if (mine === list) await takeMove(id, move.to, row, read);
    } catch (error) {
      const code = (error as { code?: unknown } | null)?.code;
      result = code === PROJECT_SHARED ? 'ask-shared' : 'failed';
      // Refused for what the page shows wrongly: a Project or a chat that is gone.
      if (mine === list && result === 'failed' && typeof code === 'string') dueList();
    }
    if (mine !== list) {
      move.settle(result);
      mine.moves.get(id)?.next?.settle('failed');
      return;
    }
    endRead(read);
    const next = list.moves.get(id)?.next ?? null;
    if (next && placeOf(list.state, id) !== next.to) {
      list.moves.set(id, { now: next, next: null });
      showMoves();
      move.settle(result);
      return sendMove(id, next);
    }
    list.moves.delete(id);
    showMoves();
    move.settle(result);
    next?.settle('moved');
  };

  /** Take in where the server has put a chat, with its row. A read asked for later may
   *  have answered already, from before this move or from after what followed it (another
   *  move, an archive), and nothing here can tell. The move is not over then: it is
   *  drawn as before, and its successor waits, until the list has been read once more. */
  const takeMove = async (id: string, to: TopicPlace, row: TopicRowData, read: number): Promise<void> => {
    const mine = list;
    if (!list.reads.has(read) || chatOvertaken(id, read) || placeOvertaken(keyOf(to), read)) {
      const asked = beginRead();
      await readList();
      if (mine !== list) return;
      // No list asked for since then has come through: this answer is the best that is
      // known, with what the stream has told meanwhile on top of it.
      if (list.listSaid < asked) {
        const answer = heldRow(list.state, id) ? moveTopic(id, { to, scopeId: row.scope_id }) : putTopic(row);
        change(sinceRead(asked, answer), { counts: true });
      }
      endRead(asked);
      return;
    }
    // The stream told of this move already, or it will; whatever it said of the chat's
    // place before that is from before this answer.
    const told = list.kept.filter((entry) => entry.at > read && entry.moved?.id === id && entry.moved.to === to).at(-1);
    if (!told) {
      dropEcho(id);
      for (const [other, echo] of [...list.echoes]) if (echo.until <= Date.now()) dropEcho(other);
      list.echoes.set(id, { to, until: Date.now() + ECHO_WAIT_MS, timer: null });
    }
    saysOf(read, null, [id]);
    change(sinceRead(read, putTopic(row), (entry) => entry.moved?.id !== id || (!!told && entry.at > told.at)), { counts: true });
  };

  /** Move a chat: drawn at once, sent one after the other, and the last word for a
   *  chat is where it ends up. */
  const move = (id: string, to: TopicPlace, { confirmShared = false }: { confirmShared?: boolean } = {}): Promise<MoveResult> => {
    const under = list.moves.get(id);
    if (!under && placeOf(list.state, id) === to) return Promise.resolve('moved');
    return new Promise((settle) => {
      const asked: Move = { to, confirmShared, settle };
      if (under) {
        // One that never left is over: the reader has decided again.
        under.next?.settle('moved');
        under.next = asked;
        showMoves();
        return;
      }
      list.moves.set(id, { now: asked, next: null });
      showMoves();
      void sendMove(id, asked);
    });
  };

  // ── The device ──────────────────────────────────────────────────────────────

  const store = () => {
    if (list.storeTimer !== null) clearTimeout(list.storeTimer);
    list.storeTimer = null;
    const { answered, state } = list;
    if (!answered || answered.reader !== getLocalSnapshotPrincipal() || answered.epoch !== getLocalSnapshotEpoch()) return;
    const pages: Record<string, StoredTopicPage> = {};
    const held = Object.keys(state.groups).filter((key) => state.groups[key].sessions && !state.groups[key].painted);
    const first = [
      ...(held.includes(ROOT) ? [ROOT] : []),
      ...held.filter((key) => key !== ROOT && host.isOpen(key)),
      ...held.filter((key) => key !== ROOT && !shows(key)),
    ];
    for (const key of first) {
      const { sessions, cursor, total } = state.groups[key] ?? {};
      const offline = list.offlineRowIds.get(key);
      const rows = (sessions ?? []).filter((row) => !offline?.has(row.id));
      pages[key] = {
        // As many as a first read brings, so that its answer does not change the height.
        rows: rows.slice(0, firstRows()).map(({ unread: _unread, ...row }) => row),
        more: !!cursor || rows.length > firstRows(),
        total: total ?? rows.length,
      };
    }
    // Pages this document has not opened (or that remain painted) keep their last
    // server-answered snapshot, without the chats that are known to stand elsewhere by now.
    const unopened = Object.entries(list.storedPages).filter(([key]) => !(key in pages) && (key === ROOT || host.inTree(key)));
    const all = { ...pages, ...Object.fromEntries(unopened.map(([key, page]) => [key, standing(key, page)])) };
    if (!(ROOT in all)) return;
    void writeStoredTopicList({
      projects: answered.projects.filter((project) => host.inTree(project.id)),
      pages: Object.fromEntries(Object.entries(all).slice(0, STORED_PLACES)),
      unreadPlaces: state.unreadPlaces,
    });
  };

  function storeSoon() {
    if (!list.answered) return;
    if (list.storeTimer !== null) clearTimeout(list.storeTimer);
    list.storeTimer = setTimeout(store, STORE_DELAY_MS);
  }

  const standing = (key: string, page: StoredTopicPage): StoredTopicPage => {
    const rows = page.rows.filter((row) => {
      const known = placeOf(list.state, row.id);
      return known === undefined || keyOf(known) === key;
    });
    return rows.length === page.rows.length ? page : { ...page, rows, total: Math.max(0, page.total - (page.rows.length - rows.length)) };
  };

  /** A chat that left its place is not painted there again from a stored page of a
   *  Project this document has not opened. */
  const forgetStored = (id: string) => {
    for (const [key, page] of Object.entries(list.storedPages)) {
      const rows = page.rows.filter((row) => row.id !== id);
      if (rows.length === page.rows.length) continue;
      list.storedPages = { ...list.storedPages, [key]: { ...page, rows, total: Math.max(0, page.total - 1) } };
      storeSoon();
    }
  };

  /** Draw a Project's rows as the device last had them. False: it has none, or none
   *  worth drawing (an empty Project is the server's to say). */
  const paintPlace = (key: string): boolean => {
    const page = list.storedPages[key];
    if (!page || (page.rows.length === 0 && key !== ROOT) || list.state.groups[key]?.sessions) return false;
    tell(paintTopicPage(key, page));
    return true;
  };

  const discard = () => {
    clearDue();
    dropEchoes();
    if (list.storeTimer !== null) clearTimeout(list.storeTimer);
    offerChatPrefetchSource('topics', []);
    const had = list;
    list = freshList();
    if (had.state !== list.state || had.moves.size > 0) host.publish(list.state, list.shownMoves);
  };

  const search = async ({ q = '', limit = 12, exclude }: TopicSearchParams = {}): Promise<TopicSearchRow[]> => {
    const mine = list;
    const answer = await host.api().searchTopicList({ q, limit, exclude });
    return mine === list ? answer.rows : [];
  };

  return {
    /** The provider this source reads for, as it is now; before anything else. */
    connect(next: TopicListHost) {
      host = next;
    },
    state: () => list.state,
    /** Something this page did, once the server has accepted it. */
    change: (what: TopicChange, options?: { counts?: boolean }) => change(what, options),
    tell,
    readList,
    readPlace,
    search,
    onActivity,
    onInboxRow,
    onUnread,
    move,
    paintPlace,

    /** The stored list, for a document that has no answer yet. */
    paint(stored: StoredTopicList, reader: string) {
      if (list.refused) return;
      list.storedPages = stored.pages;
      if (list.state.live) return;
      list.reader = reader;
      tell(setUnreadPlaces(stored.unreadPlaces));
      for (const key of Object.keys(stored.pages)) if (shows(key)) paintPlace(key);
    },

    /** A chat this page has just created or forked, as the answer gave it. */
    created(session: WorkbenchSession) {
      change(putTopic(topicRowFrom(session, heldRow(list.state, session.id)?.row), { arrived: true }), { counts: true });
      dueRow(session.id, { provisional: true });
    },

    /** Write what is waiting, now: the page is being hidden. */
    storeNow() {
      if (list.storeTimer !== null) store();
    },

    isReading: () => list.listRead !== null,

    /** The stream is new, or back: what it told before is told, and what it did not is
     *  not coming, the echo of a move included. */
    reconnected: dropEchoes,

    /** Now, as reads are dated; and whether an answer asked for since has had this
     *  chat's row, for a read of the chat that does not go through here. */
    now: () => {
      list.clock += 1;
      return list.clock;
    },
    hasNewer: chatOvertaken,

    /** Forget this list and everything under way for it: another authorization, a
     *  sign-out, or the other way of reading. */
    discard,

    /** This reader is named now: forget the list if it is someone else's, with the
     *  reads that are out for them. Whether it was. */
    dropForReader(reader: string): boolean {
      const other = list.reader !== null && list.reader !== reader;
      if (other) discard();
      list.reader = reader;
      return other;
    },

    /** The page goes away: nothing may fire after it. */
    dispose() {
      clearDue();
      dropEchoes();
      offerChatPrefetchSource('topics', []);
      if (list.storeTimer !== null) store();
    },
  };
}
