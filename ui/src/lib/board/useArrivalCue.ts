// Arrival cue for 现场 cards that move to a new column while the board is open
// (docs/plans/2026-12-20-live-board.md §3.1).
// Applies `data-live-fresh="mint" | "ink"` directly to arriving cards for 1.8 s with zero extra
// React renders, leaving nothing behind once finished and staying off under reduced motion or `still`.
import * as React from 'react';

import { BOARD_PHASES, type BoardPhase } from './boardFeed';
import type { BoardLane } from './deriveBoard';

export const ARRIVAL_CUE_DURATION_MS = 1800;

export type ArrivalCueTone = 'mint' | 'ink';

export function arrivalCueTone(phase: BoardPhase, hold: boolean): ArrivalCueTone {
  return phase === 'stuck' || hold ? 'ink' : 'mint';
}

/**
 * Pure diff of previous vs next Session phases: returns only Sessions whose column changed
 * (never newly mounted Sessions on initial open).
 */
export function detectPhaseArrivals(
  prevPhases: ReadonlyMap<string, BoardPhase> | null,
  lanes: readonly BoardLane[],
): { nextPhases: Map<string, BoardPhase>; arrivals: Map<string, ArrivalCueTone> } {
  const nextPhases = new Map<string, BoardPhase>();
  const arrivals = new Map<string, ArrivalCueTone>();
  for (const lane of lanes) {
    for (const phase of BOARD_PHASES) {
      for (const session of lane.columns[phase].sessions) {
        nextPhases.set(session.id, phase);
        if (prevPhases !== null) {
          const prev = prevPhases.get(session.id);
          if (prev !== undefined && prev !== phase) {
            arrivals.set(session.id, arrivalCueTone(phase, session.hold));
          }
        }
      }
    }
  }
  return { nextPhases, arrivals };
}

export function useArrivalCue(
  containerRef: React.RefObject<HTMLElement | null>,
  lanes: readonly BoardLane[],
  options: { active: boolean; still: boolean; reduced: boolean },
): void {
  const { active, still, reduced } = options;
  const prevPhasesRef = React.useRef<Map<string, BoardPhase> | null>(null);
  const timersRef = React.useRef<Map<string, ReturnType<typeof setTimeout>>>(new Map());

  React.useLayoutEffect(() => {
    const container = containerRef.current;
    const timers = timersRef.current;

    if (!active || still || reduced || !container) {
      prevPhasesRef.current = null;
      for (const timer of timers.values()) clearTimeout(timer);
      timers.clear();
      container?.querySelectorAll<HTMLElement>('[data-live-fresh]').forEach((el) => {
        delete el.dataset.liveFresh;
      });
      return;
    }

    const { nextPhases, arrivals } = detectPhaseArrivals(prevPhasesRef.current, lanes);
    prevPhasesRef.current = nextPhases;
    if (arrivals.size === 0) return;

    const cardsById = new Map<string, HTMLElement>();
    container.querySelectorAll<HTMLElement>('[data-live-card]').forEach((el) => {
      const id = el.dataset.liveCard;
      if (id) cardsById.set(id, el);
    });

    for (const [sessionId, tone] of arrivals) {
      const el = cardsById.get(sessionId);
      if (!el) continue;
      const prevTimer = timers.get(sessionId);
      if (prevTimer !== undefined) clearTimeout(prevTimer);
      delete el.dataset.liveFresh;
      // Force reflow so a second arrival with the same tone within 1.8 s restarts the CSS animation.
      void el.offsetWidth;
      el.dataset.liveFresh = tone;
      const timer = setTimeout(() => {
        timers.delete(sessionId);
        if (el.isConnected) delete el.dataset.liveFresh;
      }, ARRIVAL_CUE_DURATION_MS);
      timers.set(sessionId, timer);
    }
  }, [active, containerRef, lanes, reduced, still]);

  React.useEffect(() => {
    const timers = timersRef.current;
    return () => {
      for (const timer of timers.values()) clearTimeout(timer);
      timers.clear();
    };
  }, []);
}
