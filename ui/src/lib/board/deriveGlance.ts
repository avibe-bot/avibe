// Pure view-model derivation for 现场's closed summary (`Glance`, form 新 1).
// Keeps every ordering, grouping, warm-dot, and tail decision testable without React or DOM.
import type { BotAvatar } from '@/lib/bots';

import { BOARD_PHASES, type BoardBot, type BoardPhase, type BoardSession } from './boardFeed';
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
  title: string;
}

export interface GlanceDotColumn {
  phase: BoardPhase;
  dots: GlanceDot[];
}

export interface GlanceLane {
  /** Stable lane key (Bot handle, or `'other'` for a future non-Bot lane). */
  id: string;
  /** Bot handle, or null for a lane with no Bot (reserved for future 其他会话 without reshaping Glance). */
  handle: string | null;
  name: string;
  sentence: string | null;
  avatar: BotAvatar | null;
  /** Non-empty dot columns in board order: stuck, go, wait, done. */
  columns: GlanceDotColumn[];
  /** All asks listed for this Bot, in priority order. */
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
  /** True when no ask wants a reply -> head shows 「没有事找你」. */
  allClear: boolean;
  /** False when there are no Bots, or neither Sessions on the board nor listed asks. */
  visible: boolean;
}

export interface DeriveGlanceInput {
  bots: readonly BoardBot[];
  sessions: readonly BoardSession[];
  asks: readonly EnvelopeRow[];
  /** False while `/api/inbox/envelopes` has not succeeded yet; prevents showing 「没有事找你」 on unconfirmed data. */
  asksReady?: boolean;
  avatarFor?: (handle: string) => BotAvatar | null;
  nameFor?: (handle: string, fallback: string) => string;
}

/**
 * Derive the summary's view model from the board feed (`GET /api/board`) and open asks
 * (`GET /api/inbox/envelopes`).
 *
 * Invariants:
 * - Warm dots come ONLY from `session.blocked` on the board feed, never inferred from `asks`.
 * - Every Bot returned by the board feed gets a lane, even if it has zero Sessions.
 * - Dot columns follow `BOARD_PHASES` (`stuck`, `go`, `wait`, `done`); empty columns are omitted.
 * - Inside each column, Sessions with `blocked === true` come first (stable sort).
 * - Each Bot shows at most 2 open asks wanting a reply (`blocked -> today -> whenever`, newest first);
 *   the tail uses `askCounts` / `askTail` from PR A (`还有 N 件` / `N 条看一眼` / `你回过 N 件` / null).
 */
export function deriveGlance({
  bots,
  sessions,
  asks,
  asksReady = true,
  avatarFor,
  nameFor,
}: DeriveGlanceInput): GlanceViewModel {
  const warmSessionIds = new Set<string>();
  const sessionsByBot = new Map<string, BoardSession[]>();

  for (const session of sessions) {
    if (!session.lane_bot_handle) continue;
    if (session.blocked) warmSessionIds.add(session.session_id);
    const list = sessionsByBot.get(session.lane_bot_handle);
    if (list) list.push(session);
    else sessionsByBot.set(session.lane_bot_handle, [session]);
  }

  const lanes: GlanceLane[] = bots.map((bot) => {
    const botSessions = sessionsByBot.get(bot.handle) ?? [];
    const columns: GlanceDotColumn[] = [];

    for (const phase of BOARD_PHASES) {
      const inPhase = botSessions.filter((s) => s.state === phase);
      if (inPhase.length === 0) continue;
      // Warm (blocked) Sessions first, preserving relative server order within each group.
      const ordered = inPhase
        .map((session, index) => ({ session, index }))
        .sort((a, b) => Number(b.session.blocked) - Number(a.session.blocked) || a.index - b.index)
        .map(({ session }) => ({
          sessionId: session.session_id,
          phase,
          hold: session.blocked,
          title: session.title,
        }));
      columns.push({ phase, dots: ordered });
    }

    const botAsks = listed(asks, bot.handle);
    const topAsks: GlanceAskItem[] = open(botAsks)
      .slice(0, MAX_GLANCE_ASKS)
      .map((envelope) => ({
        kind: 'envelope',
        id: envelope.message_id,
        when: envelope.when,
        subject: envelope.subject,
        envelope,
      }));
    const counts = askCounts(botAsks);
    const tail = askTail(counts, topAsks.length);
    const sentence = bot.sentence?.trim() ? bot.sentence.trim() : null;

    return {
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
    };
  });

  const openReplyCount = open(asks).length;
  const allClear = asksReady && openReplyCount === 0;
  const hasLaneSessions = lanes.some((lane) => lane.columns.length > 0);
  const visible = bots.length > 0 && (hasLaneSessions || asks.length > 0);

  return {
    lanes,
    warmSessionIds,
    openReplyCount,
    allClear,
    visible,
  };
}
