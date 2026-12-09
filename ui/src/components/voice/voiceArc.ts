// Shared arc geometry and hit-testing for hold-to-talk (Lock up-left, Cancel straight up, Edit up-right).
// Matches the approved interactive prototype (radius 160 pt phone / 170 pt desktop, 50° either side,
// 68 pt discs, 46 pt hit radius, 58 pt leave radius so targets never flicker).

import { DESKTOP_MIN_WIDTH } from '../../lib/useIsDesktop';

export type VoiceArcTarget = 'cancel' | 'lock' | 'edit';

/** Where the pointer is during a live hold: at home (release sends), over one of the three arc
 *  targets, or away (mouse moved off both the held control and the arc: release cancels). */
export type HoldOver = 'home' | VoiceArcTarget | 'away';

export type VoiceArcPoint = { x: number; b: number };

export type VoiceArcRect = {
  left: number;
  right: number;
  top: number;
  bottom: number;
  width: number;
  height: number;
};

export type VoiceArcRoot = {
  left: number;
  bottom: number;
  width: number;
  height: number;
};

export type VoiceArcGeo = {
  px: number;
  pb: number;
  R: number;
  W: number;
  H: number;
  t: Record<VoiceArcTarget, VoiceArcPoint>;
  home: { l: number; r: number; b0: number; b1: number };
  hint: { x: number; b: number };
  cardB: number;
  cardW: number;
  cardL: number;
  rootLeft: number;
  rootBottom: number;
};

export const VOICE_ARC_HIT_ENTER_PX = 46;
export const VOICE_ARC_HIT_LEAVE_PX = 58;
const VOICE_ARC_DISC_HALO_HALF_PX = 44; // 34 px disc radius + 10 px frosted halo

export type MeasureVoiceArcOptions = {
  wide?: boolean;
  /** Viewport clientX of the press. On wide layouts (`root.width >= DESKTOP_MIN_WIDTH`),
   *  centres the cluster horizontally on this coordinate, clamped to both the viewport
   *  and `homeRect`'s column. Ignored on phone widths so narrow screens stay centred. */
  anchorX?: number;
};

function clampWithin(value: number, min: number, max: number): number {
  return min <= max ? Math.min(Math.max(value, min), max) : (min + max) / 2;
}

function clampHorizontalWithColumn(
  desired: number,
  fallbackCenter: number,
  vpMin: number,
  vpMax: number,
  colMin: number,
  colMax: number,
): number {
  const min = Math.max(vpMin, colMin);
  const max = Math.min(vpMax, colMax);
  if (min <= max) return Math.min(Math.max(desired, min), max);
  return clampWithin(fallbackCenter, vpMin, vpMax);
}

export const LOCKED_MAX_SECONDS = 300;
export const LOCKED_WARN_SECONDS = 270;
export const UNDO_CANCEL_WINDOW_MS = 5_000;

export function viewportArcRoot(): VoiceArcRoot {
  if (typeof window === 'undefined') {
    return { left: 0, bottom: 844, width: 390, height: 844 };
  }
  return {
    left: 0,
    bottom: window.innerHeight,
    width: window.innerWidth,
    height: window.innerHeight,
  };
}

/** Measures the arc around `homeRect` inside `root`. For bottom-anchored surfaces (composer, phone
 *  tab bar) this puts Lock up-left, Cancel straight up, Edit up-right, hint between arc and thumb,
 *  and the preview card above the arc. */
export function measureVoiceArc(
  homeRect: VoiceArcRect,
  root: VoiceArcRoot = viewportArcRoot(),
  options: MeasureVoiceArcOptions = {},
): VoiceArcGeo | null {
  if (homeRect.width <= 0 && homeRect.height <= 0) return null;
  const W = root.width;
  const H = root.height;
  if (W <= 0 || H <= 0) return null;
  const wide = options.wide ?? W >= DESKTOP_MIN_WIDTH;
  const colL = homeRect.left - root.left;
  const colR = homeRect.right - root.left;
  const colW = Math.max(0, colR - colL);
  const colCenter = colL + colW / 2;
  const followAnchorX = options.anchorX !== undefined && Number.isFinite(options.anchorX) && W >= DESKTOP_MIN_WIDTH;
  const pxRaw = followAnchorX ? options.anchorX! - root.left : colCenter;
  const pbRaw = root.bottom - (homeRect.top + homeRect.height / 2);
  const angleDeg = W < 340 ? 42 : 50;
  const a = (angleDeg * Math.PI) / 180;

  // Top-anchored controls (e.g. BotStrip avatars near the top of the viewport or desktop sidebar):
  // keep the arc and card comfortably inside the viewport while preserving Lock / Cancel / Edit order.
  if (homeRect.top < 280 && H > 460) {
    const R = 128;
    const dx = R * Math.sin(a);
    const dy = R * Math.cos(a);
    const desiredPx = !followAnchorX && wide && pxRaw < 240 ? homeRect.right - root.left + dx + 56 : pxRaw;
    const px = followAnchorX
      ? clampHorizontalWithColumn(
          desiredPx,
          colCenter,
          dx + 40,
          W - dx - 40,
          colL + dx + VOICE_ARC_DISC_HALO_HALF_PX,
          colR - dx - VOICE_ARC_DISC_HALO_HALF_PX,
        )
      : Math.min(Math.max(desiredPx, dx + 40), W - dx - 40);
    const pb = Math.min(pbRaw, Math.max(120, H - (homeRect.bottom + 340)));
    const baseCardW = Math.min(wide ? 448 : 560, W - 40);
    const cardW = followAnchorX ? Math.min(baseCardW, Math.max(280, colW)) : baseCardW;
    const cardB = Math.min(H - 220, pb + R + 34 + 16);
    const cardL = followAnchorX
      ? clampHorizontalWithColumn(px - cardW / 2, colCenter - cardW / 2, 20, W - cardW - 20, colL, colR - cardW)
      : Math.min(Math.max(px - cardW / 2, 20), W - cardW - 20);
    return {
      px,
      pb,
      R,
      W,
      H,
      t: {
        lock: { x: px - dx, b: pb + dy },
        cancel: { x: px, b: pb + R },
        edit: { x: px + dx, b: pb + dy },
      },
      home: {
        l: colL,
        r: colR,
        b0: root.bottom - homeRect.bottom,
        b1: root.bottom - homeRect.top,
      },
      hint: { x: px, b: Math.max(24, pb + dy - 56) },
      cardB,
      cardW,
      cardL,
      rootLeft: root.left,
      rootBottom: root.bottom,
    };
  }

  const pb = pbRaw;
  const R = Math.max(104, Math.min(wide ? 170 : 160, H - pb - 40 - 250));
  const dx = R * Math.sin(a);
  const dy = R * Math.cos(a);
  const px = followAnchorX
    ? clampHorizontalWithColumn(
        pxRaw,
        colCenter,
        dx + 40,
        W - dx - 40,
        colL + dx + VOICE_ARC_DISC_HALO_HALF_PX,
        colR - dx - VOICE_ARC_DISC_HALO_HALF_PX,
      )
    : Math.min(Math.max(pxRaw, dx + 40), W - dx - 40);
  const baseCardW = Math.min(560, W - 40);
  const cardW = followAnchorX ? Math.min(baseCardW, Math.max(280, colW)) : baseCardW;
  const cardB = pb + R + 34 + 16;
  const cardL = followAnchorX
    ? clampHorizontalWithColumn(px - cardW / 2, colCenter - cardW / 2, 20, W - cardW - 20, colL, colR - cardW)
    : Math.min(Math.max(px - cardW / 2, 20), W - cardW - 20);
  return {
    px,
    pb,
    R,
    W,
    H,
    t: {
      lock: { x: px - dx, b: pb + dy },
      cancel: { x: px, b: pb + R },
      edit: { x: px + dx, b: pb + dy },
    },
    home: {
      l: colL,
      r: colR,
      b0: root.bottom - homeRect.bottom,
      b1: root.bottom - homeRect.top,
    },
    hint: { x: px, b: root.bottom - homeRect.top + 26 },
    cardB,
    cardW,
    cardL,
    rootLeft: root.left,
    rootBottom: root.bottom,
  };
}

/** Hit-tests `(clientX, clientY)` against the three arc discs (with enter/leave hysteresis) and,
 *  for a mouse, whether the pointer has left both the held box and the arc (`away`). */
export function hitVoiceArc(
  clientX: number,
  clientY: number,
  current: HoldOver,
  pointer: 'touch' | 'mouse',
  geo: VoiceArcGeo,
): HoldOver {
  const x = clientX - geo.rootLeft;
  const b = geo.rootBottom - clientY;
  for (const key of ['cancel', 'lock', 'edit'] as const) {
    const target = geo.t[key];
    const radius = current === key ? VOICE_ARC_HIT_LEAVE_PX : VOICE_ARC_HIT_ENTER_PX;
    if (Math.hypot(x - target.x, b - target.b) <= radius) return key;
  }
  if (pointer === 'mouse') {
    const inBox = (
      x >= geo.home.l - 16
      && x <= geo.home.r + 16
      && b >= geo.home.b0 - 30
      && b <= geo.home.b1 + 16
    );
    const dx = geo.R * Math.sin((50 * Math.PI) / 180);
    const inArc = (
      x >= geo.px - dx - 70
      && x <= geo.px + dx + 70
      && b >= geo.pb - 10
      && b <= geo.pb + geo.R + 60
    );
    return inBox || inArc ? 'home' : 'away';
  }
  return 'home';
}

/** Fallback arc geometry for static design frames or before a live DOM measurement is available. */
export function fallbackVoiceArc(
  entry: 'composer' | 'avatar',
  root: VoiceArcRoot = viewportArcRoot(),
): VoiceArcGeo {
  const wide = root.width >= DESKTOP_MIN_WIDTH;
  const homeRect: VoiceArcRect = entry === 'avatar'
    ? {
        left: root.width / 2 - 27,
        right: root.width / 2 + 27,
        top: root.height - 94,
        bottom: root.height - 40,
        width: 54,
        height: 54,
      }
    : {
        left: wide ? Math.max(24, (root.width - 660) / 2) : 16,
        right: wide ? Math.min(root.width - 24, (root.width + 660) / 2) : root.width - 16,
        top: root.height - 76,
        bottom: root.height - 16,
        width: wide ? Math.min(660, root.width - 48) : root.width - 32,
        height: 60,
      };
  return measureVoiceArc(homeRect, root, { wide })!;
}
