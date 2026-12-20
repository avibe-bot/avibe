// Live column-change FLIP travel wrapper for 现场 (docs/plans/2026-12-20-live-board.md §3.1, §8;
// docs/plans/web-ui-motion.md §5).
// Reuses the `FlipList` (`components/ui/flip-list.tsx`) lifecycle (`getSnapshotBeforeUpdate` ->
// next-frame `playFlip` on the Web Animations API) so moving cards, phone Strip dots, and closed
// Glance dots glide smoothly in 2D on spring 190 / 26, mass 0.95 with transform only and zero
// inline styles left at rest.
//
// Strictly inert when:
// - `active` is false (layer hidden or just became visible after morph),
// - `still`, `prefers-reduced-motion: reduce`, or `document.hidden` is active,
// - no existing Session changed column (appear/leave/reorder/height-only updates snap),
// - live updates exceed the burst cap (> 3 column moves in 1 s -> snap),
// - a pull-open morph flight is running (`[data-live-page][data-state="morph"]`).
import * as React from 'react';

import type { Box } from '@/lib/listMotion';
import {
  canAnimate,
  MotionPreferenceContext,
  playFlip,
  prefersReducedMotion,
  readMotionMs,
} from '@/lib/motion';
import {
  diffChangedPhases,
  diffChangedPlates,
  LIVE_FLYING_ATTR,
  LIVE_TRAVEL_ANIMATION_ID,
  LIVE_TRAVEL_ATTR,
  liveMoveTiming,
  planPhaseTravel,
  recordLiveTravelBurst,
  type BoardPhase,
  type TravelItemMeta,
} from '@/lib/board';

interface CoreProps {
  signature: string;
  phases: ReadonlyMap<string, BoardPhase>;
  active: boolean;
  still: boolean;
  forcedReduced: boolean | null;
  className?: string;
  children: React.ReactNode;
}

interface PendingSnapshot {
  prevPhases: ReadonlyMap<string, BoardPhase>;
  before: Map<string, Box>;
  beforeMeta: Map<string, TravelItemMeta>;
  beforePlates: Map<string, Box>;
  changedSessionIds: Set<string>;
  focusedCardId: string | null;
}

const DEFAULT_BASE_DURATION_MS = 240;

const boxOf = (el: Element): Box => {
  const r = el.getBoundingClientRect();
  return { top: r.top, left: r.left, width: r.width, height: r.height };
};

function readTravelMeta(el: HTMLElement): TravelItemMeta {
  const plateEl = el.closest<HTMLElement>('[data-live-plate^="bot:"]');
  const plateKey = plateEl?.getAttribute('data-live-plate') ?? null;

  const botEl = el.closest<HTMLElement>('[data-live-bot]');
  const laneKey =
    el.dataset.liveDotBot ??
    botEl?.getAttribute('data-live-bot') ??
    (plateKey ? plateKey.slice(4) : null);

  const phaseEl = el.closest<HTMLElement>(
    '[data-live-column], [data-live-count], [data-dot-column]',
  );
  const rawPhase =
    el.dataset.liveDotPhase ??
    phaseEl?.getAttribute('data-live-column') ??
    phaseEl?.getAttribute('data-live-count') ??
    phaseEl?.getAttribute('data-dot-column') ??
    null;
  const phase =
    rawPhase === 'stuck' || rawPhase === 'go' || rawPhase === 'wait' || rawPhase === 'done'
      ? rawPhase
      : null;

  const inGlanceDotRow = Boolean(el.closest('[data-glance-dots]'));
  return { laneKey, phase, plateKey, inGlanceDotRow };
}

function isDocumentHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true;
}

class BoardPhaseTravelCore extends React.Component<CoreProps> {
  private root = React.createRef<HTMLDivElement>();
  private pending: PendingSnapshot | null = null;
  private frame = 0;
  private changes: number[] = [];
  private playing = new Set<Animation>();
  private flyingElements = new Set<HTMLElement>();
  private settleTimers = new Set<ReturnType<typeof setTimeout>>();

  private handleVisibilityChange = () => {
    if (isDocumentHidden()) {
      this.drop();
      this.halt();
    }
  };

  componentDidMount() {
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', this.handleVisibilityChange);
    }
  }

  componentWillUnmount() {
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', this.handleVisibilityChange);
    }
    this.drop();
    this.halt();
  }

  private isBlocked(): boolean {
    const { active, still, forcedReduced } = this.props;
    if (!active || still || isDocumentHidden()) return true;
    const reduced = forcedReduced ?? prefersReducedMotion();
    if (reduced) return true;
    const root = this.root.current;
    if (!root) return true;
    // Never run live column travel while a pull-open / push-closed morph flight is active.
    if (root.closest('[data-live-page][data-state="morph"]')) return true;
    return false;
  }

  private trackedElements(): Map<string, HTMLElement> {
    const map = new Map<string, HTMLElement>();
    const root = this.root.current;
    if (!root) return map;
    root.querySelectorAll<HTMLElement>(`[${LIVE_TRAVEL_ATTR}]`).forEach((el) => {
      const key = el.getAttribute(LIVE_TRAVEL_ATTR);
      if (key) map.set(key, el);
    });
    return map;
  }

  private measurePlates(): Map<string, Box> {
    const map = new Map<string, Box>();
    const root = this.root.current;
    if (!root) return map;
    root.querySelectorAll<HTMLElement>('[data-live-plate^="bot:"]').forEach((el) => {
      const key = el.getAttribute('data-live-plate');
      if (key) map.set(key, boxOf(el));
    });
    return map;
  }

  private measureColumnBoxes(): Map<string, Box> {
    const map = new Map<string, Box>();
    const root = this.root.current;
    if (!root) return map;
    root.querySelectorAll<HTMLElement>('[data-live-column]').forEach((el) => {
      const phase = el.getAttribute('data-live-column');
      if (!phase) return;
      const plateEl = el.closest<HTMLElement>('[data-live-plate^="bot:"]');
      const key = plateEl ? `${plateEl.getAttribute('data-live-plate')!.slice(4)}:${phase}` : phase;
      map.set(key, boxOf(el));
    });
    return map;
  }

  private readFocusedCardId(): string | null {
    if (typeof document === 'undefined') return null;
    const active = document.activeElement;
    if (!(active instanceof HTMLElement)) return null;
    const root = this.root.current;
    if (!root || !root.contains(active)) return null;
    const card = active.closest<HTMLElement>('[data-live-card]');
    if (!card || !root.contains(card)) return null;
    return card.dataset.liveCard ?? null;
  }

  private restoreFocusedCard(cardId: string | null) {
    if (!cardId || typeof document === 'undefined') return;
    if (document.activeElement && document.activeElement !== document.body) return;
    const root = this.root.current;
    if (!root) return;
    const nextCard = Array.from(root.querySelectorAll<HTMLElement>('[data-live-card]')).find(
      (el) => el.dataset.liveCard === cardId,
    );
    if (nextCard && !nextCard.closest('[inert]')) {
      nextCard.focus({ preventScroll: true });
    }
  }

  private viewport() {
    const vw = typeof window !== 'undefined' ? window.innerWidth : 1440;
    const vh = typeof window !== 'undefined' ? window.innerHeight : 900;
    return { left: 0, right: vw, top: 0, bottom: vh };
  }

  getSnapshotBeforeUpdate(prevProps: CoreProps): PendingSnapshot | null {
    if (this.isBlocked() || !prevProps.active) {
      this.drop();
      this.halt();
      return null;
    }
    if (prevProps.signature === this.props.signature) return null;
    if (!canAnimate(this.root.current)) return null;

    // Only travel when an already-present Session changed column (skip appear/leave/reorder/height-only).
    const changedSessionIds = diffChangedPhases(prevProps.phases, this.props.phases);
    if (changedSessionIds.size === 0) return null;

    const focusedCardId = this.readFocusedCardId();

    if (this.pending) {
      for (const id of changedSessionIds) this.pending.changedSessionIds.add(id);
      if (!this.pending.focusedCardId && focusedCardId) {
        this.pending.focusedCardId = focusedCardId;
      }
      return null;
    }

    const before = new Map<string, Box>();
    const beforeMeta = new Map<string, TravelItemMeta>();
    for (const [id, el] of this.trackedElements()) {
      before.set(id, boxOf(el));
      beforeMeta.set(id, readTravelMeta(el));
    }
    if (before.size === 0) return null;

    const beforePlates = this.measurePlates();
    return {
      prevPhases: prevProps.phases,
      before,
      beforeMeta,
      beforePlates,
      changedSessionIds,
      focusedCardId,
    };
  }

  componentDidUpdate(_prevProps: CoreProps, _prevState: unknown, snapshot: PendingSnapshot | null) {
    if (!snapshot) return;
    this.pending = snapshot;
    this.frame = requestAnimationFrame(() => this.flush());
  }

  private drop() {
    if (this.frame) cancelAnimationFrame(this.frame);
    this.frame = 0;
    this.pending = null;
  }

  private clearFlying(el: HTMLElement) {
    el.removeAttribute(LIVE_FLYING_ATTR);
    this.flyingElements.delete(el);
  }

  private halt() {
    for (const timer of [...this.settleTimers]) {
      clearTimeout(timer);
    }
    this.settleTimers.clear();
    for (const animation of [...this.playing]) {
      animation.cancel();
    }
    this.playing.clear();
    for (const el of [...this.flyingElements]) {
      el.removeAttribute(LIVE_FLYING_ATTR);
    }
    this.flyingElements.clear();
  }

  private flush() {
    const snapshot = this.pending;
    this.drop();
    if (!snapshot || this.isBlocked()) {
      this.halt();
      return;
    }

    // Restore keyboard focus to a moved Session card if React unmounted/remounted it onto body.
    this.restoreFocusedCard(snapshot.focusedCardId);

    // Burst fallback (§5): more than 3 live column-change updates within 1 s snap instead of travelling.
    const now = typeof performance !== 'undefined' ? performance.now() : Date.now();
    const { burst, nextTimestamps } = recordLiveTravelBurst(this.changes, now);
    this.changes = nextTimestamps;
    if (burst) {
      this.halt();
      return;
    }

    // Cancel any running live travel before measuring resting layout targets so mid-flight
    // updates retarget smoothly from the live on-screen rect captured in `snapshot.before`.
    this.halt();

    const elements = this.trackedElements();
    const after = new Map<string, Box>();
    const afterMeta = new Map<string, TravelItemMeta>();
    for (const [id, el] of elements) {
      after.set(id, boxOf(el));
      afterMeta.set(id, readTravelMeta(el));
    }
    const afterPlates = this.measurePlates();
    const changedPlates = diffChangedPlates(snapshot.beforePlates, afterPlates);
    const columnBoxes = this.measureColumnBoxes();

    const timing = liveMoveTiming();
    if (timing.duration <= 0) return;

    const plan = planPhaseTravel({
      before: snapshot.before,
      after,
      beforeMeta: snapshot.beforeMeta,
      afterMeta,
      changedPlates,
      columnBoxes,
      changedSessionIds: snapshot.changedSessionIds,
      prevPhases: snapshot.prevPhases,
      nextPhases: this.props.phases,
      viewport: this.viewport(),
    });

    for (const step of plan.moves) {
      const el = elements.get(step.id);
      if (!el) continue;
      const isMovedCard = step.moved && step.id.startsWith('card:');
      if (isMovedCard) {
        el.setAttribute(LIVE_FLYING_ATTR, 'active');
        this.flyingElements.add(el);
      }

      const animation = playFlip(el, { x: step.dx, y: step.dy }, timing);
      if (!animation) {
        if (isMovedCard) this.clearFlying(el);
        continue;
      }
      animation.id = LIVE_TRAVEL_ANIMATION_ID;
      this.playing.add(animation);

      const onFinished = () => {
        this.playing.delete(animation);
        if (!isMovedCard) return;
        if (!this.flyingElements.has(el) || !el.isConnected) {
          this.clearFlying(el);
          return;
        }
        el.setAttribute(LIVE_FLYING_ATTR, 'settling');
        const settleMs = readMotionMs('--motion-duration-base') || DEFAULT_BASE_DURATION_MS;
        const timer = setTimeout(() => {
          this.settleTimers.delete(timer);
          this.clearFlying(el);
        }, settleMs);
        this.settleTimers.add(timer);
      };
      const onCancelled = () => {
        this.playing.delete(animation);
        if (isMovedCard) this.clearFlying(el);
      };
      animation.finished.then(onFinished, onCancelled);
    }

    if (plan.reveals.length > 0) {
      for (const revealId of plan.reveals) {
        const el = elements.get(revealId);
        if (!el || typeof el.animate !== 'function') continue;
        // Fold-revealed card fades in place over the second half of the travel (250..500 ms, ease-out)
        // so it never overprints the neighbour still leaving its slot.
        const animation = el.animate(
          [
            { opacity: 0, offset: 0 },
            { opacity: 0, offset: 0.5, easing: 'ease-out' },
            { opacity: 1, offset: 1 },
          ],
          { duration: timing.duration },
        );
        animation.id = LIVE_TRAVEL_ANIMATION_ID;
        this.playing.add(animation);
        const cleanup = () => this.playing.delete(animation);
        animation.finished.then(cleanup, cleanup);
      }
    }
  }

  render() {
    return (
      <div ref={this.root} data-live-travel-scope="" className={this.props.className}>
        {this.props.children}
      </div>
    );
  }
}

export interface BoardPhaseTravelProps {
  signature: string;
  phases: ReadonlyMap<string, BoardPhase>;
  active: boolean;
  still?: boolean;
  className?: string;
  children: React.ReactNode;
}

/**
 * Animates tracked `[data-live-travel-id]` cards and dots in 2D when Session phases change
 * while the surface is visible at rest.
 */
export function BoardPhaseTravel({
  signature,
  phases,
  active,
  still = false,
  className,
  children,
}: BoardPhaseTravelProps) {
  const forcedReduced = React.useContext(MotionPreferenceContext);
  return (
    <BoardPhaseTravelCore
      signature={signature}
      phases={phases}
      active={active}
      still={still}
      forcedReduced={forcedReduced}
      className={className}
    >
      {children}
    </BoardPhaseTravelCore>
  );
}
