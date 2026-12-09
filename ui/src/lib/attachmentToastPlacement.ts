import { isDesktopShell } from '@/lib/desktopShell';
import { isNativeShell } from '@/lib/native';

type Edges = readonly [left: number, top: number, right: number, bottom: number];
type Geometry = { width: number; rects: Edges[] };

declare global {
  interface Window {
    readonly __AVIBE_MINI_OCCLUSION__?: 1;
    __avibeMiniOcclusion?: { sequence: number; geometry: unknown };
  }
}

const GAP = 8;

function geometry(): Geometry | null {
  const value = window.__avibeMiniOcclusion?.geometry;
  if (!value || typeof value !== 'object') return null;
  const { width, rects } = value as Record<string, unknown>;
  if (typeof width !== 'number' || !Number.isFinite(width) || width <= 0
      || !Array.isArray(rects) || rects.length > 4096) return null;
  return {
    width,
    rects: rects.filter((rect): rect is Edges => Array.isArray(rect) && rect.length === 4
      && rect.every((n) => typeof n === 'number' && Number.isFinite(n))
      && rect[2] > rect[0] && rect[3] > rect[1]),
  };
}

function intersects(a: Edges, b: Edges, clearance = 0): boolean {
  return a[0] < b[2] + clearance && a[2] > b[0] - clearance
    && a[1] < b[3] + clearance && a[3] > b[1] - clearance;
}

/**
 * Preserve the default unless it actually overlaps. Prefer the closest side
 * at the composer edge; if there isn't room, climb above Mini. Never move
 * downward into the composer or sideways out of the chat column.
 */
function placement(stack: Edges, available: Pick<DOMRect, 'left' | 'top' | 'right'>, occupied: Edges[]): [number, number] {
  if (!occupied.some((rect) => intersects(stack, rect))) return [0, 0];
  const [left, top, right, bottom] = stack;
  const clear = (x: number, y: number) => !occupied.some((rect) =>
    intersects([left + x, top + y, right + x, bottom + y], rect, GAP));
  const horizontal = occupied.filter((rect) => rect[3] + GAP > top && rect[1] - GAP < bottom)
    .flatMap((rect) => [Math.floor(rect[0] - GAP - right), Math.ceil(rect[2] + GAP - left)])
    .filter((x) => left + x >= available.left && right + x <= available.right)
    .sort((a, b) => Math.abs(a) - Math.abs(b));
  for (const x of horizontal) {
    if (clear(x, 0)) return [x, 0];
  }
  const vertical = occupied.filter((rect) => rect[2] + GAP > left && rect[0] - GAP < right)
    .map((rect) => Math.floor(rect[1] - GAP - bottom)).filter((y) => y < 0).sort((a, b) => b - a);
  const highest = Math.min(0, Math.ceil(available.top - top));
  for (const y of vertical) {
    if (y >= highest && clear(0, y)) return [0, y];
  }
  // A tiny viewport or a very tall stack may not fit; shift only as far as
  // the available height allows so the top of the stack stays reachable.
  return [0, highest];
}

export function avoidMiniOcclusion(stack: HTMLDivElement): (() => void) | undefined {
  if (!isDesktopShell() || isNativeShell() || window.__AVIBE_MINI_OCCLUSION__ !== 1) return;
  const anchor = stack.parentElement;
  if (!anchor) return;
  let x = 0;
  let y = 0;
  const update = () => {
    const projection = geometry();
    const box = stack.getBoundingClientRect();
    const column = anchor.getBoundingClientRect();
    // Native projects in WebView logical points. The live viewport width
    // accounts for page zoom independently of the source and target DPIs.
    const factor = projection ? window.innerWidth / projection.width : 0;
    const occupied = projection?.rects.map(([l, t, r, b]): Edges => [l * factor, t * factor, r * factor, b * factor]);
    const next = occupied && box.width > 0 && box.height > 0
      ? placement(
        [box.left - x, box.top - y, box.right - x, box.bottom - y],
        {
          left: Math.min(box.left - x, Math.max(0, column.left) + GAP),
          top: GAP,
          right: Math.max(box.right - x, Math.min(window.innerWidth, column.right) - GAP),
        },
        occupied,
      ) : [0, 0];
    [x, y] = next;
    stack.style.translate = x || y ? `${x}px ${y}px` : '';
  };
  const observer = typeof ResizeObserver === 'function' ? new ResizeObserver(update) : null;
  observer?.observe(stack);
  observer?.observe(anchor);
  window.addEventListener('avibe:mini-occlusion', update);
  window.addEventListener('resize', update);
  window.addEventListener('scroll', update, true);
  update();
  return () => {
    observer?.disconnect();
    window.removeEventListener('avibe:mini-occlusion', update);
    window.removeEventListener('resize', update);
    window.removeEventListener('scroll', update, true);
    stack.style.translate = '';
  };
}
