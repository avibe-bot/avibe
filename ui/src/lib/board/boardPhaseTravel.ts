// Pure planner & WAAPI helpers for live column-change travel on 现场
// (docs/plans/2026-12-20-live-board.md §3.1, §8; docs/plans/web-ui-motion.md §5;
// prototype parts.tsx:12, Board.tsx:20,180, Glance.tsx:39).
//
// When a Session changes column while 现场 is open (cards + Strip dots) or closed (Glance dots),
// the element glides in 2D to its new slot via WAAPI `playFlip` (`transform` only, zero inline
// styles left at rest, zero effect on phone scrollLeft) on spring 190 / 26, mass 0.95.
// Never runs under reduced motion, `still`, hidden tab, burst (> 3 updates in 1 s), or while
// a pull-open morph flight is active.
import {
  BURST_OVER,
  BURST_WINDOW_MS,
  MAX_ANIMATED,
  type Box,
} from '@/lib/listMotion';
import { readMotionMs, readMotionToken, type MotionTiming } from '@/lib/motion';

import { BOARD_PHASES, type BoardPhase } from './boardFeed';
import type { BoardLane } from './deriveBoard';
import type { GlanceLane } from './deriveGlance';

/** Tag placed on WAAPI animations started by `BoardPhaseTravel` so morph can cancel them cleanly. */
export const LIVE_TRAVEL_ANIMATION_ID = 'live-phase-travel';

/** DOM attribute marking each tracked card or dot element for 2D FLIP measurement. */
export const LIVE_TRAVEL_ATTR = 'data-live-travel-id';

/** DOM attribute marking the actively flying moved card (`active` during travel, `settling` while backing fades out). */
export const LIVE_FLYING_ATTR = 'data-live-flying';

/** Minimum screen displacement (px) worth animating. */
const LIVE_TRAVEL_MIN_DELTA_PX = 0.5;

export interface TravelViewport {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export interface TravelItemMeta {
  /** Bot lane key (`data-live-bot` / `data-live-dot-bot`), or `null` for lane-less Strip dots. */
  laneKey: string | null;
  /** Phase column (`data-live-column` / `data-live-count` / `data-dot-column` / `data-live-dot-phase`). */
  phase: BoardPhase | null;
  /** Enclosing glass lane plate key (`bot:<laneKey>` from `[data-live-plate^="bot:"]`), or `null` on phone. */
  plateKey: string | null;
  /** True for closed Glance dot-field elements (all 4 phases share one flex row inside the Bot strip). */
  inGlanceDotRow?: boolean;
}

export interface PhaseTravelStep {
  id: string;
  dx: number;
  dy: number;
  /** True when the Session itself changed column (prioritized ahead of shifting neighbors). */
  moved: boolean;
}

export interface PhaseTravelPlan {
  /** Elements that glide via WAAPI 2D FLIP (`transform` only). */
  moves: PhaseTravelStep[];
  /**
   * Fold-revealed cards in affected columns whose resting slot overlaps a gliding card's
   * previous position; these fade in place over the second half of the travel so text never overprints.
   */
  reveals: string[];
}

/** Read the `--motion-spring-live-move` CSS timing tokens (`500ms`, `linear(...)` or fallback). */
export function liveMoveTiming(): MotionTiming {
  return {
    duration: readMotionMs('--motion-spring-live-move-duration'),
    easing: readMotionToken('--motion-spring-live-move') || 'cubic-bezier(0.32, 0.72, 0, 1)',
  };
}

/** Build a `sessionId -> phase` map across board lanes (includes folded sessions). */
export function buildBoardPhaseMap(lanes: readonly BoardLane[]): Map<string, BoardPhase> {
  const map = new Map<string, BoardPhase>();
  for (const lane of lanes) {
    for (const phase of BOARD_PHASES) {
      for (const session of lane.columns[phase].sessions) {
        map.set(session.id, phase);
      }
    }
  }
  return map;
}

/** Deterministic layout/phase signature for desktop `Board` or phone `BoardPhone`. */
export function boardPhaseSignature(lanes: readonly BoardLane[]): string {
  const parts: string[] = [];
  for (const lane of lanes) {
    parts.push(`[${lane.key}]`);
    for (const phase of BOARD_PHASES) {
      const col = lane.columns[phase];
      parts.push(`${phase}:`);
      for (const session of col.sessions) {
        parts.push(`${session.id}${session.hold ? '!' : ''}`);
      }
    }
  }
  return parts.join('|');
}

/** Build a `sessionId -> phase` map across summary (`Glance`) lanes. */
export function buildGlancePhaseMap(lanes: readonly GlanceLane[]): Map<string, BoardPhase> {
  const map = new Map<string, BoardPhase>();
  for (const lane of lanes) {
    for (const column of lane.columns) {
      for (const dot of column.dots) {
        map.set(dot.sessionId, column.phase);
      }
    }
  }
  return map;
}

/** Deterministic dot-field layout/phase signature for closed `Glance`. */
export function glancePhaseSignature(lanes: readonly GlanceLane[]): string {
  const parts: string[] = [];
  for (const lane of lanes) {
    parts.push(`[${lane.id}]`);
    for (const column of lane.columns) {
      parts.push(`${column.phase}:`);
      for (const dot of column.dots) {
        parts.push(`${dot.sessionId}${dot.hold ? '!' : ''}`);
      }
    }
  }
  return parts.join('|');
}

/** Find Session ids whose phase changed between two phase maps (omits newly added or removed Sessions). */
export function diffChangedPhases(
  prev: ReadonlyMap<string, BoardPhase>,
  next: ReadonlyMap<string, BoardPhase>,
): Set<string> {
  const changed = new Set<string>();
  for (const [id, phase] of next) {
    const oldPhase = prev.get(id);
    if (oldPhase !== undefined && oldPhase !== phase) {
      changed.add(id);
    }
  }
  return changed;
}

/**
 * Identify glass lane plates (`[data-live-plate^="bot:"]`) whose top edge or height changed.
 * Neighbours inside a height-changed or vertically shifted plate snap with their plate instead
 * of gliding out past its snapped border.
 */
export function diffChangedPlates(
  beforePlates: ReadonlyMap<string, Box>,
  afterPlates: ReadonlyMap<string, Box>,
): Set<string> {
  const changed = new Set<string>();
  for (const [key, after] of afterPlates) {
    const before = beforePlates.get(key);
    if (
      !before ||
      Math.abs(before.top - after.top) >= LIVE_TRAVEL_MIN_DELTA_PX ||
      Math.abs(before.height - after.height) >= LIVE_TRAVEL_MIN_DELTA_PX
    ) {
      changed.add(key);
    }
  }
  for (const key of beforePlates.keys()) {
    if (!afterPlates.has(key)) changed.add(key);
  }
  return changed;
}

/**
 * Update a sliding-window timestamp list for burst detection (`> 3` live updates in `1 s` -> snap).
 * Returns whether the incoming update exceeds the burst threshold and the pruned + updated list.
 */
export function recordLiveTravelBurst(
  timestamps: readonly number[],
  now: number,
  windowMs = BURST_WINDOW_MS,
  burstOver = BURST_OVER,
): { burst: boolean; nextTimestamps: number[] } {
  const recent = timestamps.filter((at) => now - at < windowMs);
  const burst = recent.length + 1 > burstOver;
  recent.push(now);
  return { burst, nextTimestamps: recent };
}

function sessionIdFromTravelKey(key: string): string {
  const colon = key.indexOf(':');
  return colon >= 0 ? key.slice(colon + 1) : key;
}

function boxesOverlap(a: Box, b: Box): boolean {
  return (
    a.left < b.left + b.width - 1 &&
    b.left < a.left + a.width - 1 &&
    a.top < b.top + b.height - 1 &&
    b.top < a.top + a.height - 1
  );
}

function boxCenterDistance(a: Box, b: Box): number {
  const ax = a.left + a.width / 2;
  const ay = a.top + a.height / 2;
  const bx = b.left + b.width / 2;
  const by = b.top + b.height / 2;
  return Math.abs(ax - bx) + Math.abs(ay - by);
}

function viewportDistance(box: Box, view: TravelViewport): number {
  const vw = Math.max(1, view.right - view.left);
  const vh = Math.max(1, view.bottom - view.top);
  if (
    box.left + box.width < view.left - vw ||
    box.left > view.right + vw ||
    box.top + box.height < view.top - vh ||
    box.top > view.bottom + vh
  ) {
    return Infinity;
  }
  const dx =
    box.left + box.width <= view.left
      ? view.left - (box.left + box.width)
      : box.left >= view.right
        ? box.left - view.right
        : 0;
  const dy =
    box.top + box.height <= view.top
      ? view.top - (box.top + box.height)
      : box.top >= view.bottom
        ? box.top - view.bottom
        : 0;
  return dx + dy;
}

interface Anchor {
  box: Box;
  laneKey: string | null;
  phase: BoardPhase | null;
}

function nearestAnchorDistance(box: Box, meta: TravelItemMeta | undefined, anchors: readonly Anchor[]): number {
  if (anchors.length === 0) return 0;
  let sameColMin = Infinity;
  let anyMin = Infinity;
  for (const anchor of anchors) {
    const dist = boxCenterDistance(box, anchor.box);
    if (dist < anyMin) anyMin = dist;
    if (
      meta?.phase &&
      anchor.phase === meta.phase &&
      (meta.laneKey === null || anchor.laneKey === null || anchor.laneKey === meta.laneKey)
    ) {
      if (dist < sameColMin) sameColMin = dist;
    }
  }
  return sameColMin < Infinity ? sameColMin : anyMin;
}

function visibleAreaRatio(box: Box, view: TravelViewport): number {
  const area = box.width * box.height;
  if (area <= 0) return 0;
  const xOverlap = Math.max(0, Math.min(box.left + box.width, view.right) - Math.max(box.left, view.left));
  const yOverlap = Math.max(0, Math.min(box.top + box.height, view.bottom) - Math.max(box.top, view.top));
  return (xOverlap * yOverlap) / area;
}

/**
 * Pure 2D FLIP travel planner:
 * - Only runs when `changedSessionIds` is non-empty (no travel for appear/leave/reorder/height-only).
 * - Budget of `maxItems` (default 8, docs/plans/web-ui-motion.md §5) is spent in strict order:
 *   1. Moved Session(s): card + own dot first.
 *   2. Non-dot column pieces (cards, lane heads, overflow rows) ONE WHOLE COLUMN AT A TIME,
 *      most on-screen column first (phone: front column first; desktop: landing column, then
 *      departed column). If a column's shifting pieces (plus any overlapped fold-revealed card)
 *      do not all fit in the remaining budget, the entire column snaps — never a mix inside one
 *      column.
 *   3. Neighbour dots last with whatever slots remain.
 * - Snaps neighbours inside any lane plate whose height or top shifted (lower lanes snap with their plate).
 * - Marks fold-revealed cards whose resting slot overlaps a gliding card's old slot so they fade in
 *   over the second half of the travel without overprinting.
 */
export function planPhaseTravel(input: {
  before: ReadonlyMap<string, Box>;
  after: ReadonlyMap<string, Box>;
  changedSessionIds: ReadonlySet<string>;
  viewport: TravelViewport;
  beforeMeta?: ReadonlyMap<string, TravelItemMeta>;
  afterMeta?: ReadonlyMap<string, TravelItemMeta>;
  changedPlates?: ReadonlySet<string>;
  columnBoxes?: ReadonlyMap<string, Box>;
  prevPhases?: ReadonlyMap<string, BoardPhase>;
  nextPhases?: ReadonlyMap<string, BoardPhase>;
  maxItems?: number;
}): PhaseTravelPlan {
  const {
    before,
    after,
    changedSessionIds,
    viewport,
    beforeMeta,
    afterMeta,
    changedPlates,
    columnBoxes,
    prevPhases,
    nextPhases,
    maxItems = MAX_ANIMATED,
  } = input;

  if (changedSessionIds.size === 0 || maxItems <= 0) {
    return { moves: [], reveals: [] };
  }

  const hasMeta = Boolean(beforeMeta || afterMeta);
  const affectedLanePhases = new Set<string>();
  const affectedPhases = new Set<BoardPhase>();
  const affectedGlanceLanes = new Set<string>();
  const landingColumns = new Set<string>();
  const anchors: Anchor[] = [];

  const columnKeyOf = (meta: TravelItemMeta | undefined): string => {
    if (!meta?.phase) return 'default';
    return meta.plateKey && meta.laneKey ? `${meta.laneKey}:${meta.phase}` : meta.phase;
  };

  // Pass 1: gather affected columns/lanes, landing columns, and anchor boxes from every moved Session.
  for (const [id, to] of after) {
    const sid = sessionIdFromTravelKey(id);
    if (!changedSessionIds.has(sid)) continue;
    const from = before.get(id);
    const bMeta = beforeMeta?.get(id);
    const aMeta = afterMeta?.get(id);
    if (bMeta?.phase) {
      affectedPhases.add(bMeta.phase);
      if (bMeta.laneKey) affectedLanePhases.add(`${bMeta.laneKey}:${bMeta.phase}`);
    }
    if (aMeta?.phase) {
      affectedPhases.add(aMeta.phase);
      if (aMeta.laneKey) affectedLanePhases.add(`${aMeta.laneKey}:${aMeta.phase}`);
      landingColumns.add(columnKeyOf(aMeta));
    }
    if (bMeta?.inGlanceDotRow && bMeta.laneKey) affectedGlanceLanes.add(bMeta.laneKey);
    if (aMeta?.inGlanceDotRow && aMeta.laneKey) affectedGlanceLanes.add(aMeta.laneKey);
    if (from && from.width > 0 && from.height > 0) {
      anchors.push({ box: from, laneKey: bMeta?.laneKey ?? null, phase: bMeta?.phase ?? null });
    }
    if (to.width > 0 && to.height > 0) {
      anchors.push({ box: to, laneKey: aMeta?.laneKey ?? null, phase: aMeta?.phase ?? null });
    }
  }

  // Also include prev/next phases for moved sessions even if the moved element was folded/absent.
  if (prevPhases && nextPhases) {
    for (const sid of changedSessionIds) {
      const p0 = prevPhases.get(sid);
      const p1 = nextPhases.get(sid);
      if (p0) affectedPhases.add(p0);
      if (p1) {
        affectedPhases.add(p1);
        landingColumns.add(p1);
      }
    }
  }

  interface MoveCandidate {
    step: PhaseTravelStep;
    from: Box;
    to: Box;
    colKey: string;
    isDot: boolean;
    viewDist: number;
    anchorDist: number;
    order: number;
  }

  const movedCandidates: MoveCandidate[] = [];
  const columnGroups = new Map<
    string,
    { key: string; pieces: MoveCandidate[]; firstOrder: number }
  >();
  const neighbourDots: MoveCandidate[] = [];
  const revealCandidates: Array<{ id: string; to: Box; order: number }> = [];
  let order = 0;

  // Pass 2: classify moved items, whole-column non-dot neighbours, neighbour dots, and fold-revealed cards.
  for (const [id, to] of after) {
    const idx = order++;
    const from = before.get(id);
    const meta = afterMeta?.get(id) ?? beforeMeta?.get(id);

    if (!from) {
      // Candidate fold-revealed card: already existed in this same column before the update
      // (was hidden behind `还有 N`), now mounted in an affected column whose plate did not change.
      if (
        id.startsWith('card:') &&
        prevPhases &&
        nextPhases &&
        to.width > 0 &&
        to.height > 0 &&
        viewportDistance(to, viewport) < Infinity
      ) {
        const sid = sessionIdFromTravelKey(id);
        const prevPhase = prevPhases.get(sid);
        const nextPhase = nextPhases.get(sid);
        const sameColumnAlready = prevPhase !== undefined && prevPhase === nextPhase;
        const plateSnapped = Boolean(meta?.plateKey && changedPlates?.has(meta.plateKey));
        const inAffectedColumn = hasMeta
          ? meta?.plateKey
            ? Boolean(meta.laneKey && meta.phase && affectedLanePhases.has(`${meta.laneKey}:${meta.phase}`))
            : Boolean(meta?.phase && affectedPhases.has(meta.phase))
          : true;
        if (sameColumnAlready && !plateSnapped && inAffectedColumn) {
          revealCandidates.push({ id, to, order: idx });
        }
      }
      continue;
    }

    if (from.width <= 0 || from.height <= 0 || to.width <= 0 || to.height <= 0) continue;
    const dx = from.left - to.left;
    const dy = from.top - to.top;
    if (Math.abs(dx) < LIVE_TRAVEL_MIN_DELTA_PX && Math.abs(dy) < LIVE_TRAVEL_MIN_DELTA_PX) {
      continue;
    }
    const viewDist = Math.min(viewportDistance(from, viewport), viewportDistance(to, viewport));
    if (viewDist === Infinity) continue;

    const sid = sessionIdFromTravelKey(id);
    const moved = changedSessionIds.has(sid);
    const isDot = id.startsWith('dot:');
    const colKey = columnKeyOf(meta);

    if (moved) {
      movedCandidates.push({
        step: { id, dx, dy, moved: true },
        from,
        to,
        colKey,
        isDot,
        viewDist,
        anchorDist: 0,
        order: idx,
      });
      continue;
    }

    // Neighbour eligibility:
    // 1. Snap with its lane plate whenever that plate changed height or shifted vertically.
    if (meta?.plateKey && changedPlates?.has(meta.plateKey)) {
      continue;
    }
    // 2. Only glide neighbours in affected columns (or the moved Bot's Glance dot row).
    if (hasMeta) {
      if (meta?.inGlanceDotRow) {
        if (!meta.laneKey || !affectedGlanceLanes.has(meta.laneKey)) continue;
      } else if (meta?.plateKey) {
        if (!meta.laneKey || !meta.phase || !affectedLanePhases.has(`${meta.laneKey}:${meta.phase}`)) {
          continue;
        }
      } else if (meta?.phase) {
        if (!affectedPhases.has(meta.phase)) continue;
      }
    }

    const anchorDist = Math.min(
      nearestAnchorDistance(from, meta, anchors),
      nearestAnchorDistance(to, meta, anchors),
    );
    const candidate: MoveCandidate = {
      step: { id, dx, dy, moved: false },
      from,
      to,
      colKey,
      isDot,
      viewDist,
      anchorDist,
      order: idx,
    };

    if (isDot) {
      neighbourDots.push(candidate);
    } else {
      let group = columnGroups.get(colKey);
      if (!group) {
        group = { key: colKey, pieces: [], firstOrder: idx };
        columnGroups.set(colKey, group);
      }
      group.pieces.push(candidate);
    }
  }

  // Pass 3: spend the budget of `maxItems` (8) strictly in order:
  // 1) Moved card & its own dot first.
  movedCandidates.sort((a, b) => Number(a.isDot) - Number(b.isDot) || a.viewDist - b.viewDist || a.order - b.order);

  const selectedMoves: MoveCandidate[] = [];
  const selectedRevealIds = new Set<string>();
  const selectedReveals: Array<{ id: string; order: number }> = [];

  for (const candidate of movedCandidates) {
    if (selectedMoves.length + selectedReveals.length >= maxItems) break;
    selectedMoves.push(candidate);
  }

  // Pair any fold-revealed card directly overlapped by a moved card's departing slot.
  for (const reveal of revealCandidates) {
    if (selectedMoves.length + selectedReveals.length >= maxItems) break;
    if (selectedRevealIds.has(reveal.id)) continue;
    if (selectedMoves.some((m) => !m.isDot && boxesOverlap(m.from, reveal.to))) {
      selectedRevealIds.add(reveal.id);
      selectedReveals.push({ id: reveal.id, order: reveal.order });
    }
  }

  // 2) Cards & lane heads one WHOLE column at a time: most on-screen column first, then landing
  //    column before departed column. If the whole column (plus its overlapped fold reveals) does
  //    not fit in what is left of the budget, skip the whole column so it snaps cleanly.
  const rankedColumns = [...columnGroups.values()].map((group) => {
    const colBox = columnBoxes?.get(group.key);
    const onScreenRatio = colBox
      ? visibleAreaRatio(colBox, viewport)
      : group.pieces.reduce(
          (sum, piece) => sum + Math.max(visibleAreaRatio(piece.from, viewport), visibleAreaRatio(piece.to, viewport)),
          0,
        ) / Math.max(1, group.pieces.length);
    const isLanding = landingColumns.has(group.key);
    return { ...group, onScreenRatio, isLanding };
  });

  rankedColumns.sort((a, b) => {
    if (Math.abs(a.onScreenRatio - b.onScreenRatio) > 0.02) {
      return b.onScreenRatio - a.onScreenRatio;
    }
    if (a.isLanding !== b.isLanding) {
      return Number(b.isLanding) - Number(a.isLanding);
    }
    return a.firstOrder - b.firstOrder;
  });

  for (const group of rankedColumns) {
    const remaining = maxItems - (selectedMoves.length + selectedReveals.length);
    if (remaining <= 0) break;
    const groupReveals = revealCandidates.filter(
      (r) => !selectedRevealIds.has(r.id) && group.pieces.some((p) => boxesOverlap(p.from, r.to)),
    );
    if (group.pieces.length + groupReveals.length > remaining) {
      // Whole column snaps: never animate a partial mix of cards/heads inside one column.
      continue;
    }
    for (const piece of group.pieces) selectedMoves.push(piece);
    for (const reveal of groupReveals) {
      selectedRevealIds.add(reveal.id);
      selectedReveals.push({ id: reveal.id, order: reveal.order });
    }
  }

  // 3) Other dots last with whatever budget remains (a snapping 6 px dot is not seen).
  neighbourDots.sort(
    (a, b) => a.viewDist - b.viewDist || a.anchorDist - b.anchorDist || a.order - b.order,
  );
  for (const dot of neighbourDots) {
    if (selectedMoves.length + selectedReveals.length >= maxItems) break;
    selectedMoves.push(dot);
  }

  selectedMoves.sort((a, b) => a.order - b.order);
  selectedReveals.sort((a, b) => a.order - b.order);

  return {
    moves: selectedMoves.map((entry) => entry.step),
    reveals: selectedReveals.map((entry) => entry.id),
  };
}

/** Cancel every running live column-change WAAPI animation and clear flying card backings under `root`. */
export function cancelLiveTravelAnimations(root: Element | null | undefined): void {
  if (!root) return;
  if (typeof root.getAnimations === 'function') {
    for (const animation of root.getAnimations({ subtree: true })) {
      if (animation.id === LIVE_TRAVEL_ANIMATION_ID) {
        animation.cancel();
      }
    }
  }
  root.querySelectorAll(`[${LIVE_FLYING_ATTR}]`).forEach((el) => {
    el.removeAttribute(LIVE_FLYING_ATTR);
  });
}
