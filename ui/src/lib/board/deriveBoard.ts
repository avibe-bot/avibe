// Pure view-model derivation for 现场's opened four-column board (`Board` and `BoardPhone`).
// Keeps column grouping, in-column ordering (stopped, open ask, the cards others hang under, then
// the rest; latest change first inside each group),
// per-column folding (at most 5 per lane in every column on both desktop and phone, never hiding
// stopped or unanswered-ask cards), and phone first-column selection deterministic and testable.
import { BOT_SESSION_ID_PREFIX, type BotAvatar } from '@/lib/bots';

import {
  BOARD_PHASES,
  OTHER_SESSIONS_LANE_KEY,
  countUnderLetters,
  underCountsTotal,
  type BoardBot,
  type BoardOmittedByState,
  type BoardPhase,
  type BoardSession,
  type BoardUnderCounts,
  type BoardUnderLetter,
} from './boardFeed';
import { askCounts, listed, open } from './groupAsks';
import type { EnvelopeRow } from './types';

/** Maximum cards shown per lane in every column (`stuck`, `go`, `wait`, `done`) before 「还有 N」. */
export const DEFAULT_BOARD_FOLD = 5;
/** Backwards-compatible alias for `DEFAULT_BOARD_FOLD`. */
export const DEFAULT_QUIET_FOLD = DEFAULT_BOARD_FOLD;

const QUIET_PHASE_SET: ReadonlySet<BoardPhase> = new Set<BoardPhase>(['wait', 'done']);

export function isQuietPhase(phase: BoardPhase): boolean {
  return QUIET_PHASE_SET.has(phase);
}

/**
 * Single source of truth for per-lane column folding across all four columns (`stuck`, `go`, `wait`, `done`),
 * on both desktop and phone (plan §4.11):
 * shows up to `fold` (default 5) cards per lane and returns the hidden count for 「还有 N」.
 * Cards stopped for the reader (`hold`) or with an unanswered ask (`hasAsk`) are never hidden,
 * even when more than `fold` such cards exist in one column.
 */
export function foldBoardColumn(
  sessions: readonly BoardCard[],
  _phase: BoardPhase,
  fold: number = DEFAULT_BOARD_FOLD,
): { shown: BoardCard[]; overflowCount: number } {
  const effectiveFold = Math.max(0, Math.floor(fold));
  if (sessions.length <= effectiveFold) {
    return { shown: sessions as BoardCard[], overflowCount: 0 };
  }
  const baseShown = sessions.slice(0, effectiveFold);
  const extraPinned = sessions
    .slice(effectiveFold)
    .filter((card) => card.hold || card.hasAsk);
  const shown = extraPinned.length === 0 ? baseShown : [...baseShown, ...extraPinned];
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

/** Localized words for a Session with no title of its own (views pass them; data stays i18n-free). */
export interface SessionTitleWords {
  /** The words around the name in 「X 派出」 / "from X", split from the catalog's template. */
  from: { before: string; after: string };
  /** The shipped word for an untitled Session. */
  untitled: string;
}

/**
 * 「X 派出」 in its parts, so a view can cut the name alone and keep the words around it standing
 * (`before` + `who` + `after` is the whole phrase).
 */
export interface FromPhrase {
  before: string;
  who: string;
  after: string;
}

export function fromPhrase(who: string, words: SessionTitleWords): FromPhrase {
  return { before: words.from.before, who, after: words.from.after };
}

export function fromPhraseText(phrase: FromPhrase): string {
  return `${phrase.before}${phrase.who}${phrase.after}`;
}

/**
 * The one place a Session's display title is decided: its own title (a deliberate name or its
 * goal line), else 「X 派出」 by its dispatcher, else the untitled word; never its id.
 * `from` is set when the title is 「X 派出」: views draw it on one line with only X cut, and a
 * risen card does not repeat it as its second line.
 * Without `words` (data-only callers) an absent title is the empty string.
 */
export function sessionDisplayTitle(
  title: string | null | undefined,
  dispatcherTitle: string | null | undefined,
  words?: SessionTitleWords,
): { title: string; from: FromPhrase | null } {
  const own = trimOrNull(title);
  if (own) return { title: own, from: null };
  if (!words) return { title: '', from: null };
  const who = trimOrNull(dispatcherTitle);
  if (who) {
    const from = fromPhrase(who, words);
    return { title: fromPhraseText(from), from };
  }
  return { title: words.untitled, from: null };
}

export interface BoardCard {
  id: string;
  /** Display title from `sessionDisplayTitle`. */
  title: string;
  /** Set when `title` is 「X 派出」 (no title of its own): drawn on one line, X cut; no second 「X 派出」. */
  titleFrom?: FromPhrase | null;
  phase: BoardPhase;
  /** One-line self-description; null when absent (e.g. non-Vibey Sessions render title alone). */
  line: string | null;
  /** When the Session wrote `line`; null when absent. */
  lineAt?: string | null;
  /** Whom or what the Session is stuck on or waiting for; null when absent. */
  waitsOn: string | null;
  /** ISO timestamp of the Session's current state (empty string if omitted by feed). */
  stateAt: string;
  /** Dispatching Session's id when known from the feed; null otherwise. */
  parentId?: string | null;
  /** Dispatching Session's title when another Session dispatched this one; null otherwise. */
  parent: string | null;
  /** True when a deeper Session rose to its Bot's lane as a card of its own (renders 「X 派出」). */
  risen?: boolean;
  /** Subtree Session states today in display order, capped at 60. */
  under?: readonly BoardUnderLetter[];
  /** True uncapped count of Sessions in this card's subtree today. */
  underTotal?: number;
  /** Uncapped per-state counts of Sessions in this card's subtree today. */
  underCounts?: BoardUnderCounts;
  /** True for a first-level lead with no Turn today whose descendants ran today. */
  synthesized?: boolean;
  /** True strictly when `session.blocked === true` on the board feed (renders the flat warm dot and solid card). */
  hold: boolean;
  /** True when `hold` is true, `session.asks_open > 0`, or this Session has an open unanswered reply ask (renders 「找你」 on full or dense cards). */
  hasAsk: boolean;
}

export interface BoardLaneColumn {
  phase: BoardPhase;
  quiet: boolean;
  /** All Sessions in this lane and column, in `orderColumnCards` order. */
  sessions: BoardCard[];
  /** Folded slice (up to `fold` cards, always retaining every `hold`/`hasAsk` card). */
  shown: BoardCard[];
  /** Count folded into 「还有 N」 (`sessions.length - shown.length`). */
  overflowCount: number;
}

export interface BoardLane {
  /** Bot handle, or `null` for 「其他会话」 (Sessions in no Bot's lane). */
  bot: string | null;
  /** Stable React/DOM key for pairing (`bot` handle, or `OTHER_SESSIONS_LANE_KEY`). */
  key: string;
  name: string;
  sentence: string | null;
  avatar: BotAvatar | null;
  /** Count of this lane's asks still wanting a reply (`expects === 'reply'`, not answered). */
  askCount: number;
  /** True when the ask read was truncated, so `askCount` renders with a trailing `+`. */
  asksTruncated: boolean;
  columns: Record<BoardPhase, BoardLaneColumn>;
}

export interface BoardViewModel {
  lanes: BoardLane[];
  /** Cards in each column across all rendered lanes. */
  counts: Record<BoardPhase, number>;
  /** Columns the feed left cards out of (`omitted_by_state`): their head count carries a plus. */
  countsCut: Record<BoardPhase, boolean>;
  /** Number of Bot lanes (`lanes.filter((lane) => lane.bot !== null).length`). */
  botCount: number;
  /** Cards across all rendered lanes: the sum of the four column heads. */
  totalSessions: number;
  /** True when the feed left cards out (`omitted > 0`): the title's count carries a plus. */
  totalCut: boolean;
  /** First column with at least one Session (phone landing & reset target). */
  firstNonEmptyPhase: BoardPhase;
  /** True when the ask read was truncated, so lane ask counts render as `N+`. */
  asksTruncated: boolean;
  /** False when there are neither Sessions nor listed asks in any rendered lane (matches `deriveGlance.visible`). */
  visible: boolean;
}

export interface DeriveBoardInput {
  bots: readonly BoardBot[];
  sessions: readonly BoardSession[];
  asks: readonly EnvelopeRow[];
  /** True when `GET /api/inbox/envelopes` reported `truncated: true`. */
  asksTruncated?: boolean;
  /** Cards the feed left out (`omitted`); a positive value puts a plus on the title's count. */
  omitted?: number;
  /** Per-column cards the feed left out (`omitted_by_state`); a positive value puts a plus on that head. */
  omittedByState?: BoardOmittedByState;
  /** A Bot's own permanent Session id (`ses_<handle>` when absent or unknown). */
  botSessionIdFor?: (handle: string) => string | null;
  avatarFor?: (handle: string) => BotAvatar | null;
  nameFor?: (handle: string, fallback: string) => string;
  /** Words for untitled Sessions (`sessionDisplayTitle`); without them an absent title is empty. */
  titleWords?: SessionTitleWords;
  /** Localized display name for the 「其他会话」 lane (optional; views fall back to `t('live.asks.others')`). */
  otherName?: string;
  /** Keep an otherwise-empty 「其他会话」 lane mounted while its 找你 list stays open (e.g. for Undo). */
  keepOtherLane?: boolean;
  /** Per-lane column card cap before 「还有 N」 (defaults to `DEFAULT_BOARD_FOLD` = 5). */
  fold?: number;
}

function trimOrNull(value: string | null | undefined): string | null {
  if (typeof value !== 'string') return null;
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function stateAtMs(card: BoardCard): number {
  const ms = Date.parse(card.stateAt);
  return Number.isFinite(ms) ? ms : Number.NEGATIVE_INFINITY;
}

/**
 * Order inside one column of one lane: stopped for the reader; with an open ask; the cards
 * others hang under (the Bot's own Session first, then cards with a dot row); then the rest.
 * Inside each group the latest change comes first, so the fold (five) hides leaves first.
 */
export function orderColumnCards(
  cards: readonly BoardCard[],
  botSessionId: string | null = null,
): BoardCard[] {
  const rank = (card: BoardCard): number => {
    if (card.hold) return 0;
    if (card.hasAsk) return 1;
    if (botSessionId !== null && card.id === botSessionId) return 2;
    if ((card.underTotal ?? card.under?.length ?? 0) > 0) return 3;
    return 4;
  };
  return cards
    .map((card, index) => ({ card, index, rank: rank(card), at: stateAtMs(card) }))
    .sort((a, b) => a.rank - b.rank || b.at - a.at || a.index - b.index)
    .map(({ card }) => card);
}

function buildLaneColumns(
  laneSessions: readonly BoardSession[],
  openAskSessionIds: ReadonlySet<string>,
  fold: number,
  counts: Record<BoardPhase, number>,
  botSessionId: string | null,
  titleWords: SessionTitleWords | undefined,
): Record<BoardPhase, BoardLaneColumn> {
  const columns = {} as Record<BoardPhase, BoardLaneColumn>;

  for (const phase of BOARD_PHASES) {
    const quiet = isQuietPhase(phase);
    const cards: BoardCard[] = laneSessions
      .filter((session) => session.state === phase)
      .map((session) => {
        const hold = session.blocked === true;
        const hasAsk =
          hold ||
          (session.asks_open ?? 0) > 0 ||
          openAskSessionIds.has(session.session_id);
        const under = session.under ?? [];
        const underCounts = session.under_counts ?? countUnderLetters(under);
        const countsSum = underCountsTotal(underCounts);
        const underTotal =
          typeof session.under_total === 'number' &&
          Number.isFinite(session.under_total) &&
          session.under_total >= 0
            ? Math.max(Math.floor(session.under_total), under.length)
            : Math.max(countsSum, under.length);
        const parent = trimOrNull(session.dispatched_by_title);
        const { title, from: titleFrom } = sessionDisplayTitle(session.title, parent, titleWords);
        return {
          id: session.session_id,
          title,
          titleFrom,
          phase,
          line: trimOrNull(session.line),
          lineAt: trimOrNull(session.line_at),
          waitsOn: trimOrNull(session.waits_on),
          stateAt: session.state_at,
          parentId: trimOrNull(session.dispatched_by_session_id),
          parent,
          risen: session.risen === true,
          under,
          underTotal,
          underCounts,
          synthesized: session.synthesized === true,
          hold,
          hasAsk,
        };
      });
    const ordered = orderColumnCards(cards, botSessionId);

    const { shown, overflowCount } = foldBoardColumn(ordered, phase, fold);
    counts[phase] += ordered.length;

    columns[phase] = {
      phase,
      quiet,
      sessions: ordered,
      shown,
      overflowCount,
    };
  }

  return columns;
}

/**
 * Derive the four-column board view model from `GET /api/board` and `GET /api/inbox/envelopes`.
 *
 * Invariants:
 * - Warm dot (`hold`) and solid first-in-等待中 card come strictly from `session.blocked`, never inferred from `asks` or `asks_open`.
 * - 「找你」 (`hasAsk`) shows when `session.blocked`, `session.asks_open > 0`, or an unanswered open reply envelope in `asks` matches the Session.
 * - A Session's column is always its own `session.state` (`stuck | go | wait | done`).
 * - Inside every column the order is `orderColumnCards`: stopped (`hold`), open ask (`hasAsk`),
 *   the Bot's own Session, cards with a dot row, then the rest; latest change first in each group.
 * - Every column (`stuck`, `go`, `wait`, `done`) folds to at most `fold` (default 5) cards per lane
 *   on both desktop and phone, never hiding stopped (`hold`) or unanswered-ask (`hasAsk`) cards;
 *   column head counts, Strip dots, and summary dots always count all `sessions`; the title's
 *   count is the sum of the column heads, with a plus where the feed left cards out.
 * - Sessions with `lane_bot_handle === null` (and null-lane asks) form one last lane, 「其他会话」,
 *   omitted whenever it has neither Sessions nor listed asks (unless `keepOtherLane` is true).
 * - Sessions whose non-null `lane_bot_handle` does not match any Bot in `bots` are omitted.
 */
export function deriveBoard({
  bots,
  sessions,
  asks,
  asksTruncated = false,
  omitted = 0,
  omittedByState,
  titleWords,
  botSessionIdFor,
  avatarFor,
  nameFor,
  otherName,
  keepOtherLane = false,
  fold = DEFAULT_QUIET_FOLD,
}: DeriveBoardInput): BoardViewModel {
  const openAskSessionIds = new Set<string>();
  for (const row of open(asks)) {
    openAskSessionIds.add(row.session_id);
  }

  const botHandles = new Set(bots.map((bot) => bot.handle));
  const sessionsByBot = new Map<string, BoardSession[]>();
  const otherSessions: BoardSession[] = [];
  for (const session of sessions) {
    if (session.lane_bot_handle === null) {
      otherSessions.push(session);
      continue;
    }
    if (!botHandles.has(session.lane_bot_handle)) continue;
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

  let listedAskTotal = 0;

  const lanes: BoardLane[] = bots.map((bot) => {
    const botSessions = sessionsByBot.get(bot.handle) ?? [];
    const botSessionId = botSessionIdFor?.(bot.handle) ?? `${BOT_SESSION_ID_PREFIX}${bot.handle}`;
    const columns = buildLaneColumns(
      botSessions,
      openAskSessionIds,
      fold,
      counts,
      botSessionId,
      titleWords,
    );
    const botAsks = listed(asks, bot.handle);
    listedAskTotal += botAsks.length;
    const botAskCounts = askCounts(botAsks, asksTruncated);

    return {
      bot: bot.handle,
      key: bot.handle,
      name: nameFor ? nameFor(bot.handle, bot.name) : bot.name,
      sentence: trimOrNull(bot.sentence),
      avatar: avatarFor ? avatarFor(bot.handle) : null,
      askCount: botAskCounts.reply,
      asksTruncated: botAskCounts.truncated,
      columns,
    };
  });

  const otherAsks = listed(asks, null);
  if (otherSessions.length > 0 || otherAsks.length > 0 || keepOtherLane) {
    listedAskTotal += otherAsks.length;
    const otherAskCounts = askCounts(otherAsks, asksTruncated);
    lanes.push({
      bot: null,
      key: OTHER_SESSIONS_LANE_KEY,
      name: trimOrNull(otherName) ?? '',
      sentence: null,
      avatar: null,
      askCount: otherAskCounts.reply,
      asksTruncated: otherAskCounts.truncated,
      columns: buildLaneColumns(otherSessions, openAskSessionIds, fold, counts, null, titleWords),
    });
  }

  const renderedSessions = counts.stuck + counts.go + counts.wait + counts.done;
  const countsCut = {} as Record<BoardPhase, boolean>;
  for (const phase of BOARD_PHASES) countsCut[phase] = (omittedByState?.[phase] ?? 0) > 0;
  // Blocked waits are their own cut class on the server; they belong to 等待中's head.
  if ((omittedByState?.b ?? 0) > 0) countsCut.wait = true;
  const botCount = lanes.filter((lane) => lane.bot !== null).length;
  const visible = lanes.length > 0 && (renderedSessions > 0 || listedAskTotal > 0);

  return {
    lanes,
    counts,
    countsCut,
    botCount,
    totalSessions: renderedSessions,
    totalCut: omitted > 0 || BOARD_PHASES.some((phase) => countsCut[phase]),
    firstNonEmptyPhase: firstNonEmptyPhase(counts),
    asksTruncated,
    visible,
  };
}
