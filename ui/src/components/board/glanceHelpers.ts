// Shared non-component helpers and style constants for 现场 summary components.
import type { CSSProperties } from 'react';
import clsx from 'clsx';
import type { TFunction } from 'i18next';

import type { AskTail } from '@/lib/board';

const PULSE_CYCLE_MS = 3200;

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
  if (tail.kind === 'reply') return t('live.asks.more', { n: tail.count });
  if (tail.kind === 'read') return t('live.asks.looks', { n: tail.count });
  return t('live.asks.replied', { n: tail.count });
}
