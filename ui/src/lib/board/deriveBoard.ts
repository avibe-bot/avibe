// Pure view-model derivation for 现场's opened four-column board (`Board` and `BoardPhone`).
// Keeps column grouping, in-column ordering (warm/stopped first, then open-ask, then rest),
// quiet-column folding (at most 5 per lane on desktop), and phone first-column selection
// deterministic and testable without React or DOM.
import type { BotAvatar } from '@/lib/bots';

import { BOARD_PHASES, type BoardBot, type BoardPhase, type BoardSession } from './boardFeed';
import { askCounts, listed, open } from './groupAsks';
import type { EnvelopeRow } from './types';

/** Maximum cards shown per lane in a quiet column (`wait`, `done`) on desktop before 「还有 N」. */
export const DEFAULT_QUIET_FOLD = 5;

const QUIET_PHASE_SET: ReadonlySet<BoardPhase> = new Set<BoardPhase>(['wait', 'done']);

export function isQuietPhase(phase: BoardPhase): boolean {
  return QUIET_PHASE_SET.has(phase);
}

/**
 * Single source of truth for desktop quiet-column folding (`wait`, `done`):
 * slices at most `fold` (default 5) cards per lane and returns the overflow count for 「还有 N」.
 * Active columns (`stuck`, `go`) never fold.
 */
export function foldBoardColumn(
  sessions: readonly BoardCard[],
  phase: BoardPhase,
  fold: number = DEFAULT_QUIET_FOLD,
): { shown: BoardCard[]; overflowCount: number } {
  if (!isQuietPhase(phase)) {
    return { shown: sessions as BoardCard[], overflowCount: 0 };
  }
  const effectiveFold = Math.max(0, Math.floor(fold));
  const shown = sessions.slice(0, effectiveFold);
  return { shown, overflowCount: sessions.length - shown.length };
}

/**
 * Phone opening column rule (docs/plans/2026-12-20-live-board.md §4.3):
 * land on the first column in `stuck -> go -> wait -> done` that has cards,
 * falling back to `stuck` when all columns are empty.
 */
export function firstNonEmptyPhase(counts: Record<BoardPhase, number>): BoardPhase {
  return BOARD_PHASES.find((phase) => counts[phase] > 0) ?? BOARD_PHASES[0];
}

export interface BoardCard {
  id: string;
  title: string;
  phase: BoardPhase;
  /** One-line self-description; null when absent (e.g. non-Vibey Sessions render title alone). */
  line: string | null;
  /** Whom or what the Session is stuck on or waiting for; null when absent. */
  waitsOn: string | null;
  /** ISO timestamp of the Session's current state (empty string if omitted by feed). */
  stateAt: string;
  /** Dispatching Session's title when another Session dispatched this one; null otherwise. */
  parent: string | null;
  /** True strictly when `session.blocked === true` on the board feed (renders the flat warm dot and solid card). */
  hold: boolean;
  /** True when `hold` is true, `session.asks_open > 0`, or this Session has an open unanswered reply ask (renders 「找你」 on full or dense cards). */
  hasAsk: boolean;
}

export interface BoardLaneColumn {
  phase: BoardPhase;
  quiet: boolean;
  /** All Sessions in this lane and column, ordered: stopped (`hold`) first, then `hasAsk`, then rest. */
  sessions: BoardCard[];
  /** Desktop slice (`sessions.slice(0, fold)` when quiet, else all `sessions`). */
  shown: BoardCard[];
  /** Count folded into 「还有 N」 on desktop (`sessions.length - shown.length`). */
  overflowCount: number;
}

export interface BoardLane {
  /** Bot handle, or `null` reserved for a future non-Bot lane (not emitted yet; see #5903). */
  bot: string | null;
  /** Stable React/DOM key for pairing (`bot` handle when present). */
  key: string;
  name: string;
  sentence: string | null;
  avatar: BotAvatar | null;
  /** Count of this Bot's asks still wanting a reply (`expects === 'reply'`, not answered). */
  askCount: number;
  columns: Record<BoardPhase, BoardLaneColumn>;
}

export interface BoardViewModel {
  lanes: BoardLane[];
  /** Total Sessions in each column across all rendered lanes. */
  counts: Record<BoardPhase, number>;
  /** Number of Bot lanes (`lanes.filter((lane) => lane.bot !== null).length`). */
  botCount: number;
  /** Total Sessions across all rendered lanes. */
  totalSessions: number;
  /** First column with at least one Session (phone landing & reset target). */
  firstNonEmptyPhase: BoardPhase;
  /** False when there are no Bots, or neither Sessions nor asks (matches `deriveGlance.visible`). */
  visible: boolean;
}

export interface DeriveBoardInput {
  bots: readonly BoardBot[];
  sessions: readonly BoardSession[];
  asks: readonly EnvelopeRow[];
  avatarFor?: (handle: string) => BotAvatar | null;
  nameFor?: (handle: string, fallback: string) => string;
  /** Desktop quiet-column cap per lane (defaults to `DEFAULT_QUIET_FOLD` = 5). */
  fold?: number;
}

function trimOrNull(value: string | null | undefined): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

/**
 * Derive the four-column board view model from `GET /api/board` and `GET /api/inbox/envelopes`.
 *
 * Invariants:
 * - Warm dot (`hold`) and solid first-in-等待中 card come strictly from `session.blocked`, never inferred from `asks` or `asks_open`.
 * - 「找你」 (`hasAsk`) shows when `session.blocked`, `session.asks_open > 0`, or an unanswered open reply envelope in `asks` matches the Session.
 * - A Session's column is always its own `session.state` (`stuck | go | wait | done`).
 * - Inside every column, stopped Sessions (`hold`) come first, then Sessions with an open
 *   reply ask (`hasAsk`), then the rest (stable within each bucket).
 * - Quiet columns (`wait`, `done`) fold to at most `fold` (default 5) cards per lane on desktop;
 *   active columns (`stuck`, `go`) never fold; phone renders the full `sessions` list.
 * - Sessions whose `lane_bot_handle` does not match any Bot in `bots` are omitted (no fallback lane).
 */
export function deriveBoard({
  bots,
  sessions,
  asks,
  avatarFor,
  nameFor,
  fold = DEFAULT_QUIET_FOLD,
}: DeriveBoardInput): BoardViewModel {
  const openAskSessionIds = new Set<string>();
  for (const row of open(asks)) {
    openAskSessionIds.add(row.session_id);
  }

  const sessionsByBot = new Map<string, BoardSession[]>();
  for (const session of sessions) {
    if (!session.lane_bot_handle) continue;
    const list = sessionsByBot.get(session.lane_bot_handle);
    if (list) list.push(session);
    else sessionsByBot.set(session.lane_bot_handle, [session]);
  }

  const counts: Record<BoardPhase, number> = {
    stuck: 0,
    go: 0,
    wait: 0,
    done: 0,
  };

  const lanes: BoardLane[] = bots.map((bot) => {
    const botSessions = sessionsByBot.get(bot.handle) ?? [];
    const columns = {} as Record<BoardPhase, BoardLaneColumn>;

    for (const phase of BOARD_PHASES) {
      const quiet = isQuietPhase(phase);
      const cards: BoardCard[] = botSessions
        .filter((session) => session.state === phase)
        .map((session, index) => {
          const hold = session.blocked === true;
          const hasAsk =
            hold ||
            (session.asks_open ?? 0) > 0 ||
            openAskSessionIds.has(session.session_id);
          return {
            index,
            card: {
              id: session.session_id,
              title: session.title,
              phase,
              line: trimOrNull(session.line),
              waitsOn: trimOrNull(session.waits_on),
              stateAt: session.state_at,
              parent: trimOrNull(session.dispatched_by_title),
              hold,
              hasAsk,
            },
          };
        })
        .sort(
          (a, b) =>
            Number(b.card.hold) - Number(a.card.hold) ||
            Number(b.card.hasAsk) - Number(a.card.hasAsk) ||
            a.index - b.index,
        )
        .map(({ card }) => card);

      const { shown, overflowCount } = foldBoardColumn(cards, phase, fold);
      counts[phase] += cards.length;

      columns[phase] = {
        phase,
        quiet,
        sessions: cards,
        shown,
        overflowCount,
      };
    }

    const botAsks = listed(asks, bot.handle);
    const askCount = askCounts(botAsks).reply;

    return {
      bot: bot.handle,
      key: bot.handle,
      name: nameFor ? nameFor(bot.handle, bot.name) : bot.name,
      sentence: trimOrNull(bot.sentence),
      avatar: avatarFor ? avatarFor(bot.handle) : null,
      askCount,
      columns,
    };
  });

  const totalSessions = counts.stuck + counts.go + counts.wait + counts.done;
  const botCount = lanes.filter((lane) => lane.bot !== null).length;
  const visible = bots.length > 0 && (totalSessions > 0 || asks.length > 0);

  return {
    lanes,
    counts,
    botCount,
    totalSessions,
    firstNonEmptyPhase: firstNonEmptyPhase(counts),
    visible,
  };
}
