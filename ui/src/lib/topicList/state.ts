import type { ProjectSessionsState } from '@/context/WorkbenchProjectsContext';
import type { WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';

import type { StoredTopicPage } from './snapshot';
import type { TopicPlace, TopicRowData, TopicSentence } from './types';
import type { TopicListAnswer, TopicPageAnswer, TopicRowsAnswer, TopicWireRow } from './wire';

// The one list of topics as pure data: every change to it is a function of the
// state, and so is every answer of the server. A change that arrives while a read
// is out is applied at once and again on that read's answer (`source.ts`), so each
// of them must give the same list when it is applied to one that already has it.

/** Where the root's rows stand beside the Projects' in the provider's record. */
export const ROOT = 'root';
export const keyOf = (place: TopicPlace): string => place ?? ROOT;
export const placeOfKey = (key: string): TopicPlace => (key === ROOT ? null : key);

type Withdrawn = { message_id: string; revision: number };

type SortKey = { pinned: boolean; sorted_at: string; id: string };

export type TopicGroupState = Omit<ProjectSessionsState, 'sessions'> & {
  sessions: (TopicRowData & { unread?: number })[] | null;
  /** The sort key ``cursor`` stands for: rows after it are on a later page. */
  edge?: SortKey | null;
  /** Drawn from what the device stored; no answer for this place yet. */
  painted?: boolean;
};

export type TopicState = {
  groups: Record<string, TopicGroupState>;
  /** The place of every unread chat, as the server last said it. */
  unreadPlaces: Record<string, TopicPlace>;
  /** Unread messages per place, as the last answer counted them. */
  readUnread: Record<string, number>;
  /** The last place of chats that are not among the rows held. */
  elsewhere: Record<string, string>;
  /** New chats whose row is still to be read, with the place they were told in, if any:
   *  no total has them yet, even if an unread message has told where they stand. */
  arriving: Record<string, string | null>;
  /** The last answers withdrawn from each held chat, with their last revision. */
  withdrawn: Record<string, Withdrawn[]>;
  /** An answer of the server has landed; false on what the device painted. */
  live: boolean;
};

export type TopicChange = (state: TopicState) => TopicState;

export const EMPTY_TOPIC_STATE: TopicState = {
  groups: {},
  unreadPlaces: {},
  readUnread: {},
  elsewhere: {},
  arriving: {},
  withdrawn: {},
  live: false,
};

/** Withdrawn answers remembered per chat: enough for a run of them, never a list
 *  that grows with an open page. */
const WITHDRAWN_KEPT = 8;

const EMPTY_GROUP: TopicGroupState = {
  sessions: null,
  loading: false,
  loadingMore: false,
  cursor: null,
  error: false,
};

// ── Order ─────────────────────────────────────────────────────────────────────

/** Whether ``left`` is later (> 0) or earlier (< 0) than ``right``. The server
 *  writes one format; read as times first, so another one cannot misplace a row. */
export function compareTimes(left: string, right: string): number {
  if (left === right) return 0;
  const difference = Date.parse(left) - Date.parse(right);
  if (difference) return difference;
  return left < right ? -1 : 1;
}

/** Pinned first, newest first, and for equal times the server's own key, so two
 *  rows of the same second never change places at the next read. */
export function compareTopicRows(left: SortKey, right: SortKey): number {
  if (left.pinned !== right.pinned) return left.pinned ? -1 : 1;
  const byTime = compareTimes(right.sorted_at, left.sorted_at);
  if (byTime !== 0) return byTime;
  if (left.id === right.id) return 0;
  return left.id < right.id ? 1 : -1;
}

/** Whether a row with this key stands among the rows held, or on a later page. */
export function ranksAmongRows(group: TopicGroupState | undefined, row: SortKey): boolean {
  if (!group?.sessions) return false;
  return group.cursor === null || !group.edge || compareTopicRows(row, group.edge) <= 0;
}

const keyOfRow = ({ pinned, sorted_at, id }: SortKey): SortKey => ({ pinned, sorted_at, id });

/** ``rows`` in order, without the ones that now belong to a later page. */
const rank = (group: TopicGroupState, rows: TopicRowData[]): TopicGroupState => ({
  ...group,
  sessions: rows.filter((row) => ranksAmongRows(group, row)).sort(compareTopicRows),
});

// ── Looking up ────────────────────────────────────────────────────────────────

const holdersOf = (state: TopicState, id: string): string[] =>
  Object.keys(state.groups).filter((key) => state.groups[key].sessions?.some((row) => row.id === id));

export function heldRow(state: TopicState, id: string): { key: string; row: TopicRowData & { unread?: number } } | null {
  for (const [key, group] of Object.entries(state.groups)) {
    const row = group.sessions?.find((candidate) => candidate.id === id);
    if (row) return { key, row };
  }
  return null;
}

/** Where a chat stands as far as the page knows; undefined: it does not know. */
export function placeOf(state: TopicState, id: string): TopicPlace | undefined {
  const held = heldRow(state, id);
  if (held) return placeOfKey(held.key);
  if (id in state.elsewhere) return placeOfKey(state.elsewhere[id]);
  return id in state.unreadPlaces ? state.unreadPlaces[id] : undefined;
}

/** The place whose total has this chat in it; undefined: none that the page knows. */
const countedAt = (state: TopicState, id: string): string | undefined => {
  const held = heldRow(state, id);
  if (held) return held.key;
  const place = id in state.arriving ? undefined : placeOf(state, id);
  return place === undefined ? undefined : keyOf(place);
};

// ── Pieces of a change ────────────────────────────────────────────────────────

const omit = <T,>(record: Record<string, T>, id: string): Record<string, T> => {
  if (!(id in record)) return record;
  const { [id]: _dropped, ...rest } = record;
  return rest;
};

const withGroup = (state: TopicState, key: string, change: (group: TopicGroupState) => TopicGroupState): TopicState => {
  const group = state.groups[key] ?? EMPTY_GROUP;
  const next = change(group);
  return next === group ? state : { ...state, groups: { ...state.groups, [key]: next } };
};

const counted = (state: TopicState, key: string, by: number): TopicState => {
  const total = state.groups[key]?.total;
  if (total === undefined) return state;
  return withGroup(state, key, (group) => ({ ...group, total: Math.max(0, total + by) }));
};

/** The same for the answer's unread messages, which stand in until the page has its
 *  own map; ``by`` is what one chat has. */
const countedUnread = (state: TopicState, key: string, by: number): TopicState =>
  by === 0 || !(key in state.readUnread)
    ? state
    : { ...state, readUnread: { ...state.readUnread, [key]: Math.max(0, state.readUnread[key] + by) } };

const without = (state: TopicState, key: string, id: string): TopicState =>
  withGroup(state, key, (group) => {
    const rows = group.sessions?.filter((row) => row.id !== id);
    return rows && rows.length !== group.sessions?.length ? { ...group, sessions: rows } : group;
  });

/** Put ``row`` in its place among the rows held, or note that it stands beyond them. */
const put = (state: TopicState, key: string, row: TopicRowData): TopicState => {
  const next = withGroup(state, key, (group) => {
    if (!group.sessions) return group;
    const ranked = rank(group, [...group.sessions.filter((other) => other.id !== row.id), row]);
    // A place without a further page has exactly the rows it holds.
    return ranked.cursor === null ? { ...ranked, total: ranked.sessions!.length } : ranked;
  });
  const held = next.groups[key]?.sessions?.some((other) => other.id === row.id) ?? false;
  if (held) return row.id in next.elsewhere ? { ...next, elsewhere: omit(next.elsewhere, row.id) } : next;
  return { ...next, elsewhere: { ...next.elsewhere, [row.id]: key } };
};

/** A chat as a create, a fork or a rename answers it: without the list's fields.
 *  What the page has of them stays; a chat it does not have yet gets the least that
 *  is true until its own row is read. */
export function topicRowFrom(session: WorkbenchSession, held?: TopicRowData | null): TopicRowData {
  const sent = session as Partial<TopicRowData>;
  const complete = typeof sent.capabilities?.can_move === 'boolean' ? sent.capabilities : undefined;
  return {
    ...held,
    ...session,
    partner: sent.partner !== undefined ? sent.partner : held?.partner ?? null,
    sentence: sent.sentence !== undefined ? sent.sentence : held?.sentence ?? null,
    sorted_at: sent.sorted_at ?? held?.sorted_at ?? session.created_at,
    capabilities: complete ?? held?.capabilities ?? { can_chat: true, can_move: false, can_edit: true },
  };
}

// ── Changes ───────────────────────────────────────────────────────────────────

/** Change fields of a held row; ranked anew only when its key changed. */
export const patchTopic = (id: string, patch: (row: TopicRowData) => TopicRowData): TopicChange => (state) => {
  let next = state;
  for (const key of holdersOf(state, id)) {
    next = withGroup(next, key, (group) => {
      let moved = false;
      let changed = false;
      const rows = group.sessions!.map((row) => {
        if (row.id !== id) return row;
        const patched = patch(row);
        changed ||= patched !== row;
        moved ||= patched.pinned !== row.pinned || patched.sorted_at !== row.sorted_at;
        return patched;
      });
      if (!changed) return group;
      return moved ? rank(group, rows) : { ...group, sessions: rows };
    });
    if (!next.groups[key].sessions!.some((row) => row.id === id)) {
      next = { ...next, elsewhere: { ...next.elsewhere, [id]: key } };
    }
  }
  return next;
};

/** The server's own row for a chat. One that was expected (``expectTopic``), or
 *  ``arrived`` with this very answer, is new in its place, which counts one more. */
export const putTopic = (row: TopicRowData, { arrived = false }: { arrived?: boolean } = {}): TopicChange => (state) => {
  const to = keyOf(row.project_id);
  const known = countedAt(state, row.id);
  const isNew = known === undefined && (arrived || row.id in state.arriving);
  const holders = holdersOf(state, row.id);
  let next = row.id in state.arriving ? { ...state, arriving: omit(state.arriving, row.id) } : state;
  for (const key of holders) {
    if (key !== to) next = counted(without(next, key, row.id), key, -1);
  }
  // Known in another place without its row held there: it is counted off all the same.
  if (holders.length === 0 && known !== undefined && known !== to) next = counted(next, known, -1);
  const unread = (row as { unread?: number }).unread ?? heldRow(state, row.id)?.row.unread ?? 0;
  if (known !== undefined) next = countedUnread(next, known, -(heldRow(state, row.id)?.row.unread ?? unread));
  if (known !== undefined || isNew) next = countedUnread(next, to, unread);
  if (known !== to && (isNew || known !== undefined)) next = counted(next, to, 1);
  next = put(next, to, row);
  return row.id in next.unreadPlaces && next.unreadPlaces[row.id] !== row.project_id
    ? { ...next, unreadPlaces: { ...next.unreadPlaces, [row.id]: row.project_id } }
    : next;
};

/** A chat left the list: archived, hidden, or gone where this reader cannot see. */
export const dropTopic = (id: string): TopicChange => (state) => {
  let next = state;
  const known = countedAt(state, id);
  const holders = holdersOf(state, id);
  for (const key of holders) next = counted(without(next, key, id), key, -1);
  if (holders.length === 0 && known !== undefined) next = counted(next, known, -1);
  if (known !== undefined) next = countedUnread(next, known, -(heldRow(state, id)?.row.unread ?? 0));
  if (!(id in next.elsewhere || id in next.unreadPlaces || id in next.arriving)) return next;
  return {
    ...next,
    elsewhere: omit(next.elsewhere, id),
    unreadPlaces: omit(next.unreadPlaces, id),
    arriving: omit(next.arriving, id),
  };
};

/** A new chat was told of, and its row is yet to be read. */
export const expectTopic = (id: string, place?: TopicPlace): TopicChange => (state) =>
  heldRow(state, id) || id in state.elsewhere || id in state.arriving
    ? state
    : { ...state, arriving: { ...state.arriving, [id]: place === undefined ? null : keyOf(place) } };

/** A chat stands in another place. It keeps its time and its words. */
export const moveTopic = (
  id: string,
  { from, to, scopeId = null }: { from?: TopicPlace; to: TopicPlace; scopeId?: string | null },
): TopicChange => (state) => {
  const target = keyOf(to);
  const held = heldRow(state, id);
  if (held) {
    const { row } = held;
    if (row.project_id === to && holdersOf(state, id).join() === target) return state;
    return putTopic({ ...row, project_id: to, scope_id: scopeId })(state);
  }
  if (id in state.arriving) {
    // Its row is being read and says where it stands; only its unread place is known.
    return id in state.unreadPlaces ? { ...state, unreadPlaces: { ...state.unreadPlaces, [id]: to } } : state;
  }
  const left = countedAt(state, id) ?? (from !== undefined ? keyOf(from) : null);
  let next = state;
  if (left !== target) {
    if (left !== null) next = counted(next, left, -1);
    next = counted(next, target, 1);
  }
  return {
    ...next,
    elsewhere: { ...next.elsewhere, [id]: target },
    unreadPlaces: id in next.unreadPlaces ? { ...next.unreadPlaces, [id]: to } : next.unreadPlaces,
  };
};

// ── Sentences ─────────────────────────────────────────────────────────────────

const revisionOf = (sentence: TopicSentence): number => sentence.revision ?? 0;

/** What the row says after an event, and what the event withdrew.
 *
 *  Events of one chat can overtake each other: they are computed at the moment of
 *  sending, in more than one process. So a sentence is taken by what it says about
 *  itself, never by arriving last:
 *   - the same message: the higher revision;
 *   - a later message: always, unless it is known to be withdrawn;
 *   - an earlier message, or none: only as a withdrawal of the one shown. That does
 *     not move the row, so its time is the row's; an older time is an old event. */
function sentenceAfter(
  row: TopicRowData,
  incoming: TopicSentence | null,
  sortedAt: string | undefined,
  withdrawn: readonly Withdrawn[],
): { sentence: TopicSentence | null; withdrew?: TopicSentence } {
  const shown = row.sentence;
  const late = sortedAt !== undefined && compareTimes(sortedAt, row.sorted_at) < 0;
  if (incoming && withdrawn.some((gone) => gone.message_id === incoming.message_id && revisionOf(incoming) <= gone.revision)) {
    return { sentence: shown };
  }
  // Nothing is shown, so nothing newer can be lost to it.
  if (!shown) return { sentence: incoming };
  if (incoming?.message_id === shown.message_id) {
    return { sentence: revisionOf(incoming) >= revisionOf(shown) ? incoming : shown };
  }
  if (incoming && compareTimes(incoming.at, shown.at) >= 0) return { sentence: incoming };
  return late ? { sentence: shown } : { sentence: incoming, withdrew: shown };
}

/** An answer, a rewrite or a withdrawal: the row moves to its time and says the
 *  newest words. ``sentence`` undefined: unchanged. */
export const answerTopic = (
  id: string,
  { sentence, sortedAt }: { sentence?: TopicSentence | null; sortedAt?: string },
): TopicChange => (state) => {
  const held = heldRow(state, id);
  if (!held) return state;
  const spoken = sentence === undefined
    ? { sentence: held.row.sentence }
    : sentenceAfter(held.row, sentence, sortedAt, state.withdrawn[id] ?? []);
  const next = patchTopic(id, (row) => {
    const later = sortedAt !== undefined && compareTimes(sortedAt, row.sorted_at) > 0;
    if (!later && spoken.sentence === row.sentence) return row;
    return { ...row, sentence: spoken.sentence, sorted_at: later ? sortedAt : row.sorted_at };
  })(state);
  if (!spoken.withdrew) return next;
  const { message_id } = spoken.withdrew;
  const others = (next.withdrawn[id] ?? []).filter((gone) => gone.message_id !== message_id);
  const withdrawn = [...others, { message_id, revision: revisionOf(spoken.withdrew) }].slice(-WITHDRAWN_KEPT);
  return { ...next, withdrawn: { ...next.withdrawn, [id]: withdrawn } };
};

/** Where an unread chat of this list stands, learned from its own event. */
export const noteUnreadPlace = (id: string, place: TopicPlace): TopicChange => (state) => {
  const known = placeOf(state, id);
  const at = known === undefined ? place : known;
  return id in state.unreadPlaces && state.unreadPlaces[id] === at
    ? state
    : { ...state, unreadPlaces: { ...state.unreadPlaces, [id]: at } };
};

export const setUnreadPlaces = (unreadPlaces: Record<string, TopicPlace>): TopicChange => (state) => ({ ...state, unreadPlaces });

export const setGroupFlags = (
  key: string,
  flags: Partial<Pick<TopicGroupState, 'loading' | 'loadingMore' | 'error' | 'stale'>>,
): TopicChange => (state) => withGroup(state, key, (group) => ({ ...group, ...flags }));

// ── Answers ───────────────────────────────────────────────────────────────────

const answered = (page: TopicRowsAnswer, total: number | undefined): TopicGroupState => ({
  sessions: [...page.rows].sort(compareTopicRows),
  cursor: page.next,
  edge: page.rows.length > 0 ? keyOfRow(page.rows[page.rows.length - 1]) : null,
  loading: false,
  loadingMore: false,
  error: false,
  total,
});

/** One chat stands in one place: what an answer placed leaves every other one. */
const claimed = (groups: Record<string, TopicGroupState>, rows: Record<string, readonly TopicWireRow[]>): Record<string, TopicGroupState> => {
  const at = new Map(Object.entries(rows).flatMap(([key, list]) => list.map((row) => [row.id, key] as const)));
  let next = groups;
  for (const [key, group] of Object.entries(groups)) {
    const kept = group.sessions?.filter((row) => (at.get(row.id) ?? key) === key);
    if (kept && kept.length !== group.sessions?.length) next = { ...next, [key]: { ...group, sessions: kept } };
  }
  return next;
};

/** The whole list. ``keep``: places whose rows were read or paged on after this
 *  read was asked for; only their totals are taken. */
export const applyTopicList = (answer: TopicListAnswer, keep: ReadonlySet<string> = new Set()): TopicChange => (state) => {
  const groups: Record<string, TopicGroupState> = {};
  const read: Record<string, readonly TopicWireRow[]> = {};
  const readUnread: Record<string, number> = { [ROOT]: answer.root.unread };
  const place = (key: string, total: number, page: TopicRowsAnswer | undefined) => {
    const held = state.groups[key];
    if (page && !keep.has(key)) {
      groups[key] = answered(page, total);
      read[key] = page.rows;
    } else {
      // Rows of a closed Project were not read with the others: shown at once when
      // it opens again, and read again then.
      groups[key] = { ...EMPTY_GROUP, ...held, total, ...(held?.sessions && !page && !keep.has(key) ? { stale: true } : {}) };
    }
  };
  place(ROOT, answer.root.total, answer.root);
  for (const project of answer.projects) {
    place(project.id, project.total, answer.open[project.id]);
    readUnread[project.id] = project.unread;
  }
  const placed = claimed(groups, read);
  const held = new Set(Object.values(placed).flatMap((group) => group.sessions?.map((row) => row.id) ?? []));
  return {
    groups: placed,
    unreadPlaces: answer.unread_projects,
    readUnread,
    elsewhere: {},
    arriving: {},
    withdrawn: Object.fromEntries(Object.entries(state.withdrawn).filter(([id]) => held.has(id))),
    live: true,
  };
};

/** The rows of one place, from its beginning, or on from ``after``. */
export const applyTopicPage = (key: string, answer: TopicPageAnswer, after: string | null = null): TopicChange => (state) => {
  const fresh = answered(answer, answer.total);
  const held = after === null ? [] : state.groups[key]?.sessions ?? [];
  const have = new Set(held.map((row) => row.id));
  const rows = [...held, ...answer.rows.filter((row) => !have.has(row.id))].sort(compareTopicRows);
  const edge = fresh.edge ?? (after === null ? null : state.groups[key]?.edge ?? null);
  return {
    ...state,
    groups: claimed({ ...state.groups, [key]: { ...fresh, edge, sessions: rows } }, { [key]: answer.rows }),
    readUnread: { ...state.readUnread, [key]: answer.unread },
    // Its total has whatever was new here.
    arriving: Object.fromEntries(Object.entries(state.arriving).filter(([, place]) => place !== key)),
    elsewhere: Object.fromEntries(Object.entries(state.elsewhere).filter(([id]) => !rows.some((row) => row.id === id))),
  };
};

/** A place as the device last stored it, until the server answers for it. Its
 *  cursor only says that there is more: a painted place is never paged on from. */
export const paintTopicPage = (key: string, page: StoredTopicPage): TopicChange => (state) => {
  if (state.groups[key]?.sessions) return state;
  // A chat that is known to stand elsewhere by now is not drawn here as well.
  const rows = page.rows.filter((row) => {
    const known = placeOf(state, row.id);
    return known === undefined || keyOf(known) === key;
  });
  return withGroup(state, key, (group) => ({
    ...group,
    sessions: rows,
    cursor: page.more ? 'stored' : null,
    painted: true,
    edge: rows.length > 0 ? keyOfRow(rows[rows.length - 1]) : null,
    total: group.total ?? page.total,
    error: false,
  }));
};

/** Projects that left the list take their rows and their numbers with them. */
export const keepProjects = (projects: readonly Pick<WorkbenchProject, 'id'>[]): TopicChange => (state) => {
  const listed = new Set<string>([ROOT, ...projects.map((project) => project.id)]);
  if (Object.keys(state.groups).every((key) => listed.has(key))
    && Object.values(state.unreadPlaces).every((place) => listed.has(keyOf(place)))) return state;
  return {
    ...state,
    groups: Object.fromEntries(Object.entries(state.groups).filter(([key]) => listed.has(key))),
    unreadPlaces: Object.fromEntries(Object.entries(state.unreadPlaces).filter(([, place]) => listed.has(keyOf(place)))),
    elsewhere: Object.fromEntries(Object.entries(state.elsewhere).filter(([, key]) => listed.has(key))),
  };
};

/** The list as the reader sees it: moves still under way laid over what the server
 *  said, so one that fails is simply gone and nothing has to be put back. */
export function layMoves(state: TopicState, moves: ReadonlyMap<string, TopicPlace>): TopicState {
  let shown = state;
  for (const [id, to] of moves) shown = moveTopic(id, { to })(shown);
  return shown;
}
