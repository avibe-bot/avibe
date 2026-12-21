// One-line subtree dot row for a 现场 card (ui/design: board/board-shipped-scale/*).
// Renders 6 px flat `PhaseDot` marks in the exact order given by `under`, grouped by consecutive
// state (3 px inside a state, 10 px between states) on a single non-wrapping line, fading out
// across the last third whenever not everything is drawn (width overflow OR feed cap).
// Props-only; returns null with zero layout space when `under` is empty.
import * as React from 'react';
import clsx from 'clsx';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';

import {
  countUnderLetters,
  type BoardPhase,
  type BoardUnderCounts,
  type BoardUnderLetter,
} from '@/lib/board';
import { useMotionPreference } from '@/lib/motion';

import { PhaseDot } from './PhaseDot';

interface DotItem {
  phase: BoardPhase;
  hold: boolean;
  index: number;
}

interface DotGroup {
  phase: BoardPhase;
  items: DotItem[];
}

function letterToDot(letter: BoardUnderLetter, index: number): DotItem {
  switch (letter) {
    case 's':
      return { phase: 'stuck', hold: false, index };
    case 'g':
      return { phase: 'go', hold: false, index };
    case 'b':
      return { phase: 'wait', hold: true, index };
    case 'w':
      return { phase: 'wait', hold: false, index };
    case 'd':
      return { phase: 'done', hold: false, index };
  }
}

function groupConsecutiveDots(under: readonly BoardUnderLetter[]): DotGroup[] {
  const groups: DotGroup[] = [];
  for (let i = 0; i < under.length; i += 1) {
    const item = letterToDot(under[i]!, i);
    const prev = groups[groups.length - 1];
    if (prev && prev.phase === item.phase) {
      prev.items.push(item);
    } else {
      groups.push({ phase: item.phase, items: [item] });
    }
  }
  return groups;
}

/**
 * Concise screen-reader summary for a card's subtree dot row, using existing `live.phase.*`
 * keys in column order. Stopped Sessions are folded into the waiting count so one Session is
 * never announced as two (e.g. `等待中 1，其中 1 个停着等` / `Waiting 1, 1 of them stopped for you`).
 */
export function formatUnderLabel(
  counts: BoardUnderCounts,
  t: TFunction,
  isZh: boolean,
  blockedCount = 0,
): string {
  const parts: string[] = [];
  if (counts.s > 0) parts.push(`${t('live.phase.stuck')} ${counts.s}`);
  if (counts.g > 0) parts.push(`${t('live.phase.go')} ${counts.g}`);
  if (blockedCount > 0) {
    parts.push(
      t('live.phase.waitBlocked', {
        wait: Math.max(counts.w, blockedCount),
        blocked: blockedCount,
      }),
    );
  } else if (counts.w > 0) {
    parts.push(`${t('live.phase.wait')} ${counts.w}`);
  }
  if (counts.d > 0) parts.push(`${t('live.phase.done')} ${counts.d}`);
  return parts.join(isZh ? '，' : ', ');
}

export interface DotRowProps {
  /** Subtree state letters in display order (`'s'`, `'g'`, `'w'`, `'b'`, `'d'`). Empty renders nothing. */
  under: readonly BoardUnderLetter[];
  /** Uncapped per-state counts used for screen-reader summary; derived from `under` when omitted. */
  counts?: BoardUnderCounts;
  /** Uncapped total Sessions under this card; fades the row when larger than `under.length`. */
  total?: number;
  /** Owning Session id used to stagger working dots' pulse phases deterministically. */
  sessionId?: string;
  /** Render working dots still at full opacity (e.g. static captures). */
  still?: boolean;
  className?: string;
}

export function DotRow({
  under,
  counts,
  total,
  sessionId,
  still = false,
  className,
}: DotRowProps) {
  const { t, i18n } = useTranslation();
  const { reduced } = useMotionPreference();
  const rowRef = React.useRef<HTMLSpanElement>(null);
  const [overflows, setOverflows] = React.useState(false);

  React.useLayoutEffect(() => {
    const el = rowRef.current;
    if (!el || under.length === 0) {
      setOverflows(false);
      return undefined;
    }
    const measure = () => {
      const next = el.scrollWidth > el.clientWidth + 1;
      setOverflows((prev) => (prev === next ? prev : next));
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    return () => observer.disconnect();
  }, [under]);

  if (under.length === 0) return null;

  const derived = countUnderLetters(under);
  const providedSum = counts ? counts.s + counts.g + counts.w + counts.d : 0;
  const effectiveCounts = counts && providedSum > 0 ? counts : derived;
  const countsSum =
    effectiveCounts.s + effectiveCounts.g + effectiveCounts.w + effectiveCounts.d;
  const effectiveTotal =
    typeof total === 'number' && Number.isFinite(total) && total >= 0
      ? Math.max(Math.floor(total), under.length)
      : Math.max(countsSum, under.length);
  const capped = effectiveTotal > under.length;
  const cut = capped || overflows;

  let blockedCount = 0;
  for (const letter of under) {
    if (letter === 'b') blockedCount += 1;
  }

  const isZh = (i18n.resolvedLanguage ?? i18n.language ?? '').toLowerCase().startsWith('zh');
  const label = formatUnderLabel(effectiveCounts, t, isZh, blockedCount);
  const groups = groupConsecutiveDots(under);
  const effectiveStill = still || reduced;
  const seedPrefix = sessionId ?? 'under';

  return (
    <span
      ref={rowRef}
      role="img"
      aria-label={label}
      data-live-under-dots=""
      data-cut={cut ? 'true' : undefined}
      className={clsx(
        'flex min-w-0 flex-nowrap items-center gap-x-2.5 overflow-hidden',
        cut && 'mask-r-from-67%',
        className,
      )}
    >
      {groups.map((group, groupIndex) => (
        <span
          key={`${group.phase}-${groupIndex}`}
          data-under-group={group.phase}
          className="flex shrink-0 items-center gap-0.75"
        >
          {group.items.map((item) => (
            <PhaseDot
              key={item.index}
              phase={item.phase}
              hold={item.hold}
              pulseKey={`${seedPrefix}:under:${item.index}`}
              still={effectiveStill}
            />
          ))}
        </span>
      ))}
    </span>
  );
}
