// Pure view-model derivation for 现场's closed summary (`Glance`, form 新 1).
// Keeps every ordering, grouping, warm-dot, and tail decision testable without React or DOM.
import type { BotAvatar } from '@/lib/bots';

import {
  BOARD_PHASES,
  OTHER_SESSIONS_LANE_KEY,
  type BoardBot,
  type BoardPhase,
  type BoardSession,
} from './boardFeed';
import { sessionDisplayTitle, type SessionTitleWords } from './deriveBoard';
import { askCounts, askTail, listed, open } from './groupAsks';
import type { AskCounts, AskTail, EnvelopeRow, EnvelopeWhen } from './types';

/** At most two asks shown directly under each Bot in the summary; the rest move into the tail. */
export const MAX_GLANCE_ASKS = 2;

export interface GlanceEnvelopeAskItem {
  kind: 'envelope';
  id: string;
  when: EnvelopeWhen;
  subject: string;
  envelope: EnvelopeRow;
}

/** Tagged item for an ask line in `Glance`, so future non-envelope items can join without reshaping it. */
export type GlanceAskItem = GlanceEnvelopeAskItem;

export interface GlanceDot {
  sessionId: string;
  phase: BoardPhase;
  /** True iff `session.blocked === true` (open `when=blocked` envelope on this Session). */
  hold: boolean;
  /** Display title from `sessionDisplayTitle`. */
  title: string;
}

export interface GlanceDotColumn {
  phase: BoardPhase;
  dots: GlanceDot[];
}

export interface GlanceLane {
  /** Stable lane key (Bot handle, or `OTHER_SESSIONS_LANE_KEY` for 「其他会话」). */
  id: string;
  /** Bot handle, or null for 「其他会话」 (Sessions in no Bot's lane). */
  handle: string | null;
  name: string;
  sentence: string | null;
  avatar: BotAvatar | null;
  /** Non-empty dot columns in board order: stuck, go, wait, done. */
  columns: GlanceDotColumn[];
  /** All asks listed for this lane, in priority order. */
  asks: EnvelopeRow[];
  /** Up to two most pressing asks still wanting a reply (`expects === 'reply'`, not answered). */
  topAsks: GlanceAskItem[];
  counts: AskCounts;
  tail: AskTail;
}

export interface GlanceViewModel {
  lanes: GlanceLane[];
  /** Session ids with `session.blocked === true` (the ONLY source of warm dots). */
  warmSessionIds: ReadonlySet<string>;
  /** Total open asks that still want a reply across the summary. */
  openReplyCount: number;
  /** True when the ask read was truncated, so displayed ask counts are lower bounds (`N+`). */
  asksTruncated: boolean;
  /** True when no ask wants a reply -> head shows 「没有事找你」. */
  allClear: boolean;
  /** False when there are neither Sessions on the board nor listed asks in any rendered lane. */
  visible: boolean;
}

export interface DeriveGlanceInput {
  bots: readonly BoardBot[];
  sessions: readonly BoardSession[];
  asks: readonly EnvelopeRow[];
  /** False while `/api/inbox/envelopes` has not succeeded yet; prevents showing 「没有事找你」 on unconfirmed data. */
  asksReady?: boolean;
  /** True when `GET /api/inbox/envelopes` reported `truncated: true`. */
  asksTruncated?: boolean;
  avatarFor?: (handle: string) => BotAvatar | null;
  nameFor?: (handle: string, fallback: string) => string;
  /** Localized display name for the 「其他会话」 lane (optional; views fall back to `t('live.asks.others')`). */
  otherName?: string;
  /** Keep an otherwise-empty 「其他会话」 lane mounted while its 找你 list stays open (e.g. for Undo). */
  keepOtherLane?: boolean;
  /** Keep an otherwise-empty lane (Bot handle or `OTHER_SESSIONS_LANE_KEY`) mounted while its 找你 list stays open (e.g. for Undo). */
  keepLaneKey?: string | null;
  /** Words for untitled Sessions (`sessionDisplayTitle`). */
  titleWords?: SessionTitleWords;
}

function buildDotColumns(
  laneSessions: readonly BoardSession[],
  titleWords: SessionTitleWords | undefined,
): GlanceDotColumn[] {
  const columns: GlanceDotColumn[] = [];
  for (const phase of BOARD_PHASES) {
    const inPhase = laneSessions.filter((s) => s.state === phase);
    if (inPhase.length === 0) continue;
    // Warm (blocked) Sessions first, preserving relative server order within each group.
    const ordered = inPhase
      .map((session, index) => ({ session, index }))
      .sort((a, b) => Number(b.session.blocked) - Number(a.session.blocked) || a.index - b.index)
      .map(({ session }) => ({
        sessionId: session.session_id,
        phase,
        hold: session.blocked,
        title: sessionDisplayTitle(session.title, session.dispatched_by_title, titleWords).title,
      }));
    columns.push({ phase, dots: ordered });
  }
  return columns;
}

function buildTopAsks(laneAsks: readonly EnvelopeRow[]): GlanceAskItem[] {
  return open(laneAsks)
    .slice(0, MAX_GLANCE_ASKS)
    .map((envelope) => ({
      kind: 'envelope',
      id: envelope.message_id,
      when: envelope.when,
      subject: envelope.subject,
      envelope,
    }));
}

/**
 * Derive the summary's view model from the board feed (`GET /api/board`) and open asks
 * (`GET /api/inbox/envelopes`).
 *
 * Invariants:
 * - Warm dots come ONLY from `session.blocked` on the board feed, never inferred from `asks`.
 * - A Bot appears in the closed summary ONLY when it has a Session today OR at least one row
 *   in its 找你 list (wanting a reply, worth a look, or replied), unless `keepLaneKey` keeps it
 *   mounted while its list stays open for Undo.
 * - Sessions with `lane_bot_handle === null` (and null-lane asks) form one last lane, 「其他会话」,
 *   omitted whenever it has neither Sessions nor listed asks (unless kept open for Undo).
 * - Dot columns follow `BOARD_PHASES` (`stuck`, `go`, `wait`, `done`); empty columns are omitted.
 * - Inside each column, Sessions with `blocked === true` come first (stable sort).
 * - Each lane shows at most 2 open asks wanting a reply (`blocked -> today -> whenever`, newest first);
 *   the tail uses `askCounts` / `askTail` (`还有 N 件` / `N 条看一眼` / `你回过 N 件` / null).
 */
export function deriveGlance({
  bots,
  sessions,
  asks,
  asksReady = true,
  asksTruncated = false,
  avatarFor,
  nameFor,
  otherName,
  keepOtherLane = false,
  keepLaneKey = null,
  titleWords,
}: DeriveGlanceInput): GlanceViewModel {
  const botHandles = new Set(bots.map((bot) => bot.handle));
  const warmSessionIds = new Set<string>();
  const sessionsByBot = new Map<string, BoardSession[]>();
  const otherSessions: BoardSession[] = [];

  for (const session of sessions) {
    if (session.lane_bot_handle === null) {
      if (session.blocked) warmSessionIds.add(session.session_id);
      otherSessions.push(session);
      continue;
    }
    if (!botHandles.has(session.lane_bot_handle)) continue;
    if (session.blocked) warmSessionIds.add(session.session_id);
    const list = sessionsByBot.get(session.lane_bot_handle);
    if (list) list.push(session);
    else sessionsByBot.set(session.lane_bot_handle, [session]);
  }

  const lanes: GlanceLane[] = [];
  for (const bot of bots) {
    const botSessions = sessionsByBot.get(bot.handle) ?? [];
    const botAsks = listed(asks, bot.handle);
    if (botSessions.length === 0 && botAsks.length === 0 && keepLaneKey !== bot.handle) {
      continue;
    }
    const columns = buildDotColumns(botSessions, titleWords);
    const topAsks = buildTopAsks(botAsks);
    const counts = askCounts(botAsks, asksTruncated);
    const tail = askTail(counts, topAsks.length);
    const sentence = bot.sentence?.trim() ? bot.sentence.trim() : null;

    lanes.push({
      id: bot.handle,
      handle: bot.handle,
      name: nameFor ? nameFor(bot.handle, bot.name) : bot.name,
      sentence,
      avatar: avatarFor ? avatarFor(bot.handle) : null,
      columns,
      asks: botAsks,
      topAsks,
      counts,
      tail,
    });
  }

  const otherAsks = listed(asks, null);
  if (
    otherSessions.length > 0 ||
    otherAsks.length > 0 ||
    keepOtherLane ||
    keepLaneKey === OTHER_SESSIONS_LANE_KEY
  ) {
    const columns = buildDotColumns(otherSessions, titleWords);
    const topAsks = buildTopAsks(otherAsks);
    const counts = askCounts(otherAsks, asksTruncated);
    const tail = askTail(counts, topAsks.length);
    lanes.push({
      id: OTHER_SESSIONS_LANE_KEY,
      handle: null,
      name: otherName?.trim() || '',
      sentence: null,
      avatar: null,
      columns,
      asks: otherAsks,
      topAsks,
      counts,
      tail,
    });
  }

  const openReplyCount = lanes.reduce((sum, lane) => sum + lane.counts.reply, 0);
  const allClear = asksReady && !asksTruncated && openReplyCount === 0;
  const hasLaneSessions = lanes.some((lane) => lane.columns.length > 0);
  const hasLaneAsks = lanes.some((lane) => lane.asks.length > 0);
  const visible = lanes.length > 0 && (hasLaneSessions || hasLaneAsks);

  return {
    lanes,
    warmSessionIds,
    openReplyCount,
    asksTruncated,
    allClear,
    visible,
  };
}
