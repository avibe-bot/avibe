// Pull-open flight engine for 现场 (docs/plans/2026-12-20-live-board.md §6, §7).
//
// Both layouts (`Glance` and `Board`/`BoardPhone`) stay mounted. One progress value `p` in [0, 1]
// drives every element between its summary rect (p = 0) and its board rect (p = 1). While dragging,
// the pointer sets `p` directly; on release (or tap), an exact damped-spring step (190 / 27.5 / 1)
// carries `p` to 0 or 1, preserving release velocity and remaining catchable mid-flight.
//
// Positions are measured once when the move starts. Each frame writes only `transform` and `opacity`
// on content (plus rect/radius/opacity on childless glass plates inside an isolated fixed holder).
// At rest (p = 0 or 1) every inline style and plate is removed, leaving the board and phone's native
// horizontal scroll-snap untouched. Reduced motion cross-fades on `--motion-duration-fast` with no
// travel, and treats a drag on the handle as a tap.
import { readMotionMs } from '@/lib/motion';

import { LIVE_FLYING_ATTR, cancelLiveTravelAnimations } from './boardPhaseTravel';

export type MorphState = 'closed' | 'open' | 'morph';
export type MorphSide = 'closed' | 'open';

export interface MorphRect {
  x: number;
  y: number;
  w: number;
  h: number;
  cx: number;
  cy: number;
}

export interface SpringConfig {
  stiffness: number;
  damping: number;
  mass: number;
  restDelta: number;
  restSpeed: number;
}

export interface SpringState {
  value: number;
  velocity: number;
}

export interface SpringStepResult extends SpringState {
  done: boolean;
}

/** Owner-approved pull-open spring (plan §7): stiffness 190, damping 27.5, mass 1. */
export const MORPH_SPRING: SpringConfig = {
  stiffness: 190,
  damping: 27.5,
  mass: 1,
  restDelta: 0.0015,
  restSpeed: 0.02,
};

/** Pointer movement in px before a press becomes a drag; less is a tap (plan §7). */
export const DRAG_SLOP_PX = 6;
/** Flick velocity threshold in px/ms (downward positive): faster goes the way of the flick (plan §7). */
export const FLICK_VELOCITY_PX_PER_MS = 0.3;
/** Progress threshold when released slowly: > 0.5 opens, <= 0.5 closes (plan §7). */
export const RELEASE_PROGRESS_THRESHOLD = 0.5;
/** Floor on handle-to-handle travel distance so short viewports stay controllable. */
export const MIN_TRAVEL_SPAN_PX = 120;
/**
 * Samples older than this at release count as a still finger (zero velocity, no flick).
 * Intentionally kept distinct from `motion.ts`'s `releaseVelocity`, which averages across
 * `RELEASE_WINDOW_MS` rather than hard-zeroing a paused finger before lift (plan §7).
 */
export const RECENT_TRACK_MAX_AGE_MS = 90;
/** Trailing window (ms) used to measure flick velocity so an earlier stationary hold never dilutes a flick. */
export const RECENT_TRACK_WINDOW_MS = 100;
/** Max hold duration (ms) for a reduced-motion press/drag on the handle to count as a tap. */
export const REDUCED_TAP_MAX_DURATION_MS = 800;
/** Max horizontal drift (px) from pointerdown for a reduced-motion gesture to count as a tap. */
export const REDUCED_TAP_MAX_DRIFT_X_PX = 80;
/** Max vertical drift (px) from pointerdown for a reduced-motion gesture to count as a tap. */
export const REDUCED_TAP_MAX_DRIFT_Y_PX = 240;

export function clamp(x: number, min = 0, max = 1): number {
  return Math.min(max, Math.max(min, x));
}

/** Smoothstep of `x` across `[a, b]` (denoted `ss(a, b)` in plan §7). */
export function smoothstep(a: number, b: number, x: number): number {
  if (a === b) return x < a ? 0 : 1;
  const t = clamp((x - a) / (b - a), 0, 1);
  return t * t * (3 - 2 * t);
}

export function mix(a: number, b: number, t: number): number {
  return a + (b - a) * t;
}

export function roundPx(n: number): string {
  return `${Math.round(n * 100) / 100}px`;
}

/**
 * Handle chevron SVG path: `k = 1` points down (closed), `k = 0` is a flat bar (mid-flight),
 * `k = -1` points up (open).
 */
export function chevronPath(k: number): string {
  const outer = Math.round((9 - 2.2 * k) * 100) / 100;
  const tip = Math.round((9 + 2.2 * k) * 100) / 100;
  return `M4.5 ${outer} L9 ${tip} L13.5 ${outer}`;
}

/**
 * Advance a damped harmonic oscillator analytically over `dtSec` seconds.
 * Unconditionally stable for any frame delta and mathematically identical across frame rates.
 */
export function stepSpring(
  state: SpringState,
  target: number,
  dtSec: number,
  config: SpringConfig = MORPH_SPRING,
): SpringStepResult {
  const { stiffness, damping, mass, restDelta, restSpeed } = config;
  const x0 = state.value - target;
  const v0 = state.velocity;

  if (Math.abs(x0) <= restDelta && Math.abs(v0) <= restSpeed) {
    return { value: target, velocity: 0, done: true };
  }
  if (dtSec <= 0) {
    return { value: state.value, velocity: state.velocity, done: false };
  }

  const w0 = Math.sqrt(stiffness / mass);
  const zeta = damping / (2 * Math.sqrt(stiffness * mass));
  let x: number;
  let v: number;

  if (zeta < 1 - 1e-6) {
    const wd = w0 * Math.sqrt(1 - zeta * zeta);
    const decay = Math.exp(-zeta * w0 * dtSec);
    const cos = Math.cos(wd * dtSec);
    const sin = Math.sin(wd * dtSec);
    const A = x0;
    const B = (v0 + zeta * w0 * x0) / wd;
    x = decay * (A * cos + B * sin);
    v = decay * ((B * wd - zeta * w0 * A) * cos - (A * wd + zeta * w0 * B) * sin);
  } else if (zeta > 1 + 1e-6) {
    const gamma = w0 * Math.sqrt(zeta * zeta - 1);
    const r1 = -zeta * w0 + gamma;
    const r2 = -zeta * w0 - gamma;
    const c1 = (v0 - r2 * x0) / (2 * gamma);
    const c2 = (r1 * x0 - v0) / (2 * gamma);
    const e1 = Math.exp(r1 * dtSec);
    const e2 = Math.exp(r2 * dtSec);
    x = c1 * e1 + c2 * e2;
    v = c1 * r1 * e1 + c2 * r2 * e2;
  } else {
    const decay = Math.exp(-w0 * dtSec);
    const B = v0 + w0 * x0;
    x = decay * (x0 + B * dtSec);
    v = decay * (v0 - w0 * B * dtSec);
  }

  if (Math.abs(x) <= restDelta && Math.abs(v) <= restSpeed) {
    return { value: target, velocity: 0, done: true };
  }
  return { value: target + x, velocity: v, done: false };
}

/**
 * Signed travel distance from closed foot center to open pill center (plan §7).
 * Preserves sign so a tall summary whose foot sits below the open pill still follows the handle
 * instead of inverting drag direction, with a `MIN_TRAVEL_SPAN_PX` magnitude floor.
 */
export function computeTravelSpan(closedHandleCenterY: number, openHandleCenterY: number): number {
  const diff = openHandleCenterY - closedHandleCenterY;
  const magnitude = Math.max(MIN_TRAVEL_SPAN_PX, Math.abs(diff));
  return diff < 0 ? -magnitude : magnitude;
}

/** Progress `p` in [0, 1] from a drag starting at `startProgress` over signed `spanPx`. */
export function dragProgress(startProgress: number, deltaY: number, spanPx: number): number {
  const denom = Math.abs(spanPx) < 1 ? (spanPx < 0 ? -1 : 1) : spanPx;
  return clamp(startProgress + deltaY / denom, 0, 1);
}

/**
 * Release velocity in px/ms (downward positive) from recent `[timeStamp, clientY]` samples.
 * Returns 0 if the finger paused (`>= RECENT_TRACK_MAX_AGE_MS`) before lifting, and excludes
 * earlier stationary-hold samples outside `RECENT_TRACK_WINDOW_MS` so a brief hold before a
 * short flick never dilutes the flick velocity.
 */
export function computeTrackVelocity(
  track: readonly (readonly [number, number])[],
  releaseTimeMs: number,
): number {
  if (track.length < 2) return 0;
  const last = track[track.length - 1]!;
  if (releaseTimeMs - last[0] >= RECENT_TRACK_MAX_AGE_MS) return 0;

  let first = last;
  for (let i = track.length - 2; i >= 0; i -= 1) {
    const sample = track[i]!;
    if (last[0] - sample[0] <= RECENT_TRACK_WINDOW_MS) {
      first = sample;
    } else {
      break;
    }
  }
  if (first === last) {
    const prev = track[track.length - 2]!;
    if (last[0] - prev[0] > RECENT_TRACK_WINDOW_MS * 2) return 0;
    first = prev;
  }
  const dt = last[0] - first[0];
  return dt > 0 ? (last[1] - first[1]) / dt : 0;
}

/** Decide whether a released drag opens (1) or closes (0), honoring signed `spanPx` (plan §7). */
export function decideReleaseTarget(
  progress: number,
  velocityPxPerMs: number,
  spanPx = 1,
): 0 | 1 {
  const directed = spanPx < 0 ? -velocityPxPerMs : velocityPxPerMs;
  if (directed > FLICK_VELOCITY_PX_PER_MS) return 1;
  if (directed < -FLICK_VELOCITY_PX_PER_MS) return 0;
  return progress > RELEASE_PROGRESS_THRESHOLD ? 1 : 0;
}

/** Convert pointer velocity (px/ms) to spring progress velocity (progress units / s). */
export function velocityToProgressPerSec(velocityPxPerMs: number, spanPx: number): number {
  const denom = Math.abs(spanPx) < 1 ? (spanPx < 0 ? -1 : 1) : spanPx;
  return (velocityPxPerMs / denom) * 1000;
}

/** Handle chevron path and word opacities at progress `p` (plan §6, §7). */
export function evaluateHandleMorph(p: number): {
  path: string;
  expandOpacity: number;
  collapseOpacity: number;
} {
  return {
    path: chevronPath(mix(1, -1, smoothstep(0.2, 0.8, p))),
    expandOpacity: 1 - smoothstep(0.22, 0.5, p),
    collapseOpacity: smoothstep(0.5, 0.78, p),
  };
}

/** Reduced-motion cross-fade opacities at progress `p` (plan §7: no travel, opacity only). */
export function evaluateReducedCrossfade(p: number): {
  summaryOpacity: number;
  boardOpacity: number;
} {
  const clamped = clamp(p, 0, 1);
  return {
    summaryOpacity: 1 - clamped,
    boardOpacity: clamped,
  };
}

/** Progress window over which the handle's opaque `live-raised` backing enters as the foot leaves the sheet. */
const HANDLE_BACKING_START = 0.05;
const HANDLE_BACKING_END = 0.35;
const DEFAULT_HANDLE_FAST_MS = 160;
const DEFAULT_HANDLE_BASE_MS = 240;

/** Base z-index for cards during pull-open/close flights (`stuck: 5 < go: 6 < wait: 7 < done: 8`). */
export const MORPH_CARD_BASE_Z_INDEX = 5;
/** Default smoothstep opacity window for `ride` pieces (`mk:`, `more:`). */
export const RIDE_FADE_DEFAULT = { from: 0.4, to: 0.9 } as const;
/** Late smoothstep opacity window for lane-head 「N 件找你 ›」 (`asks:`), entering as the plate nears width. */
export const LANE_ASKS_FADE = { from: 0.82, to: 1 } as const;

/**
 * Pure opacity curve for the handle's opaque `live-raised` backing during flight (plan §6):
 * ramps `0 -> 1` on `ss(0.05, 0.35, p)` as the foot leaves the closed summary sheet, and runs
 * backwards (`1 -> 0`) on closing as the foot rejoins the sheet.
 */
export function evaluateHandleBacking(p: number): number {
  return smoothstep(HANDLE_BACKING_START, HANDLE_BACKING_END, p);
}

/**
 * Stacking z-index for a card during opening/closing morph flight so a later column
 * (`stuck` < `go` < `wait` < `done`) always paints above an earlier one (and all stay
 * beneath the sticky column header `z-10` and elevated handle layer).
 */
export function morphCardColumnZIndex(phase: string | null | undefined): number {
  switch (phase) {
    case 'stuck':
      return MORPH_CARD_BASE_Z_INDEX;
    case 'go':
      return MORPH_CARD_BASE_Z_INDEX + 1;
    case 'wait':
      return MORPH_CARD_BASE_Z_INDEX + 2;
    case 'done':
      return MORPH_CARD_BASE_Z_INDEX + 3;
    default:
      return MORPH_CARD_BASE_Z_INDEX;
  }
}

/** Pure opacity curve for `ride` pieces (`mk:`, `more:`, and lane-head `asks:`). */
export function evaluateRideOpacity(
  p: number,
  fadeFrom: number = RIDE_FADE_DEFAULT.from,
  fadeTo: number = RIDE_FADE_DEFAULT.to,
): number {
  return smoothstep(fadeFrom, fadeTo, p);
}

export function rectFromBox(x: number, y: number, w: number, h: number): MorphRect {
  return { x, y, w, h, cx: x + w / 2, cy: y + h / 2 };
}

export function rectOf(el: Element): MorphRect {
  const r = el.getBoundingClientRect();
  return rectFromBox(r.left, r.top, r.width, r.height);
}

export function isRectShown(r: MorphRect, vw: number, vh: number): boolean {
  return r.w > 0 && r.x < vw - 2 && r.x + r.w > 2 && r.y < vh + 260 && r.y + r.h > -260;
}

export function horizontalOverlap(r: MorphRect, vw: number): number {
  return Math.min(r.x + r.w, vw) - Math.max(r.x, 0);
}

export function horizontalOverlapInRange(r: MorphRect, left: number, right: number): number {
  return Math.min(r.x + r.w, right) - Math.max(r.x, left);
}

// ---- Pure pairing planner (testable without DOM) ----

export interface MorphItemInput<T = string> {
  ref: T;
  key: string;
  rect: MorphRect;
  /** True when the item scales between summary and board (`data-live-ms`). */
  scalable?: boolean;
  /** True for late board fade-ins (`data-live-late`: 0.82..1 instead of 0.5..1). */
  late?: boolean;
  /** False when the element sits in a non-front phone column (peeking edge). */
  inFrontColumn?: boolean;
  /** Owning plate key (used to enforce at most one paired `card:` line per Bot). */
  plateKey?: string | null;
  /** Bot handle on a summary dot (for `more:<bot>:<phase>` pairing). */
  dotBot?: string | null;
  /** Phase on a summary dot (for `more:<bot>:<phase>` pairing). */
  dotPhase?: string | null;
  /** Title rect inside a summary line or board card (for title-onto-title `xfade`). */
  titleRect?: MorphRect;
  /** Mark rect inside a board card (origin for `grow(dot, card)`). */
  markRect?: MorphRect;
  /** Content/text rect inside a board card (`rect` inset by CSS padding). */
  textRect?: MorphRect;
}

/** Linearly travelling head name box (`solid` with `transform-origin: 0 50%`). */
export interface TravellingNameRect {
  fromX: number;
  toX: number;
  fromW: number;
  toW: number;
  fromCy: number;
  toCy: number;
  fromH: number;
  toH: number;
}

function intersectLinearPositive(
  lo: number,
  hi: number,
  a: number,
  b: number,
): [number, number] {
  if (b === 0) return a > 0 ? [lo, hi] : [1, 0];
  const root = -a / b;
  return b > 0 ? [Math.max(lo, root), hi] : [lo, Math.min(hi, root)];
}

/**
 * Exact progress `p ∈ [0, 1]` when a linearly travelling head name (`solid` with
 * `transform-origin: 0 50%`) finishes crossing a card's text box (`card rect` less padding).
 * Returns `null` when the name never overlaps the text box during `p ∈ [0, 1]`.
 */
export function headNameClearProgress(
  name: TravellingNameRect,
  cardText: MorphRect,
): number | null {
  if (cardText.w <= 0 || cardText.h <= 0) return null;
  const x0a = name.fromX;
  const x0b = name.toX;
  const x1a = name.fromX + name.fromW;
  const x1b = name.toX + name.toW;
  const y0a = name.fromCy - name.fromH / 2;
  const y0b = name.toCy - name.toH / 2;
  const y1a = name.fromCy + name.fromH / 2;
  const y1b = name.toCy + name.toH / 2;

  const tLeft = cardText.x;
  const tRight = cardText.x + cardText.w;
  const tTop = cardText.y;
  const tBottom = cardText.y + cardText.h;

  let lo = 0;
  let hi = 1;
  [lo, hi] = intersectLinearPositive(lo, hi, x1a - tLeft, x1b - x1a);
  [lo, hi] = intersectLinearPositive(lo, hi, tRight - x0a, -(x0b - x0a));
  [lo, hi] = intersectLinearPositive(lo, hi, y1a - tTop, y1b - y1a);
  [lo, hi] = intersectLinearPositive(lo, hi, tBottom - y0a, -(y0b - y0a));

  if (hi - lo <= 1e-6) return null;
  return hi;
}

export interface MorphPlateInput<T = string> {
  ref: T;
  key: string;
  rect: MorphRect;
  radii: [number, number, number, number];
  look: string;
}

export interface MorphPlateHintInput {
  key: string;
  rect: MorphRect;
}

export type MorphItemAction<T = string> =
  | { kind: 'solid'; a: T; b: T; dx: number; dy: number; scale: number; lead: boolean; isHandle: boolean }
  | { kind: 'say'; a: T; b: T; dx: number; dy: number; nx: number; ny: number }
  | { kind: 'ride'; b: T; dx: number; dy: number; fadeFrom: number; fadeTo: number }
  | { kind: 'xfade'; a: T; b: T; dx: number; dy: number }
  | { kind: 'grow'; dot: T; card: T; dx: number; dy: number; originX: number; originY: number }
  | { kind: 'toPoint'; dot: T; dx: number; dy: number }
  | { kind: 'fadeIn'; b: T; from: number }
  | { kind: 'fadeOut'; a: T }
  | { kind: 'fastFadeOut'; a: T };

export interface MorphPlateAction<T = string> {
  key: string;
  fromRef: T | null;
  toRef: T | null;
  fromLook: string | null;
  toLook: string | null;
  fromRect: MorphRect;
  toRect: MorphRect;
  fromRadii: [number, number, number, number];
  toRadii: [number, number, number, number];
  quick: boolean;
  isHandle: boolean;
}

export interface MorphPlan<TItem = string, TPlate = string> {
  actions: MorphItemAction<TItem>[];
  plates: MorphPlateAction<TPlate>[];
  span: number | null;
}

function collectItems<T>(
  items: readonly MorphItemInput<T>[],
  onlyShown: boolean,
  vw: number,
  vh: number,
): { map: Map<string, MorphItemInput<T>>; loose: MorphItemInput<T>[] } {
  const map = new Map<string, MorphItemInput<T>>();
  const loose: MorphItemInput<T>[] = [];
  for (const item of items) {
    if (onlyShown && !isRectShown(item.rect, vw, vh)) continue;
    if (
      item.key === 'in' ||
      item.key === 'out' ||
      (onlyShown && item.inFrontColumn === false)
    ) {
      loose.push(item);
      continue;
    }
    const prev = map.get(item.key);
    if (prev && horizontalOverlap(prev.rect, vw) >= horizontalOverlap(item.rect, vw)) {
      if (onlyShown) loose.push(item);
      continue;
    }
    if (prev && onlyShown) loose.push(prev);
    map.set(item.key, item);
  }
  return { map, loose };
}

function collectPlates<T>(
  plates: readonly MorphPlateInput<T>[],
  onlyShown: boolean,
  vw: number,
  vh: number,
): Map<string, MorphPlateInput<T>> {
  const map = new Map<string, MorphPlateInput<T>>();
  for (const plate of plates) {
    if (onlyShown && !isRectShown(plate.rect, vw, vh)) continue;
    const prev = map.get(plate.key);
    if (prev && horizontalOverlap(prev.rect, vw) >= horizontalOverlap(plate.rect, vw)) continue;
    map.set(plate.key, plate);
  }
  return map;
}

/**
 * Pure pairing table and glass-plate planner (exact port of prototype `morph.ts`, plan §7).
 */
export function planMorphPairing<TItem = string, TPlate = string>(input: {
  itemsA: readonly MorphItemInput<TItem>[];
  itemsB: readonly MorphItemInput<TItem>[];
  platesA: readonly MorphPlateInput<TPlate>[];
  platesB: readonly MorphPlateInput<TPlate>[];
  plateHintsB: readonly MorphPlateHintInput[];
  vw: number;
  vh: number;
  /** Horizontal bounds of the phone/compact scroller (defaults to `[0, vw]`). */
  scrollerBounds?: { left: number; right: number };
}): MorphPlan<TItem, TPlate> {
  const { vw, vh } = input;
  const scrollerLeft = input.scrollerBounds?.left ?? 0;
  const scrollerRight = input.scrollerBounds?.right ?? vw;
  const scrollerW = Math.max(1, scrollerRight - scrollerLeft);
  const a = collectItems(input.itemsA, false, vw, vh);
  const b = collectItems(input.itemsB, true, vw, vh);
  const pa = collectPlates(input.platesA, false, vw, vh);
  const pb = collectPlates(input.platesB, true, vw, vh);
  const actions: MorphItemAction<TItem>[] = [];
  const used = new Set<string>();
  const pairedLinePlates = new Set<string>();
  let span: number | null = null;

  const travellingNames: TravellingNameRect[] = [];
  for (const [key, bv] of b.map) {
    if (!key.startsWith('name:')) continue;
    const av = a.map.get(key);
    if (!av) continue;
    const scale = bv.scalable && bv.rect.w > 0 ? av.rect.w / bv.rect.w : 1;
    travellingNames.push({
      fromX: av.rect.x,
      toX: bv.rect.x,
      fromW: bv.rect.w * scale,
      toW: bv.rect.w,
      fromCy: av.rect.cy,
      toCy: bv.rect.cy,
      fromH: bv.rect.h * scale,
      toH: bv.rect.h,
    });
  }

  const pushFadeIn = (bv: MorphItemInput<TItem>) => {
    actions.push({ kind: 'fadeIn', b: bv.ref, from: bv.late ? 0.82 : 0.5 });
  };

  // In a phone front column, delay a card's fade-in until every crossing travelling head's name
  // has left the card's text box (card rect less padding), never before 0.5, ending at 1.
  const pushFrontCardFadeIn = (bv: MorphItemInput<TItem>) => {
    let from = bv.late ? 0.82 : 0.5;
    const cardText = bv.textRect ?? bv.rect;
    for (const headName of travellingNames) {
      const clearAt = headNameClearProgress(headName, cardText);
      if (clearAt !== null && clearAt < 1) {
        from = Math.max(from, Math.min(0.96, clearAt));
      }
    }
    actions.push({ kind: 'fadeIn', b: bv.ref, from });
  };

  for (const [key, bv] of b.map) {
    const av = a.map.get(key);
    if (key.startsWith('say:') && av) {
      const bot = key.slice(4);
      const an = a.map.get(`name:${bot}`);
      const bn = b.map.get(`name:${bot}`);
      actions.push({
        kind: 'say',
        a: av.ref,
        b: bv.ref,
        dx: av.rect.x - bv.rect.x,
        dy: av.rect.cy - bv.rect.cy,
        nx: an && bn ? an.rect.x - bn.rect.x : 0,
        ny: an && bn ? an.rect.cy - bn.rect.cy : 0,
      });
      used.add(key);
    } else if (key.startsWith('asks:')) {
      const bot = key.slice(5);
      const an = a.map.get(`name:${bot}`);
      const bn = b.map.get(`name:${bot}`);
      if (an && bn) {
        const plateA = pa.get(`bot:${bot}`);
        const plateB = pb.get(`bot:${bot}`);
        // Vertically ride the lane head (`name:<bot>`); horizontally track the lane plate's
        // right edge on desktop (where the plate widens symmetrically) so right-aligned
        // 「N 件找你 ›」 never pokes past the glass plate's right edge while fading in.
        const dx =
          plateA && plateB
            ? plateA.rect.x + plateA.rect.w - (plateB.rect.x + plateB.rect.w)
            : an.rect.x - bn.rect.x;
        actions.push({
          kind: 'ride',
          b: bv.ref,
          dx,
          dy: an.rect.cy - bn.rect.cy,
          fadeFrom: LANE_ASKS_FADE.from,
          fadeTo: LANE_ASKS_FADE.to,
        });
      } else {
        actions.push({ kind: 'fadeIn', b: bv.ref, from: LANE_ASKS_FADE.from });
      }
    } else if (key.startsWith('mk:')) {
      const phase = key.slice(3);
      const aw = a.map.get(`w:${phase}`);
      const bw = b.map.get(`w:${phase}`);
      if (aw && bw) {
        actions.push({
          kind: 'ride',
          b: bv.ref,
          dx: aw.rect.x - bw.rect.x,
          dy: aw.rect.cy - bw.rect.cy,
          fadeFrom: RIDE_FADE_DEFAULT.from,
          fadeTo: RIDE_FADE_DEFAULT.to,
        });
      } else {
        pushFadeIn(bv);
      }
    } else if (key.startsWith('more:')) {
      const [, bot, phase] = key.split(':');
      let firstDot: MorphItemInput<TItem> | undefined;
      for (const [ak, candidate] of a.map) {
        if (
          ak.startsWith('dot:') &&
          candidate.dotBot === bot &&
          candidate.dotPhase === phase &&
          !b.map.has(`card:${ak.slice(4)}`)
        ) {
          firstDot = candidate;
          break;
        }
      }
      if (firstDot) {
        actions.push({
          kind: 'ride',
          b: bv.ref,
          dx: firstDot.rect.cx - bv.rect.x - 4,
          dy: firstDot.rect.cy - bv.rect.cy,
          fadeFrom: RIDE_FADE_DEFAULT.from,
          fadeTo: RIDE_FADE_DEFAULT.to,
        });
      } else {
        pushFadeIn(bv);
      }
    } else if (key.startsWith('card:')) {
      const id = key.slice(5);
      const dot = a.map.get(`dot:${id}`);
      if (horizontalOverlapInRange(bv.rect, scrollerLeft, scrollerRight) < bv.rect.w * 0.5) {
        pushFadeIn(bv);
      } else if (av && (av.plateKey == null || !pairedLinePlates.has(av.plateKey))) {
        if (av.plateKey != null) pairedLinePlates.add(av.plateKey);
        const at = av.titleRect ?? av.rect;
        const bt = bv.titleRect ?? bv.rect;
        actions.push({
          kind: 'xfade',
          a: av.ref,
          b: bv.ref,
          dx: at.x - bt.x,
          dy: at.y - bt.y,
        });
        used.add(key);
      } else if (dot && !b.map.has(`dot:${id}`)) {
        const mark = bv.markRect ?? bv.rect;
        actions.push({
          kind: 'grow',
          dot: dot.ref,
          card: bv.ref,
          dx: dot.rect.cx - mark.cx,
          dy: dot.rect.cy - mark.cy,
          originX: mark.cx - bv.rect.x,
          originY: mark.cy - bv.rect.y,
        });
        used.add(`dot:${id}`);
      } else {
        pushFrontCardFadeIn(bv);
      }
    } else if (av) {
      const scale = bv.scalable && bv.rect.w > 0 ? av.rect.w / bv.rect.w : 1;
      const isHandle = key === 'handle';
      actions.push({
        kind: 'solid',
        a: av.ref,
        b: bv.ref,
        dx: av.rect.x - bv.rect.x,
        dy: av.rect.cy - bv.rect.cy,
        scale,
        lead: key.startsWith('dot:'),
        isHandle,
      });
      used.add(key);
      if (isHandle) {
        span = computeTravelSpan(av.rect.cy, bv.rect.cy);
      }
    } else {
      pushFadeIn(bv);
    }
  }

  for (const loose of b.loose) pushFadeIn(loose);
  for (const loose of a.loose) actions.push({ kind: 'fadeOut', a: loose.ref });

  for (const [key, av] of a.map) {
    if (used.has(key)) continue;
    if (key.startsWith('dot:')) {
      const id = key.slice(4);
      const card = b.map.get(`card:${id}`);
      const more =
        av.dotBot && av.dotPhase ? b.map.get(`more:${av.dotBot}:${av.dotPhase}`) : undefined;
      if (card) {
        const mark = card.markRect ?? card.rect;
        actions.push({
          kind: 'toPoint',
          dot: av.ref,
          dx: mark.cx - av.rect.cx,
          dy: mark.cy - av.rect.cy,
        });
      } else if (more) {
        actions.push({
          kind: 'toPoint',
          dot: av.ref,
          dx: more.rect.x + 4 - av.rect.cx,
          dy: more.rect.cy - av.rect.cy,
        });
      } else {
        actions.push({ kind: 'fadeOut', a: av.ref });
      }
    } else if (key.startsWith('card:') || key.startsWith('ask:') || key.startsWith('tail:')) {
      // Unpaired summary lines, ask lines, and tails clear within the first 12% so cards never
      // bloom over lingering summary text (plan §7).
      actions.push({ kind: 'fastFadeOut', a: av.ref });
    } else {
      actions.push({ kind: 'fadeOut', a: av.ref });
    }
  }

  // ---- Glass plates ----
  const hints = input.plateHintsB
    .filter(
      (hint) =>
        horizontalOverlapInRange(hint.rect, scrollerLeft, scrollerRight) >
          Math.min(hint.rect.w, scrollerW) * 0.5 && hint.rect.y < vh,
    )
    .sort((x, y) => x.rect.y - y.rect.y);

  const plates: MorphPlateAction<TPlate>[] = [];
  const botPlateKeys = [...pa.keys()].filter((k) => k.startsWith('bot:'));

  for (const [key, av] of pa) {
    const bv = pb.get(key);
    let toRect: MorphRect;
    let toRadii: [number, number, number, number] = [0, 0, 0, 0];
    const quick = key === 'sheet';

    if (bv) {
      toRect = bv.rect;
      toRadii = bv.radii;
    } else if (key === 'sheet') {
      toRect = av.rect;
      toRadii = av.radii;
    } else {
      const idx = hints.findIndex((h) => h.key === key);
      if (idx < 0 && hints.length > 0 && key.startsWith('bot:')) {
        const nextHint = botPlateKeys
          .slice(botPlateKeys.indexOf(key) + 1)
          .map((botKey) => hints.find((h) => h.key === botKey))
          .find(Boolean);
        const y = nextHint ? nextHint.rect.y - 10 : vh;
        toRect = rectFromBox(scrollerLeft, y, scrollerW, 0);
      } else {
        const top = idx >= 0 ? hints[idx]!.rect.y - 10 : av.rect.y + (vh - av.rect.y) * 0.4;
        const bottom = idx >= 0 && hints[idx + 1] ? hints[idx + 1]!.rect.y - 10 : vh;
        toRect = rectFromBox(scrollerLeft, top, scrollerW, Math.max(40, bottom - top));
      }
    }

    plates.push({
      key,
      fromRef: av.ref,
      toRef: bv ? bv.ref : null,
      fromLook: av.look,
      toLook: bv ? bv.look : null,
      fromRect: av.rect,
      toRect,
      fromRadii: av.radii,
      toRadii,
      quick,
      isHandle: key === 'foot',
    });
  }

  // Desktop board lanes with no summary counterpart (idle Bots omitted from Glance) open up
  // edge-to-edge between their neighbours in summary order (reverse of a phone strip closing up).
  const botPlateKeysB = [...pb.keys()].filter((k) => k.startsWith('bot:'));
  for (let i = 0; i < botPlateKeysB.length; i += 1) {
    const key = botPlateKeysB[i]!;
    if (pa.has(key)) continue;
    const bv = pb.get(key)!;
    const nextInA = botPlateKeysB
      .slice(i + 1)
      .map((botKey) => pa.get(botKey))
      .find(Boolean);
    const prevInA = botPlateKeysB
      .slice(0, i)
      .reverse()
      .map((botKey) => pa.get(botKey))
      .find(Boolean);
    const footA = pa.get('foot');
    const headA = pa.get('head');
    const fromRect = nextInA
      ? rectFromBox(nextInA.rect.x, nextInA.rect.y, nextInA.rect.w, 0)
      : prevInA
        ? rectFromBox(prevInA.rect.x, prevInA.rect.y + prevInA.rect.h, prevInA.rect.w, 0)
        : footA
          ? rectFromBox(footA.rect.x, footA.rect.y, footA.rect.w, 0)
          : headA
            ? rectFromBox(headA.rect.x, headA.rect.y + headA.rect.h, headA.rect.w, 0)
            : rectFromBox(bv.rect.x, bv.rect.y, bv.rect.w, 0);

    plates.push({
      key,
      fromRef: null,
      toRef: bv.ref,
      fromLook: null,
      toLook: bv.look,
      fromRect,
      toRect: bv.rect,
      fromRadii: [0, 0, 0, 0],
      toRadii: bv.radii,
      quick: false,
      isHandle: false,
    });
  }

  return { actions, plates, span };
}

// ---- DOM Morph Controller ----

type Op = (p: number) => void;

export interface BoardMorphCallbacks {
  getPhone: () => boolean;
  getReduced: () => boolean;
  onCommit: (open: boolean, fromLifecycle?: boolean) => void;
  onStateChange?: (state: MorphState, fromLifecycle?: boolean) => void;
}

const DEFAULT_SPAN_PX = 400;
const FALLBACK_DESKTOP_HEADER_GAP_PX = 72;

function readRadii(el: HTMLElement, r: MorphRect): [number, number, number, number] {
  const cs = getComputedStyle(el);
  const cap = Math.min(r.w, r.h) / 2;
  const parse = (value: string) => Math.min(cap, parseFloat(value) || 0);
  return [
    parse(cs.borderTopLeftRadius),
    parse(cs.borderTopRightRadius),
    parse(cs.borderBottomRightRadius),
    parse(cs.borderBottomLeftRadius),
  ];
}

function cleanEmptyStyleAttr(el: HTMLElement): void {
  // Synchronize lazy browser CSSOM style attributes (Chromium Blink `style_attribute_is_dirty_`)
  // before removing `style`, otherwise empty `style=""` attributes survive at rest.
  if (el.style.length === 0 && el.hasAttribute('style')) {
    el.removeAttribute('style');
  }
}

function isBoxMeasurable(r: MorphRect): boolean {
  return r.w > 0 || r.h > 0;
}

export class BoardMorphController {
  private root: HTMLElement | null = null;
  private callbacks: BoardMorphCallbacks;
  private state: MorphState = 'closed';
  private from: MorphSide = 'closed';
  private p = 0;
  private velocity = 0;
  private target: 0 | 1 = 0;
  private span = DEFAULT_SPAN_PX;
  private ops: Op[] = [];
  private dirty = new Set<HTMLElement>();
  private undo: (() => void)[] = [];
  private plates: HTMLElement[] = [];
  private handleEntryAnim: Animation | null = null;
  private handleSettleTimer: ReturnType<typeof setTimeout> | null = null;
  private handleSettlingEl: HTMLElement | null = null;
  private cardSettleTimer: ReturnType<typeof setTimeout> | null = null;
  private settlingCards: HTMLElement[] = [];
  private flyingMorphCards: HTMLElement[] = [];
  private rafId: number | null = null;
  private lastClosedGlanceTop: number | null = null;
  private unbindRoot: (() => void) | null = null;
  private cancelDrag: (() => void) | null = null;

  constructor(callbacks: BoardMorphCallbacks) {
    this.callbacks = callbacks;
  }

  getState(): MorphState {
    return this.state;
  }

  getProgress(): number {
    return this.p;
  }

  mount(root: HTMLElement, initialOpen: boolean): void {
    this.unmount();
    this.root = root;
    const initial: MorphSide = initialOpen ? 'open' : 'closed';
    this.state = initial;
    this.from = initial;
    this.p = initialOpen ? 1 : 0;
    this.target = initialOpen ? 1 : 0;
    this.velocity = 0;
    root.dataset.state = initial;

    if (!initialOpen) {
      this.recordClosedGlanceTop(root);
    }

    const onPointerDown = (event: PointerEvent) => {
      if (event.button !== 0 || !event.isPrimary) return;
      const handle = (event.target as Element | null)?.closest?.('[data-live-handle]');
      if (!handle || !root.contains(handle)) return;
      this.startPointerGesture(event);
    };

    const onClick = (event: MouseEvent) => {
      if (event.detail !== 0) return;
      const handle = (event.target as Element | null)?.closest?.('[data-live-handle]');
      if (!handle || !root.contains(handle)) return;
      this.toggle();
    };

    root.addEventListener('pointerdown', onPointerDown);
    root.addEventListener('click', onClick);
    this.unbindRoot = () => {
      root.removeEventListener('pointerdown', onPointerDown);
      root.removeEventListener('click', onClick);
    };
  }

  unmount(): void {
    this.stopAnimation();
    this.clearHandleSettling();
    this.clearCardSettling();
    this.cancelDrag?.();
    this.cancelDrag = null;
    this.unbindRoot?.();
    this.unbindRoot = null;
    this.clear();
    this.root = null;
  }

  /** Synchronize resting state when the `open` prop changes externally (not mid-flight). */
  syncOpen(open: boolean): void {
    if (!this.root || this.state === 'morph') return;
    const next: MorphSide = open ? 'open' : 'closed';
    this.state = next;
    this.from = next;
    this.p = open ? 1 : 0;
    this.target = open ? 1 : 0;
    this.velocity = 0;
    this.root.dataset.state = next;
    if (!open) this.recordClosedGlanceTop(this.root);
  }

  /** Toggle between closed and open (or reverse current flight target if mid-flight). */
  toggle(): void {
    const next: 0 | 1 =
      this.state === 'open' ? 0 : this.state === 'closed' ? 1 : this.target === 1 ? 0 : 1;
    this.to(next, 0);
  }

  /**
   * Cancel any active pointer drag and close (reversing an opening flight mid-way, same as pill).
   * Safe to invoke from a React lifecycle/effect (avoids `flushSync` re-entrancy).
   */
  cancelDragAndClose(): void {
    this.cancelDrag?.();
    this.cancelDrag = null;
    this.to(0, 0, true);
  }

  /**
   * Close immediately with zero flight, zero plates, and zero inline styles (used when browser
   * Back restores Inbox after a route navigation away from an open board).
   */
  closeImmediately(): void {
    this.cancelDrag?.();
    this.cancelDrag = null;
    if (!this.root) return;
    this.commitImmediately(0, true);
  }

  /** Animate from the current state to `target` (0 = summary, 1 = board). */
  to(target: 0 | 1, velocityPerSec = 0, fromLifecycle = false): void {
    if (!this.root) return;
    if (
      (target === 1 && this.state === 'open') ||
      (target === 0 && this.state === 'closed') ||
      (this.state === 'morph' &&
        this.target === target &&
        this.rafId !== null &&
        velocityPerSec === 0)
    ) {
      return;
    }
    if (this.callbacks.getReduced()) {
      this.runReducedCrossfade(target, fromLifecycle);
      return;
    }
    if (!this.canMeasureLayouts(this.root)) {
      this.commitImmediately(target, fromLifecycle);
      return;
    }
    this.begin(false, fromLifecycle);
    this.runSpring(target, velocityPerSec);
  }

  private recordClosedGlanceTop(root: HTMLElement): void {
    const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]');
    if (!layerA) return;
    const rect = rectOf(layerA);
    if (rect.h > 0 || rect.w > 0) {
      this.lastClosedGlanceTop = rect.y + (typeof window !== 'undefined' ? window.scrollY : 0);
    }
  }

  private canMeasureLayouts(root: HTMLElement): boolean {
    const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]');
    const layerB = root.querySelector<HTMLElement>('[data-live-layer="board"]');
    if (!layerA || !layerB) return false;
    return isBoxMeasurable(rectOf(layerA)) || isBoxMeasurable(rectOf(layerB));
  }

  private commitImmediately(target: 0 | 1, fromLifecycle = false): void {
    this.stopAnimation();
    this.clearHandleSettling();
    this.clearCardSettling();
    this.clear();
    const next: MorphSide = target === 1 ? 'open' : 'closed';
    this.state = next;
    this.from = next;
    this.p = target;
    this.target = target;
    this.velocity = 0;
    if (this.root) {
      this.root.dataset.state = next;
      delete this.root.dataset.from;
      delete this.root.dataset.reduced;
    }
    this.callbacks.onCommit(target === 1, fromLifecycle);
    this.callbacks.onStateChange?.(next, fromLifecycle);
  }

  // ---- Pointer gesture (drag, flick, tap, mid-flight catch) ----

  private startPointerGesture(downEvent: PointerEvent): void {
    if (this.cancelDrag || !this.root) return;
    const pointerId = downEvent.pointerId;
    const x0 = downEvent.clientX;
    const y0 = downEvent.clientY;
    const t0 = downEvent.timeStamp;
    const captureEl = (downEvent.target as Element | null)?.closest?.<HTMLElement>('[data-live-handle]');

    const releaseCapture = () => {
      if (captureEl && typeof captureEl.releasePointerCapture === 'function') {
        try {
          if (captureEl.hasPointerCapture?.(pointerId)) {
            captureEl.releasePointerCapture(pointerId);
          }
        } catch {
          // Ignore synthetic/detached pointer release errors.
        }
      }
    };

    if (captureEl && typeof captureEl.setPointerCapture === 'function') {
      try {
        captureEl.setPointerCapture(pointerId);
      } catch {
        // Synthetic pointer events without active OS pointer id cannot be captured.
      }
    }

    // Plan §7: under reduced motion, a drag on the handle counts as a tap, unless held too long
    // or dragged far away/sideways from the handle.
    if (this.callbacks.getReduced()) {
      const handleRect = captureEl ? rectOf(captureEl) : null;
      const cleanup = () => {
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onCancel);
        window.removeEventListener('blur', onAbort);
        document.removeEventListener('visibilitychange', onVisibility);
        captureEl?.removeEventListener('lostpointercapture', onAbort);
        releaseCapture();
        this.cancelDrag = null;
      };
      const onUp = (ev: PointerEvent) => {
        if (ev.pointerId !== pointerId) return;
        cleanup();
        const elapsed = ev.timeStamp - t0;
        const dx = Math.abs(ev.clientX - x0);
        const dy = Math.abs(ev.clientY - y0);
        const insideHandle =
          handleRect !== null &&
          handleRect.w > 0 &&
          ev.clientX >= handleRect.x - 12 &&
          ev.clientX <= handleRect.x + handleRect.w + 12 &&
          ev.clientY >= handleRect.y - 12 &&
          ev.clientY <= handleRect.y + handleRect.h + 12;
        const withinDragEnvelope =
          elapsed <= REDUCED_TAP_MAX_DURATION_MS &&
          dx <= REDUCED_TAP_MAX_DRIFT_X_PX &&
          dy <= REDUCED_TAP_MAX_DRIFT_Y_PX;
        if (insideHandle || withinDragEnvelope) {
          this.toggle();
        }
      };
      const onCancel = (ev: PointerEvent) => {
        if (ev.pointerId !== pointerId) return;
        cleanup();
      };
      const onAbort = () => cleanup();
      const onVisibility = () => {
        if (document.hidden) cleanup();
      };
      this.cancelDrag = cleanup;
      window.addEventListener('pointerup', onUp);
      window.addEventListener('pointercancel', onCancel);
      window.addEventListener('blur', onAbort);
      document.addEventListener('visibilitychange', onVisibility);
      captureEl?.addEventListener('lostpointercapture', onAbort);
      return;
    }

    const caught = this.state === 'morph';
    if (caught) this.stopAnimation();
    const p0 = this.state === 'open' ? 1 : this.state === 'closed' ? 0 : this.p;
    let moved = false;
    const track: [number, number][] = [[t0, y0]];

    const cleanup = () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onCancel);
      window.removeEventListener('blur', onAbort);
      window.removeEventListener('keydown', onKeyDown);
      document.removeEventListener('visibilitychange', onVisibility);
      captureEl?.removeEventListener('lostpointercapture', onAbort);
      releaseCapture();
      this.root?.removeAttribute('data-drag');
      this.cancelDrag = null;
    };

    const settleAfterCancel = () => {
      cleanup();
      if (moved) {
        // Cancel after a drag snaps by position only (no flick velocity).
        const nextTarget = decideReleaseTarget(this.p, 0, this.span);
        this.runSpring(nextTarget, 0);
      } else if (caught) {
        this.runSpring(this.target, 0);
      }
    };

    const onMove = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      const dy = ev.clientY - y0;
      if (!moved) {
        if (Math.abs(dy) < DRAG_SLOP_PX) return;
        if (this.root && !this.canMeasureLayouts(this.root)) return;
        moved = true;
        this.begin(false);
        this.root?.setAttribute('data-drag', '');
      }
      track.push([ev.timeStamp, ev.clientY]);
      while (track.length > 2 && ev.timeStamp - track[1]![0] > RECENT_TRACK_WINDOW_MS * 1.5) {
        track.shift();
      }
      if (track.length > 8) track.shift();
      this.setProgress(dragProgress(p0, dy, this.span));
      if (ev.cancelable) ev.preventDefault();
    };

    const onUp = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      cleanup();
      if (!moved) {
        if (caught) {
          this.runSpring(this.target, 0);
        } else {
          this.toggle();
        }
        return;
      }
      const velocityPxPerMs = computeTrackVelocity(track, ev.timeStamp);
      const nextTarget = decideReleaseTarget(this.p, velocityPxPerMs, this.span);
      this.runSpring(nextTarget, velocityToProgressPerSec(velocityPxPerMs, this.span));
    };

    const onCancel = (ev: PointerEvent) => {
      if (ev.pointerId !== pointerId) return;
      settleAfterCancel();
    };

    const onAbort = () => settleAfterCancel();

    const onVisibility = () => {
      if (document.hidden) settleAfterCancel();
    };

    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') settleAfterCancel();
    };

    this.cancelDrag = cleanup;
    window.addEventListener('pointermove', onMove, { passive: false });
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onCancel);
    window.addEventListener('blur', onAbort);
    window.addEventListener('keydown', onKeyDown);
    document.addEventListener('visibilitychange', onVisibility);
    captureEl?.addEventListener('lostpointercapture', onAbort);
  }

  // ---- Reduced-motion fast cross-fade ----

  private runReducedCrossfade(target: 0 | 1, fromLifecycle = false): void {
    const root = this.root;
    if (!root) return;
    const duration = readMotionMs('--motion-duration-fast');
    if (
      duration <= 0 ||
      typeof requestAnimationFrame !== 'function' ||
      !this.canMeasureLayouts(root)
    ) {
      this.commitImmediately(target, fromLifecycle);
      return;
    }

    this.begin(true, fromLifecycle);
    this.target = target;
    this.stopAnimation();

    const startP = this.p;
    const distance = Math.abs(target - startP);
    const totalMs = Math.max(1, duration * distance);
    let startedAt: number | null = null;

    const tick = (now: number) => {
      if (startedAt === null) startedAt = now;
      const elapsed = now - startedAt;
      const t = clamp(elapsed / totalMs, 0, 1);
      this.setProgress(mix(startP, target, t));
      if (t >= 1) {
        this.rafId = null;
        this.finish(target === 1 ? 'open' : 'closed');
        return;
      }
      this.rafId = requestAnimationFrame(tick);
    };

    this.rafId = requestAnimationFrame(tick);
  }

  // ---- Spring runner ----

  private runSpring(target: 0 | 1, velocityPerSec: number): void {
    this.target = target;
    this.velocity = velocityPerSec;
    this.stopAnimation();

    if (typeof requestAnimationFrame !== 'function') {
      this.finish(target === 1 ? 'open' : 'closed');
      return;
    }

    let lastTime: number | null = null;
    const tick = (now: number) => {
      if (lastTime === null) {
        lastTime = now;
        this.rafId = requestAnimationFrame(tick);
        return;
      }
      const dtSec = Math.min(0.064, Math.max(0, (now - lastTime) / 1000));
      lastTime = now;
      const next = stepSpring({ value: this.p, velocity: this.velocity }, this.target, dtSec);
      this.velocity = next.velocity;
      this.setProgress(next.value);
      if (next.done) {
        this.rafId = null;
        this.finish(this.target === 1 ? 'open' : 'closed');
        return;
      }
      this.rafId = requestAnimationFrame(tick);
    };

    this.rafId = requestAnimationFrame(tick);
  }

  private stopAnimation(): void {
    if (this.rafId !== null && typeof cancelAnimationFrame === 'function') {
      cancelAnimationFrame(this.rafId);
    }
    this.rafId = null;
  }

  // ---- Lifecycle: begin -> measure once -> apply every frame -> finish & clear ----

  private begin(reduced: boolean, fromLifecycle = false): void {
    const root = this.root;
    if (!root || this.state === 'morph') return;
    this.clearHandleSettling();
    this.clearCardSettling();
    // Blur focus inside the morphing tree so a programmatic focus ring on `<h1>` does not stay
    // behind while the title text flies across the page.
    if (
      typeof document !== 'undefined' &&
      document.activeElement instanceof HTMLElement &&
      root.contains(document.activeElement)
    ) {
      document.activeElement.blur();
    }
    // Stop any in-flight live column-change travel before measuring morph geometry.
    cancelLiveTravelAnimations(root);
    this.from = this.state;
    if (this.from === 'closed') {
      this.recordClosedGlanceTop(root);
    }

    const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]');
    const layerB = root.querySelector<HTMLElement>('[data-live-layer="board"]');
    if (!layerA || !layerB) return;

    this.prepareLayersForFlight(root, layerA, layerB, this.from);

    this.state = 'morph';
    root.dataset.state = 'morph';
    root.dataset.from = this.from;
    if (reduced) root.dataset.reduced = 'true';
    else delete root.dataset.reduced;

    if (reduced) {
      this.buildReducedOps(root, layerA, layerB);
    } else {
      this.measureAndBuildOps(root, layerA, layerB);
    }

    this.apply(this.p);
    this.callbacks.onStateChange?.('morph', fromLifecycle);
  }

  private finish(target: MorphSide): void {
    const root = this.root;
    if (!root) return;
    const changed = this.from !== target;
    const wasReduced = root.dataset.reduced === 'true';
    this.stopAnimation();
    this.clear();
    this.state = target;
    this.from = target;
    this.p = target === 'open' ? 1 : 0;
    this.target = target === 'open' ? 1 : 0;
    this.velocity = 0;
    root.dataset.state = target;
    delete root.dataset.from;
    delete root.dataset.reduced;
    this.callbacks.onCommit(target === 'open');
    if (target === 'open' && !wasReduced) {
      this.startHandleSettling(root);
      this.startCardSettling(root);
    }
    if (
      changed &&
      typeof window !== 'undefined' &&
      !this.callbacks.getPhone() &&
      window.scrollY !== 0
    ) {
      window.scrollTo(0, 0);
    }
    if (target === 'closed') {
      this.recordClosedGlanceTop(root);
    }
    this.callbacks.onStateChange?.(target);
  }

  private startHandleSettling(root: HTMLElement): void {
    this.clearHandleSettling();
    const openHandle = root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-handle="open"]');
    if (!openHandle) return;
    openHandle.setAttribute('data-live-handle-settling', '');
    this.handleSettlingEl = openHandle;
    const baseMs = readMotionMs('--motion-duration-base') || DEFAULT_HANDLE_BASE_MS;
    this.handleSettleTimer = setTimeout(() => {
      this.clearHandleSettling();
    }, baseMs);
  }

  private clearHandleSettling(): void {
    if (this.handleSettleTimer !== null) {
      clearTimeout(this.handleSettleTimer);
      this.handleSettleTimer = null;
    }
    if (this.handleSettlingEl) {
      this.handleSettlingEl.removeAttribute('data-live-handle-settling');
      this.handleSettlingEl = null;
    }
  }

  private startCardSettling(root: HTMLElement): void {
    this.clearCardSettling();
    const cards = Array.from(
      root.querySelectorAll<HTMLElement>('[data-live-layer="board"] [data-live-card]'),
    );
    if (cards.length === 0) return;
    for (const card of cards) {
      card.setAttribute(LIVE_FLYING_ATTR, 'settling');
    }
    this.settlingCards = cards;
    const baseMs = readMotionMs('--motion-duration-base') || DEFAULT_HANDLE_BASE_MS;
    this.cardSettleTimer = setTimeout(() => {
      this.clearCardSettling();
    }, baseMs);
  }

  private clearCardSettling(): void {
    if (this.cardSettleTimer !== null) {
      clearTimeout(this.cardSettleTimer);
      this.cardSettleTimer = null;
    }
    for (const card of this.settlingCards) {
      // Never clobber a card that has since started an active live column-change flight.
      if (card.getAttribute(LIVE_FLYING_ATTR) === 'settling') {
        card.removeAttribute(LIVE_FLYING_ATTR);
      }
    }
    this.settlingCards = [];
  }

  private setProgress(next: number): void {
    this.p = next;
    this.apply(next);
  }

  private apply(p: number): void {
    for (let i = 0; i < this.ops.length; i += 1) {
      this.ops[i]!(p);
    }
  }

  private touch(el: HTMLElement): CSSStyleDeclaration {
    this.dirty.add(el);
    return el.style;
  }

  private overrideStyle(
    el: HTMLElement,
    props: Partial<Record<keyof CSSStyleDeclaration, string>>,
  ): void {
    const saved: [string, string][] = [];
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined) continue;
      const cssName = key.replace(/[A-Z]/g, (ch) => `-${ch.toLowerCase()}`);
      saved.push([cssName, el.style.getPropertyValue(cssName)]);
      el.style.setProperty(cssName, value);
    }
    this.undo.push(() => {
      for (const [cssName, prev] of saved) {
        if (prev) el.style.setProperty(cssName, prev);
        else el.style.removeProperty(cssName);
      }
      cleanEmptyStyleAttr(el);
    });
  }

  private clear(): void {
    if (this.handleEntryAnim) {
      this.handleEntryAnim.cancel();
      this.handleEntryAnim = null;
    }
    for (const card of this.flyingMorphCards) {
      if (card.getAttribute(LIVE_FLYING_ATTR) === 'active') {
        card.removeAttribute(LIVE_FLYING_ATTR);
      }
    }
    this.flyingMorphCards = [];
    for (const el of this.dirty) {
      el.style.transform = '';
      el.style.transformOrigin = '';
      el.style.opacity = '';
      el.style.removeProperty('--live-bgp');
      cleanEmptyStyleAttr(el);
    }
    this.dirty.clear();
    for (let i = this.undo.length - 1; i >= 0; i -= 1) {
      this.undo[i]!();
    }
    this.undo = [];
    for (const plate of this.plates) {
      plate.remove();
    }
    this.plates = [];
    this.ops = [];
  }

  /**
   * Align both layers to their exact resting viewport geometry before measuring,
   * lifting any clipping containers only for the length of the move (plan §7).
   */
  private prepareLayersForFlight(
    root: HTMLElement,
    layerA: HTMLElement,
    layerB: HTMLElement,
    from: MorphSide,
  ): void {
    const phone = this.callbacks.getPhone();
    const scrollY = typeof window !== 'undefined' ? window.scrollY : 0;

    if (phone) {
      // Layer A lives inside scrolling <main>; promote it to fixed at its exact screen rect while
      // holding a spacer on its slot so Inbox cards underneath never jump.
      const glanceRect = rectOf(layerA);
      const slot = root.querySelector<HTMLElement>('[data-live-layer-slot="glance"]');
      if (slot && glanceRect.h > 0) {
        this.overrideStyle(slot, { minHeight: `${glanceRect.h}px` });
      }
      this.overrideStyle(layerA, {
        position: 'fixed',
        top: `${glanceRect.y}px`,
        left: `${glanceRect.x}px`,
        width: `${glanceRect.w}px`,
        visibility: 'visible',
        zIndex: '47',
      });
      this.overrideStyle(layerB, {
        visibility: 'visible',
        overflow: 'visible',
        zIndex: '46',
      });
      return;
    }

    // Desktop: Inbox header + body are visible when closed and hidden when open.
    const inboxRoot = root.closest<HTMLElement>('[data-live-inbox]') ?? root.parentElement ?? root;
    const inboxRect = rectOf(inboxRoot);
    const openTop = inboxRect.y + scrollY;
    const openLeft = inboxRect.x;
    const openWidth = inboxRect.w;

    if (from === 'closed') {
      // Layer A stays in flow at its exact closed position; Layer B sits fixed at its exact open
      // position (top of Inbox container, full content width).
      this.overrideStyle(layerA, {
        position: 'relative',
        visibility: 'visible',
        zIndex: '30',
      });
      this.overrideStyle(layerB, {
        position: 'fixed',
        top: `${openTop}px`,
        left: `${openLeft}px`,
        width: `${openWidth}px`,
        height: 'auto',
        overflow: 'visible',
        visibility: 'visible',
        zIndex: '25',
      });
      const handleBar = layerB.querySelector<HTMLElement>('[data-live-handle-bar]');
      if (handleBar) {
        this.overrideStyle(handleBar, {
          position: 'fixed',
          left: `${openLeft}px`,
          width: `${openWidth}px`,
          bottom: 'calc(0.875rem + env(safe-area-inset-bottom))',
        });
      }
    } else {
      // Closing from open: freeze Layer B at its exact current viewport rect (including any scroll),
      // temporarily reveal desktop Inbox chrome so it fades in cleanly on `ss(0.65, 1, 1 - p)`
      // instead of popping on the last frame, and place Layer A at its closed screen top.
      const boardRect = rectOf(layerB);
      this.overrideStyle(layerB, {
        position: 'fixed',
        top: `${boardRect.y}px`,
        left: `${boardRect.x}px`,
        width: `${boardRect.w}px`,
        height: 'auto',
        overflow: 'visible',
        visibility: 'visible',
        zIndex: '25',
      });
      const handleBar = layerB.querySelector<HTMLElement>('[data-live-handle-bar]');
      if (handleBar) {
        this.overrideStyle(handleBar, {
          position: 'fixed',
          left: `${boardRect.x}px`,
          width: `${boardRect.w}px`,
          bottom: 'calc(0.875rem + env(safe-area-inset-bottom))',
        });
      }
      inboxRoot.querySelectorAll<HTMLElement>('[data-live-inbox-chrome]').forEach((el) => {
        this.overrideStyle(el, {
          display: 'flex',
          ...(scrollY > 0 ? { transform: `translate3d(0,${roundPx(scrollY)},0)` } : {}),
        });
      });
      const desktopHeader = inboxRoot.querySelector<HTMLElement>('[data-live-inbox-header]');
      const headerRect = desktopHeader ? rectOf(desktopHeader) : null;
      const closedTop =
        this.lastClosedGlanceTop ??
        (headerRect && headerRect.h > 0
          ? headerRect.y + headerRect.h + 24
          : openTop + (desktopHeader ? FALLBACK_DESKTOP_HEADER_GAP_PX : 0));
      this.overrideStyle(layerA, {
        position: 'fixed',
        top: `${closedTop}px`,
        left: `${openLeft}px`,
        width: `${openWidth}px`,
        height: 'auto',
        overflow: 'visible',
        visibility: 'visible',
        zIndex: '30',
      });
      // Hold Glance's closed height in flow so desktop Inbox body sits below the summary
      // (at its exact closed y-coordinate) instead of sliding up behind the collapsing lanes.
      const glanceRect = rectOf(layerA);
      const slot = root.querySelector<HTMLElement>('[data-live-layer-slot="glance"]');
      if (slot && glanceRect.h > 0) {
        this.overrideStyle(slot, { minHeight: `${glanceRect.h}px` });
      }
    }
  }

  private buildReducedOps(root: HTMLElement, layerA: HTMLElement, layerB: HTMLElement): void {
    const sa = this.touch(layerA);
    const sb = this.touch(layerB);
    const ops: Op[] = [
      (p) => {
        const { summaryOpacity, boardOpacity } = evaluateReducedCrossfade(p);
        sa.opacity = String(summaryOpacity);
        sb.opacity = String(boardOpacity);
      },
    ];

    const backdrop = root.querySelector<HTMLElement>('[data-live-backdrop]');
    if (backdrop) {
      const sBack = this.touch(backdrop);
      ops.push((p) => {
        sBack.opacity = String(clamp(p, 0, 1));
      });
    }

    if (!this.callbacks.getPhone()) {
      const inboxRoot = root.closest<HTMLElement>('[data-live-inbox]');
      inboxRoot?.querySelectorAll<HTMLElement>('[data-live-inbox-chrome]').forEach((el) => {
        const s = this.touch(el);
        ops.push((p) => {
          s.opacity = String(1 - clamp(p, 0, 1));
        });
      });
    }

    this.ops = ops;
  }

  private measureAndBuildOps(root: HTMLElement, layerA: HTMLElement, layerB: HTMLElement): void {
    const holder = root.querySelector<HTMLElement>('[data-live-plates]');
    if (!holder) return;
    const vw = typeof window !== 'undefined' ? window.innerWidth : 1440;
    const vh = typeof window !== 'undefined' ? window.innerHeight : 900;

    // Measure front-column overlap against the scroller's own bounds (important on narrow desktop
    // compact boards where columns cap at `max-w-md` inside a wider browser viewport).
    const scroller = layerB.querySelector<HTMLElement>('[data-live-scroller]');
    const scrollerRect = scroller ? rectOf(scroller) : null;
    const scrollerBounds =
      scrollerRect && scrollerRect.w > 0
        ? {
            left: Math.max(0, scrollerRect.x),
            right: Math.min(vw, scrollerRect.x + scrollerRect.w),
          }
        : { left: 0, right: vw };
    const scrollerWidth = Math.max(1, scrollerBounds.right - scrollerBounds.left);

    const colFrontCache = new Map<Element, boolean>();
    const isInFrontColumn = (el: HTMLElement): boolean => {
      const col = el.closest('[data-live-mcol]');
      if (!col) return true;
      let ok = colFrontCache.get(col);
      if (ok === undefined) {
        const colRect = rectOf(col);
        ok =
          horizontalOverlapInRange(colRect, scrollerBounds.left, scrollerBounds.right) >
          Math.min(colRect.w, scrollerWidth) * 0.5;
        colFrontCache.set(col, ok);
      }
      return ok;
    };

    const readItems = (layer: HTMLElement, isBoard: boolean): MorphItemInput<HTMLElement>[] => {
      const result: MorphItemInput<HTMLElement>[] = [];
      layer.querySelectorAll<HTMLElement>('[data-live-m]').forEach((el) => {
        const key = el.getAttribute('data-live-m');
        if (!key) return;
        const rect = rectOf(el);
        const plateEl = el.closest('[data-live-plate]');
        const titleEl = isBoard
          ? el.querySelector('[data-live-card-title]')
          : el.querySelector('[data-live-line-title]');
        const markEl = isBoard ? el.querySelector('[data-live-mark]') : null;
        let textRect: MorphRect | undefined;
        if (isBoard && key.startsWith('card:')) {
          const cs = getComputedStyle(el);
          const pl = parseFloat(cs.paddingLeft) || 0;
          const pr = parseFloat(cs.paddingRight) || 0;
          const pt = parseFloat(cs.paddingTop) || 0;
          const pb = parseFloat(cs.paddingBottom) || 0;
          const tw = Math.max(0, rect.w - pl - pr);
          const th = Math.max(0, rect.h - pt - pb);
          textRect = {
            x: rect.x + pl,
            y: rect.y + pt,
            w: tw,
            h: th,
            cx: rect.x + pl + tw / 2,
            cy: rect.y + pt + th / 2,
          };
        }
        result.push({
          ref: el,
          key,
          rect,
          scalable: el.hasAttribute('data-live-ms'),
          late: el.hasAttribute('data-live-late'),
          inFrontColumn: isBoard ? isInFrontColumn(el) : true,
          plateKey: plateEl?.getAttribute('data-live-plate') ?? null,
          dotBot: el.dataset.liveDotBot ?? null,
          dotPhase: el.dataset.liveDotPhase ?? null,
          titleRect: titleEl ? rectOf(titleEl) : undefined,
          markRect: markEl ? rectOf(markEl) : undefined,
          textRect,
        });
      });
      return result;
    };

    const readPlates = (layer: HTMLElement): MorphPlateInput<HTMLElement>[] => {
      const result: MorphPlateInput<HTMLElement>[] = [];
      layer.querySelectorAll<HTMLElement>('[data-live-plate]').forEach((el) => {
        const key = el.getAttribute('data-live-plate');
        if (!key) return;
        const rect = rectOf(el);
        result.push({
          ref: el,
          key,
          rect,
          radii: readRadii(el, rect),
          look: el.dataset.liveLook ?? '',
        });
      });
      return result;
    };

    const plateHintsB: MorphPlateHintInput[] = [];
    layerB.querySelectorAll<HTMLElement>('[data-live-platehint]').forEach((el) => {
      const key = el.dataset.livePlatehint;
      if (!key) return;
      plateHintsB.push({ key, rect: rectOf(el) });
    });

    const plan = planMorphPairing({
      itemsA: readItems(layerA, false),
      itemsB: readItems(layerB, true),
      platesA: readPlates(layerA),
      platesB: readPlates(layerB),
      plateHintsB,
      vw,
      vh,
      scrollerBounds,
    });

    if (plan.span !== null) {
      this.span = plan.span;
    }

    // Lift clipping on any ancestor of a travelling piece inside the layers for the length of the
    // move (restored in `clear()`), except `[data-live-scroller]` which lifts its top clip via CSS
    // padding expansion without disturbing `scrollLeft` (plan §7).
    const travelling: HTMLElement[] = [];
    for (const action of plan.actions) {
      switch (action.kind) {
        case 'solid':
        case 'say':
        case 'ride':
          travelling.push(action.b);
          break;
        case 'xfade':
          travelling.push(action.a, action.b);
          break;
        case 'grow':
          travelling.push(action.dot, action.card);
          break;
        case 'toPoint':
          travelling.push(action.dot);
          break;
      }
    }
    const lifted = new Set<HTMLElement>();
    for (const el of travelling) {
      for (
        let ancestor = el.parentElement;
        ancestor && ancestor !== layerA && ancestor !== layerB && root.contains(ancestor);
        ancestor = ancestor.parentElement
      ) {
        if (lifted.has(ancestor) || ancestor.hasAttribute('data-live-scroller')) continue;
        const cs = getComputedStyle(ancestor);
        if (
          cs.overflow === 'hidden' ||
          cs.overflow === 'clip' ||
          cs.overflowX === 'hidden' ||
          cs.overflowX === 'clip' ||
          cs.overflowY === 'hidden' ||
          cs.overflowY === 'clip'
        ) {
          lifted.add(ancestor);
          this.overrideStyle(ancestor, { overflow: 'visible' });
        }
      }
    }

    const ops: Op[] = [];
    let handleWordsSource: HTMLElement | null = null;

    // Compile pure pairing actions into per-frame style writers (transform & opacity only).
    for (const action of plan.actions) {
      switch (action.kind) {
        case 'solid': {
          const sa = this.touch(action.a);
          const sb = this.touch(action.b);
          sa.opacity = '0';
          if (action.isHandle) {
            // Handle words travel inside the elevated handle plate above both layouts so no card
            // can ever paint between the handle's plate and its words (plan §6).
            sb.opacity = '0';
            handleWordsSource = action.b;
            break;
          }
          sb.transformOrigin = '0 50%';
          const { dx, dy, scale, lead } = action;
          ops.push((p) => {
            const q = lead ? smoothstep(0, 0.62, p) : p;
            sb.transform = `translate3d(${roundPx(dx * (1 - q))},${roundPx(dy * (1 - q))},0) scale(${mix(scale, 1, q)})`;
          });
          break;
        }
        case 'say': {
          const sa = this.touch(action.a);
          const sb = this.touch(action.b);
          sa.opacity = '0';
          const { dx, dy, nx, ny } = action;
          ops.push((p) => {
            const under = p < 0.45;
            sb.transform = under
              ? `translate3d(${roundPx(dx - nx * p)},${roundPx(dy - ny * p)},0)`
              : `translate3d(${roundPx(nx * (1 - p))},${roundPx(ny * (1 - p))},0)`;
            sb.opacity = String(under ? 1 - smoothstep(0, 0.28, p) : smoothstep(0.5, 0.9, p));
          });
          break;
        }
        case 'ride': {
          const sb = this.touch(action.b);
          const { dx, dy, fadeFrom, fadeTo } = action;
          ops.push((p) => {
            sb.transform = `translate3d(${roundPx(dx * (1 - p))},${roundPx(dy * (1 - p))},0)`;
            sb.opacity = String(evaluateRideOpacity(p, fadeFrom, fadeTo));
          });
          break;
        }
        case 'xfade': {
          const sa = this.touch(action.a);
          const sb = this.touch(action.b);
          const { dx, dy } = action;
          ops.push((p) => {
            sa.transform = `translate3d(${roundPx(-dx * p)},${roundPx(-dy * p)},0)`;
            sa.opacity = String(1 - smoothstep(0, 0.2, p));
            sb.transform = `translate3d(${roundPx(dx * (1 - p))},${roundPx(dy * (1 - p))},0)`;
            sb.opacity = String(smoothstep(0.03, 0.26, p));
          });
          break;
        }
        case 'grow': {
          const sa = this.touch(action.dot);
          const sb = this.touch(action.card);
          sb.transformOrigin = `${roundPx(action.originX)} ${roundPx(action.originY)}`;
          const { dx, dy } = action;
          ops.push((p) => {
            sb.transform = `translate3d(${roundPx(dx * (1 - p))},${roundPx(dy * (1 - p))},0) scale(${mix(0.3, 1, smoothstep(0, 0.9, p))})`;
            sb.opacity = String(smoothstep(0.06, 0.5, p));
            sa.transform = `translate3d(${roundPx(-dx * p)},${roundPx(-dy * p)},0)`;
            sa.opacity = String(1 - smoothstep(0.25, 0.6, p));
          });
          break;
        }
        case 'toPoint': {
          const sa = this.touch(action.dot);
          const { dx, dy } = action;
          ops.push((p) => {
            sa.transform = `translate3d(${roundPx(dx * p)},${roundPx(dy * p)},0)`;
            sa.opacity = String(1 - smoothstep(0.3, 0.7, p));
          });
          break;
        }
        case 'fadeIn': {
          const sb = this.touch(action.b);
          const { from } = action;
          ops.push((p) => {
            sb.opacity = String(smoothstep(from, 1, p));
          });
          break;
        }
        case 'fadeOut': {
          const sa = this.touch(action.a);
          ops.push((p) => {
            sa.opacity = String(1 - smoothstep(0, 0.35, p));
          });
          break;
        }
        case 'fastFadeOut': {
          const sa = this.touch(action.a);
          ops.push((p) => {
            sa.opacity = String(1 - smoothstep(0, 0.12, p));
          });
          break;
        }
      }
    }

    // Every card carries the opaque `live-raised` face in opening and closing flights,
    // stacked with later columns above earlier ones (`stuck < go < wait < done`) so a card
    // hides its neighbour instead of printing through it; backing fades out on landing open.
    layerB.querySelectorAll<HTMLElement>('[data-live-card]').forEach((card) => {
      const colPhase = card.closest<HTMLElement>('[data-live-column]')?.dataset.liveColumn;
      card.setAttribute(LIVE_FLYING_ATTR, 'active');
      this.flyingMorphCards.push(card);
      this.overrideStyle(card, { zIndex: String(morphCardColumnZIndex(colPhase)) });
    });

    // Phone strip raised cell fill + text tone (`ss(0.55, 1)`).
    layerB.querySelectorAll<HTMLElement>('[data-live-mbg]').forEach((el) => {
      const s = this.touch(el);
      ops.push((p) => {
        s.setProperty('--live-bgp', String(smoothstep(0.55, 1, p)));
      });
    });

    // Phone full-screen aurora backdrop fades over BrandHeader, TabBar, and Inbox.
    const backdrop = root.querySelector<HTMLElement>('[data-live-backdrop]');
    if (backdrop) {
      const sBack = this.touch(backdrop);
      ops.push((p) => {
        sBack.opacity = String(smoothstep(0, 0.45, p));
      });
    }

    // Desktop Inbox header and list fade out on open (1 - ss(0, 0.35)) and fade in on close
    // (ss(0.65, 1, 1 - p) === 1 - ss(0, 0.35, p)) so Inbox never pops in on the last frame.
    if (!this.callbacks.getPhone()) {
      const inboxRoot = root.closest<HTMLElement>('[data-live-inbox]');
      inboxRoot?.querySelectorAll<HTMLElement>('[data-live-inbox-chrome]').forEach((el) => {
        const s = this.touch(el);
        ops.push((p) => {
          s.opacity = String(1 - smoothstep(0, 0.35, p));
        });
      });
    }

    // Two-layer glass plates (summary look fades out, board look fades in).
    // The moving handle plate (backing + glass + words together) mounts in `[data-live-handle-layer]`
    // strictly above both Glance and Board layouts so no card shows through or paints over it.
    const handleHolder = root.querySelector<HTMLElement>('[data-live-handle-layer]') ?? holder;
    for (const plateAction of plan.plates) {
      const plate = document.createElement('div');
      plate.className = 'live-morph-plate';
      let backingOuter: HTMLElement | null = null;
      if (plateAction.isHandle) {
        plate.dataset.liveHandle = 'morph';
        backingOuter = document.createElement('i');
        backingOuter.setAttribute('data-live-handle-backing', '');
        const backingInner = document.createElement('b');
        backingOuter.appendChild(backingInner);
        plate.appendChild(backingOuter);
        if (this.from === 'open' && typeof backingInner.animate === 'function') {
          const fastMs = readMotionMs('--motion-duration-fast') || DEFAULT_HANDLE_FAST_MS;
          this.handleEntryAnim = backingInner.animate([{ opacity: 0 }, { opacity: 1 }], {
            duration: fastMs,
            easing: 'ease-out',
          });
        }
      }

      let fromLayer: HTMLElement | null = null;
      if (plateAction.fromLook !== null) {
        fromLayer = document.createElement('i');
        fromLayer.className = plateAction.fromLook;
        plate.appendChild(fromLayer);
      }

      let toLayer: HTMLElement | null = null;
      if (plateAction.toLook !== null) {
        toLayer = document.createElement('i');
        toLayer.className = plateAction.toLook;
        plate.appendChild(toLayer);
      }

      if (plateAction.isHandle && handleWordsSource) {
        const wordsClone = handleWordsSource.cloneNode(true) as HTMLElement;
        wordsClone.removeAttribute('data-live-m');
        wordsClone.setAttribute('data-live-handle-words', '');
        wordsClone.style.position = 'relative';
        wordsClone.style.zIndex = '1';
        wordsClone.style.pointerEvents = 'none';
        wordsClone.style.opacity = '';
        wordsClone.style.transform = '';
        plate.appendChild(wordsClone);

        const path = wordsClone.querySelector<SVGPathElement>('[data-live-handle-chev] path');
        const expandWord = wordsClone.querySelector<HTMLElement>('[data-live-handle-word="expand"]');
        const collapseWord = wordsClone.querySelector<HTMLElement>('[data-live-handle-word="collapse"]');
        if (path && expandWord && collapseWord) {
          ops.push((p) => {
            const h = evaluateHandleMorph(p);
            path.setAttribute('d', h.path);
            expandWord.style.opacity = String(h.expandOpacity);
            collapseWord.style.opacity = String(h.collapseOpacity);
          });
        }
      }

      (plateAction.isHandle ? handleHolder : holder).appendChild(plate);
      this.plates.push(plate);

      const s = plate.style;
      const { fromRect, toRect, fromRadii, toRadii, quick } = plateAction;
      ops.push((p) => {
        s.transform = `translate3d(${roundPx(mix(fromRect.x, toRect.x, p))},${roundPx(mix(fromRect.y, toRect.y, p))},0)`;
        s.width = roundPx(mix(fromRect.w, toRect.w, p));
        s.height = roundPx(mix(fromRect.h, toRect.h, p));
        s.borderRadius = fromRadii
          .map((r, i) => roundPx(mix(r, toRadii[i]!, p)))
          .join(' ');
        if (backingOuter) {
          backingOuter.style.opacity = String(evaluateHandleBacking(p));
        }
        if (fromLayer) {
          fromLayer.style.opacity = String(
            1 - (quick ? smoothstep(0, 0.4, p) : smoothstep(0.05, toLayer ? 0.7 : 0.95, p)),
          );
        }
        if (toLayer) {
          toLayer.style.opacity = String(smoothstep(0.05, 0.7, p));
        }
      });
    }

    this.ops = ops;
  }
}
