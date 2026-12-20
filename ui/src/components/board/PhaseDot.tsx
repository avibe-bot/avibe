// Session state dots for 现场's dot field (docs/plans/2026-12-20-live-board.md §3, §3.1).
// Flat marks only — no halo, no glow, no ring around a dot. Only the working dot (`go`, not held)
// pulses slowly; reduced motion and `still` keep it at full opacity.
import clsx from 'clsx';

import type { BoardPhase } from '@/lib/board';

import { pulseDelayStyle } from './glanceHelpers';

const LOOK: Record<BoardPhase, string> = {
  stuck: 'bg-destructive',
  go: 'bg-mint',
  wait: 'border border-mint/80',
  done: 'bg-muted/35',
};

export interface PhaseDotProps {
  phase: BoardPhase;
  /** True when the Session has an open `when=blocked` envelope: draws the flat warm dot. */
  hold?: boolean;
  /** Session id for staggering the working dot's pulse phase. */
  sessionId?: string;
  /** Render still at full opacity (e.g. static captures). */
  still?: boolean;
  className?: string;
}

/**
 * A Session's state as one 6 px wordless dot in `Glance`'s dot field: red = stuck, mint = working
 * (slow pulse), hollow mint ring = waiting, grey = done today, flat warm dot = stopped on the
 * reader (`hold`). Accessible summary lives on the enclosing `DotField` (`role="img"`).
 */
export function PhaseDot({
  phase,
  hold = false,
  sessionId,
  still = false,
  className,
}: PhaseDotProps) {
  const pulsing = phase === 'go' && !hold && !still;
  return (
    <span
      aria-hidden="true"
      data-phase={hold ? 'blocked' : phase}
      style={pulsing ? pulseDelayStyle(sessionId) : undefined}
      className={clsx(
        'inline-block size-1.5 shrink-0 rounded-full',
        hold ? 'bg-warm' : LOOK[phase],
        pulsing && 'live-dot-pulse',
        className,
      )}
    />
  );
}
