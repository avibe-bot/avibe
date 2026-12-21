// @vitest-environment jsdom
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import * as React from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { MotionPreferenceContext } from '@/lib/motion';

import { Board } from '@/components/board/Board';
import { LivePage } from '@/components/board/LivePage';

import {
  DRAG_SLOP_PX,
  FLICK_VELOCITY_PX_PER_MS,
  LANE_ASKS_FADE,
  MIN_TRAVEL_SPAN_PX,
  MORPH_CARD_BASE_Z_INDEX,
  MORPH_SPRING,
  RECENT_TRACK_MAX_AGE_MS,
  RIDE_FADE_DEFAULT,
  chevronPath,
  computeRestoredClosedScroll,
  computeTrackVelocity,
  computeTravelSpan,
  decideReleaseTarget,
  dragProgress,
  evaluateHandleBacking,
  evaluateHandleMorph,
  evaluatePhoneFlightChrome,
  evaluateReducedCrossfade,
  evaluateRideOpacity,
  gateFadeInByTravellers,
  isSummaryHeadInView,
  morphCardColumnZIndex,
  planMorphPairing,
  plateCoversHeadProgress,
  rectFromBox,
  stepSpring,
  travellingBoxClearProgress,
  velocityToProgressPerSec,
  type MorphItemInput,
  type MorphPlateInput,
  type TravellingBox,
} from './boardMorph';
import type { BoardBot, BoardPhase, BoardSession } from './boardFeed';
import { deriveBoard } from './deriveBoard';
import { deriveGlance } from './deriveGlance';
import { ARRIVAL_CUE_DURATION_MS, detectPhaseArrivals } from './useArrivalCue';

describe('boardMorph pure spring & progress math', () => {
  it('steps the 190 / 27.5 / 1 spring smoothly from 0 to 1 and settles within rest thresholds', () => {
    let state = { value: 0, velocity: 0 };
    let frames = 0;
    let maxVal = 0;
    let done = false;
    while (!done && frames < 120) {
      const next = stepSpring(state, 1, 1 / 60, MORPH_SPRING);
      state = { value: next.value, velocity: next.velocity };
      maxVal = Math.max(maxVal, next.value);
      done = next.done;
      frames += 1;
    }
    expect(done).toBe(true);
    expect(state.value).toBe(1);
    expect(state.velocity).toBe(0);
    // Nearly critically damped (zeta ≈ 0.9975): settles cleanly in ~30–65 frames with negligible overshoot.
    expect(frames).toBeGreaterThan(15);
    expect(frames).toBeLessThan(80);
    expect(maxVal).toBeLessThan(1.01);
  });

  it('is frame-rate independent (analytical step) and supports critically/overdamped configs', () => {
    let stepped = { value: 0.2, velocity: 1.5 };
    for (let i = 0; i < 4; i += 1) {
      const next = stepSpring(stepped, 1, 0.016, MORPH_SPRING);
      stepped = { value: next.value, velocity: next.velocity };
    }
    const single = stepSpring({ value: 0.2, velocity: 1.5 }, 1, 0.064, MORPH_SPRING);
    expect(stepped.value).toBeCloseTo(single.value, 10);
    expect(stepped.velocity).toBeCloseTo(single.velocity, 10);

    // Critically damped (zeta = 1) and overdamped (zeta > 1) both converge to target.
    const critical = stepSpring(
      { value: 0, velocity: 0 },
      1,
      0.5,
      { stiffness: 100, damping: 20, mass: 1, restDelta: 0.001, restSpeed: 0.01 },
    );
    expect(critical.value).toBeGreaterThan(0.95);
    const over = stepSpring(
      { value: 0, velocity: 0 },
      1,
      0.5,
      { stiffness: 100, damping: 30, mass: 1, restDelta: 0.001, restSpeed: 0.01 },
    );
    expect(over.value).toBeGreaterThan(0.8);
    expect(over.value).toBeLessThan(1);
  });

  it('preserves flick momentum and reverses cleanly when retargeted mid-flight', () => {
    const slow = stepSpring({ value: 0.2, velocity: 0 }, 1, 0.05);
    const flicked = stepSpring({ value: 0.2, velocity: 6 }, 1, 0.05);
    expect(flicked.value).toBeGreaterThan(slow.value);

    // Mid-flight moving toward 1, suddenly retargeted back to 0.
    let state = { value: 0.45, velocity: 2.5 };
    let done = false;
    for (let i = 0; i < 120 && !done; i += 1) {
      const next = stepSpring(state, 0, 1 / 60);
      state = { value: next.value, velocity: next.velocity };
      done = next.done;
    }
    expect(done).toBe(true);
    expect(state.value).toBe(0);
  });

  it('computes positive travel span across short, tall, scrolled, and unscrolled summaries so drag/flick UP always closes and DOWN always opens', () => {
    // Short summary unscrolled: exact handle-to-handle distance.
    expect(computeTravelSpan(440, 880)).toBe(440);
    expect(computeTravelSpan(527, 864)).toBe(337);
    expect(computeTravelSpan(560, 818)).toBe(258);
    // Scrolled tall summary whose closed handle sits above the open pill: exact distance.
    expect(computeTravelSpan(450, 864)).toBe(414);
    // Close handles floor at MIN_TRAVEL_SPAN_PX.
    expect(computeTravelSpan(300, 360)).toBe(MIN_TRAVEL_SPAN_PX);
    // Tall summary unscrolled (closedHandleTop 1031 > openHandleTop 842) or scrolled slightly below pill:
    // stays POSITIVE at MIN_TRAVEL_SPAN_PX so dragging/flicking UP on 「收起」 always closes (BUG 1).
    expect(computeTravelSpan(1054, 864)).toBe(MIN_TRAVEL_SPAN_PX);
    expect(computeTravelSpan(884, 864)).toBe(MIN_TRAVEL_SPAN_PX);
    expect(computeTravelSpan(1800, 808)).toBe(MIN_TRAVEL_SPAN_PX);

    // Drag progress: down opens (p: 0 -> 1), up closes (p: 1 -> 0) in every geometry.
    expect(dragProgress(0, 132, 440)).toBeCloseTo(0.3, 6);
    expect(dragProgress(0, 264, 440)).toBeCloseTo(0.6, 6);
    expect(dragProgress(0, -40, 440)).toBe(0);
    expect(dragProgress(0, 900, 440)).toBe(1);
    expect(dragProgress(1, -129, 258)).toBeCloseTo(0.5, 6);
    // Tall summary open pill: dragging UP decreases p from 1 toward 0; flick UP closes (0); flick DOWN opens (1).
    const tallSpan = computeTravelSpan(1054, 864);
    expect(dragProgress(1, -60, tallSpan)).toBeCloseTo(0.5, 6);
    expect(dragProgress(1, -120, tallSpan)).toBe(0);
    expect(decideReleaseTarget(0.85, -0.5)).toBe(0);
    expect(decideReleaseTarget(0.15, 0.5)).toBe(1);
    expect(velocityToProgressPerSec(-0.6, tallSpan)).toBeCloseTo(-5, 6);
    // Even if a negative span is passed directly, dragProgress/velocity keep downward-open / upward-close direction.
    expect(dragProgress(1, -100, -200)).toBeCloseTo(0.5, 6);
    expect(velocityToProgressPerSec(-0.4, -200)).toBeCloseTo(-2, 6);
  });

  it('restores pre-open Inbox scroll on close and preserves the closed handle screen y when summary height changes (C9 ruling (a))', () => {
    // Unchanged summary height restores exact pre-open scroll (604 in walk 2; 0 when unscrolled).
    expect(
      computeRestoredClosedScroll({ savedScrollTop: 604, savedHandleOffset: 927, currentHandleOffset: 927 }),
    ).toBe(604);
    expect(
      computeRestoredClosedScroll({ savedScrollTop: 0, savedHandleOffset: 400, currentHandleOffset: 400 }),
    ).toBe(0);
    // Summary grew by +40 px while board was open -> scroll shifts +40 so closed handle keeps its exact screen y.
    expect(
      computeRestoredClosedScroll({ savedScrollTop: 604, savedHandleOffset: 927, currentHandleOffset: 967 }),
    ).toBe(644);
    // Summary shrank by -120 px -> scroll shifts -120; clamps cleanly at 0 if summary shrank past top.
    expect(
      computeRestoredClosedScroll({ savedScrollTop: 604, savedHandleOffset: 927, currentHandleOffset: 807 }),
    ).toBe(484);
    expect(
      computeRestoredClosedScroll({ savedScrollTop: 100, savedHandleOffset: 927, currentHandleOffset: 400 }),
    ).toBe(0);
  });

  it('detects whether the closed summary head strip is in view on phone (C9 ruling (c))', () => {
    expect(isSummaryHeadInView(rectFromBox(16, 60, 358, 56), 56, 844)).toBe(true);
    expect(isSummaryHeadInView(rectFromBox(16, 0, 358, 56), 0, 844)).toBe(true);
    // Scrolled above top of scroll viewport -> not in view.
    expect(isSummaryHeadInView(rectFromBox(16, -40, 358, 56), 0, 844)).toBe(false);
    expect(isSummaryHeadInView(rectFromBox(16, 20, 358, 56), 56, 844)).toBe(false);
    expect(isSummaryHeadInView(null, 0, 844)).toBe(false);
  });

  it('gates stationary page title and column-heads capsule until crossing travelling names and cards clear their boxes (C9 ruling (b)(1))', () => {
    const capsuleBox = rectFromBox(292, 84, 1116, 54);
    // Travelling Bot name moving from scrolled-off y = -150 down to y = 220 crosses capsule [84, 138].
    const crossingName: TravellingBox = {
      kind: 'linear',
      box: { fromX: 350, toX: 350, fromW: 120, toW: 120, fromCy: -140, toCy: 230, fromH: 20, toH: 20 },
    };
    const clearAt = travellingBoxClearProgress(crossingName, capsuleBox);
    expect(clearAt).not.toBeNull();
    // Bottom of name (cy + 10) crosses capsule bottom (138) when -150 + 370 * p = 138 -> p ≈ 0.778.
    expect(clearAt!).toBeGreaterThan(0.75);
    expect(clearAt!).toBeLessThan(0.8);
    expect(gateFadeInByTravellers(0.5, capsuleBox, [crossingName])).toBeCloseTo(clearAt!, 4);

    // Growing card travelling from a scrolled-off dot across the capsule also delays fade-in past 0.5.
    const crossingCard: TravellingBox = {
      kind: 'grow',
      rect: rectFromBox(574, 200, 240, 96),
      dx: 120,
      dy: -380,
      originX: 12,
      originY: 16,
    };
    const cardClear = travellingBoxClearProgress(crossingCard, capsuleBox);
    expect(cardClear).not.toBeNull();
    expect(cardClear!).toBeGreaterThan(0.6);
    expect(gateFadeInByTravellers(0.5, capsuleBox, [crossingCard])).toBeGreaterThan(0.6);

    // Unscrolled traveller staying below the capsule never overlaps -> keeps base 0.5.
    const unscrolledName: TravellingBox = {
      kind: 'linear',
      box: { fromX: 350, toX: 350, fromW: 120, toW: 120, fromCy: 180, toCy: 170, fromH: 20, toH: 20 },
    };
    expect(travellingBoxClearProgress(unscrolledName, capsuleBox)).toBeNull();
    expect(gateFadeInByTravellers(0.5, capsuleBox, [unscrolledName])).toBe(0.5);
  });

  it('enforces release decision thresholds: 0.3 px/ms flick, excludes stationary hold samples, and p > 0.5 fallback', () => {
    // Slow releases fall back strictly to p > 0.5.
    expect(decideReleaseTarget(0.5, 0)).toBe(0);
    expect(decideReleaseTarget(0.501, 0)).toBe(1);
    expect(decideReleaseTarget(0.49, FLICK_VELOCITY_PX_PER_MS)).toBe(0);
    expect(decideReleaseTarget(0.51, -FLICK_VELOCITY_PX_PER_MS)).toBe(1);

    // Faster than 0.3 px/ms goes the way of the flick regardless of progress.
    expect(decideReleaseTarget(0.15, 0.31)).toBe(1);
    expect(decideReleaseTarget(0.85, -0.31)).toBe(0);

    // Track velocity calculation, 90 ms staleness window, and excluding an initial stationary hold.
    expect(computeTrackVelocity([[100, 200], [150, 225]], 160)).toBeCloseTo(0.5, 6);
    expect(computeTrackVelocity([[100, 200], [150, 225]], 150 + RECENT_TRACK_MAX_AGE_MS)).toBe(0);
    expect(computeTrackVelocity([[100, 200]], 110)).toBe(0);
    expect(
      computeTrackVelocity(
        [
          [0, 400],
          [1000, 410],
          [1016, 430],
          [1032, 450],
        ],
        1033,
      ),
    ).toBeCloseTo(1.25, 6);

    expect(velocityToProgressPerSec(0.44, 440)).toBeCloseTo(1, 6);
  });

  it('evaluates handle chevron flattening and word cross-fade across p', () => {
    expect(chevronPath(1)).toBe('M4.5 6.8 L9 11.2 L13.5 6.8');
    expect(chevronPath(0)).toBe('M4.5 9 L9 9 L13.5 9');
    expect(chevronPath(-1)).toBe('M4.5 11.2 L9 6.8 L13.5 11.2');

    const closed = evaluateHandleMorph(0);
    expect(closed.path).toBe(chevronPath(1));
    expect(closed.expandOpacity).toBe(1);
    expect(closed.collapseOpacity).toBe(0);

    const mid = evaluateHandleMorph(0.5);
    expect(mid.path).toBe(chevronPath(0));
    expect(mid.expandOpacity).toBe(0);
    expect(mid.collapseOpacity).toBe(0);

    const open = evaluateHandleMorph(1);
    expect(open.path).toBe(chevronPath(-1));
    expect(open.expandOpacity).toBe(0);
    expect(open.collapseOpacity).toBe(1);

    expect(evaluateReducedCrossfade(0.3)).toEqual({ summaryOpacity: 0.7, boardOpacity: 0.3 });
  });

  it('evaluates handle opaque backing timing (ss(0.05, 0.35) forwards and backwards, base-duration open settle token)', () => {
    // Opening from closed: 0 at sheet, smoothstep 0..1 across 0.05..0.35, 1 across 0.35..1 (and symmetrical backwards on closing).
    expect(evaluateHandleBacking(0)).toBe(0);
    expect(evaluateHandleBacking(0.05)).toBe(0);
    expect(evaluateHandleBacking(0.2)).toBeCloseTo(0.5, 4);
    expect(evaluateHandleBacking(0.3)).toBeGreaterThan(0.9);
    expect(evaluateHandleBacking(0.35)).toBe(1);
    expect(evaluateHandleBacking(0.7)).toBe(1);
    expect(evaluateHandleBacking(1)).toBe(1);

    // Open-pill settle backing fades out on `--motion-duration-base` in CSS.
    const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8');
    expect(css).toContain("[data-live-handle='open'][data-live-handle-settling]::after");
    expect(css).toContain('live-fly-backing-out var(--motion-duration-base)');
  });

  it('orders card flight z-index strictly by column (stuck < go < wait < done) and gates lane-head asks fade on ss(0.82, 1)', () => {
    expect(morphCardColumnZIndex('stuck')).toBe(MORPH_CARD_BASE_Z_INDEX);
    expect(morphCardColumnZIndex('go')).toBe(MORPH_CARD_BASE_Z_INDEX + 1);
    expect(morphCardColumnZIndex('wait')).toBe(MORPH_CARD_BASE_Z_INDEX + 2);
    expect(morphCardColumnZIndex('done')).toBe(MORPH_CARD_BASE_Z_INDEX + 3);
    expect(morphCardColumnZIndex(null)).toBe(MORPH_CARD_BASE_Z_INDEX);

    // Lane-head asks stay invisible through p=0.82, enter smoothly at 0.85/0.91, and land at 1.
    expect(evaluateRideOpacity(0, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBe(0);
    expect(evaluateRideOpacity(0.3, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBe(0);
    expect(evaluateRideOpacity(0.6, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBe(0);
    expect(evaluateRideOpacity(0.82, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBe(0);
    expect(evaluateRideOpacity(0.85, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBeGreaterThan(0);
    expect(evaluateRideOpacity(0.85, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBeLessThan(0.15);
    expect(evaluateRideOpacity(0.91, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBeCloseTo(0.5, 2);
    expect(evaluateRideOpacity(1, LANE_ASKS_FADE.from, LANE_ASKS_FADE.to)).toBe(1);

    // Default ride curve (`mk:` / `more:`) stays on ss(0.4, 0.9).
    expect(evaluateRideOpacity(0.4, RIDE_FADE_DEFAULT.from, RIDE_FADE_DEFAULT.to)).toBe(0);
    expect(evaluateRideOpacity(0.65, RIDE_FADE_DEFAULT.from, RIDE_FADE_DEFAULT.to)).toBeCloseTo(0.5, 2);
    expect(evaluateRideOpacity(0.9, RIDE_FADE_DEFAULT.from, RIDE_FADE_DEFAULT.to)).toBe(1);
  });
});

describe('planMorphPairing (pairing table and glass plates)', () => {
  it('pairs desktop counts, faces, names, sentences, paired/unpaired lines, dots-to-cards, overflow more, handle span, and plates', () => {
    const itemsA: MorphItemInput[] = [
      { ref: 'a-title', key: 'title', rect: rectFromBox(240, 120, 48, 30), scalable: true },
      { ref: 'a-n-go', key: 'n:go', rect: rectFromBox(400, 120, 20, 28), scalable: true },
      { ref: 'a-w-go', key: 'w:go', rect: rectFromBox(424, 124, 40, 18) },
      { ref: 'a-face', key: 'face:pm', rect: rectFromBox(240, 180, 30, 30), scalable: true },
      { ref: 'a-name', key: 'name:pm', rect: rectFromBox(282, 186, 64, 20), scalable: true },
      { ref: 'a-say', key: 'say:pm', rect: rectFromBox(360, 186, 200, 20) },
      // Two summary lines in the same Bot plate: only the first pairs as xfade; second fast-fades and its card grows from dot.
      {
        ref: 'a-line-1',
        key: 'card:s1',
        rect: rectFromBox(240, 220, 500, 32),
        plateKey: 'bot:pm',
        titleRect: rectFromBox(270, 224, 120, 20),
      },
      {
        ref: 'a-line-2',
        key: 'card:s2',
        rect: rectFromBox(240, 256, 500, 32),
        plateKey: 'bot:pm',
        titleRect: rectFromBox(270, 260, 120, 20),
      },
      { ref: 'a-dot-s1', key: 'dot:s1', rect: rectFromBox(700, 192, 6, 6), dotBot: 'pm', dotPhase: 'stuck' },
      { ref: 'a-dot-s2', key: 'dot:s2', rect: rectFromBox(710, 192, 6, 6), dotBot: 'pm', dotPhase: 'go' },
      { ref: 'a-dot-s3', key: 'dot:s3', rect: rectFromBox(720, 192, 6, 6), dotBot: 'pm', dotPhase: 'wait' },
      { ref: 'a-ask', key: 'ask:e1', rect: rectFromBox(240, 292, 500, 32) },
      { ref: 'a-clear', key: 'out', rect: rectFromBox(900, 124, 80, 18) },
      { ref: 'a-handle', key: 'handle', rect: rectFromBox(680, 440, 56, 18) },
    ];

    const itemsB: MorphItemInput[] = [
      { ref: 'b-title', key: 'title', rect: rectFromBox(300, 36, 60, 36), scalable: true },
      { ref: 'b-sub', key: 'in', rect: rectFromBox(370, 48, 120, 18), late: true },
      { ref: 'b-n-go', key: 'n:go', rect: rectFromBox(560, 96, 26, 32), scalable: true },
      { ref: 'b-mk-go', key: 'mk:go', rect: rectFromBox(592, 104, 8, 8) },
      { ref: 'b-w-go', key: 'w:go', rect: rectFromBox(606, 100, 40, 18) },
      { ref: 'b-face', key: 'face:pm', rect: rectFromBox(320, 160, 28, 28), scalable: true },
      { ref: 'b-name', key: 'name:pm', rect: rectFromBox(358, 164, 64, 20), scalable: true },
      { ref: 'b-say', key: 'say:pm', rect: rectFromBox(434, 164, 260, 20) },
      {
        ref: 'b-card-s1',
        key: 'card:s1',
        rect: rectFromBox(320, 200, 240, 96),
        titleRect: rectFromBox(342, 210, 120, 20),
        markRect: rectFromBox(332, 216, 8, 8),
      },
      {
        ref: 'b-card-s2',
        key: 'card:s2',
        rect: rectFromBox(574, 200, 240, 96),
        titleRect: rectFromBox(596, 210, 120, 20),
        markRect: rectFromBox(586, 216, 8, 8),
      },
      { ref: 'b-more', key: 'more:pm:wait', rect: rectFromBox(828, 300, 60, 16) },
      { ref: 'b-handle', key: 'handle', rect: rectFromBox(822, 880, 56, 18) },
    ];

    const platesA: MorphPlateInput[] = [
      { ref: 'pa-sheet', key: 'sheet', rect: rectFromBox(200, 104, 896, 360), radii: [24, 24, 24, 24], look: 'shadow-live-sheet' },
      { ref: 'pa-head', key: 'head', rect: rectFromBox(200, 104, 896, 56), radii: [24, 24, 0, 0], look: 'head-a' },
      { ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(200, 160, 896, 258), radii: [0, 0, 0, 0], look: 'strip-a' },
      { ref: 'pa-foot', key: 'foot', rect: rectFromBox(200, 418, 896, 46), radii: [0, 0, 24, 24], look: 'foot-a' },
    ];
    const platesB: MorphPlateInput[] = [
      { ref: 'pb-head', key: 'head', rect: rectFromBox(292, 84, 1116, 54), radii: [24, 24, 24, 24], look: 'head-b' },
      { ref: 'pb-pm', key: 'bot:pm', rect: rectFromBox(300, 150, 1100, 320), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-foot', key: 'foot', rect: rectFromBox(782, 867, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
    ];

    const plan = planMorphPairing({
      itemsA,
      itemsB,
      platesA,
      platesB,
      plateHintsB: [],
      vw: 1440,
      vh: 960,
    });

    // Handle travel span computed from handle vertical centers (449 -> 889 = 440 px).
    expect(plan.span).toBe(440);

    // Title scales 48 / 60 = 0.8; face scales 30 / 28.
    expect(plan.actions).toContainEqual(
      expect.objectContaining({ kind: 'solid', a: 'a-title', b: 'b-title', scale: 48 / 60, lead: false }),
    );
    expect(plan.actions).toContainEqual(
      expect.objectContaining({ kind: 'solid', a: 'a-face', b: 'b-face', scale: 30 / 28 }),
    );
    // Column mark rides with its label.
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'ride', b: 'b-mk-go' }));
    // Bot sentence uses the split `say` curve tracking name delta.
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'say', a: 'a-say', b: 'b-say' }));
    // First summary line pairs with card s1 via xfade; its dot travels to s1's mark.
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'xfade', a: 'a-line-1', b: 'b-card-s1' }));
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'toPoint', dot: 'a-dot-s1' }));
    // Second summary line fast-fades (0..0.12) and card s2 grows from dot s2.
    expect(plan.actions).toContainEqual({ kind: 'fastFadeOut', a: 'a-line-2' });
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'grow', dot: 'a-dot-s2', card: 'b-card-s2' }));
    // Folded dot s3 travels to `more:pm:wait`, which rides from dot s3.
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'ride', b: 'b-more' }));
    expect(plan.actions).toContainEqual(expect.objectContaining({ kind: 'toPoint', dot: 'a-dot-s3' }));
    // Late subtitle fades in at 0.82..1; ask lines fast-fade in 0..0.12; unmatched clear fades out.
    expect(plan.actions).toContainEqual({ kind: 'fadeIn', b: 'b-sub', from: 0.82 });
    expect(plan.actions).toContainEqual({ kind: 'fastFadeOut', a: 'a-ask' });
    expect(plan.actions).toContainEqual({ kind: 'fadeOut', a: 'a-clear' });

    // Plates: sheet stays and fades quickly; head, bot:pm, foot morph A -> B.
    expect(plan.plates.find((p) => p.key === 'sheet')).toMatchObject({ quick: true, toRef: null });
    expect(plan.plates.find((p) => p.key === 'bot:pm')).toMatchObject({ fromRef: 'pa-pm', toRef: 'pb-pm' });
    expect(plan.plates.find((p) => p.key === 'foot')).toMatchObject({ isHandle: true, toRef: 'pb-foot' });
  });

  it('on desktop: opens board lanes with no summary counterpart edge-to-edge between their neighbours, their heads coming in once their plate lies under them', () => {
    const itemsA: MorphItemInput[] = [
      { ref: 'a-face-pm', key: 'face:pm', rect: rectFromBox(260, 180, 30, 30), scalable: true },
      { ref: 'a-name-pm', key: 'name:pm', rect: rectFromBox(300, 186, 60, 18), scalable: true },
      { ref: 'a-face-cso', key: 'face:cso', rect: rectFromBox(260, 280, 30, 30), scalable: true },
      { ref: 'a-name-cso', key: 'name:cso', rect: rectFromBox(300, 286, 60, 18), scalable: true },
      { ref: 'a-handle', key: 'handle', rect: rectFromBox(680, 375, 60, 18) },
    ];
    const itemsB: MorphItemInput[] = [
      { ref: 'b-face-pub', key: 'face:pub', rect: rectFromBox(40, 140, 28, 28), scalable: true },
      { ref: 'b-name-pub', key: 'name:pub', rect: rectFromBox(78, 145, 50, 18), scalable: true },
      { ref: 'b-say-pub', key: 'say:pub', rect: rectFromBox(140, 145, 160, 16) },
      { ref: 'b-face-pm', key: 'face:pm', rect: rectFromBox(40, 220, 28, 28), scalable: true },
      { ref: 'b-name-pm', key: 'name:pm', rect: rectFromBox(78, 225, 60, 18), scalable: true },
      { ref: 'b-face-sec', key: 'face:sec', rect: rectFromBox(40, 340, 28, 28), scalable: true },
      { ref: 'b-name-sec', key: 'name:sec', rect: rectFromBox(78, 345, 50, 18), scalable: true },
      { ref: 'b-face-cso', key: 'face:cso', rect: rectFromBox(40, 420, 28, 28), scalable: true },
      { ref: 'b-name-cso', key: 'name:cso', rect: rectFromBox(78, 425, 60, 18), scalable: true },
      { ref: 'b-face-idle', key: 'face:idle', rect: rectFromBox(40, 540, 28, 28), scalable: true },
      { ref: 'b-handle', key: 'handle', rect: rectFromBox(680, 840, 60, 18) },
    ];
    const platesA: MorphPlateInput[] = [
      { ref: 'pa-head', key: 'head', rect: rectFromBox(240, 100, 960, 60), radii: [24, 24, 0, 0], look: 'head-a' },
      { ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(240, 160, 960, 100), radii: [0, 0, 0, 0], look: 'strip-a' },
      { ref: 'pa-cso', key: 'bot:cso', rect: rectFromBox(240, 260, 960, 100), radii: [0, 0, 0, 0], look: 'strip-a' },
      { ref: 'pa-foot', key: 'foot', rect: rectFromBox(240, 360, 960, 46), radii: [0, 0, 24, 24], look: 'foot-a' },
    ];
    const platesB: MorphPlateInput[] = [
      { ref: 'pb-head', key: 'head', rect: rectFromBox(20, 60, 1400, 60), radii: [24, 24, 24, 24], look: 'head-b' },
      { ref: 'pb-pub', key: 'bot:pub', rect: rectFromBox(20, 130, 1400, 56), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-pm', key: 'bot:pm', rect: rectFromBox(20, 200, 1400, 110), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-sec', key: 'bot:sec', rect: rectFromBox(20, 325, 1400, 56), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-cso', key: 'bot:cso', rect: rectFromBox(20, 400, 1400, 110), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-idle', key: 'bot:idle', rect: rectFromBox(20, 525, 1400, 56), radii: [24, 24, 24, 24], look: 'lane-b' },
      { ref: 'pb-foot', key: 'foot', rect: rectFromBox(652, 830, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
    ];

    const plan = planMorphPairing({
      itemsA,
      itemsB,
      platesA,
      platesB,
      plateHintsB: [],
      vw: 1440,
      vh: 900,
    });

    // An idle lane's head is one standing piece: face, name and sentence come in together, not
    // before p 0.5 and not before their own plate (opening from the seam) lies under the head.
    const fadeFrom = (ref: string) => {
      const action = plan.actions.find((a) => a.kind === 'fadeIn' && a.b === ref);
      return action && action.kind === 'fadeIn' ? action.from : null;
    };
    // `pub` plate: y 160 -> 130, h 0 -> 56; head box y 140..168 is covered once y <= 140 (p ≈ 2/3).
    expect(fadeFrom('b-face-pub')).toBeGreaterThan(0.63);
    expect(fadeFrom('b-face-pub')).toBeLessThan(0.68);
    expect(fadeFrom('b-name-pub')).toBe(fadeFrom('b-face-pub'));
    expect(fadeFrom('b-say-pub')).toBe(fadeFrom('b-face-pub'));
    // `sec` plate: y 260 -> 325, h 0 -> 56; its bottom reaches the head's 368 at p ≈ 0.89.
    expect(fadeFrom('b-face-sec')).toBeCloseTo(0.9, 1);
    expect(fadeFrom('b-face-sec')).toBeGreaterThan(0.85);

    // Leading idle Bot (`pub`) opens from height 0 right at the seam above `pm` (y = 160).
    expect(plan.plates.find((p) => p.key === 'bot:pub')).toMatchObject({
      fromRef: null,
      toRef: 'pb-pub',
      fromLook: null,
      toLook: 'lane-b',
      fromRect: { x: 240, y: 160, w: 960, h: 0 },
      toRect: { x: 20, y: 130, w: 1400, h: 56 },
    });
    // Middle idle Bot (`sec`) opens from height 0 right at the seam between `pm` and `cso` (y = 260).
    expect(plan.plates.find((p) => p.key === 'bot:sec')).toMatchObject({
      fromRef: null,
      toRef: 'pb-sec',
      fromRect: { x: 240, y: 260, w: 960, h: 0 },
      toRect: { x: 20, y: 325, w: 1400, h: 56 },
    });
    // Trailing idle Bot (`idle`) opens from height 0 right at the seam below `cso` (y = 360).
    expect(plan.plates.find((p) => p.key === 'bot:idle')).toMatchObject({
      fromRef: null,
      toRef: 'pb-idle',
      fromRect: { x: 240, y: 360, w: 960, h: 0 },
      toRect: { x: 20, y: 525, w: 1400, h: 56 },
    });
  });

  it('on a scrolled desktop summary: an idle lane head waits for the travelling face and name crossing it (walk 3, problem 8 / F-mid-scrolled)', () => {
    // 观察 (`obs`) travels from a scrolled summary row down past the idle 歪比 (`wb`) lane, which
    // opens between 观察 and the next lane; 歪比's head must not show under 观察's head mid-flight.
    const plan = planMorphPairing({
      itemsA: [
        { ref: 'a-face-obs', key: 'face:obs', rect: rectFromBox(300, -120, 30, 30), scalable: true },
        { ref: 'a-name-obs', key: 'name:obs', rect: rectFromBox(340, -114, 60, 18), scalable: true },
        { ref: 'a-face-run', key: 'face:run', rect: rectFromBox(300, 80, 30, 30), scalable: true },
        { ref: 'a-name-run', key: 'name:run', rect: rectFromBox(340, 86, 60, 18), scalable: true },
        { ref: 'a-handle', key: 'handle', rect: rectFromBox(680, 440, 56, 18) },
      ],
      itemsB: [
        { ref: 'b-face-wb', key: 'face:wb', rect: rectFromBox(40, 180, 28, 28), scalable: true },
        { ref: 'b-name-wb', key: 'name:wb', rect: rectFromBox(78, 185, 50, 18), scalable: true },
        { ref: 'b-face-obs', key: 'face:obs', rect: rectFromBox(40, 260, 28, 28), scalable: true },
        { ref: 'b-name-obs', key: 'name:obs', rect: rectFromBox(78, 265, 60, 18), scalable: true },
        { ref: 'b-face-run', key: 'face:run', rect: rectFromBox(40, 420, 28, 28), scalable: true },
        { ref: 'b-name-run', key: 'name:run', rect: rectFromBox(78, 425, 60, 18), scalable: true },
        { ref: 'b-handle', key: 'handle', rect: rectFromBox(680, 860, 56, 18) },
      ],
      platesA: [
        { ref: 'pa-head', key: 'head', rect: rectFromBox(292, -300, 896, 56), radii: [24, 24, 0, 0], look: 'head-a' },
        { ref: 'pa-obs', key: 'bot:obs', rect: rectFromBox(292, -140, 896, 100), radii: [0, 0, 0, 0], look: 'strip-a' },
        { ref: 'pa-run', key: 'bot:run', rect: rectFromBox(292, 60, 896, 100), radii: [0, 0, 0, 0], look: 'strip-a' },
        { ref: 'pa-foot', key: 'foot', rect: rectFromBox(292, 418, 896, 46), radii: [0, 0, 24, 24], look: 'foot-a' },
      ],
      platesB: [
        { ref: 'pb-head', key: 'head', rect: rectFromBox(20, 84, 1400, 54), radii: [24, 24, 24, 24], look: 'head-b' },
        { ref: 'pb-wb', key: 'bot:wb', rect: rectFromBox(20, 166, 1400, 56), radii: [24, 24, 24, 24], look: 'lane-b' },
        { ref: 'pb-obs', key: 'bot:obs', rect: rectFromBox(20, 240, 1400, 150), radii: [24, 24, 24, 24], look: 'lane-b' },
        { ref: 'pb-run', key: 'bot:run', rect: rectFromBox(20, 400, 1400, 110), radii: [24, 24, 24, 24], look: 'lane-b' },
        { ref: 'pb-foot', key: 'foot', rect: rectFromBox(652, 842, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
      ],
      plateHintsB: [],
      vw: 1440,
      vh: 900,
    });

    const fadeFrom = (ref: string) => {
      const action = plan.actions.find((a) => a.kind === 'fadeIn' && a.b === ref);
      return action && action.kind === 'fadeIn' ? action.from : null;
    };
    const headBox = rectFromBox(40, 180, 88, 28);
    const obsName: TravellingBox = {
      kind: 'linear',
      box: { fromX: 340, toX: 78, fromW: 60, toW: 60, fromCy: -105, toCy: 274, fromH: 18, toH: 18 },
    };
    const nameClear = travellingBoxClearProgress(obsName, headBox);
    expect(nameClear).not.toBeNull();
    expect(nameClear!).toBeGreaterThan(0.5);

    const wbFrom = fadeFrom('b-face-wb')!;
    expect(wbFrom).toBeGreaterThanOrEqual(nameClear! - 0.01);
    expect(fadeFrom('b-name-wb')).toBe(wbFrom);
    // Not drawn at all before it may come in: a fade-in of `ss(from, 1)` is zero until `from`.
    expect(wbFrom).toBeGreaterThan(0.5);
    // Its own plate lies under the head by then.
    const wbPlate = plan.plates.find((p) => p.key === 'bot:wb')!;
    expect(wbFrom).toBeGreaterThanOrEqual(
      plateCoversHeadProgress(wbPlate.fromRect, wbPlate.toRect, headBox),
    );
    // Paired heads still travel.
    expect(plan.actions.some((a) => a.kind === 'solid' && a.b === 'b-name-obs')).toBe(true);
  });

  it('on phone: leads dots to Strip first, keeps peeking column fading in place, and closes absent Bot plates edge-to-edge', () => {
    const itemsA: MorphItemInput[] = [
      { ref: 'a-dot-1', key: 'dot:s1', rect: rectFromBox(30, 220, 6, 6), dotBot: 'cso', dotPhase: 'stuck' },
      { ref: 'a-face-pm', key: 'face:pm', rect: rectFromBox(30, 140, 36, 36), scalable: true },
      { ref: 'a-face-cso', key: 'face:cso', rect: rectFromBox(30, 260, 36, 36), scalable: true },
      { ref: 'a-handle', key: 'handle', rect: rectFromBox(167, 540, 56, 18) },
    ];
    const itemsB: MorphItemInput[] = [
      // Strip holds the target dot -> dot pairs with Strip (`lead: true`), card does NOT grow from dot.
      { ref: 'b-strip-dot-1', key: 'dot:s1', rect: rectFromBox(26, 140, 6, 6) },
      // Front column (stuck) has only cso.
      { ref: 'b-face-cso', key: 'face:cso', rect: rectFromBox(18, 220, 24, 24), scalable: true, inFrontColumn: true },
      { ref: 'b-card-1', key: 'card:s1', rect: rectFromBox(16, 250, 315, 96), inFrontColumn: true },
      // Peeking next column (go) has pm: must NOT fly, fades in place.
      { ref: 'b-face-pm-peek', key: 'face:pm', rect: rectFromBox(350, 220, 24, 24), scalable: true, inFrontColumn: false },
      { ref: 'b-card-peek', key: 'card:s2', rect: rectFromBox(350, 250, 315, 96), inFrontColumn: false },
      { ref: 'b-handle', key: 'handle', rect: rectFromBox(167, 798, 56, 18) },
    ];
    const platesA: MorphPlateInput[] = [
      { ref: 'pa-head', key: 'head', rect: rectFromBox(16, 60, 358, 56), radii: [24, 24, 0, 0], look: 'head-a' },
      { ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(16, 116, 358, 130), radii: [0, 0, 0, 0], look: 'strip-a' },
      { ref: 'pa-cso', key: 'bot:cso', rect: rectFromBox(16, 246, 358, 130), radii: [0, 0, 0, 0], look: 'strip-a' },
      { ref: 'pa-foot', key: 'foot', rect: rectFromBox(16, 524, 358, 48), radii: [0, 0, 24, 24], look: 'foot-a' },
    ];
    const platesB: MorphPlateInput[] = [
      { ref: 'pb-head', key: 'head', rect: rectFromBox(10, 74, 370, 96), radii: [24, 24, 24, 24], look: 'strip-b' },
      { ref: 'pb-foot', key: 'foot', rect: rectFromBox(127, 786, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
    ];

    const plan = planMorphPairing({
      itemsA,
      itemsB,
      platesA,
      platesB,
      plateHintsB: [{ key: 'bot:cso', rect: rectFromBox(16, 210, 315, 200) }],
      vw: 390,
      vh: 844,
    });

    expect(plan.span).toBe(258);
    // Dot travels first to Strip (`lead: true`).
    expect(plan.actions).toContainEqual(
      expect.objectContaining({ kind: 'solid', a: 'a-dot-1', b: 'b-strip-dot-1', lead: true }),
    );
    // Front card fades in (does not grow from dot because dot paired with Strip).
    expect(plan.actions).toContainEqual({ kind: 'fadeIn', b: 'b-card-1', from: 0.5 });
    // Peeking column face and card fade in place; pm's summary face fades out.
    expect(plan.actions).toContainEqual({ kind: 'fadeIn', b: 'b-face-pm-peek', from: 0.5 });
    expect(plan.actions).toContainEqual({ kind: 'fadeIn', b: 'b-card-peek', from: 0.5 });
    expect(plan.actions).toContainEqual({ kind: 'fadeOut', a: 'a-face-pm' });
    // Absent Bot plate (`bot:pm`) closes up edge-to-edge (h = 0) right against `bot:cso`'s top (210 - 10 = 200).
    const pmPlate = plan.plates.find((p) => p.key === 'bot:pm')!;
    expect(pmPlate.toRect).toMatchObject({ x: 0, y: 200, w: 390, h: 0 });
    const csoPlate = plan.plates.find((p) => p.key === 'bot:cso')!;
    expect(csoPlate.toRect).toMatchObject({ x: 0, y: 200, w: 390, h: 644 });
  });

  it('tolerates folded cards in stuck/go on desktop (dots travel to more:) and on phone (dots travel to Strip, more: fades in place)', () => {
    // Desktop: stuck and go have folded dots whose cards are not in the DOM; dots travel to `more:<bot>:<phase>`.
    const desktopPlan = planMorphPairing({
      itemsA: [
        { ref: 'a-dot-st1', key: 'dot:st1', rect: rectFromBox(700, 180, 6, 6), dotBot: 'pm', dotPhase: 'stuck' },
        { ref: 'a-dot-st6', key: 'dot:st6', rect: rectFromBox(710, 180, 6, 6), dotBot: 'pm', dotPhase: 'stuck' },
        { ref: 'a-dot-go1', key: 'dot:go1', rect: rectFromBox(730, 180, 6, 6), dotBot: 'pm', dotPhase: 'go' },
        { ref: 'a-dot-go6', key: 'dot:go6', rect: rectFromBox(740, 180, 6, 6), dotBot: 'pm', dotPhase: 'go' },
      ],
      itemsB: [
        { ref: 'b-card-st1', key: 'card:st1', rect: rectFromBox(40, 220, 260, 80) },
        { ref: 'b-more-st', key: 'more:pm:stuck', rect: rectFromBox(40, 560, 60, 16) },
        { ref: 'b-card-go1', key: 'card:go1', rect: rectFromBox(320, 220, 260, 80) },
        { ref: 'b-more-go', key: 'more:pm:go', rect: rectFromBox(320, 560, 60, 16) },
      ],
      platesA: [],
      platesB: [],
      plateHintsB: [],
      vw: 1440,
      vh: 900,
    });

    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'grow', dot: 'a-dot-st1', card: 'b-card-st1' }),
    );
    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'toPoint', dot: 'a-dot-st6' }),
    );
    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'ride', b: 'b-more-st' }),
    );
    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'grow', dot: 'a-dot-go1', card: 'b-card-go1' }),
    );
    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'toPoint', dot: 'a-dot-go6' }),
    );
    expect(desktopPlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'ride', b: 'b-more-go' }),
    );

    // Phone: folded card's dot (`go6`) pairs with the Strip (`solid`, `lead: true`), and `more:pm:go`
    // fades in where it stands (`fadeIn`) rather than flying across cards from the summary dot row.
    const phonePlan = planMorphPairing({
      itemsA: [
        { ref: 'a-dot-go1', key: 'dot:go1', rect: rectFromBox(30, 200, 6, 6), dotBot: 'pm', dotPhase: 'go' },
        { ref: 'a-dot-go6', key: 'dot:go6', rect: rectFromBox(40, 200, 6, 6), dotBot: 'pm', dotPhase: 'go' },
      ],
      itemsB: [
        { ref: 'b-strip-go1', key: 'dot:go1', rect: rectFromBox(110, 120, 6, 6) },
        { ref: 'b-strip-go6', key: 'dot:go6', rect: rectFromBox(120, 120, 6, 6) },
        { ref: 'b-card-go1', key: 'card:go1', rect: rectFromBox(16, 220, 315, 80), inFrontColumn: true },
        { ref: 'b-more-go', key: 'more:pm:go', rect: rectFromBox(16, 620, 60, 16), inFrontColumn: true },
      ],
      platesA: [],
      platesB: [],
      plateHintsB: [],
      vw: 390,
      vh: 844,
    });

    expect(phonePlan.actions).toContainEqual(
      expect.objectContaining({ kind: 'solid', a: 'a-dot-go6', b: 'b-strip-go6', lead: true }),
    );
    expect(phonePlan.actions).toContainEqual({ kind: 'fadeIn', b: 'b-more-go', from: 0.5 });
  });

  it('measures compact desktop front-column overlap and plate hints against scroller bounds (not full window width)', () => {
    // 1000 px browser window with 260 px sidebar: embedded compact board scroller is [280, 960] (w = 680),
    // and its front column is capped at max-w-md (448 px < 500 px = vw * 0.5).
    const plan = planMorphPairing({
      itemsA: [
        { ref: 'a-face-cso', key: 'face:cso', rect: rectFromBox(300, 200, 30, 30), scalable: true },
        { ref: 'a-dot-1', key: 'dot:s1', rect: rectFromBox(700, 210, 6, 6), dotBot: 'cso', dotPhase: 'stuck' },
      ],
      itemsB: [
        { ref: 'b-face-cso', key: 'face:cso', rect: rectFromBox(296, 220, 24, 24), scalable: true, inFrontColumn: true },
        { ref: 'b-card-1', key: 'card:s1', rect: rectFromBox(296, 250, 448, 96), inFrontColumn: true },
      ],
      platesA: [
        { ref: 'pa-cso', key: 'bot:cso', rect: rectFromBox(300, 180, 620, 120), radii: [0, 0, 0, 0], look: 'strip-a' },
      ],
      platesB: [],
      plateHintsB: [{ key: 'bot:cso', rect: rectFromBox(296, 210, 448, 160) }],
      vw: 1000,
      vh: 900,
      scrollerBounds: { left: 280, right: 960 },
    });

    expect(plan.actions).toContainEqual(
      expect.objectContaining({ kind: 'solid', a: 'a-face-cso', b: 'b-face-cso' }),
    );
    expect(plan.actions).toContainEqual(
      expect.objectContaining({ kind: 'grow', dot: 'a-dot-1', card: 'b-card-1' }),
    );
    // Compact plate spreads cleanly within the scroller bounds [280, 960] without crossing the sidebar.
    expect(plan.plates.find((p) => p.key === 'bot:cso')!.toRect).toMatchObject({
      x: 280,
      y: 200,
      w: 680,
      h: 700,
    });
  });

  it('rides lane-head asks with the lane head vertically and plate right edge horizontally, fading in on ss(0.82, 1)', () => {
    const desktopPlan = planMorphPairing({
      itemsA: [
        { ref: 'a-name-pm', key: 'name:pm', rect: rectFromBox(400, 260, 64, 20), scalable: true },
        { ref: 'a-name-other', key: 'name:__other__', rect: rectFromBox(400, 420, 64, 20), scalable: true },
      ],
      itemsB: [
        { ref: 'b-name-pm', key: 'name:pm', rect: rectFromBox(280, 320, 64, 20), scalable: true },
        { ref: 'b-asks-pm', key: 'asks:pm', rect: rectFromBox(1320, 320, 68, 20), late: true },
        { ref: 'b-name-other', key: 'name:__other__', rect: rectFromBox(280, 560, 64, 20), scalable: true },
        { ref: 'b-asks-other', key: 'asks:__other__', rect: rectFromBox(1320, 560, 68, 20), late: true },
        { ref: 'b-asks-orphan', key: 'asks:orphan', rect: rectFromBox(1320, 620, 68, 20), late: true },
      ],
      platesA: [
        { ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(360, 240, 896, 80), radii: [0, 0, 0, 0], look: '' },
        { ref: 'pa-other', key: 'bot:__other__', rect: rectFromBox(360, 400, 896, 80), radii: [0, 0, 0, 0], look: '' },
      ],
      platesB: [
        { ref: 'pb-pm', key: 'bot:pm', rect: rectFromBox(240, 300, 1160, 180), radii: [24, 24, 24, 24], look: '' },
        { ref: 'pb-other', key: 'bot:__other__', rect: rectFromBox(240, 540, 1160, 120), radii: [24, 24, 24, 24], look: '' },
      ],
      plateHintsB: [],
      vw: 1440,
      vh: 900,
    });

    expect(desktopPlan.actions).toContainEqual({
      kind: 'ride',
      b: 'b-asks-pm',
      dx: -144,
      dy: -60,
      fadeFrom: 0.82,
      fadeTo: 1,
    });
    expect(desktopPlan.actions).toContainEqual({
      kind: 'ride',
      b: 'b-asks-other',
      dx: -144,
      dy: -140,
      fadeFrom: 0.82,
      fadeTo: 1,
    });
    expect(desktopPlan.actions).toContainEqual({
      kind: 'fadeIn',
      b: 'b-asks-orphan',
      from: 0.82,
    });

    // Phone (no `bot:pm` plate in `platesB`): falls back to exact name offset `(an.x - bn.x, an.cy - bn.cy)`.
    const phonePlan = planMorphPairing({
      itemsA: [{ ref: 'a-name-pm', key: 'name:pm', rect: rectFromBox(64, 200, 64, 20), scalable: true }],
      itemsB: [
        { ref: 'b-name-pm', key: 'name:pm', rect: rectFromBox(48, 280, 64, 20), scalable: true },
        { ref: 'b-asks-pm', key: 'asks:pm', rect: rectFromBox(290, 280, 68, 20), late: true },
      ],
      platesA: [{ ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(16, 180, 358, 90), radii: [0, 0, 0, 0], look: '' }],
      platesB: [],
      plateHintsB: [],
      vw: 390,
      vh: 844,
    });
    expect(phonePlan.actions).toContainEqual({
      kind: 'ride',
      b: 'b-asks-pm',
      dx: 16,
      dy: -80,
      fadeFrom: 0.82,
      fadeTo: 1,
    });
  });

  it('on a scrolled desktop summary: gates column-heads capsule, title, and stationary head plate behind crossing names and cards', () => {
    const plan = planMorphPairing({
      itemsA: [
        { ref: 'a-title', key: 'title', rect: rectFromBox(300, -340, 48, 30), scalable: true },
        { ref: 'a-name-run', key: 'name:run', rect: rectFromBox(350, -150, 120, 20), scalable: true },
        { ref: 'a-dot-1', key: 'dot:s1', rect: rectFromBox(700, -144, 6, 6), dotBot: 'run', dotPhase: 'go' },
        { ref: 'a-handle', key: 'handle', rect: rectFromBox(680, 440, 56, 18) },
      ],
      itemsB: [
        { ref: 'b-title', key: 'title', rect: rectFromBox(300, 36, 60, 36), scalable: true },
        { ref: 'b-sub', key: 'in', rect: rectFromBox(370, 48, 120, 18), late: true },
        { ref: 'b-n-stuck', key: 'n:stuck', rect: rectFromBox(310, 96, 24, 32), scalable: true },
        { ref: 'b-mk-stuck', key: 'mk:stuck', rect: rectFromBox(340, 104, 8, 8) },
        { ref: 'b-w-stuck', key: 'w:stuck', rect: rectFromBox(354, 100, 40, 18) },
        { ref: 'b-name-run', key: 'name:run', rect: rectFromBox(350, 220, 120, 20), scalable: true },
        {
          ref: 'b-card-1',
          key: 'card:s1',
          rect: rectFromBox(574, 240, 240, 96),
          markRect: rectFromBox(586, 256, 8, 8),
        },
        { ref: 'b-handle', key: 'handle', rect: rectFromBox(680, 860, 56, 18) },
      ],
      platesA: [
        { ref: 'pa-head', key: 'head', rect: rectFromBox(292, -356, 896, 56), radii: [24, 24, 0, 0], look: 'head-a' },
        { ref: 'pa-foot', key: 'foot', rect: rectFromBox(292, 418, 896, 46), radii: [0, 0, 24, 24], look: 'foot-a' },
      ],
      platesB: [
        { ref: 'pb-head', key: 'head', rect: rectFromBox(292, 84, 1116, 54), radii: [24, 24, 24, 24], look: 'head-b' },
        { ref: 'pb-foot', key: 'foot', rect: rectFromBox(652, 842, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
      ],
      plateHintsB: [],
      vw: 1440,
      vh: 900,
    });

    // Scrolled-off summary title does not fly across lanes; board title fades in where it stands (gated > 0.5).
    const bTitleFade = plan.actions.find((a) => a.kind === 'fadeIn' && a.b === 'b-title');
    expect(bTitleFade && bTitleFade.kind === 'fadeIn' ? bTitleFade.from : 0).toBeGreaterThan(0.5);
    expect(plan.actions).toContainEqual({ kind: 'fadeOut', a: 'a-title' });

    // Column-heads capsule items wait until `name:run` & `card:s1` have cleared the capsule box (> 0.7).
    const nStuckFade = plan.actions.find((a) => a.kind === 'fadeIn' && a.b === 'b-n-stuck');
    expect(nStuckFade && nStuckFade.kind === 'fadeIn' ? nStuckFade.from : 0).toBeGreaterThan(0.7);
    const headPlate = plan.plates.find((p) => p.key === 'head')!;
    expect(headPlate.fromRect).toEqual(headPlate.toRect);
    expect(headPlate.fadeInFrom).toBeGreaterThan(0.7);
  });

  it('on a scrolled phone summary whose head strip is out of view: enters noPairMode so only the handle travels', () => {
    const plan = planMorphPairing({
      itemsA: [
        { ref: 'a-face-pm', key: 'face:pm', rect: rectFromBox(30, -100, 36, 36), scalable: true },
        { ref: 'a-dot-1', key: 'dot:s1', rect: rectFromBox(30, 120, 6, 6), dotBot: 'pm', dotPhase: 'stuck' },
        { ref: 'a-handle', key: 'handle', rect: rectFromBox(167, 460, 56, 18) },
      ],
      itemsB: [
        { ref: 'b-face-pm', key: 'face:pm', rect: rectFromBox(18, 220, 24, 24), scalable: true, inFrontColumn: true },
        { ref: 'b-dot-1', key: 'dot:s1', rect: rectFromBox(26, 140, 6, 6) },
        { ref: 'b-handle', key: 'handle', rect: rectFromBox(167, 798, 56, 18) },
      ],
      platesA: [
        { ref: 'pa-head', key: 'head', rect: rectFromBox(16, -240, 358, 56), radii: [24, 24, 0, 0], look: 'head-a' },
        { ref: 'pa-pm', key: 'bot:pm', rect: rectFromBox(16, -184, 358, 130), radii: [0, 0, 0, 0], look: 'strip-a' },
        { ref: 'pa-foot', key: 'foot', rect: rectFromBox(16, 444, 358, 48), radii: [0, 0, 24, 24], look: 'foot-a' },
      ],
      platesB: [
        { ref: 'pb-head', key: 'head', rect: rectFromBox(10, 74, 370, 96), radii: [24, 24, 24, 24], look: 'strip-b' },
        { ref: 'pb-foot', key: 'foot', rect: rectFromBox(127, 786, 136, 44), radii: [22, 22, 22, 22], look: 'pill-b' },
      ],
      plateHintsB: [],
      vw: 390,
      vh: 844,
      phone: true,
      viewportTop: 56,
    });

    expect(plan.noPairMode).toBe(true);
    expect(plan.span).toBe(338);
    expect(plan.actions).toHaveLength(1);
    expect(plan.actions[0]).toMatchObject({ kind: 'solid', isHandle: true });
    expect(plan.plates).toHaveLength(1);
    expect(plan.plates[0]).toMatchObject({ key: 'foot', isHandle: true });
  });
});

// ---- DOM controller & integration tests ----

function makeBot(handle: string, name: string, sentence: string | null = null): BoardBot {
  return { handle, name, sentence };
}

function makeSession(
  session_id: string,
  lane_bot_handle: string,
  state: BoardPhase,
  overrides: Partial<BoardSession> = {},
): BoardSession {
  return {
    session_id,
    title: session_id,
    lane_bot_handle,
    dispatched_by_title: null,
    state,
    state_source: 'system',
    state_at: new Date(Date.UTC(2026, 11, 20, 12, 0, 0)).toISOString(),
    line: 'doing work',
    waits_on: null,
    blocked: false,
    ...overrides,
  };
}

function pointerEvent(
  type: string,
  init: { clientY: number; clientX?: number; pointerId?: number; button?: number; timeStamp?: number },
): Event {
  const ev = new Event(type, { bubbles: true, cancelable: true });
  Object.defineProperties(ev, {
    clientX: { value: init.clientX ?? 648 },
    clientY: { value: init.clientY },
    pointerId: { value: init.pointerId ?? 1 },
    button: { value: init.button ?? 0 },
    isPrimary: { value: true },
    timeStamp: { value: init.timeStamp ?? 100 },
  });
  return ev;
}

function mockLayoutRects(root: HTMLElement) {
  const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]')!;
  const layerB = root.querySelector<HTMLElement>('[data-live-layer="board"]')!;
  const closedHandle = layerA.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
  const openHandle = layerB.querySelector<HTMLElement>('[data-live-handle="open"]')!;
  const closedHandleInner = closedHandle.querySelector<HTMLElement>('[data-live-m="handle"]')!;
  const openHandleInner = openHandle.querySelector<HTMLElement>('[data-live-m="handle"]')!;

  const setRect = (el: Element | null, x: number, y: number, w: number, h: number) => {
    if (!el) return;
    vi.spyOn(el, 'getBoundingClientRect').mockReturnValue({
      x,
      y,
      left: x,
      top: y,
      right: x + w,
      bottom: y + h,
      width: w,
      height: h,
      toJSON: () => ({}),
    } as DOMRect);
  };

  setRect(root, 0, 0, 1440, 960);
  setRect(layerA, 200, 104, 896, 360);
  setRect(layerB, 300, 32, 1100, 900);
  setRect(closedHandle, 200, 418, 896, 46);
  setRect(openHandle, 782, 867, 136, 44);
  setRect(closedHandleInner, 620, 432, 56, 18);
  setRect(openHandleInner, 822, 880, 56, 18);

  root.querySelectorAll('[data-live-m], [data-live-plate], [data-live-mcol], [data-live-platehint]').forEach((el) => {
    if (
      el === closedHandle ||
      el === openHandle ||
      el === closedHandleInner ||
      el === openHandleInner
    ) {
      return;
    }
    setRect(el, 220, 180, 120, 28);
  });
}

function snapshotInlineStyles(root: HTMLElement): string[] {
  return Array.from(root.querySelectorAll<HTMLElement>('*'))
    .filter((el) => el.style.length > 0 || el.hasAttribute('style'))
    .map((el) => `${el.tagName}.${el.className}:${el.getAttribute('style') ?? ''}`);
}

function collectMorphInlineStyles(root: HTMLElement): string[] {
  const offenders: string[] = [];
  root
    .querySelectorAll<HTMLElement>(
      '[data-live-m], [data-live-plate], [data-live-mbg], [data-live-layer], [data-live-layer-slot], [data-live-handle-bar], [data-live-backdrop]',
    )
    .forEach((el) => {
      if (el.style.length > 0 || el.hasAttribute('style')) {
        offenders.push(
          `${el.tagName}[${el.getAttribute('data-live-m') ?? el.getAttribute('data-live-layer') ?? el.getAttribute('data-live-plate')}]: ${JSON.stringify(el.getAttribute('style'))}`,
        );
      }
    });
  return offenders;
}

describe('BoardMorphController DOM lifecycle', () => {
  let rafQueue: Array<(time: number) => void>;
  let rafIdCounter: number;

  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    rafQueue = [];
    rafIdCounter = 0;
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb: FrameRequestCallback) => {
      rafIdCounter += 1;
      rafQueue.push(cb);
      return rafIdCounter;
    });
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation(() => {});
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
  });

  function flushFrames(count: number, stepMs = 16, startMs = 0) {
    let now = startMs;
    for (let i = 0; i < count && rafQueue.length > 0; i += 1) {
      const batch = rafQueue.splice(0, rafQueue.length);
      now += stepMs;
      for (const cb of batch) cb(now);
    }
  }

  it('drags p with pointer, catches & reverses mid-flight, settles with zero inline styles left at rest, and never touches phone scrollLeft', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });
    let open = false;
    const onOpenChange = vi.fn((next: boolean) => {
      open = next;
    });

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <LivePage glance={glance} board={board} open={open} phone onOpenChange={onOpenChange} />
      </MotionPreferenceContext.Provider>,
    );

    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    const stylesBefore = snapshotInlineStyles(root);
    mockLayoutRects(root);
    const scroller = root.querySelector<HTMLElement>('[data-live-scroller]')!;
    scroller.scrollLeft = 240;

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    // Pointer down + move < DRAG_SLOP_PX does not start drag.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + DRAG_SLOP_PX - 1, timeStamp: 110 }));
    expect(root.dataset.state).toBe('closed');
    expect(root.hasAttribute('data-drag')).toBe(false);

    // Drag past slop -> enters morph, creates plates, updates chevron.
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 220, timeStamp: 130 }));
    expect(root.dataset.state).toBe('morph');
    expect(root.hasAttribute('data-drag')).toBe(true);
    expect(root.querySelectorAll('.live-morph-plate').length).toBeGreaterThan(0);
    // Phone scroller horizontal position untouched during morph.
    expect(scroller.scrollLeft).toBe(240);

    // Flick down (> 0.3 px/ms) -> releases toward open (1).
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 250, timeStamp: 150 }));
    window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 250, timeStamp: 155 }));
    expect(root.hasAttribute('data-drag')).toBe(false);

    // Step a few frames mid-flight, then CATCH the moving handle plate and drag back up to close!
    flushFrames(3, 16, 200);
    expect(root.dataset.state).toBe('morph');
    const movingPlate = root.querySelector<HTMLElement>('[data-live-handle="morph"]')!;
    expect(movingPlate).toBeTruthy();

    movingPlate.dispatchEvent(pointerEvent('pointerdown', { clientY: 600, timeStamp: 260 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 300, timeStamp: 280 }));
    window.dispatchEvent(pointerEvent('pointerup', { clientY: 300, timeStamp: 285 }));

    // Let spring settle back to closed.
    flushFrames(90, 16, 300);
    expect(root.dataset.state).toBe('closed');
    expect(onOpenChange).toHaveBeenLastCalledWith(false);
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);
    expect(snapshotInlineStyles(root)).toEqual(stylesBefore);
    expect(scroller.scrollLeft).toBe(240);

    // Now tap handle -> opens completely and leaves zero inline styles at rest.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 1500 }));
    window.dispatchEvent(pointerEvent('pointerup', { clientY: 441, timeStamp: 1520 }));
    expect(root.dataset.state).toBe('morph');
    flushFrames(90, 16, 1530);
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <LivePage glance={glance} board={board} open={open} phone onOpenChange={onOpenChange} />
      </MotionPreferenceContext.Provider>,
    );
    expect(open).toBe(true);
    expect(root.dataset.state).toBe('open');
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);
    expect(snapshotInlineStyles(root)).toEqual(stylesBefore);
  });

  it('reduced motion: treats drag on the handle as a tap, creates zero plates, cross-fades opacity only, and cleans all inline styles', () => {
    document.documentElement.style.setProperty('--motion-duration-fast', '160ms');
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });
    let open = false;
    const onOpenChange = vi.fn((next: boolean) => {
      open = next;
    });

    const { container } = render(
      <MotionPreferenceContext.Provider value={true}>
        <LivePage glance={glance} board={board} open={open} onOpenChange={onOpenChange} />
      </MotionPreferenceContext.Provider>,
    );

    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    const stylesBefore = snapshotInlineStyles(root);
    mockLayoutRects(root);
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;

    // Drag > 100 px under reduced motion: must NOT drag or create plates; pointerup acts as tap.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 600, timeStamp: 140 }));
    expect(root.dataset.state).toBe('closed');
    expect(root.hasAttribute('data-drag')).toBe(false);
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);

    window.dispatchEvent(pointerEvent('pointerup', { clientY: 600, timeStamp: 150 }));
    expect(root.dataset.state).toBe('morph');
    expect(root.dataset.reduced).toBe('true');
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);

    // Mid-way through 160 ms cross-fade: no transforms written on any element, only opacity.
    flushFrames(2, 80, 150);
    root.querySelectorAll<HTMLElement>('[data-live-m]').forEach((el) => {
      expect(el.style.transform).toBe('');
    });

    // Complete 160 ms cross-fade -> open, zero leftover inline styles.
    flushFrames(5, 80, 310);
    expect(open).toBe(true);
    expect(root.dataset.state).toBe('open');
    expect(root.dataset.reduced).toBeUndefined();
    expect(collectMorphInlineStyles(root)).toEqual([]);
    expect(snapshotInlineStyles(root)).toEqual(stylesBefore);

    // Under reduced motion, dragging far away or holding too long does NOT toggle.
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    openHandle.dispatchEvent(pointerEvent('pointerdown', { clientX: 850, clientY: 889, timeStamp: 1000 }));
    window.dispatchEvent(pointerEvent('pointerup', { clientX: 1100, clientY: 889, timeStamp: 2500 }));
    expect(open).toBe(true);
    expect(root.dataset.state).toBe('open');

    document.documentElement.style.removeProperty('--motion-duration-fast');
  });

  it('pairs real Glance and Board DOM elements (fast-fading ask/tail lines by p=0.12, growing card from dot, aria-expanded, and shield during morph)', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const asks = [
      {
        message_id: 'e1',
        session_id: 's1',
        session_title: '搜索改造',
        lane_bot_handle: 'pm',
        bot_handle: null,
        dispatched_by_session_id: null,
        dispatched_by_title: null,
        subject: '签名的密码改为保护档',
        expects: 'reply' as const,
        when: 'blocked' as const,
        created_at: new Date(Date.UTC(2026, 11, 20, 11, 0, 0)).toISOString(),
        answered_at: null,
        buttons: [],
        chosen: null,
      },
      {
        message_id: 'e2',
        session_id: 's1',
        session_title: '搜索改造',
        lane_bot_handle: 'pm',
        bot_handle: null,
        dispatched_by_session_id: null,
        dispatched_by_title: null,
        subject: '第二件找你',
        expects: 'reply' as const,
        when: 'today' as const,
        created_at: new Date(Date.UTC(2026, 11, 20, 11, 5, 0)).toISOString(),
        answered_at: null,
        buttons: [],
        chosen: null,
      },
      {
        message_id: 'e3',
        session_id: 's1',
        session_title: '搜索改造',
        lane_bot_handle: 'pm',
        bot_handle: null,
        dispatched_by_session_id: null,
        dispatched_by_title: null,
        subject: '第三件进尾部',
        expects: 'reply' as const,
        when: 'whenever' as const,
        created_at: new Date(Date.UTC(2026, 11, 20, 11, 10, 0)).toISOString(),
        answered_at: null,
        buttons: [],
        chosen: null,
      },
    ];
    const glance = deriveGlance({ bots, sessions, asks });
    const board = deriveBoard({ bots, sessions, asks });

    const { container } = render(
      <MotionPreferenceContext.Provider value={false}>
        <LivePage glance={glance} board={board} open={false} onOpenChange={vi.fn()} />
      </MotionPreferenceContext.Provider>,
    );
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    expect(closedHandle.getAttribute('aria-expanded')).toBe('false');
    expect(openHandle.getAttribute('aria-expanded')).toBe('true');

    // Drag to p ≈ 0.25 (span = 448): ask lines & tail must already be at opacity 0 (fastFadeOut 0..0.12),
    // card s1 grows from dot s1, and plates shield covers the viewport while morphing.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 112, timeStamp: 120 }));
    expect(root.dataset.state).toBe('morph');

    const askEl = root.querySelector<HTMLElement>('[data-live-m="ask:e1"]')!;
    const tailEl = root.querySelector<HTMLElement>('[data-live-m="tail:pm"]')!;
    const cardEl = root.querySelector<HTMLElement>('[data-live-card="s1"]')!;
    const dotEl = root.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-m="dot:s1"]')!;
    expect(askEl.style.opacity).toBe('0');
    expect(tailEl.style.opacity).toBe('0');
    expect(cardEl.style.transform).toContain('scale(');
    expect(Number(cardEl.style.opacity)).toBeGreaterThan(0);
    expect(dotEl.style.transform).toContain('translate3d(');

    // S2 shield contract: index.css enables pointer-events: auto & touch-action: none on
    // `[data-live-plates]` strictly while `data-state="morph"`, keeping `pointer-events-none` at rest.
    const platesHolder = root.querySelector<HTMLElement>('[data-live-plates]')!;
    expect(platesHolder.className).toContain('pointer-events-none');
    const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8');
    expect(css).toMatch(/\[data-live-page\]\[data-state='morph'\]\s+\[data-live-plates\]\s*\{[^}]*pointer-events:\s*auto[^}]*touch-action:\s*none/s);

    // Cleanly cancel drag back to closed.
    window.dispatchEvent(pointerEvent('pointercancel', { clientY: 441 + 112, timeStamp: 130 }));
    flushFrames(90, 16, 140);
    expect(root.dataset.state).toBe('closed');
    expect(collectMorphInlineStyles(root)).toEqual([]);
  });

  it('lifts overflow:hidden/clip on any ancestor of a travelling piece during flight and restores it at rest', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    const { container } = render(
      <MotionPreferenceContext.Provider value={false}>
        <LivePage glance={glance} board={board} open={false} onOpenChange={vi.fn()} />
      </MotionPreferenceContext.Provider>,
    );
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    // Simulate a clipping ancestor around a travelling Bot name inside the board layer.
    const boardName = root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-m="name:pm"]')!;
    const clippingParent = boardName.parentElement!;
    clippingParent.style.overflow = 'hidden';

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 200, timeStamp: 120 }));
    expect(root.dataset.state).toBe('morph');

    // During flight, NO ancestor of any travelling element inside either layer keeps overflow hidden/clip
    // (except `[data-live-scroller]` which lifts its clip via CSS padding expansion).
    const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]')!;
    const layerB = root.querySelector<HTMLElement>('[data-live-layer="board"]')!;
    const travellingEls = Array.from(root.querySelectorAll<HTMLElement>('[data-live-m]')).filter(
      (el) => Boolean(el.style.transform),
    );
    expect(travellingEls.length).toBeGreaterThan(0);
    for (const el of travellingEls) {
      for (
        let anc = el.parentElement;
        anc && anc !== layerA && anc !== layerB && root.contains(anc);
        anc = anc.parentElement
      ) {
        if (anc.hasAttribute('data-live-scroller')) continue;
        const cs = getComputedStyle(anc);
        expect(cs.overflowX).not.toBe('hidden');
        expect(cs.overflowX).not.toBe('clip');
        expect(cs.overflowY).not.toBe('hidden');
        expect(cs.overflowY).not.toBe('clip');
      }
    }
    expect(clippingParent.style.overflow).toBe('visible');

    // Once cancelled and settled at rest, the ancestor's original overflow is restored cleanly.
    window.dispatchEvent(pointerEvent('pointercancel', { clientY: 441 + 200, timeStamp: 130 }));
    flushFrames(90, 16, 140);
    expect(root.dataset.state).toBe('closed');
    expect(clippingParent.style.overflow).toBe('hidden');
  });

  it('recovers cleanly from pointercancel (no flick), window blur (dropped pointerup), and visibilitychange without freezing UI', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });
    let open = false;
    const onOpenChange = vi.fn((next: boolean) => {
      open = next;
    });

    const { container } = render(
      <MotionPreferenceContext.Provider value={false}>
        <LivePage glance={glance} board={board} open={open} onOpenChange={onOpenChange} />
      </MotionPreferenceContext.Provider>,
    );
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;

    // 1. Fast downward drag to p ≈ 0.25 followed by pointercancel: must ignore flick velocity and snap back to closed.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 112, timeStamp: 120 }));
    window.dispatchEvent(pointerEvent('pointercancel', { clientY: 441 + 112, timeStamp: 125 }));
    expect(root.hasAttribute('data-drag')).toBe(false);
    flushFrames(90, 16, 140);
    expect(root.dataset.state).toBe('closed');
    expect(open).toBe(false);
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);

    // 2. Drag past p = 0.7 then window blur (dropped pointerup): must NOT freeze in morph; settles to open!
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 2000 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 320, timeStamp: 2040 }));
    expect(root.hasAttribute('data-drag')).toBe(true);
    window.dispatchEvent(new Event('blur'));
    expect(root.hasAttribute('data-drag')).toBe(false);
    flushFrames(90, 16, 2060);
    expect(root.dataset.state).toBe('open');
    expect(open).toBe(true);
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);
  });

  it('reverses an opening flight mid-way on Back without leaving Inbox, and pops the single history entry cleanly on drag-close (no double entry)', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      const location = useLocation();
      const navigate = useNavigate();
      const token =
        location.state && typeof location.state === 'object'
          ? String((location.state as Record<string, unknown>).__liveBoardToken ?? '')
          : '';
      return (
        <div>
          <span data-testid="path">{location.pathname}</span>
          <span data-testid="token">{token}</span>
          <span data-testid="open-flag">{String(open)}</span>
          <button type="button" data-testid="back-btn" onClick={() => navigate(-1)}>
            Back
          </button>
          <MotionPreferenceContext.Provider value={false}>
            <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} />
          </MotionPreferenceContext.Provider>
        </div>
      );
    }

    const { container } = render(
      <MemoryRouter initialEntries={['/projects', '/inbox']} initialIndex={1}>
        <Routes>
          <Route path="/projects" element={<span data-testid="path">/projects</span>} />
          <Route path="/inbox" element={<Harness />} />
        </Routes>
      </MemoryRouter>,
    );

    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;

    // 1. Tap open -> enters morph -> pushes ONE token entry right away.
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441, timeStamp: 120 }));
    });
    expect(root.dataset.state).toBe('morph');
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(screen.getByTestId('token').textContent).not.toBe('');

    // Advance 3 frames mid-flight, then press Back -> stays on /inbox and reverses back to closed!
    act(() => {
      flushFrames(3, 16, 130);
    });
    expect(root.dataset.state).toBe('morph');
    fireEvent.click(screen.getByTestId('back-btn'));
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(screen.getByTestId('token').textContent).toBe('');

    // Let reversed spring settle -> closed, zero plates, zero leftover styles, still on /inbox.
    act(() => {
      flushFrames(90, 16, 200);
    });
    expect(root.dataset.state).toBe('closed');
    expect(screen.getByTestId('open-flag').textContent).toBe('false');
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);

    // 2. Open completely by drag down -> single token entry pushed; abort drag up -> still open, single token;
    //    then flick up to close by drag -> pops that ONE token entry cleanly.
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 2000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 310, timeStamp: 2040 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 310, timeStamp: 2250 }));
      flushFrames(90, 16, 2260);
    });
    expect(root.dataset.state).toBe('open');
    expect(screen.getByTestId('open-flag').textContent).toBe('true');
    const openToken = screen.getByTestId('token').textContent;
    expect(openToken).not.toBe('');

    // Aborted drag up (30%, still finger) -> snaps back to open with the SAME single token entry.
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    act(() => {
      openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 4000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 130, timeStamp: 4050 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 889 - 130, timeStamp: 4250 }));
      flushFrames(90, 16, 4260);
    });
    expect(root.dataset.state).toBe('open');
    expect(screen.getByTestId('token').textContent).toBe(openToken);

    // 3. Press Back from open -> starts closing flight (token popped); catch the closing handle
    //    mid-flight and flick it open again -> board settles open AND restores its synthetic history
    //    entry so the next Back closes the board instead of leaving /inbox!
    fireEvent.click(screen.getByTestId('back-btn'));
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(screen.getByTestId('token').textContent).toBe('');
    act(() => {
      flushFrames(4, 16, 4800);
    });
    expect(root.dataset.state).toBe('morph');
    const closingMorphHandle = root.querySelector<HTMLElement>('[data-live-handle="morph"]')!;
    act(() => {
      closingMorphHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 700, timeStamp: 5000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 860, timeStamp: 5030 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 860, timeStamp: 5040 }));
      flushFrames(90, 16, 5050);
    });
    expect(root.dataset.state).toBe('open');
    expect(screen.getByTestId('open-flag').textContent).toBe('true');
    expect(screen.getByTestId('token').textContent).toBe(openToken);

    // Next Back after reversal closes the board cleanly instead of leaving /inbox.
    fireEvent.click(screen.getByTestId('back-btn'));
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(screen.getByTestId('token').textContent).toBe('');
    act(() => {
      flushFrames(90, 16, 6500);
    });
    expect(root.dataset.state).toBe('closed');
    expect(screen.getByTestId('open-flag').textContent).toBe('false');
    expect(screen.getByTestId('path').textContent).toBe('/inbox');

    // Re-open by drag, then close by flick up -> pops the single token entry cleanly.
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 7000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 310, timeStamp: 7040 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 310, timeStamp: 7250 }));
      flushFrames(90, 16, 7260);
    });
    expect(root.dataset.state).toBe('open');
    expect(screen.getByTestId('token').textContent).toBe(openToken);

    // Close by flick up -> pops the single token entry cleanly (still on /inbox, token cleared).
    act(() => {
      openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 8000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 150, timeStamp: 8040 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 889 - 150, timeStamp: 8050 }));
      flushFrames(90, 16, 8060);
    });
    expect(root.dataset.state).toBe('closed');
    expect(screen.getByTestId('open-flag').textContent).toBe('false');
    expect(screen.getByTestId('path').textContent).toBe('/inbox');
    expect(screen.getByTestId('token').textContent).toBe('');

    // One Back now navigates directly to /projects (proving zero leftover / double history entry).
    fireEvent.click(screen.getByTestId('back-btn'));
    expect(screen.getByTestId('path').textContent).toBe('/projects');
  });

  it('keeps [data-live-plates] out of the phone inert subtree so closing flights stay catchable', () => {
    const bots = [makeBot('pm', '产品经理')];
    const sessions = [makeSession('s1', 'pm', 'stuck', { title: '隔离演练' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function PhoneHarness() {
      const [open, setOpen] = React.useState(true);
      return (
        <div data-testid="app-shell">
          <div data-testid="inbox-sibling">inbox</div>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} phone />
        </div>
      );
    }

    const { container } = render(
      <MotionPreferenceContext.Provider value={false}>
        <PhoneHarness />
      </MotionPreferenceContext.Provider>,
    );

    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    const plates = root.querySelector<HTMLElement>('[data-live-plates]')!;
    const glanceSlot = root.querySelector<HTMLElement>('[data-live-layer-slot="glance"]')!;
    const inboxSibling = screen.getByTestId('inbox-sibling');

    // Opening phone board marks unrelated siblings inert, while leaving `[data-live-plates]` non-inert.
    expect(inboxSibling.inert).toBe(true);
    expect(glanceSlot.inert).toBe(true);
    expect(Boolean(plates.inert)).toBe(false);
    expect(plates.hasAttribute('inert')).toBe(false);

    mockLayoutRects(root);
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;

    // Start closing via tap -> still `open === true` during closing flight; morph handle must have no inert ancestor.
    act(() => {
      openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 889, timeStamp: 120 }));
      flushFrames(4, 16, 130);
    });
    expect(root.dataset.state).toBe('morph');
    const morphHandle = root.querySelector<HTMLElement>('[data-live-handle="morph"]')!;
    expect(morphHandle).toBeTruthy();
    for (let cur: HTMLElement | null = morphHandle; cur; cur = cur.parentElement) {
      expect(Boolean(cur.inert)).toBe(false);
      expect(cur.hasAttribute('inert')).toBe(false);
    }

    // Catch the closing handle mid-flight and pull downward -> reverses cleanly back to `open`.
    act(() => {
      morphHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 700, timeStamp: 200 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 850, timeStamp: 230 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 850, timeStamp: 240 }));
      flushFrames(90, 16, 250);
    });
    expect(root.dataset.state).toBe('open');
    expect(Boolean(plates.inert)).toBe(false);
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);
  });

  it('flies handle plate and words together in [data-live-handle-layer] with opaque backing and base-duration open settle', () => {
    vi.useFakeTimers();
    const bots = [makeBot('pm', '产品经理')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    const animateSpy = vi.fn(() => ({ cancel: vi.fn() }) as unknown as Animation);
    Object.defineProperty(Element.prototype, 'animate', {
      configurable: true,
      writable: true,
      value: animateSpy,
    });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <MotionPreferenceContext.Provider value={false}>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} phone manageHistory={false} />
        </MotionPreferenceContext.Provider>
      );
    }

    const { container } = render(<Harness />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    const handleLayer = root.querySelector<HTMLElement>('[data-live-handle-layer]')!;
    mockLayoutRects(root);

    // Drag open to p ~ 0.5: handle plate + cloned words live inside `[data-live-handle-layer]` (above both layouts).
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 230, timeStamp: 140 }));
    });
    expect(root.dataset.state).toBe('morph');
    const morphHandle = handleLayer.querySelector<HTMLElement>('[data-live-handle="morph"]')!;
    expect(morphHandle).toBeTruthy();
    expect(morphHandle.querySelector('[data-live-handle-words]')).toBeTruthy();
    const backing = morphHandle.querySelector<HTMLElement>('[data-live-handle-backing]')!;
    expect(backing).toBeTruthy();
    expect(Number(backing.style.opacity)).toBe(1);
    // Both real handle word spans stay hidden while the elevated clone travels with the plate.
    expect(root.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-m="handle"]')?.style.opacity).toBe('0');
    expect(root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-m="handle"]')?.style.opacity).toBe('0');
    // Opening from closed did NOT run open-start WAAPI entry animation.
    expect(animateSpy).not.toHaveBeenCalled();

    // Release past 50% -> settles open; `[data-live-handle="open"]` fades its settling backing out over base duration (240ms).
    act(() => {
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 310, timeStamp: 300 }));
      flushFrames(90, 16, 316);
    });
    expect(root.dataset.state).toBe('open');
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    expect(openHandle.hasAttribute('data-live-handle-settling')).toBe(true);
    expect(handleLayer.children).toHaveLength(0);

    act(() => {
      vi.advanceTimersByTime(240);
    });
    expect(openHandle.hasAttribute('data-live-handle-settling')).toBe(false);
    expect(collectMorphInlineStyles(root)).toEqual([]);

    // Start closing from open pill -> runs fast-duration (160ms) WAAPI entry fade on inner backing,
    // and `[data-live-handle-layer]` stays non-inert on phone so it stays catchable.
    expect(Boolean(handleLayer.inert)).toBe(false);
    act(() => {
      openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 1000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 200, timeStamp: 1040 }));
    });
    expect(animateSpy).toHaveBeenCalledTimes(1);
    expect(animateSpy.mock.calls[0]?.[1]).toMatchObject({ duration: 160, easing: 'ease-out' });

    // Finish closing -> zero settling attribute on open handle and zero leftover styles/plates.
    act(() => {
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 320, timeStamp: 1180 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 889 - 320, timeStamp: 1200 }));
      flushFrames(90, 16, 1216);
    });
    expect(root.dataset.state).toBe('closed');
    expect(openHandle.hasAttribute('data-live-handle-settling')).toBe(false);
    expect(handleLayer.children).toHaveLength(0);
    expect(collectMorphInlineStyles(root)).toEqual([]);
    vi.useRealTimers();
  });

  it('gives every card an opaque flying face stacked by column in opening/closing flights, settles on landing open, and rides lane-head asks on ss(0.82, 1)', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [
      makeSession('s_stuck', 'pm', 'stuck', { title: '签名失败', waits_on: '证书' }),
      makeSession('s_go', 'pm', 'go', { title: '搜索改造', line: '在做' }),
      makeSession('s_wait', 'pm', 'wait', { title: '等待审核', line: '排队中' }),
      makeSession('s_done', 'pm', 'done', { title: '已完成项', line: '合并了' }),
    ];
    const asks = [
      {
        message_id: 'a1',
        session_id: 's_wait',
        session_title: '等待审核',
        lane_bot_handle: 'pm',
        bot_handle: 'pm',
        dispatched_by_session_id: null,
        dispatched_by_title: null,
        subject: '确认发布范围',
        expects: 'reply' as const,
        when: 'today' as const,
        created_at: '2026-12-20T11:59:00Z',
        answered_at: null,
        buttons: [],
        chosen: null,
      },
    ];
    const glance = deriveGlance({ bots, sessions, asks });
    const board = deriveBoard({ bots, sessions, asks });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <MotionPreferenceContext.Provider value={false}>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} manageHistory={false} />
        </MotionPreferenceContext.Provider>
      );
    }

    const { container } = render(<Harness />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    const cardStuck = root.querySelector<HTMLElement>('[data-live-card="s_stuck"]')!;
    const cardGo = root.querySelector<HTMLElement>('[data-live-card="s_go"]')!;
    const cardWait = root.querySelector<HTMLElement>('[data-live-card="s_wait"]')!;
    const cardDone = root.querySelector<HTMLElement>('[data-live-card="s_done"]')!;
    const laneAsks = root.querySelector<HTMLElement>('[data-live-layer="board"] [data-live-m="asks:pm"]')!;

    // Drag to p ≈ 0.5 during opening: EVERY card (including quiet wait/done) carries data-live-flying="active"
    // with column-ordered z-index (stuck 5 < go 6 < wait 7 < done 8), and lane-head asks is still invisible.
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 224, timeStamp: 140 }));
    });
    expect(root.dataset.state).toBe('morph');
    for (const [card, expectedZ] of [
      [cardStuck, '5'],
      [cardGo, '6'],
      [cardWait, '7'],
      [cardDone, '8'],
    ] as const) {
      expect(card.getAttribute('data-live-flying')).toBe('active');
      expect(card.style.zIndex).toBe(expectedZ);
    }
    expect(Number(laneAsks.style.opacity)).toBe(0);

    // Drag to p ≈ 0.88: lane-head asks fades in smoothly with a translate3d ride offset.
    act(() => {
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 394, timeStamp: 180 }));
    });
    expect(Number(laneAsks.style.opacity)).toBeGreaterThan(0);
    expect(Number(laneAsks.style.opacity)).toBeLessThan(1);
    expect(laneAsks.style.transform).toContain('translate3d(');

    // Release -> lands open: cards transition to `settling` with zero inline styles, then clear after base duration.
    act(() => {
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 394, timeStamp: 320 }));
      flushFrames(90, 16, 336);
    });
    expect(root.dataset.state).toBe('open');
    expect(collectMorphInlineStyles(root)).toEqual([]);
    for (const card of [cardStuck, cardGo, cardWait, cardDone]) {
      expect(card.getAttribute('data-live-flying')).toBe('settling');
    }

    // Simulate an active live phase-travel starting on `cardGo` during settling -> timer must not clobber it.
    cardGo.setAttribute('data-live-flying', 'active');
    act(() => {
      vi.advanceTimersByTime(240);
    });
    expect(cardStuck.hasAttribute('data-live-flying')).toBe(false);
    expect(cardWait.hasAttribute('data-live-flying')).toBe(false);
    expect(cardDone.hasAttribute('data-live-flying')).toBe(false);
    expect(cardGo.getAttribute('data-live-flying')).toBe('active');
    cardGo.removeAttribute('data-live-flying');

    // Closing flight from open: EVERY card again carries `data-live-flying="active"` and column z-index,
    // and lands closed with zero `data-live-flying` and zero inline styles.
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    act(() => {
      openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 1000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 224, timeStamp: 1040 }));
    });
    expect(root.dataset.state).toBe('morph');
    expect(cardWait.getAttribute('data-live-flying')).toBe('active');
    expect(cardDone.getAttribute('data-live-flying')).toBe('active');
    expect(Number(cardDone.style.zIndex)).toBeGreaterThan(Number(cardWait.style.zIndex));

    act(() => {
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 889 - 360, timeStamp: 1120 }));
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 889 - 360, timeStamp: 1260 }));
      flushFrames(90, 16, 1276);
    });
    expect(root.dataset.state).toBe('closed');
    for (const card of [cardStuck, cardGo, cardWait, cardDone]) {
      expect(card.hasAttribute('data-live-flying')).toBe(false);
    }
    expect(collectMorphInlineStyles(root)).toEqual([]);
    vi.useRealTimers();
  });

  it('supports direct controller mount/unmount cleanly without leaking window or document listeners across open/close cycles', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <MotionPreferenceContext.Provider value={false}>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} manageHistory={false} />
        </MotionPreferenceContext.Provider>
      );
    }

    const { container } = render(<Harness />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    let netWindowListeners = 0;
    let netDocListeners = 0;
    const origWinAdd = window.addEventListener.bind(window);
    const origWinRem = window.removeEventListener.bind(window);
    const origDocAdd = document.addEventListener.bind(document);
    const origDocRem = document.removeEventListener.bind(document);
    vi.spyOn(window, 'addEventListener').mockImplementation((...args: Parameters<typeof window.addEventListener>) => {
      netWindowListeners += 1;
      return origWinAdd(...args);
    });
    vi.spyOn(window, 'removeEventListener').mockImplementation((...args: Parameters<typeof window.removeEventListener>) => {
      netWindowListeners -= 1;
      return origWinRem(...args);
    });
    vi.spyOn(document, 'addEventListener').mockImplementation((...args: Parameters<typeof document.addEventListener>) => {
      netDocListeners += 1;
      return origDocAdd(...args);
    });
    vi.spyOn(document, 'removeEventListener').mockImplementation((...args: Parameters<typeof document.removeEventListener>) => {
      netDocListeners -= 1;
      return origDocRem(...args);
    });

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    for (let i = 0; i < 5; i += 1) {
      const t = 1000 + i * 2000;
      act(() => {
        closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: t }));
        window.dispatchEvent(pointerEvent('pointerup', { clientY: 441, timeStamp: t + 20 }));
        flushFrames(90, 16, t + 30);
      });
      expect(root.dataset.state).toBe('open');
      act(() => {
        openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: t + 1000 }));
        window.dispatchEvent(pointerEvent('pointerup', { clientY: 889, timeStamp: t + 1020 }));
        flushFrames(90, 16, t + 1030);
      });
      expect(root.dataset.state).toBe('closed');
    }
    act(() => {
      vi.advanceTimersByTime(300);
    });
    vi.useRealTimers();
    expect(netWindowListeners).toBe(0);
    expect(netDocListeners).toBe(0);
  });

  it('fades desktop Inbox chrome (head, filter bar, rows) out on 1 - ss(0, 0.35) so opacity is 0 at p=0.37 when handle backing is whole (C9 ruling (b)(2))', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    const { container } = render(
      <div data-live-inbox="">
        <div data-live-inbox-header="" data-live-inbox-chrome="" data-testid="inbox-head">
          Inbox Head
        </div>
        <MotionPreferenceContext.Provider value={false}>
          <LivePage glance={glance} board={board} open={false} onOpenChange={vi.fn()} manageHistory={false} />
        </MotionPreferenceContext.Provider>
        <div data-live-inbox-chrome="" data-testid="inbox-body">
          Filter Bar & Rows
        </div>
      </div>,
    );

    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);
    const head = screen.getByTestId('inbox-head');
    const body = screen.getByTestId('inbox-body');
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;

    // span = 889 - 441 = 448 px; p = 0.175 (~78 px) -> mid-fade ~0.5; p = 0.37 (~166 px) -> opacity 0 & backing 1.
    closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 78, timeStamp: 120 }));
    expect(Number(head.style.opacity)).toBeGreaterThan(0.4);
    expect(Number(head.style.opacity)).toBeLessThan(0.6);
    expect(Number(body.style.opacity)).toBeCloseTo(Number(head.style.opacity), 4);

    window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 166, timeStamp: 140 }));
    expect(head.style.opacity).toBe('0');
    expect(body.style.opacity).toBe('0');
    const backing = root.querySelector<HTMLElement>('[data-live-handle-backing]')!;
    expect(backing.style.opacity).toBe('1');

    window.dispatchEvent(pointerEvent('pointercancel', { clientY: 441 + 166, timeStamp: 150 }));
    flushFrames(90, 16, 166);
    expect(root.dataset.state).toBe('closed');
    expect(head.hasAttribute('style')).toBe(false);
    expect(body.hasAttribute('style')).toBe(false);
  });

  it('sets data-no-pair="true" on scrolled phone no-pair flights so index.css preserves real plate surfaces, sheen, and Strip cell', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <MotionPreferenceContext.Provider value={false}>
          <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} phone manageHistory={false} />
        </MotionPreferenceContext.Provider>
      );
    }

    const { container } = render(<Harness />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    // Move the closed summary's head plate above the viewport (scrolled phone summary).
    const glanceHeadPlate = root.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-plate="head"]')!;
    vi.spyOn(glanceHeadPlate, 'getBoundingClientRect').mockReturnValue({
      x: 16, y: -180, left: 16, top: -180, right: 374, bottom: -124, width: 358, height: 56, toJSON: () => ({}),
    } as DOMRect);

    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 260, timeStamp: 140 }));
    });
    expect(root.dataset.state).toBe('morph');
    expect(root.dataset.noPair).toBe('true');
    // Only the handle plate mounts; real surface preservation is verified via computed styles in
    // `e2e/motion/board-morph.spec.ts`.
    expect(root.querySelectorAll('.live-morph-plate')).toHaveLength(1);

    // Release past 0.5 -> settles open, clears data-no-pair, settles handle backing, and does not tag cards settling.
    act(() => {
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 260, timeStamp: 300 }));
      flushFrames(90, 16, 316);
    });
    expect(root.dataset.state).toBe('open');
    expect(root.dataset.noPair).toBeUndefined();
    expect(root.querySelector<HTMLElement>('[data-live-handle="open"]')?.hasAttribute('data-live-handle-settling')).toBe(true);
    expect(root.querySelector<HTMLElement>('[data-live-card="s1"]')?.hasAttribute('data-live-flying')).toBe(false);
  });

  it('preserves saved Inbox scroll across zero-duration reduced-motion immediate commits when open board was scrolled', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    // Force zero-duration reduced-motion token so `runReducedCrossfade` takes `commitImmediately`.
    document.documentElement.style.setProperty('--motion-duration-base', '0ms');

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <main id="app-shell-scroll" style={{ overflowY: 'auto' }}>
          <MotionPreferenceContext.Provider value={true}>
            <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} manageHistory={false} />
          </MotionPreferenceContext.Provider>
        </main>
      );
    }

    try {
      const { container } = render(<Harness />);
      const main = container.querySelector<HTMLElement>('#app-shell-scroll')!;
      const root = container.querySelector<HTMLElement>('[data-live-page]')!;
      mockLayoutRects(root);
      main.scrollTop = 604;

      const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
      const openHandle = root.querySelector<HTMLElement>('[data-live-handle="open"]')!;

      // Open from scrolled Inbox (604): saves 604 and scrolls desktop board to 0.
      act(() => {
        closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
        window.dispatchEvent(pointerEvent('pointerup', { clientY: 441, timeStamp: 120 }));
      });
      expect(root.dataset.state).toBe('open');
      expect(main.scrollTop).toBe(0);

      // User scrolls the opened board to 420, then closes via zero-duration immediate commit.
      main.scrollTop = 420;
      act(() => {
        openHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 889, timeStamp: 300 }));
        window.dispatchEvent(pointerEvent('pointerup', { clientY: 889, timeStamp: 320 }));
      });
      expect(root.dataset.state).toBe('closed');
      // Must restore pre-open Inbox scroll (604), NOT the board's scroll (420).
      expect(main.scrollTop).toBe(604);
    } finally {
      document.documentElement.style.removeProperty('--motion-duration-base');
    }
  });

  it('evaluates phone flight chrome opacities at p=0.2, 0.38, and 0.58 (C9b pure curves)', () => {
    // Scrolled phone (`noPairMode = true`):
    // - inbox chrome + tab bar out on 1 - ss(0, 0.35)
    // - brand bar whole until 0.35, then out on 1 - ss(0.35, 0.5) before board enters at 0.5
    // - backdrop waits until 0.5 (`ss(0.5, 1)`) so it never washes out the brand bar early
    const s20 = evaluatePhoneFlightChrome(0.2, true);
    expect(s20.inboxChromeOpacity).toBeGreaterThan(0.35);
    expect(s20.inboxChromeOpacity).toBeLessThan(0.45);
    expect(s20.tabBarOpacity).toBeCloseTo(s20.inboxChromeOpacity, 6);
    expect(s20.brandBarOpacity).toBe(1);
    expect(s20.backdropOpacity).toBe(0);

    const s35 = evaluatePhoneFlightChrome(0.35, true);
    expect(s35.inboxChromeOpacity).toBe(0);
    expect(s35.tabBarOpacity).toBe(0);
    expect(s35.brandBarOpacity).toBe(1);
    expect(s35.backdropOpacity).toBe(0);

    const s38 = evaluatePhoneFlightChrome(0.38, true);
    expect(s38.inboxChromeOpacity).toBe(0);
    expect(s38.tabBarOpacity).toBe(0);
    expect(s38.brandBarOpacity).toBeGreaterThan(0.85);
    expect(s38.brandBarOpacity).toBeLessThan(0.95);
    expect(s38.backdropOpacity).toBe(0);

    const s50 = evaluatePhoneFlightChrome(0.5, true);
    expect(s50.brandBarOpacity).toBe(0);
    expect(s50.backdropOpacity).toBe(0);

    const s58 = evaluatePhoneFlightChrome(0.58, true);
    expect(s58.inboxChromeOpacity).toBe(0);
    expect(s58.tabBarOpacity).toBe(0);
    expect(s58.brandBarOpacity).toBe(0);
    expect(s58.backdropOpacity).toBeGreaterThan(0.04);
    expect(s58.backdropOpacity).toBeLessThan(0.1);

    const s100 = evaluatePhoneFlightChrome(1, true);
    expect(s100.backdropOpacity).toBe(1);

    // Top-of-summary phone (`noPairMode = false`): inbox chrome + tab bar still out on 1 - ss(0, 0.35),
    // brand bar untouched (null), backdrop keeps ss(0, 0.45).
    const t20 = evaluatePhoneFlightChrome(0.2, false);
    expect(t20.brandBarOpacity).toBeNull();
    expect(t20.inboxChromeOpacity).toBeCloseTo(s20.inboxChromeOpacity, 6);
    expect(t20.tabBarOpacity).toBeCloseTo(s20.tabBarOpacity, 6);
    expect(t20.backdropOpacity).toBeGreaterThan(0.35);

    const t38 = evaluatePhoneFlightChrome(0.38, false);
    expect(t38.inboxChromeOpacity).toBe(0);
    expect(t38.tabBarOpacity).toBe(0);
    expect(t38.brandBarOpacity).toBeNull();
  });

  it('clips scrolled summary below brand bar, holds brand bar until p=0.35, fades it on 0.35..0.5, and fades phone Inbox chrome + tab bar on 0..0.35 (C9b)', () => {
    const bots = [makeBot('pm', '产品经理', '在带 2.5')];
    const sessions = [makeSession('s1', 'pm', 'go', { title: '搜索改造' })];
    const glance = deriveGlance({ bots, sessions, asks: [] });
    const board = deriveBoard({ bots, sessions, asks: [] });

    function Harness() {
      const [open, setOpen] = React.useState(false);
      return (
        <div data-testid="phone-shell">
          <header data-testid="phone-brand-bar">Avibe</header>
          <main id="app-shell-scroll">
            <div data-live-inbox="">
              <MotionPreferenceContext.Provider value={false}>
                <LivePage glance={glance} board={board} open={open} onOpenChange={setOpen} phone manageHistory={false} />
              </MotionPreferenceContext.Provider>
              <div data-live-inbox-chrome="" data-testid="phone-inbox-chrome">
                Search, Filter & Rows
              </div>
            </div>
          </main>
          <nav data-mobile-tab-bar="" data-testid="phone-tab-bar">
            Tab Bar
          </nav>
        </div>
      );
    }

    const { container } = render(<Harness />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    mockLayoutRects(root);

    const brandBar = screen.getByTestId('phone-brand-bar');
    const inboxChrome = screen.getByTestId('phone-inbox-chrome');
    const tabBar = screen.getByTestId('phone-tab-bar');
    const main = container.querySelector<HTMLElement>('#app-shell-scroll')!;
    const layerA = root.querySelector<HTMLElement>('[data-live-layer="glance"]')!;
    const layerB = root.querySelector<HTMLElement>('[data-live-layer="board"]')!;
    const backdrop = root.querySelector<HTMLElement>('[data-live-backdrop]')!;

    // Phone shell geometry: brand bar 0..44, scrollable <main> 44..844, scrolled summary extends to y=-180.
    vi.spyOn(brandBar, 'getBoundingClientRect').mockReturnValue({
      x: 0, y: 0, left: 0, top: 0, right: 390, bottom: 44, width: 390, height: 44, toJSON: () => ({}),
    } as DOMRect);
    vi.spyOn(main, 'getBoundingClientRect').mockReturnValue({
      x: 0, y: 44, left: 0, top: 44, right: 390, bottom: 844, width: 390, height: 800, toJSON: () => ({}),
    } as DOMRect);
    vi.spyOn(layerA, 'getBoundingClientRect').mockReturnValue({
      x: 16, y: -180, left: 16, top: -180, right: 374, bottom: 460, width: 358, height: 640, toJSON: () => ({}),
    } as DOMRect);
    const glanceHeadPlate = root.querySelector<HTMLElement>('[data-live-layer="glance"] [data-live-plate="head"]')!;
    vi.spyOn(glanceHeadPlate, 'getBoundingClientRect').mockReturnValue({
      x: 16, y: -180, left: 16, top: -180, right: 374, bottom: -124, width: 358, height: 56, toJSON: () => ({}),
    } as DOMRect);

    // Closed handle at y=441, open handle at y=889 -> span = 448 px.
    // p = 0.20 -> +90 px; p = 0.38 -> +170 px; p = 0.58 -> +260 px.
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 441, timeStamp: 100 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 90, timeStamp: 120 }));
    });
    expect(root.dataset.noPair).toBe('true');
    // Summary is clipped cleanly at the bottom of the 44 px brand bar (44 - (-180) = 224 px).
    expect(layerA.style.clipPath).toBe('inset(224px -120px -120px -120px)');
    // At p ≈ 0.20: brand bar is whole (1), summary/inbox chrome/tab bar are fading (~0.39), backdrop & board are 0.
    expect(brandBar.style.opacity).toBe('1');
    expect(Number(layerA.style.opacity)).toBeGreaterThan(0.35);
    expect(Number(layerA.style.opacity)).toBeLessThan(0.45);
    expect(Number(inboxChrome.style.opacity)).toBeCloseTo(Number(layerA.style.opacity), 4);
    expect(Number(tabBar.style.opacity)).toBeCloseTo(Number(layerA.style.opacity), 4);
    expect(backdrop.style.opacity).toBe('0');
    expect(layerB.style.opacity).toBe('0');

    // At p ≈ 0.38: summary, inbox chrome, and tab bar are 0; brand bar is fading on 1 - ss(0.35, 0.5); board & backdrop still 0.
    act(() => {
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 170, timeStamp: 140 }));
    });
    expect(layerA.style.opacity).toBe('0');
    expect(inboxChrome.style.opacity).toBe('0');
    expect(tabBar.style.opacity).toBe('0');
    expect(Number(brandBar.style.opacity)).toBeGreaterThan(0.85);
    expect(Number(brandBar.style.opacity)).toBeLessThan(0.95);
    expect(backdrop.style.opacity).toBe('0');
    expect(layerB.style.opacity).toBe('0');

    // At p ≈ 0.58: brand bar, summary, inbox chrome, and tab bar are all 0; board & backdrop entering on ss(0.5, 1).
    act(() => {
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 441 + 260, timeStamp: 160 }));
    });
    expect(layerA.style.opacity).toBe('0');
    expect(inboxChrome.style.opacity).toBe('0');
    expect(tabBar.style.opacity).toBe('0');
    expect(brandBar.style.opacity).toBe('0');
    expect(Number(layerB.style.opacity)).toBeGreaterThan(0.04);
    expect(Number(layerB.style.opacity)).toBeLessThan(0.1);
    expect(Number(backdrop.style.opacity)).toBeCloseTo(Number(layerB.style.opacity), 4);

    // Release past 0.5 -> settles open and leaves zero inline styles on shell chrome or layers.
    act(() => {
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 441 + 260, timeStamp: 300 }));
      flushFrames(90, 16, 316);
    });
    expect(root.dataset.state).toBe('open');
    expect(brandBar.hasAttribute('style')).toBe(false);
    expect(inboxChrome.hasAttribute('style')).toBe(false);
    expect(tabBar.hasAttribute('style')).toBe(false);
    expect(layerA.hasAttribute('style')).toBe(false);
  });
});

describe('arrival cue (§3.1)', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    vi.useFakeTimers();
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('detects only column changes after initial open and marks mint vs ink tones', () => {
    const bots = [makeBot('pm', '产品经理')];
    const initial = deriveBoard({
      bots,
      sessions: [
        makeSession('s1', 'pm', 'go'),
        makeSession('s2', 'pm', 'go'),
      ],
      asks: [],
    });
    const first = detectPhaseArrivals(null, initial.lanes);
    expect(first.arrivals.size).toBe(0);

    const moved = deriveBoard({
      bots,
      sessions: [
        makeSession('s1', 'pm', 'done'),
        makeSession('s2', 'pm', 'stuck'),
      ],
      asks: [],
    });
    const second = detectPhaseArrivals(first.nextPhases, moved.lanes);
    expect(second.arrivals.get('s1')).toBe('mint');
    expect(second.arrivals.get('s2')).toBe('ink');
  });

  it('sets data-live-fresh on arriving cards while open, clears after 1.8s, and stays off under reduced motion', () => {
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'go', { title: '搜索改造' })],
      asks: [],
    });
    const vm2 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'wait', { title: '搜索改造' })],
      asks: [],
    });

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    expect(container.querySelector('[data-live-fresh]')).toBeNull();

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    const card = container.querySelector<HTMLElement>('[data-live-card="s1"]')!;
    expect(card.dataset.liveFresh).toBe('mint');

    vi.advanceTimersByTime(ARRIVAL_CUE_DURATION_MS);
    expect(card.dataset.liveFresh).toBeUndefined();

    // Under reduced motion, moving columns does not trigger arrival cue.
    rerender(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    rerender(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    expect(container.querySelector('[data-live-fresh]')).toBeNull();
  });
});
