// Shared non-component helpers and style constants for 现场 summary components.
import type { CSSProperties } from 'react';
import clsx from 'clsx';
import type { TFunction } from 'i18next';

import type { TranslationKey } from '@/i18n/types';
import {
  countUnderLetters,
  formatAskCount,
  type AskTail,
  type BoardPhase,
  type BoardUnderCounts,
  type BoardUnderLetter,
  type GlanceDotColumn,
} from '@/lib/board';

const PULSE_CYCLE_MS = 3200;

const PHASE_LABEL_KEY: Record<BoardPhase, TranslationKey> = {
  stuck: 'live.phase.stuck',
  go: 'live.phase.go',
  wait: 'live.phase.wait',
  done: 'live.phase.done',
};

/**
 * Deterministic negative animation-delay in `[-3.2s, 0s)` derived from a Session id so a row or
 * column of working dots never blinks in step (docs/plans/2026-12-20-live-board.md §3.1).
 */
export function pulseDelayStyle(sessionId?: string): CSSProperties | undefined {
  if (!sessionId) return undefined;
  let hash = 0;
  for (let i = 0; i < sessionId.length; i += 1) {
    hash = (hash * 31 + sessionId.charCodeAt(i)) % PULSE_CYCLE_MS;
  }
  return { animationDelay: `-${hash / 1000}s` };
}

export const GLANCE_LINE_ROW =
  'group/line press press-surface flex w-full items-center rounded-md py-2.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring';

export const glanceMarkColumn = (phone: boolean) =>
  clsx('grid shrink-0 place-items-center', phone ? 'mr-3.5 w-2' : 'mr-3 w-7.5');

/** Format the summary tail from PR A's `askTail` result. */
export function formatAskTail(tail: AskTail, t: TFunction): string | null {
  if (!tail) return null;
  const n = formatAskCount(tail.count, tail.truncated);
  if (tail.kind === 'reply') return t('live.asks.more', { n });
  if (tail.kind === 'read') return t('live.asks.looks', { n });
  return t('live.asks.replied', { n });
}

/**
 * Concise screen-reader summary for a Bot's wordless dot row, e.g.
 * `推进中 4，等待中 10，今天完成 9，停着等 1` / `Working 4, Waiting 10, Done today 9, Stopped 1`.
 */
export function formatDotFieldLabel(
  columns: readonly GlanceDotColumn[],
  t: TFunction,
  isZh: boolean,
): string {
  const parts: string[] = [];
  let blockedCount = 0;
  for (const column of columns) {
    if (column.dots.length === 0) continue;
    parts.push(`${t(PHASE_LABEL_KEY[column.phase])} ${column.dots.length}`);
    for (const dot of column.dots) {
      if (dot.hold) blockedCount += 1;
    }
  }
  if (blockedCount > 0) {
    parts.push(`${t('live.when.blocked')} ${blockedCount}`);
  }
  return parts.join(isZh ? '，' : ', ');
}

/**
 * Screen-reader summary of a subtree dot row (a card's and a panel row's), in column order.
 * Stopped Sessions are folded into the waiting count so one Session is never announced as two
 * (e.g. `推进中 2，等待中 1，其中 1 个停着等` / `Working 2, Waiting 1, 1 of them stopped for you`).
 * `counts` (uncapped) wins over the letters when it carries any Session.
 */
export function formatUnderLabel(
  under: readonly BoardUnderLetter[],
  counts: BoardUnderCounts | undefined,
  t: TFunction,
  isZh: boolean,
): string {
  const provided = counts && counts.s + counts.g + counts.w + counts.d > 0 ? counts : null;
  const effective = provided ?? countUnderLetters(under);
  let blockedCount = 0;
  for (const letter of under) {
    if (letter === 'b') blockedCount += 1;
  }
  const parts: string[] = [];
  if (effective.s > 0) parts.push(`${t('live.phase.stuck')} ${effective.s}`);
  if (effective.g > 0) parts.push(`${t('live.phase.go')} ${effective.g}`);
  if (blockedCount > 0) {
    parts.push(
      t('live.phase.waitBlocked', {
        wait: Math.max(effective.w, blockedCount),
        blocked: blockedCount,
      }),
    );
  } else if (effective.w > 0) {
    parts.push(`${t('live.phase.wait')} ${effective.w}`);
  }
  if (effective.d > 0) parts.push(`${t('live.phase.done')} ${effective.d}`);
  return parts.join(isZh ? '，' : ', ');
}
