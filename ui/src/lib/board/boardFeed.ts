// Client and wire types for the 现场 board feed (`GET /api/board`, E4, behind `session-whiteboard`).
// Kept in one module so any server field rename is a one-file change.
// Intentionally free of i18n keys so data modules stay surface-agnostic.
import { apiFetch } from '@/lib/apiFetch';

export const BOARD_PATH = '/api/board';

/** Maximum number of subtree dots carried in a card's `under` array. */
export const MAX_BOARD_UNDER = 60;

export function sessionDispatchesPath(sessionId: string): string {
  return `${BOARD_PATH}/sessions/${encodeURIComponent(sessionId)}/dispatches`;
}

/**
 * Stable collision-free lane key for 「其他会话」 (Sessions in no Bot's lane).
 * Bot handles must begin with an ASCII letter (`[a-z]`), so `__other__` can never collide with a Bot.
 */
export const OTHER_SESSIONS_LANE_KEY = '__other__';

/** The four columns of 现场 in display order: 卡住, 推进中, 等待中, 今天完成. */
export type BoardPhase = 'stuck' | 'go' | 'wait' | 'done';
/** Alias aligned with `ui/design/kit/board/marks.tsx`. */
export type Phase = BoardPhase;

export const BOARD_PHASES: readonly BoardPhase[] = ['stuck', 'go', 'wait', 'done'] as const;
/** Alias aligned with `ui/design/kit/board/sessions.ts`. */
export const PHASES: readonly Phase[] = BOARD_PHASES;

export type BoardStateSource = 'system' | 'digest';

/**
 * One-letter subtree state code carried in `BoardSession.under`:
 * `'s'` stuck, `'g'` go, `'w'` wait, `'b'` stopped-for-reader (warm dot in wait), `'d'` done.
 */
export type BoardUnderLetter = 's' | 'g' | 'w' | 'b' | 'd';

/**
 * Uncapped per-state counts of Sessions in a card's subtree today. `b` (stopped for the reader)
 * is its own count and is not in `w`; 等待中 is `w + b`.
 */
export interface BoardUnderCounts {
  s: number;
  g: number;
  b: number;
  w: number;
  d: number;
}

/** Sum of every state in `BoardUnderCounts`. */
export function underCountsTotal(counts: BoardUnderCounts): number {
  return counts.s + counts.g + counts.b + counts.w + counts.d;
}

/**
 * Optional per-state omitted counts when capped by the server. `b` (blocked waits, a cut class of
 * their own since E7) is 0 when the server does not send it; a column's cut is `wait + b`.
 */
export type BoardOmittedByState = Record<BoardPhase, number> & { b: number };

/** Where a Session's title came from: a name someone gave it, or its goal line. */
export type BoardTitleSource = 'deliberate' | 'goal';

export interface BoardBot {
  handle: string;
  name: string;
  sentence: string | null;
}

export interface BoardSession {
  session_id: string;
  /** The Session's title, or null when it has none (views show `sessionDisplayTitle`, never the id). */
  title: string | null;
  /** Where `title` came from; null or absent when unknown. */
  title_source?: BoardTitleSource | null;
  /** Bot handle whose lane this Session belongs to, or null when in no Bot's lane. */
  lane_bot_handle: string | null;
  dispatched_by_session_id?: string | null;
  dispatched_by_title: string | null;
  state: BoardPhase;
  state_source: BoardStateSource;
  state_at: string;
  line: string | null;
  /** When the Session wrote `line`; null when `line` is null or the server does not send it. */
  line_at?: string | null;
  waits_on: string | null;
  /** Stopped for the reader (unanswered `when=blocked` ask AND no Turn running): the ONLY source of the warm dot and first-in-等待中 solid card. */
  blocked: boolean;
  /** Count of open unanswered reply envelopes (`expects === 'reply'` and `answered_at === null`) on this Session; defaults to 0 when absent. */
  asks_open?: number;
  /** Subtree Session states today in display order, capped at `MAX_BOARD_UNDER` (60). */
  under?: BoardUnderLetter[];
  /** True uncapped count of Sessions in this card's subtree today; defaults to 0 when absent. */
  under_total?: number;
  /** Uncapped per-state counts of Sessions in this card's subtree today. */
  under_counts?: BoardUnderCounts;
  /** True when a deeper Session rose to its Bot's lane as its own card (shows 「X 派出」). */
  risen?: boolean;
  /** True for a first-level lead with no Turn today whose descendants ran today (not counted in top-level `total`). */
  synthesized?: boolean;
}

/** Alias kept for compatibility with earlier dispatches-row code. */
export type BoardUnderCode = BoardUnderLetter;

export interface SessionDispatchRow {
  session_id: string;
  /** The Session's title, or null when it has none (views show `sessionDisplayTitle`, never the id). */
  title: string | null;
  /** Where `title` came from; null or absent when unknown. */
  title_source?: BoardTitleSource | null;
  state: BoardPhase;
  state_at: string;
  line: string | null;
  /** When the Session wrote `line`; null when absent. */
  line_at?: string | null;
  asks_open: number;
  blocked: boolean;
  under: BoardUnderLetter[];
  under_total: number;
  under_counts: BoardUnderCounts;
}

export interface SessionDispatchSelf {
  session_id: string;
  /** The Session's title, or null when it has none (views show `sessionDisplayTitle`, never the id). */
  title: string | null;
  /** Where `title` came from; null or absent when unknown. */
  title_source?: BoardTitleSource | null;
  state: BoardPhase;
  state_at: string;
  blocked: boolean;
  line: string | null;
  /** When the Session wrote `line`; null when absent. */
  line_at?: string | null;
  dispatched_by_session_id: string | null;
  dispatched_by_title: string | null;
}

export interface SessionDispatchesResponse {
  /** True when the route returned dispatches; false on 404/403 or `{ enabled: false }`. */
  available: boolean;
  /** False only when the server explicitly returned `{ enabled: false }`. */
  enabled: boolean;
  /** Live snapshot of the queried Session itself (null when absent). */
  self: SessionDispatchSelf | null;
  /** The Session's own self-description line from the dispatches route (null when absent). */
  line: string | null;
  rows: SessionDispatchRow[];
  finished_more: number;
  truncated: boolean;
}

export interface BoardFeedResponse {
  enabled: boolean;
  bots: BoardBot[];
  sessions: BoardSession[];
  /** True uncapped count of Sessions the board covers today when provided by the server (synthesized cards excluded). */
  total?: number;
  /** Count of Sessions omitted by the server cap; defaults to 0 when absent. */
  omitted?: number;
  /** True when the server capped the feed response; defaults to false when absent. */
  truncated?: boolean;
  /** Optional per-state omitted counts when provided by the server. */
  omitted_by_state?: BoardOmittedByState;
}

export class BoardFeedApiError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'BoardFeedApiError';
    this.code = code;
    this.status = status;
  }
}

type RawObject = Record<string, unknown>;

function optionalString(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function isBoardPhase(value: unknown): value is BoardPhase {
  return value === 'stuck' || value === 'go' || value === 'wait' || value === 'done';
}

function isBoardUnderLetter(value: unknown): value is BoardUnderLetter {
  return value === 's' || value === 'g' || value === 'w' || value === 'b' || value === 'd';
}

function normalizeTitleSource(value: unknown): BoardTitleSource | null {
  return value === 'deliberate' || value === 'goal' ? value : null;
}

function normalizeStateSource(value: unknown): BoardStateSource {
  return value === 'digest' ? 'digest' : 'system';
}

function nonNegativeInt(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return 0;
  return Math.floor(value);
}

function optionalNonNegativeInt(value: unknown): number | undefined {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) return undefined;
  return Math.floor(value);
}

/** Count `under` state letters into `{ s, g, b, w, d }` (`'b'` is its own count, not in `w`). */
export function countUnderLetters(under: readonly BoardUnderLetter[]): BoardUnderCounts {
  const counts: BoardUnderCounts = { s: 0, g: 0, b: 0, w: 0, d: 0 };
  for (const letter of under) counts[letter] += 1;
  return counts;
}

export function normalizeUnderCounts(
  raw: unknown,
  derived: BoardUnderCounts,
): BoardUnderCounts {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ...derived };
  }
  const obj = raw as RawObject;
  const has = (key: keyof BoardUnderCounts): boolean =>
    typeof obj[key] === 'number' && Number.isFinite(obj[key]);
  const pick = (key: keyof BoardUnderCounts): number =>
    has(key) ? nonNegativeInt(obj[key]) : derived[key];
  let b = pick('b');
  let w = has('w') ? nonNegativeInt(obj.w) : derived.w;
  if (has('w') && !has('b')) {
    // Before E7 an explicit `w` counted the stopped Sessions too: take them out of it.
    b = Math.min(derived.b, w);
    w -= b;
  }
  return {
    s: pick('s'),
    g: pick('g'),
    b,
    w,
    d: pick('d'),
  };
}

function normalizeOmittedByState(raw: unknown): BoardOmittedByState | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const obj = raw as RawObject;
  const hasAny = [...BOARD_PHASES, 'b'].some(
    (key) => typeof obj[key] === 'number' && Number.isFinite(obj[key]),
  );
  if (!hasAny) return undefined;
  return {
    stuck: nonNegativeInt(obj.stuck),
    go: nonNegativeInt(obj.go),
    wait: nonNegativeInt(obj.wait),
    done: nonNegativeInt(obj.done),
    b: nonNegativeInt(obj.b),
  };
}
export function normalizeBoardBot(raw: unknown): BoardBot | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as RawObject;
  const handle = optionalString(obj.handle);
  if (!handle) return null;
  const name = optionalString(obj.name) ?? handle;
  return {
    handle,
    name,
    sentence: optionalString(obj.sentence),
  };
}

export function normalizeBoardSession(raw: unknown): BoardSession | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as RawObject;
  const sessionId = optionalString(obj.session_id);
  const laneBotHandle = optionalString(obj.lane_bot_handle);
  if (!sessionId || !isBoardPhase(obj.state)) return null;

  const dispatchedBySessionId = optionalString(obj.dispatched_by_session_id);
  const rawUnder: BoardUnderLetter[] = [];
  if (Array.isArray(obj.under)) {
    for (const entry of obj.under) {
      if (isBoardUnderLetter(entry)) rawUnder.push(entry);
    }
  }
  const under = rawUnder.length > MAX_BOARD_UNDER ? rawUnder.slice(0, MAX_BOARD_UNDER) : rawUnder;
  const derivedCounts = countUnderLetters(rawUnder);
  const underCounts = normalizeUnderCounts(obj.under_counts, derivedCounts);
  const countsSum = underCountsTotal(underCounts);
  const explicitTotal = optionalNonNegativeInt(obj.under_total);
  const underTotal =
    explicitTotal !== undefined
      ? Math.max(explicitTotal, under.length)
      : Math.max(countsSum, under.length);

  return {
    session_id: sessionId,
    title: optionalString(obj.title),
    title_source: normalizeTitleSource(obj.title_source),
    lane_bot_handle: laneBotHandle,
    ...(dispatchedBySessionId ? { dispatched_by_session_id: dispatchedBySessionId } : {}),
    dispatched_by_title: optionalString(obj.dispatched_by_title),
    state: obj.state,
    state_source: normalizeStateSource(obj.state_source),
    state_at: optionalString(obj.state_at) ?? '',
    line: optionalString(obj.line),
    line_at: optionalString(obj.line_at),
    waits_on: optionalString(obj.waits_on),
    blocked: obj.blocked === true,
    asks_open: nonNegativeInt(obj.asks_open),
    under,
    under_total: underTotal,
    under_counts: underCounts,
    risen: obj.risen === true,
    synthesized: obj.synthesized === true,
  };
}

export function normalizeSessionDispatchSelf(raw: unknown): SessionDispatchSelf | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as RawObject;
  const sessionId = optionalString(obj.session_id);
  if (!sessionId || !isBoardPhase(obj.state)) return null;
  return {
    session_id: sessionId,
    title: optionalString(obj.title),
    title_source: normalizeTitleSource(obj.title_source),
    state: obj.state,
    state_at: optionalString(obj.state_at) ?? '',
    blocked: obj.blocked === true,
    line: optionalString(obj.line),
    line_at: optionalString(obj.line_at),
    dispatched_by_session_id: optionalString(obj.dispatched_by_session_id),
    dispatched_by_title: optionalString(obj.dispatched_by_title),
  };
}

export function normalizeSessionDispatchRow(raw: unknown): SessionDispatchRow | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as RawObject;
  const sessionId = optionalString(obj.session_id);
  if (!sessionId || !isBoardPhase(obj.state)) return null;
  const rawUnder: BoardUnderLetter[] = [];
  if (Array.isArray(obj.under)) {
    for (const entry of obj.under) {
      if (isBoardUnderLetter(entry)) rawUnder.push(entry);
    }
  }
  const under = rawUnder.length > MAX_BOARD_UNDER ? rawUnder.slice(0, MAX_BOARD_UNDER) : rawUnder;
  const derivedCounts = countUnderLetters(rawUnder);
  const underCounts = normalizeUnderCounts(obj.under_counts, derivedCounts);
  const countsSum = underCountsTotal(underCounts);
  const explicitTotal = optionalNonNegativeInt(obj.under_total);
  const underTotal =
    explicitTotal !== undefined
      ? Math.max(explicitTotal, under.length)
      : Math.max(countsSum, under.length);

  return {
    session_id: sessionId,
    title: optionalString(obj.title),
    title_source: normalizeTitleSource(obj.title_source),
    state: obj.state,
    state_at: optionalString(obj.state_at) ?? '',
    line: optionalString(obj.line),
    line_at: optionalString(obj.line_at),
    asks_open: nonNegativeInt(obj.asks_open),
    blocked: obj.blocked === true,
    under,
    under_total: underTotal,
    under_counts: underCounts,
  };
}

function extractErrorCode(payload: RawObject | null, status: number): string {
  if (typeof payload?.code === 'string' && payload.code) return payload.code;
  if (typeof payload?.error === 'string' && payload.error) return payload.error;
  if (payload?.error && typeof payload.error === 'object') {
    const nested = (payload.error as RawObject).code;
    if (typeof nested === 'string' && nested) return nested;
  }
  return `http_${status}`;
}

export const boardFeedApi = {
  /**
   * Read the live board feed. Treats HTTP 404, HTTP 403, or `{ enabled: false }` as feature off;
   * treats a missing `enabled` field as on when both `bots` and `sessions` arrays arrive.
   */
  get: async (signal?: AbortSignal): Promise<BoardFeedResponse> => {
    const response = await apiFetch(BOARD_PATH, { signal });
    if (response.status === 404 || response.status === 403) {
      return { enabled: false, bots: [], sessions: [], omitted: 0, truncated: false };
    }
    const payload = (await response.json().catch(() => null)) as RawObject | null;
    if (!response.ok) {
      throw new BoardFeedApiError(extractErrorCode(payload, response.status), response.status);
    }
    if (!payload || payload.enabled === false) {
      return { enabled: false, bots: [], sessions: [], omitted: 0, truncated: false };
    }
    if (!Array.isArray(payload.bots) || !Array.isArray(payload.sessions)) {
      return { enabled: false, bots: [], sessions: [], omitted: 0, truncated: false };
    }
    const bots: BoardBot[] = [];
    for (const item of payload.bots) {
      const normalized = normalizeBoardBot(item);
      if (normalized) bots.push(normalized);
    }
    const sessions: BoardSession[] = [];
    for (const item of payload.sessions) {
      const normalized = normalizeBoardSession(item);
      if (normalized) sessions.push(normalized);
    }
    const total = optionalNonNegativeInt(payload.total);
    const omitted = nonNegativeInt(payload.omitted);
    const truncated = payload.truncated === true;
    const omittedByState = normalizeOmittedByState(payload.omitted_by_state);
    return {
      enabled: true,
      bots,
      sessions,
      ...(total !== undefined ? { total } : {}),
      omitted,
      truncated,
      ...(omittedByState ? { omitted_by_state: omittedByState } : {}),
    };
  },
};

const UNAVAILABLE_DISPATCHES: SessionDispatchesResponse = {
  available: false,
  enabled: true,
  self: null,
  line: null,
  rows: [],
  finished_more: 0,
  truncated: false,
};

const DISABLED_DISPATCHES: SessionDispatchesResponse = {
  available: false,
  enabled: false,
  self: null,
  line: null,
  rows: [],
  finished_more: 0,
  truncated: false,
};

export const sessionDispatchesApi = {
  /**
   * Read the Sessions started today by `sessionId` (`GET /api/board/sessions/<session_id>/dispatches`).
   * - HTTP 404 / 403 -> `{ available: false, enabled: true, rows: [], ... }` (panel shows words + 「去它的对话」 only).
   * - HTTP 200 `{ enabled: false }` -> `{ available: false, enabled: false, rows: [], ... }`.
   * - Other non-OK statuses throw `BoardFeedApiError` so callers preserve their last snapshot.
   */
  get: async (sessionId: string, signal?: AbortSignal): Promise<SessionDispatchesResponse> => {
    const response = await apiFetch(sessionDispatchesPath(sessionId), { signal });
    if (response.status === 404 || response.status === 403) {
      return UNAVAILABLE_DISPATCHES;
    }
    const payload = (await response.json().catch(() => null)) as RawObject | null;
    if (!response.ok) {
      throw new BoardFeedApiError(extractErrorCode(payload, response.status), response.status);
    }
    if (!payload || payload.enabled === false) {
      return DISABLED_DISPATCHES;
    }
    if (!Array.isArray(payload.rows)) {
      return UNAVAILABLE_DISPATCHES;
    }
    const rows: SessionDispatchRow[] = [];
    for (const item of payload.rows) {
      const normalized = normalizeSessionDispatchRow(item);
      if (normalized) rows.push(normalized);
    }
    const self = normalizeSessionDispatchSelf(payload.self);
    return {
      available: true,
      enabled: true,
      self,
      line: optionalString(payload.line) ?? self?.line ?? null,
      rows,
      finished_more: nonNegativeInt(payload.finished_more),
      truncated: payload.truncated === true,
    };
  },
};
