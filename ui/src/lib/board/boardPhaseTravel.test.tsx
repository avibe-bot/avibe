// @vitest-environment jsdom
import * as React from 'react';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { act, cleanup, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import type { Box } from '@/lib/listMotion';
import { MotionPreferenceContext } from '@/lib/motion';

import { Board, BoardPhone } from '@/components/board/Board';
import { Glance } from '@/components/board/Glance';
import { LivePage } from '@/components/board/LivePage';

import type { BoardBot, BoardPhase, BoardSession } from './boardFeed';
import {
  headNameClearProgress,
  planMorphPairing,
  rectFromBox,
  stepSpring,
  type SpringConfig,
} from './boardMorph';
import {
  LIVE_FLYING_ATTR,
  LIVE_TRAVEL_ANIMATION_ID,
  boardPhaseSignature,
  buildBoardPhaseMap,
  buildGlancePhaseMap,
  cancelLiveTravelAnimations,
  diffChangedPhases,
  diffChangedPlates,
  glancePhaseSignature,
  planPhaseTravel,
  recordLiveTravelBurst,
  type TravelItemMeta,
} from './boardPhaseTravel';

// Owner-approved live column-change spring (plan §3.1, §8; prototype parts.tsx:12) used to
// verify the CSS `--motion-spring-live-move` linear() stops analytically.
const EXPECTED_LIVE_MOVE_SPRING: SpringConfig = {
  stiffness: 190,
  damping: 26,
  mass: 0.95,
  restDelta: 0.004,
  restSpeed: 0.02,
};
const EXPECTED_LIVE_MOVE_DURATION_MS = 500;
import { deriveBoard } from './deriveBoard';
import { deriveGlance } from './deriveGlance';

function makeBot(handle: string, name: string): BoardBot {
  return { handle, name, sentence: 'status line' };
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
    line: 'working',
    waits_on: null,
    blocked: false,
    ...overrides,
  };
}

function makeFiveLaneFortySessionFixture() {
  const bots = Array.from({ length: 5 }, (_, i) => makeBot(`bot${i}`, `伙伴 ${i + 1}`));
  const phases: BoardPhase[] = ['stuck', 'go', 'go', 'wait', 'wait', 'wait', 'done', 'done'];
  const sessions: BoardSession[] = [];
  for (let b = 0; b < 5; b += 1) {
    for (let s = 0; s < 8; s += 1) {
      sessions.push(
        makeSession(`b${b}_s${s}`, `bot${b}`, phases[s]!, {
          title: `任务 ${b}-${s}`,
          state_at: new Date(Date.UTC(2026, 11, 20, 12, 0, 59 - s)).toISOString(),
        }),
      );
    }
  }
  return { bots, sessions };
}

function pointerEvent(type: string, opts: { clientY: number; clientX?: number; timeStamp?: number }) {
  const ev = new MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX: opts.clientX ?? 200,
    clientY: opts.clientY,
    button: 0,
  });
  Object.defineProperty(ev, 'pointerId', { value: 1 });
  Object.defineProperty(ev, 'pointerType', { value: 'mouse' });
  Object.defineProperty(ev, 'isPrimary', { value: true });
  if (opts.timeStamp !== undefined) {
    Object.defineProperty(ev, 'timeStamp', { value: opts.timeStamp });
  }
  return ev;
}

describe('boardPhaseTravel pure spring, burst & planner', () => {
  it('matches the CSS --motion-spring-live-move linear() token to spring 190 / 26, mass 0.95', () => {
    const css = readFileSync(resolve(process.cwd(), 'src/index.css'), 'utf8');
    const durMatch = /--motion-spring-live-move-duration:\s*(\d+)ms;/.exec(css);
    expect(durMatch).toBeTruthy();
    expect(Number(durMatch![1])).toBe(EXPECTED_LIVE_MOVE_DURATION_MS);

    const linearMatch = /--motion-spring-live-move:\s*linear\(([^)]+)\);/.exec(css);
    expect(linearMatch).toBeTruthy();

    const stops = linearMatch![1]!.split(',').map((s) => s.trim());
    expect(stops.length).toBeGreaterThanOrEqual(10);
    for (const stop of stops) {
      const parts = stop.split(/\s+/);
      if (parts.length !== 2 || !parts[1]!.endsWith('%')) continue;
      const value = Number(parts[0]);
      const pct = Number(parts[1]!.slice(0, -1));
      const tSec = (EXPECTED_LIVE_MOVE_DURATION_MS * pct) / 100_000;
      const expected = stepSpring({ value: 0, velocity: 0 }, 1, tSec, EXPECTED_LIVE_MOVE_SPRING).value;
      expect(Math.abs(value - expected)).toBeLessThan(0.005);
    }

    const end = stepSpring(
      { value: 0, velocity: 0 },
      1,
      EXPECTED_LIVE_MOVE_DURATION_MS / 1000,
      EXPECTED_LIVE_MOVE_SPRING,
    );
    expect(Math.abs(1 - end.value)).toBeLessThanOrEqual(0.004);
  });

  it('produces deterministic signatures, diffs only genuine phase changes, and detects changed plates & bursts', () => {
    const bots = [makeBot('pm', '产品经理')];
    const b1 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });
    const b2 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'wait'), makeSession('s2', 'pm', 'wait'), makeSession('s3', 'pm', 'done')],
      asks: [],
    });
    expect(boardPhaseSignature(b1.lanes)).not.toBe(boardPhaseSignature(b2.lanes));
    expect(diffChangedPhases(buildBoardPhaseMap(b1.lanes), buildBoardPhaseMap(b2.lanes))).toEqual(new Set(['s1']));

    const g1 = deriveGlance({ bots, sessions: [makeSession('s1', 'pm', 'go')], asks: [] });
    const g2 = deriveGlance({ bots, sessions: [makeSession('s1', 'pm', 'done')], asks: [] });
    expect(glancePhaseSignature(g1.lanes)).not.toBe(glancePhaseSignature(g2.lanes));
    expect(diffChangedPhases(buildGlancePhaseMap(g1.lanes), buildGlancePhaseMap(g2.lanes))).toEqual(new Set(['s1']));

    // Plate height/top change detection.
    const platesBefore = new Map<string, Box>([
      ['bot:b0', { left: 0, top: 100, width: 900, height: 300 }],
      ['bot:b1', { left: 0, top: 420, width: 900, height: 200 }],
    ]);
    const platesAfter = new Map<string, Box>([
      ['bot:b0', { left: 0, top: 100, width: 900, height: 360 }],
      ['bot:b1', { left: 0, top: 480, width: 900, height: 200 }],
    ]);
    expect(diffChangedPlates(platesBefore, platesAfter)).toEqual(new Set(['bot:b0', 'bot:b1']));

    // Burst window (> 3 updates within 1 s -> burst; after 1 s -> resumes).
    let ts: number[] = [];
    for (const t of [100, 300, 600]) {
      const res = recordLiveTravelBurst(ts, t);
      expect(res.burst).toBe(false);
      ts = res.nextTimestamps;
    }
    const fourth = recordLiveTravelBurst(ts, 900);
    expect(fourth.burst).toBe(true);
    const afterWindow = recordLiveTravelBurst(fourth.nextTimestamps, 2100);
    expect(afterWindow.burst).toBe(false);
  });

  it('spends the 8-element cap cleanly: moved card + own dot -> whole columns (most on-screen / landing first) -> other dots last', () => {
    const phoneViewport = { left: 0, right: 390, top: 0, bottom: 844 };

    // Empty changedSessionIds -> empty plan.
    expect(
      planPhaseTravel({
        before: new Map([['card:s1', { left: 10, top: 10, width: 200, height: 50 }]]),
        after: new Map([['card:s1', { left: 10, top: 70, width: 200, height: 50 }]]),
        changedSessionIds: new Set(),
        viewport: phoneViewport,
      }),
    ).toEqual({ moves: [], reveals: [] });

    // Phone case (`s-phone-quiet-zoom`): card leaves front column `go` -> peeking `wait`.
    // 1 moved card + 1 moved dot (2), 3 pieces in front `go` (card + lane head + card),
    // 5 pieces in peeking `wait` (does not fit alongside front `go`), and 6 shifting Strip dots!
    const before = new Map<string, Box>([
      ['card:release', { left: 16, top: 220, width: 310, height: 64 }],
      ['dot:release', { left: 110, top: 120, width: 6, height: 6 }],
      ['card:designer', { left: 16, top: 292, width: 310, height: 64 }],
      ['grouphead:go:cso', { left: 16, top: 372, width: 310, height: 28 }],
      ['card:verify', { left: 16, top: 408, width: 310, height: 72 }],
    ]);
    const after = new Map<string, Box>([
      ['card:release', { left: 336, top: 220, width: 310, height: 48 }],
      ['dot:release', { left: 210, top: 120, width: 6, height: 6 }],
      ['card:designer', { left: 16, top: 220, width: 310, height: 64 }],
      ['grouphead:go:cso', { left: 16, top: 300, width: 310, height: 28 }],
      ['card:verify', { left: 16, top: 336, width: 310, height: 72 }],
    ]);
    const beforeMeta = new Map<string, TravelItemMeta>([
      ['card:release', { laneKey: 'pm', phase: 'go', plateKey: null }],
      ['dot:release', { laneKey: null, phase: 'go', plateKey: null }],
      ['card:designer', { laneKey: 'pm', phase: 'go', plateKey: null }],
      ['grouphead:go:cso', { laneKey: 'cso', phase: 'go', plateKey: null }],
      ['card:verify', { laneKey: 'cso', phase: 'go', plateKey: null }],
    ]);
    const afterMeta = new Map<string, TravelItemMeta>([
      ['card:release', { laneKey: 'pm', phase: 'wait', plateKey: null }],
      ['dot:release', { laneKey: null, phase: 'wait', plateKey: null }],
      ['card:designer', { laneKey: 'pm', phase: 'go', plateKey: null }],
      ['grouphead:go:cso', { laneKey: 'cso', phase: 'go', plateKey: null }],
      ['card:verify', { laneKey: 'cso', phase: 'go', plateKey: null }],
    ]);
    // 5 cards in peeking `wait` column (only ~15% on screen; 5 > 3 remaining -> whole `wait` snaps!).
    for (let i = 0; i < 5; i += 1) {
      const id = `card:w${i}`;
      before.set(id, { left: 336, top: 220 + i * 56, width: 310, height: 48 });
      after.set(id, { left: 336, top: 276 + i * 56, width: 310, height: 48 });
      beforeMeta.set(id, { laneKey: 'pm', phase: 'wait', plateKey: null });
      afterMeta.set(id, { laneKey: 'pm', phase: 'wait', plateKey: null });
    }
    // 6 shifting Strip dots (MUST come LAST after front column's cards + lane head!).
    for (let i = 0; i < 6; i += 1) {
      const id = `dot:d${i}`;
      before.set(id, { left: 210 + i * 9, top: 120, width: 6, height: 6 });
      after.set(id, { left: 219 + i * 9, top: 120, width: 6, height: 6 });
      beforeMeta.set(id, { laneKey: null, phase: 'wait', plateKey: null });
      afterMeta.set(id, { laneKey: null, phase: 'wait', plateKey: null });
    }
    const columnBoxes = new Map<string, Box>([
      ['go', { left: 16, top: 180, width: 310, height: 600 }],
      ['wait', { left: 336, top: 180, width: 310, height: 600 }],
    ]);

    const phonePlan = planPhaseTravel({
      before,
      after,
      beforeMeta,
      afterMeta,
      columnBoxes,
      changedSessionIds: new Set(['release']),
      viewport: phoneViewport,
    });
    const phoneIds = phonePlan.moves.map((m) => m.id);
    expect(phoneIds).toHaveLength(8);
    // 1. Moved card + own dot.
    expect(phoneIds).toContain('card:release');
    expect(phoneIds).toContain('dot:release');
    // 2. ALL 3 pieces of the front `go` column glide together (head never snaps under designer card).
    expect(phoneIds).toContain('card:designer');
    expect(phoneIds).toContain('grouphead:go:cso');
    expect(phoneIds).toContain('card:verify');
    // 3. Peeking `wait` column (5 pieces > 3 left) snaps as a WHOLE column (zero partial mix!).
    for (let i = 0; i < 5; i += 1) {
      expect(phoneIds).not.toContain(`card:w${i}`);
    }
    // 4. Remaining 3 slots go to Strip dots.
    expect(phoneIds.filter((id) => id.startsWith('dot:d'))).toHaveLength(3);

    // Desktop case: both columns 100% on screen -> landing column fits BEFORE departed column;
    // oversized departed column snaps as a whole; shifted lower lane plate snaps.
    const deskViewport = { left: 0, right: 1440, top: 0, bottom: 900 };
    const dBefore = new Map<string, Box>([
      ['card:s1', { left: 580, top: 200, width: 240, height: 48 }],
      ['card:land1', { left: 320, top: 200, width: 240, height: 60 }],
      ['card:land2', { left: 320, top: 268, width: 240, height: 60 }],
      ['card:lower', { left: 580, top: 600, width: 240, height: 48 }],
    ]);
    const dAfter = new Map<string, Box>([
      ['card:s1', { left: 320, top: 200, width: 240, height: 60 }],
      ['card:land1', { left: 320, top: 268, width: 240, height: 60 }],
      ['card:land2', { left: 320, top: 336, width: 240, height: 60 }],
      ['card:lower', { left: 580, top: 660, width: 240, height: 48 }],
    ]);
    const dBMeta = new Map<string, TravelItemMeta>([
      ['card:s1', { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' }],
      ['card:land1', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:land2', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:lower', { laneKey: 'cso', phase: 'wait', plateKey: 'bot:cso' }],
    ]);
    const dAMeta = new Map<string, TravelItemMeta>([
      ['card:s1', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:land1', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:land2', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:lower', { laneKey: 'cso', phase: 'wait', plateKey: 'bot:cso' }],
    ]);
    // 6 shifting cards in departed `wait` (> 5 slots left after moved + 2 landing) -> whole `wait` snaps!
    for (let i = 0; i < 6; i += 1) {
      const id = `card:dep${i}`;
      dBefore.set(id, { left: 580, top: 260 + i * 56, width: 240, height: 48 });
      dAfter.set(id, { left: 580, top: 204 + i * 56, width: 240, height: 48 });
      dBMeta.set(id, { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' });
      dAMeta.set(id, { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' });
    }
    const deskPlan = planPhaseTravel({
      before: dBefore,
      after: dAfter,
      beforeMeta: dBMeta,
      afterMeta: dAMeta,
      changedPlates: new Set(['bot:cso']),
      changedSessionIds: new Set(['s1']),
      viewport: deskViewport,
    });
    expect(deskPlan.moves.map((m) => m.id)).toEqual(['card:s1', 'card:land1', 'card:land2']);

    // Fold-revealed card overlapping a gliding neighbour's old slot is paired into `reveals`.
    const revBefore = new Map<string, Box>([
      ['card:moved', { left: 580, top: 200, width: 240, height: 48 }],
      ['card:stay', { left: 580, top: 260, width: 240, height: 48 }],
    ]);
    const revAfter = new Map<string, Box>([
      ['card:moved', { left: 320, top: 200, width: 240, height: 80 }],
      ['card:stay', { left: 580, top: 200, width: 240, height: 48 }],
      ['card:revealed', { left: 580, top: 260, width: 240, height: 48 }],
    ]);
    const revBMeta = new Map<string, TravelItemMeta>([
      ['card:moved', { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' }],
      ['card:stay', { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' }],
    ]);
    const revAMeta = new Map<string, TravelItemMeta>([
      ['card:moved', { laneKey: 'pm', phase: 'go', plateKey: 'bot:pm' }],
      ['card:stay', { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' }],
      ['card:revealed', { laneKey: 'pm', phase: 'wait', plateKey: 'bot:pm' }],
    ]);
    const revPlan = planPhaseTravel({
      before: revBefore,
      after: revAfter,
      beforeMeta: revBMeta,
      afterMeta: revAMeta,
      changedPlates: new Set(),
      changedSessionIds: new Set(['moved']),
      prevPhases: new Map<string, BoardPhase>([
        ['moved', 'wait'],
        ['stay', 'wait'],
        ['revealed', 'wait'],
      ]),
      nextPhases: new Map<string, BoardPhase>([
        ['moved', 'go'],
        ['stay', 'wait'],
        ['revealed', 'wait'],
      ]),
      viewport: deskViewport,
    });
    expect(revPlan.moves.map((m) => m.id)).toEqual(['card:moved', 'card:stay']);
    expect(revPlan.reveals).toEqual(['card:revealed']);
  });

  it('computes exact head-name clear progress for upward, downward, and non-crossing phone front-column cards', () => {
    // 1. Busy day (head moving UP: 首席安全官 cy 392 -> 239, card top 262 + 10 padding = textTop 272).
    const upName = {
      fromX: 70,
      toX: 50,
      fromW: 90,
      toW: 72,
      fromCy: 392,
      toCy: 239,
      fromH: 22.5,
      toH: 18,
    };
    const busyCardText = rectFromBox(29, 272, 278, 88);
    const upClear = headNameClearProgress(upName, busyCardText);
    expect(upClear).not.toBeNull();
    // At p = upClear, name's bottom edge sits exactly on cardText.y (272) — near ~0.84.
    expect(upClear!).toBeGreaterThan(0.8);
    expect(upClear!).toBeLessThan(0.9);

    // 2. Quiet day (head moving DOWN: 首席安全官 cy 270 -> 590 across 产品经理's cards).
    const downName = {
      fromX: 70,
      toX: 50,
      fromW: 90,
      toW: 72,
      fromCy: 270,
      toCy: 590,
      fromH: 22.5,
      toH: 18,
    };
    // Early card near top (y=280..340): cleared early (< 0.5) -> planMorphPairing floors at 0.5.
    const topCardText = rectFromBox(29, 280, 278, 60);
    const earlyClear = headNameClearProgress(downName, topCardText);
    expect(earlyClear).not.toBeNull();
    expect(earlyClear!).toBeLessThan(0.5);

    // Lower card just above head's resting slot (y=480..540): cleared late (~0.87).
    const lowCardText = rectFromBox(29, 480, 278, 60);
    const lateClear = headNameClearProgress(downName, lowCardText);
    expect(lateClear).not.toBeNull();
    expect(lateClear!).toBeGreaterThan(0.8);
    expect(lateClear!).toBeLessThan(0.95);

    // Card below head's resting slot (y=620..700): NEVER crossed -> null (keeps default 0.5).
    const belowCardText = rectFromBox(29, 620, 278, 80);
    expect(headNameClearProgress(downName, belowCardText)).toBeNull();

    // Verify `planMorphPairing` wires the exact per-card `from` thresholds on phone front column.
    const plan = planMorphPairing({
      itemsA: [
        { ref: 'a-name', key: 'name:cso', rect: rectFromBox(70, 259, 90, 22), scalable: true },
        { ref: 'a-dot-top', key: 'dot:top', rect: rectFromBox(120, 200, 6, 6) },
        { ref: 'a-dot-low', key: 'dot:low', rect: rectFromBox(130, 200, 6, 6) },
        { ref: 'a-dot-below', key: 'dot:below', rect: rectFromBox(140, 200, 6, 6) },
      ],
      itemsB: [
        { ref: 'b-name', key: 'name:cso', rect: rectFromBox(50, 581, 72, 18), scalable: true, inFrontColumn: true },
        { ref: 'b-dot-top', key: 'dot:top', rect: rectFromBox(110, 120, 6, 6), inFrontColumn: true },
        { ref: 'b-dot-low', key: 'dot:low', rect: rectFromBox(120, 120, 6, 6), inFrontColumn: true },
        { ref: 'b-dot-below', key: 'dot:below', rect: rectFromBox(130, 120, 6, 6), inFrontColumn: true },
        { ref: 'b-card-top', key: 'card:top', rect: rectFromBox(16, 270, 304, 80), textRect: topCardText, inFrontColumn: true },
        { ref: 'b-card-low', key: 'card:low', rect: rectFromBox(16, 470, 304, 80), textRect: lowCardText, inFrontColumn: true },
        { ref: 'b-card-below', key: 'card:below', rect: rectFromBox(16, 610, 304, 100), textRect: belowCardText, inFrontColumn: true },
      ],
      platesA: [],
      platesB: [],
      plateHintsB: [],
      vw: 390,
      vh: 844,
    });
    const fadeFrom = (ref: string) =>
      plan.actions.find((a) => a.kind === 'fadeIn' && a.b === ref);
    expect(fadeFrom('b-card-top')).toEqual({ kind: 'fadeIn', b: 'b-card-top', from: 0.5 });
    expect(fadeFrom('b-card-below')).toEqual({ kind: 'fadeIn', b: 'b-card-below', from: 0.5 });
    const lowFade = fadeFrom('b-card-low');
    expect(lowFade?.kind === 'fadeIn' && lowFade.from).toBeCloseTo(lateClear!, 4);
  });
});

interface RecordedAnimation {
  el: Element;
  keyframes: Keyframe[];
  options: KeyframeAnimationOptions;
  id: string;
  cancel: ReturnType<typeof vi.fn>;
  resolveFinished: () => void;
  rejectFinished: () => void;
  settled: boolean;
}

describe('BoardPhaseTravel DOM integration', () => {
  let rafQueue: Map<number, (time: number) => void>;
  let nextRafId: number;
  let recorded: RecordedAnimation[];
  let rectMap: Map<string, DOMRect>;
  let plateRectMap: Map<string, DOMRect>;
  let nowMs: number;
  let hiddenValue: boolean;

  beforeEach(async () => {
    await i18n.changeLanguage('zh');
    document.documentElement.style.setProperty('--motion-spring-live-move-duration', '500ms');
    document.documentElement.style.setProperty(
      '--motion-spring-live-move',
      'linear(0, 0.5 25%, 1)',
    );
    document.documentElement.style.setProperty('--motion-duration-base', '240ms');
    rafQueue = new Map();
    nextRafId = 1;
    recorded = [];
    rectMap = new Map();
    plateRectMap = new Map();
    nowMs = 1000;
    hiddenValue = false;

    vi.spyOn(performance, 'now').mockImplementation(() => nowMs);
    Object.defineProperty(document, 'hidden', {
      configurable: true,
      get: () => hiddenValue,
    });

    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((cb: FrameRequestCallback) => {
      const id = nextRafId++;
      rafQueue.set(id, cb);
      return id;
    });
    vi.spyOn(window, 'cancelAnimationFrame').mockImplementation((id: number) => {
      rafQueue.delete(id);
    });

    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      const travelKey = this.getAttribute('data-live-travel-id');
      if (travelKey && rectMap.has(travelKey)) return rectMap.get(travelKey)!;
      const plateKey = this.getAttribute('data-live-plate');
      if (plateKey && plateRectMap.has(plateKey)) return plateRectMap.get(plateKey)!;
      const handle = this.getAttribute('data-live-handle');
      if (handle === 'closed') {
        return makeDomRect(200, 420, 896, 46);
      }
      if (handle === 'open') {
        return makeDomRect(580, 860, 136, 44);
      }
      return makeDomRect(0, 0, 100, 40);
    });

    Object.defineProperty(Element.prototype, 'animate', {
      configurable: true,
      writable: true,
      value: vi.fn(function (
        this: Element,
        keyframes: Keyframe[],
        options: KeyframeAnimationOptions,
      ) {
        let resolveFinished!: () => void;
        let rejectFinished!: () => void;
        const finished = new Promise<void>((res, rej) => {
          resolveFinished = res;
          rejectFinished = rej;
        });
        // Prevent unhandled rejection noise in tests when animations are cancelled.
        finished.catch(() => {});
        const entry: RecordedAnimation = {
          el: this,
          keyframes,
          options,
          id: '',
          cancel: vi.fn(() => {
            if (!entry.settled) {
              entry.settled = true;
              rejectFinished();
            }
          }),
          resolveFinished: () => {
            if (!entry.settled) {
              entry.settled = true;
              resolveFinished();
            }
          },
          rejectFinished: () => {
            if (!entry.settled) {
              entry.settled = true;
              rejectFinished();
            }
          },
          settled: false,
        };
        recorded.push(entry);
        const anim = {
          get id() {
            return entry.id;
          },
          set id(value: string) {
            entry.id = value;
          },
          cancel: entry.cancel,
          finished,
        };
        return anim as unknown as Animation;
      }),
    });
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    document.documentElement.style.removeProperty('--motion-spring-live-move-duration');
    document.documentElement.style.removeProperty('--motion-spring-live-move');
    document.documentElement.style.removeProperty('--motion-duration-base');
  });

  function makeDomRect(left: number, top: number, width: number, height: number): DOMRect {
    return {
      x: left,
      y: top,
      left,
      top,
      right: left + width,
      bottom: top + height,
      width,
      height,
      toJSON: () => ({}),
    } as DOMRect;
  }

  function setBox(key: string, left: number, top: number, width: number, height: number) {
    rectMap.set(key, makeDomRect(left, top, width, height));
  }

  function setPlateBox(key: string, left: number, top: number, width: number, height: number) {
    plateRectMap.set(key, makeDomRect(left, top, width, height));
  }

  function flushRaf() {
    const entries = [...rafQueue.entries()];
    rafQueue.clear();
    for (const [, cb] of entries) cb(nowMs);
  }

  it('glides a desktop Board card on an opaque flying backing (not on neighbours), fades backing out after landing, and leaves zero inline styles', async () => {
    vi.useFakeTimers();
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });
    const vm2 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'wait'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 90);
    setBox('card:s2', 580, 180, 240, 48);

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    flushRaf();
    expect(recorded).toHaveLength(0);

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 580, 180, 240, 48);
    setBox('card:s2', 580, 240, 240, 48);
    flushRaf();

    expect(recorded).toHaveLength(2);
    const s1Anim = recorded.find((r) => r.el.getAttribute('data-live-travel-id') === 'card:s1')!;
    expect(s1Anim.id).toBe(LIVE_TRAVEL_ANIMATION_ID);
    expect(s1Anim.keyframes).toEqual([
      { transform: 'translate(-260px, 0px)' },
      { transform: 'translate(0px, 0px)' },
    ]);
    expect(s1Anim.options).toMatchObject({ duration: 500, easing: 'linear(0, 0.5 25%, 1)' });

    const s1Card = container.querySelector<HTMLElement>('[data-live-card="s1"]')!;
    const s2Card = container.querySelector<HTMLElement>('[data-live-card="s2"]')!;
    // Moved card flies on opaque `live-raised` backing; shifting neighbour gets NO backing.
    expect(s1Card.getAttribute(LIVE_FLYING_ATTR)).toBe('active');
    expect(s2Card.getAttribute(LIVE_FLYING_ATTR)).toBeNull();
    expect(s1Card.dataset.liveFresh).toBe('mint');
    expect(s1Card.getAttribute('style')).toBeNull();

    // When travel lands, backing switches to `settling` fade-out and clears after base duration (240ms).
    await act(async () => {
      s1Anim.resolveFinished();
      await Promise.resolve();
    });
    expect(s1Card.getAttribute(LIVE_FLYING_ATTR)).toBe('settling');

    act(() => {
      vi.advanceTimersByTime(240);
    });
    expect(s1Card.getAttribute(LIVE_FLYING_ATTR)).toBeNull();
    expect(s1Card.getAttribute('style')).toBeNull();
  });

  it('fades in a fold-revealed card over the second half of travel (250..500ms ease-out) and snaps it under reduced motion', () => {
    const bots = [makeBot('pm', '产品经理')];
    const mk = (id: string, phase: BoardPhase, min: number) =>
      makeSession(id, 'pm', phase, {
        state_at: new Date(Date.UTC(2026, 11, 20, 12, min, 0)).toISOString(),
      });
    // Fold wait column at 2 visible cards: w1 (slot 0), w2 (slot 1), w3 (hidden in `还有 1`).
    const vm1 = deriveBoard({
      bots,
      sessions: [mk('w1', 'wait', 30), mk('w2', 'wait', 20), mk('w3', 'wait', 10)],
      asks: [],
    });
    // w1 leaves wait -> go; w2 shifts up to slot 0; w3 is revealed from fold into slot 1!
    const vm2 = deriveBoard({
      bots,
      sessions: [mk('w1', 'go', 30), mk('w2', 'wait', 20), mk('w3', 'wait', 10)],
      asks: [],
    });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:w1', 580, 180, 240, 48);
    setBox('card:w2', 580, 236, 240, 48);

    const { rerender, unmount } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} fold={2} active />
      </MotionPreferenceContext.Provider>,
    );
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} fold={2} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:w1', 320, 180, 240, 80);
    setBox('card:w2', 580, 180, 240, 48);
    setBox('card:w3', 580, 236, 240, 48);
    flushRaf();

    const w3Anim = recorded.find((r) => r.el.getAttribute('data-live-travel-id') === 'card:w3');
    expect(w3Anim).toBeTruthy();
    expect(w3Anim!.id).toBe(LIVE_TRAVEL_ANIMATION_ID);
    expect(w3Anim!.keyframes).toEqual([
      { opacity: 0, offset: 0 },
      { opacity: 0, offset: 0.5, easing: 'ease-out' },
      { opacity: 1, offset: 1 },
    ]);
    expect(w3Anim!.options).toMatchObject({ duration: 500 });
    unmount();

    // Under reduced motion, fold-revealed card appears immediately with zero animations.
    recorded = [];
    const r2 = render(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm1.lanes} counts={vm1.counts} fold={2} active />
      </MotionPreferenceContext.Provider>,
    );
    r2.rerender(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm2.lanes} counts={vm2.counts} fold={2} active />
      </MotionPreferenceContext.Provider>,
    );
    flushRaf();
    expect(recorded).toHaveLength(0);
    r2.unmount();
  });

  it('does not travel on appear-only, leave-only, same-column reorder-only, or height/text-only updates (S1)', () => {
    const bots = [makeBot('pm', '产品经理')];
    const s1 = makeSession('s1', 'pm', 'go', {
      line: 'short',
      state_at: new Date(Date.UTC(2026, 11, 20, 12, 10, 0)).toISOString(),
    });
    const s2 = makeSession('s2', 'pm', 'go', {
      line: 'short',
      state_at: new Date(Date.UTC(2026, 11, 20, 12, 5, 0)).toISOString(),
    });
    const vmBase = deriveBoard({ bots, sessions: [s1, s2], asks: [] });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 80);
    setBox('card:s2', 320, 270, 240, 80);

    const { rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vmBase.lanes} counts={vmBase.counts} active />
      </MotionPreferenceContext.Provider>,
    );

    // 1. Appear-only: add s3 in `go`.
    const vmAppear = deriveBoard({
      bots,
      sessions: [s1, s2, makeSession('s3', 'pm', 'go')],
      asks: [],
    });
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vmAppear.lanes} counts={vmAppear.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s2', 320, 360, 240, 80);
    flushRaf();
    expect(recorded).toHaveLength(0);

    // 2. Leave-only: remove s3.
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vmBase.lanes} counts={vmBase.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s2', 320, 270, 240, 80);
    flushRaf();
    expect(recorded).toHaveLength(0);

    // 3. Reorder-only within same column: bump s2 timestamp ahead of s1.
    const vmReorder = deriveBoard({
      bots,
      sessions: [
        s1,
        makeSession('s2', 'pm', 'go', {
          state_at: new Date(Date.UTC(2026, 11, 20, 12, 20, 0)).toISOString(),
        }),
      ],
      asks: [],
    });
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vmReorder.lanes} counts={vmReorder.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s2', 320, 180, 240, 80);
    setBox('card:s1', 320, 270, 240, 80);
    flushRaf();
    expect(recorded).toHaveLength(0);

    // 4. Height/text-only update: longer line on s2, same phases.
    const vmHeight = deriveBoard({
      bots,
      sessions: [
        s1,
        makeSession('s2', 'pm', 'go', {
          line: 'a much longer line that grows card height',
          state_at: new Date(Date.UTC(2026, 11, 20, 12, 20, 0)).toISOString(),
        }),
      ],
      asks: [],
    });
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vmHeight.lanes} counts={vmHeight.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 320, 300, 240, 80);
    flushRaf();
    expect(recorded).toHaveLength(0);
  });

  it('enforces the 8-element cap and >3/1s burst snap fallback, and resumes after the burst window (S2)', () => {
    const bots = [makeBot('pm', '产品经理')];
    const baseSessions = Array.from({ length: 12 }, (_, i) =>
      makeSession(`s${i}`, 'pm', i === 0 ? 'go' : 'wait', {
        state_at: new Date(Date.UTC(2026, 11, 20, 12, 0, 59 - i)).toISOString(),
      }),
    );

    setPlateBox('bot:pm', 100, 120, 900, 700);
    setBox('card:s0', 320, 180, 240, 60);
    for (let i = 1; i < 12; i += 1) {
      setBox(`card:s${i}`, 580, 180 + (i - 1) * 52, 240, 46);
    }

    const vm1 = deriveBoard({ bots, sessions: baseSessions, asks: [] });
    const { rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} fold={20} active />
      </MotionPreferenceContext.Provider>,
    );

    // Move 1 (t=1000ms): s0 moves go -> wait, shifting 11 neighbours -> strictly capped at 8!
    const step = (targetPhase: BoardPhase, shiftY: number) => {
      const next = deriveBoard({
        bots,
        sessions: baseSessions.map((s) => (s.session_id === 's0' ? { ...s, state: targetPhase } : s)),
        asks: [],
      });
      rerender(
        <MotionPreferenceContext.Provider value={false}>
          <Board lanes={next.lanes} counts={next.counts} fold={20} active />
        </MotionPreferenceContext.Provider>,
      );
      setBox('card:s0', targetPhase === 'wait' ? 580 : 320, 180, 240, 46);
      for (let i = 1; i < 12; i += 1) {
        setBox(`card:s${i}`, 580, 180 + (i - 1) * 52 + shiftY, 240, 46);
      }
      flushRaf();
    };

    // Move 1 (t=1000ms): s0 moves go -> wait, shifting 11 neighbours in `wait` (> 7 left):
    // whole `wait` column snaps cleanly (only `card:s0` travels — never a partial mix!).
    step('wait', 52);
    expect(recorded.map((r) => r.el.getAttribute('data-live-travel-id'))).toEqual(['card:s0']);

    // Move 2 (t=1200ms) & Move 3 (t=1400ms) within 1 s -> still travel.
    recorded = [];
    nowMs = 1200;
    step('go', 0);
    expect(recorded.length).toBeGreaterThan(0);

    recorded = [];
    nowMs = 1400;
    step('wait', 52);
    expect(recorded.length).toBeGreaterThan(0);

    // Move 4 (t=1600ms, 4th update within 1 s) -> burst fallback snaps (0 travel animations)!
    recorded = [];
    nowMs = 1600;
    step('go', 0);
    expect(recorded).toHaveLength(0);

    // After 1 s quiet (t=2800ms) -> travel resumes!
    recorded = [];
    nowMs = 2800;
    step('wait', 52);
    expect(recorded.length).toBeGreaterThan(0);
    expect(recorded.length).toBeLessThanOrEqual(8);
  });

  it('snaps lower-lane cards and height-changed lane neighbours on a 5-lane, 40-Session board (S3)', () => {
    const { bots, sessions } = makeFiveLaneFortySessionFixture();
    const vm1 = deriveBoard({ bots, sessions, asks: [] });

    // Lay out all 5 lane plates and their 40 cards.
    for (let b = 0; b < 5; b += 1) {
      setPlateBox(`bot:bot${b}`, 100, 120 + b * 240, 960, 220);
      for (let s = 0; s < 8; s += 1) {
        setBox(`card:b${b}_s${s}`, 120 + (s % 4) * 230, 160 + b * 240 + Math.floor(s / 4) * 54, 210, 46);
      }
    }

    const { rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );

    // Move b0_s1 (`go` -> `wait`) in lane 0; lane 0 plate grows +60 px, pushing lanes 1..4 down +60 px.
    const vm2 = deriveBoard({
      bots,
      sessions: sessions.map((s) => (s.session_id === 'b0_s1' ? { ...s, state: 'wait' as BoardPhase } : s)),
      asks: [],
    });
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setPlateBox('bot:bot0', 100, 120, 960, 280);
    for (let b = 1; b < 5; b += 1) {
      setPlateBox(`bot:bot${b}`, 100, 180 + b * 240, 960, 220);
      for (let s = 0; s < 8; s += 1) {
        setBox(`card:b${b}_s${s}`, 120 + (s % 4) * 230, 220 + b * 240 + Math.floor(s / 4) * 54, 210, 46);
      }
    }
    setBox('card:b0_s1', 580, 160, 210, 46);
    setBox('card:b0_s3', 580, 214, 210, 46);
    flushRaf();

    // ONLY the moved card glides; lane 0's neighbours and ALL cards in lower lanes 1..4 snap with their plates!
    expect(recorded.map((r) => r.el.getAttribute('data-live-travel-id'))).toEqual(['card:b0_s1']);
  });

  it('retargets cleanly mid-travel when the same Session moves twice (go -> wait -> done)', () => {
    const bots = [makeBot('pm', '产品经理')];
    const mk = (phase: BoardPhase) => deriveBoard({ bots, sessions: [makeSession('s1', 'pm', phase)], asks: [] });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 80);

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={mk('go').lanes} counts={mk('go').counts} active />
      </MotionPreferenceContext.Provider>,
    );

    // Move 1: go -> wait.
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={mk('wait').lanes} counts={mk('wait').counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 580, 180, 240, 48);
    flushRaf();
    expect(recorded).toHaveLength(1);
    const firstAnim = recorded[0]!;
    expect(firstAnim.cancel).not.toHaveBeenCalled();

    // Mid-flight (before firstAnim resolves), on-screen rect is halfway at x=450; move 2: wait -> done!
    setBox('card:s1', 450, 180, 240, 48);
    nowMs = 1200;
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={mk('done').lanes} counts={mk('done').counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 840, 180, 240, 48);
    flushRaf();

    // First animation cancelled, second animation starts smoothly from mid-flight x=450 -> x=840 (dx = -390).
    expect(firstAnim.cancel).toHaveBeenCalledTimes(1);
    expect(recorded).toHaveLength(2);
    expect(recorded[1]!.keyframes).toEqual([
      { transform: 'translate(-390px, 0px)' },
      { transform: 'translate(0px, 0px)' },
    ]);
    expect(container.querySelector('[data-live-card="s1"]')?.getAttribute(LIVE_FLYING_ATTR)).toBe('active');
  });

  it('preserves keyboard focus with preventScroll when a focused card moves column and does not steal focus otherwise (N5)', () => {
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });
    const vm2 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'wait'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 80);
    setBox('card:s2', 580, 180, 240, 48);

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active onOpenSession={vi.fn()} />
      </MotionPreferenceContext.Provider>,
    );

    const initialCard = container.querySelector<HTMLButtonElement>('[data-live-card="s1"]')!;
    initialCard.focus();
    expect(document.activeElement).toBe(initialCard);

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active onOpenSession={vi.fn()} />
      </MotionPreferenceContext.Provider>,
    );
    const movedCard = container.querySelector<HTMLButtonElement>('[data-live-card="s1"]')!;
    const focusSpy = vi.spyOn(movedCard, 'focus');
    // Unmounting/remounting into a new column drops focus to document.body.
    expect(document.activeElement).toBe(document.body);

    setBox('card:s1', 580, 180, 240, 48);
    setBox('card:s2', 580, 240, 240, 48);
    flushRaf();

    expect(focusSpy).toHaveBeenCalledWith({ preventScroll: true });
    expect(document.activeElement).toBe(movedCard);

    // If the user already moved focus to another card before flush, do NOT steal focus.
    const otherCard = container.querySelector<HTMLButtonElement>('[data-live-card="s2"]')!;
    movedCard.focus();
    nowMs = 2500;
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active onOpenSession={vi.fn()} />
      </MotionPreferenceContext.Provider>,
    );
    otherCard.focus();
    setBox('card:s1', 320, 180, 240, 80);
    flushRaf();
    expect(document.activeElement).toBe(otherCard);
  });

  it('drops travel on hidden tab and visibilitychange, and cleans up pending/running work on unmount (N6)', () => {
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({ bots, sessions: [makeSession('s1', 'pm', 'go')], asks: [] });
    const vm2 = deriveBoard({ bots, sessions: [makeSession('s1', 'pm', 'wait')], asks: [] });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 80);

    const { container, rerender, unmount } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );

    // 1. Tab hidden at snapshot -> 0 animations.
    hiddenValue = true;
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 580, 180, 240, 48);
    flushRaf();
    expect(recorded).toHaveLength(0);

    // 2. Visible move starts animation; hiding tab via visibilitychange cancels it and clears flying attr.
    hiddenValue = false;
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 320, 180, 240, 80);
    flushRaf();
    expect(recorded).toHaveLength(1);
    expect(container.querySelector('[data-live-card="s1"]')?.getAttribute(LIVE_FLYING_ATTR)).toBe('active');

    hiddenValue = true;
    document.dispatchEvent(new Event('visibilitychange'));
    expect(recorded[0]!.cancel).toHaveBeenCalledTimes(1);
    expect(container.querySelector('[data-live-card="s1"]')?.getAttribute(LIVE_FLYING_ATTR)).toBeNull();

    // 3. Unmount with a pending rAF cancels the rAF and runs zero animations.
    hiddenValue = false;
    recorded = [];
    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    expect(rafQueue.size).toBe(1);
    unmount();
    expect(rafQueue.size).toBe(0);
    flushRaf();
    expect(recorded).toHaveLength(0);
  });

  it('glides phone Strip dots and column cards without modifying scroller.scrollLeft', () => {
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });
    const vm2 = deriveBoard({
      bots,
      sessions: [makeSession('s1', 'pm', 'wait'), makeSession('s2', 'pm', 'wait')],
      asks: [],
    });

    setBox('dot:s1', 120, 130, 6, 6);
    setBox('dot:s2', 210, 130, 6, 6);
    setBox('card:s1', 16, 220, 315, 90);
    setBox('card:s2', 345, 220, 315, 48);

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <BoardPhone
          lanes={vm1.lanes}
          counts={vm1.counts}
          botCount={vm1.botCount}
          totalSessions={vm1.totalSessions}
          firstNonEmptyPhase={vm1.firstNonEmptyPhase}
          open
        />
      </MotionPreferenceContext.Provider>,
    );
    const scroller = container.querySelector<HTMLElement>('[data-live-scroller]')!;
    scroller.scrollLeft = 314;

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <BoardPhone
          lanes={vm2.lanes}
          counts={vm2.counts}
          botCount={vm2.botCount}
          totalSessions={vm2.totalSessions}
          firstNonEmptyPhase={vm2.firstNonEmptyPhase}
          open
        />
      </MotionPreferenceContext.Provider>,
    );
    setBox('dot:s1', 210, 130, 6, 6);
    setBox('dot:s2', 219, 130, 6, 6);
    setBox('card:s1', 345, 220, 315, 48);
    setBox('card:s2', 345, 280, 315, 48);
    flushRaf();

    const ids = recorded.map((r) => r.el.getAttribute('data-live-travel-id'));
    expect(ids).toContain('dot:s1');
    expect(ids).toContain('card:s1');
    expect(container.querySelector('[data-live-card="s1"]')?.getAttribute(LIVE_FLYING_ATTR)).toBe('active');
    expect(container.querySelector('[data-live-card="s2"]')?.getAttribute(LIVE_FLYING_ATTR)).toBeNull();
    expect(scroller.scrollLeft).toBe(314);
  });

  it('glides closed Glance summary dots across columns without touching inner pulsing PhaseDot', () => {
    const bots = [makeBot('pm', '产品经理')];
    const g1 = deriveGlance({
      bots,
      sessions: [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'done')],
      asks: [],
    });
    const g2 = deriveGlance({
      bots,
      sessions: [makeSession('s1', 'pm', 'done'), makeSession('s2', 'pm', 'done')],
      asks: [],
    });

    setPlateBox('bot:pm', 100, 160, 800, 96);
    setBox('dot:s1', 700, 190, 6, 6);
    setBox('dot:s2', 740, 190, 6, 6);

    const { container, rerender } = render(
      <MotionPreferenceContext.Provider value={false}>
        <Glance lanes={g1.lanes} allClear={g1.allClear} active />
      </MotionPreferenceContext.Provider>,
    );

    rerender(
      <MotionPreferenceContext.Provider value={false}>
        <Glance lanes={g2.lanes} allClear={g2.allClear} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('dot:s1', 740, 190, 6, 6);
    setBox('dot:s2', 749, 190, 6, 6);
    flushRaf();

    const dotAnim = recorded.find((r) => r.el.getAttribute('data-live-travel-id') === 'dot:s1');
    expect(dotAnim).toBeTruthy();
    expect(dotAnim!.keyframes).toEqual([
      { transform: 'translate(-40px, 0px)' },
      { transform: 'translate(0px, 0px)' },
    ]);
    expect(container.querySelector('[data-live-travel-id="dot:s1"]')?.getAttribute('style')).toBeNull();
  });

  it('holds live feed updates during a pull-open flight and applies them with travel & cue once settled at rest', () => {
    const bots = [makeBot('pm', '产品经理')];
    const sBefore = [makeSession('s1', 'pm', 'go'), makeSession('s2', 'pm', 'wait')];
    const sAfter = [makeSession('s1', 'pm', 'wait'), makeSession('s2', 'pm', 'wait')];
    const gBefore = deriveGlance({ bots, sessions: sBefore, asks: [] });
    const bBefore = deriveBoard({ bots, sessions: sBefore, asks: [] });
    const gAfter = deriveGlance({ bots, sessions: sAfter, asks: [] });
    const bAfter = deriveBoard({ bots, sessions: sAfter, asks: [] });

    setPlateBox('bot:pm', 100, 120, 900, 260);
    setBox('card:s1', 320, 180, 240, 80);
    setBox('card:s2', 580, 180, 240, 48);

    function Harness({ nextFeed }: { nextFeed: boolean }) {
      const [open, setOpen] = React.useState(false);
      return (
        <MotionPreferenceContext.Provider value={false}>
          <LivePage
            glance={nextFeed ? gAfter : gBefore}
            board={nextFeed ? bAfter : bBefore}
            open={open}
            onOpenChange={setOpen}
            manageHistory={false}
          />
        </MotionPreferenceContext.Provider>
      );
    }

    const { container, rerender } = render(<Harness nextFeed={false} />);
    const root = container.querySelector<HTMLElement>('[data-live-page]')!;
    const closedHandle = root.querySelector<HTMLElement>('[data-live-handle="closed"]')!;

    // Drag handle past slop and hold mid-flight (`data-state="morph"`).
    act(() => {
      closedHandle.dispatchEvent(pointerEvent('pointerdown', { clientY: 443, timeStamp: 1000 }));
      window.dispatchEvent(pointerEvent('pointermove', { clientY: 740, timeStamp: 1040 }));
    });
    expect(root.dataset.state).toBe('morph');

    // Feed change arrives while held: board keeps pre-flight feed (s1 stays in `go`, no cue, no travel).
    rerender(<Harness nextFeed />);
    const goColDuringHold = root.querySelector('[data-live-layer="board"] [data-live-column="go"]')!;
    expect(goColDuringHold.querySelector('[data-live-card="s1"]')).toBeTruthy();
    expect(root.querySelector('[data-live-fresh]')).toBeNull();
    expect(recorded).toHaveLength(0);

    // Release past 50% -> flight settles OPEN; deferred feed then applies and travels with its cue!
    act(() => {
      window.dispatchEvent(pointerEvent('pointerup', { clientY: 740, timeStamp: 1200 }));
      for (let i = 0; i < 90; i += 1) {
        nowMs += 16;
        flushRaf();
      }
    });
    expect(root.dataset.state).toBe('open');
    const waitColAtRest = root.querySelector('[data-live-layer="board"] [data-live-column="wait"]')!;
    expect(waitColAtRest.querySelector('[data-live-card="s1"]')).toBeTruthy();
    expect(waitColAtRest.querySelector<HTMLElement>('[data-live-card="s1"]')?.dataset.liveFresh).toBe('mint');

    // Update target resting box for s1 in `wait` and flush the deferred travel frame.
    setBox('card:s1', 580, 180, 240, 48);
    setBox('card:s2', 580, 240, 240, 48);
    nowMs += 16;
    flushRaf();
    expect(recorded.some((r) => r.el.getAttribute('data-live-travel-id') === 'card:s1')).toBe(true);
  });

  it('stays strictly silent under reduced motion, still, inactive, or during pull-open morph, and clears flying attrs on cancel', () => {
    const bots = [makeBot('pm', '产品经理')];
    const vm1 = deriveBoard({ bots, sessions: [makeSession('s1', 'pm', 'go')], asks: [] });
    const vm2 = deriveBoard({ bots, sessions: [makeSession('s1', 'pm', 'wait')], asks: [] });

    setBox('card:s1', 320, 180, 240, 90);

    // 1. Reduced motion -> zero travel.
    const r1 = render(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm1.lanes} counts={vm1.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    r1.rerender(
      <MotionPreferenceContext.Provider value={true}>
        <Board lanes={vm2.lanes} counts={vm2.counts} active />
      </MotionPreferenceContext.Provider>,
    );
    setBox('card:s1', 580, 180, 240, 48);
    flushRaf();
    expect(recorded).toHaveLength(0);
    r1.unmount();

    // 2. Active pull-open morph -> zero travel.
    setBox('card:s1', 320, 180, 240, 90);
    const r2 = render(
      <div data-live-page="" data-state="morph">
        <MotionPreferenceContext.Provider value={false}>
          <Board lanes={vm1.lanes} counts={vm1.counts} active />
        </MotionPreferenceContext.Provider>
      </div>,
    );
    r2.rerender(
      <div data-live-page="" data-state="morph">
        <MotionPreferenceContext.Provider value={false}>
          <Board lanes={vm2.lanes} counts={vm2.counts} active />
        </MotionPreferenceContext.Provider>
      </div>,
    );
    setBox('card:s1', 580, 180, 240, 48);
    flushRaf();
    expect(recorded).toHaveLength(0);
    r2.unmount();

    // 3. `cancelLiveTravelAnimations` cancels only `live-phase-travel` animations and removes `data-live-flying`.
    const cancelTravel = vi.fn();
    const cancelOther = vi.fn();
    const fakeRoot = document.createElement('div');
    const card = document.createElement('div');
    card.setAttribute(LIVE_FLYING_ATTR, 'active');
    fakeRoot.appendChild(card);
    fakeRoot.getAnimations = vi.fn(() => [
      { id: LIVE_TRAVEL_ANIMATION_ID, cancel: cancelTravel } as unknown as Animation,
      { id: 'other-anim', cancel: cancelOther } as unknown as Animation,
    ]);
    cancelLiveTravelAnimations(fakeRoot);
    expect(cancelTravel).toHaveBeenCalledTimes(1);
    expect(cancelOther).not.toHaveBeenCalled();
    expect(card.getAttribute(LIVE_FLYING_ATTR)).toBeNull();
  });
});
