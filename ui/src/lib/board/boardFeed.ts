// Client and wire types for the 现场 board feed (`GET /api/board`, E4, behind `session-whiteboard`).
// Kept in one module so any server field rename is a one-file change.
// Intentionally free of i18n keys so data modules stay surface-agnostic.
import { apiFetch } from '@/lib/apiFetch';

export const BOARD_PATH = '/api/board';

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

export interface BoardBot {
  handle: string;
  name: string;
  sentence: string | null;
}

export interface BoardSession {
  session_id: string;
  title: string;
  /** Bot handle whose lane this Session belongs to, or null when in no Bot's lane. */
  lane_bot_handle: string | null;
  dispatched_by_title: string | null;
  state: BoardPhase;
  state_source: BoardStateSource;
  state_at: string;
  line: string | null;
  waits_on: string | null;
  /** Stopped for the reader (unanswered `when=blocked` ask AND no Turn running): the ONLY source of the warm dot and first-in-等待中 solid card. */
  blocked: boolean;
  /** Count of open unanswered reply envelopes (`expects === 'reply'` and `answered_at === null`) on this Session; defaults to 0 when absent. */
  asks_open?: number;
}

export interface BoardFeedResponse {
  enabled: boolean;
  bots: BoardBot[];
  sessions: BoardSession[];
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

function normalizeStateSource(value: unknown): BoardStateSource {
  return value === 'digest' ? 'digest' : 'system';
}

function nonNegativeInt(value: unknown): number {
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return 0;
  return Math.floor(value);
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

  return {
    session_id: sessionId,
    title: optionalString(obj.title) ?? sessionId,
    lane_bot_handle: laneBotHandle,
    dispatched_by_title: optionalString(obj.dispatched_by_title),
    state: obj.state,
    state_source: normalizeStateSource(obj.state_source),
    state_at: optionalString(obj.state_at) ?? '',
    line: optionalString(obj.line),
    waits_on: optionalString(obj.waits_on),
    blocked: obj.blocked === true,
    asks_open: nonNegativeInt(obj.asks_open),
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
      return { enabled: false, bots: [], sessions: [] };
    }
    const payload = (await response.json().catch(() => null)) as RawObject | null;
    if (!response.ok) {
      throw new BoardFeedApiError(extractErrorCode(payload, response.status), response.status);
    }
    if (!payload || payload.enabled === false) {
      return { enabled: false, bots: [], sessions: [] };
    }
    if (!Array.isArray(payload.bots) || !Array.isArray(payload.sessions)) {
      return { enabled: false, bots: [], sessions: [] };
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
    return {
      enabled: true,
      bots,
      sessions,
    };
  },
};
