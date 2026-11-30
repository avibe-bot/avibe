/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const telemetry = vi.hoisted(() => ({ emit: vi.fn() }));
vi.mock('./voiceTelemetry', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./voiceTelemetry')>()),
  emitVoiceTelemetry: telemetry.emit,
}));

import { notePageHoldTap, VoiceCaptureTrace } from './voiceCaptureTrace';

// Drain any accumulated page clicks through the real flush boundary.
const drainClicks = () => {
  new VoiceCaptureTrace('hold').finish('cancelled');
  telemetry.emit.mockClear();
};

describe('voiceCaptureTrace page hold clicks and threshold', () => {
  beforeEach(() => {
    drainClicks();
  });

  afterEach(() => {
    drainClicks();
  });

  it('aggregates plain clicks with buckets and median, flushes once on trace finish, and does not emit per click', () => {
    notePageHoldTap({ durationMs: 49, opened: false, holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 50, opened: false, holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 80, opened: false, holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 100, opened: true, holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 120, opened: true, holdStart: { ms: 100, source: 'status' } });

    // No per-click telemetry flood.
    expect(telemetry.emit).not.toHaveBeenCalled();

    const trace = new VoiceCaptureTrace('hold');
    trace.holdStart(100, 'status');

    // toEvent() is non-destructive; repeated reads see the same pending batch until finish().
    const preview = trace.toEvent('sent');
    expect(preview).toMatchObject({
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
      holdTaps: 5,
      holdTapsOpen: 2,
      holdTapsW50: 4,
      holdTapsW80: 3,
      holdTapsW100: 2,
      holdTapsW120: 1,
      holdTapsMedianMs: 80,
    });

    trace.finish('sent');
    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      event: 'capture_trace',
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
      holdTaps: 5,
      holdTapsOpen: 2,
      holdTapsW50: 4,
      holdTapsW80: 3,
      holdTapsW100: 2,
      holdTapsW120: 1,
      holdTapsMedianMs: 80,
    });

    // Flushed: a second trace with no new clicks omits holdTaps* while keeping its own threshold.
    const next = new VoiceCaptureTrace('hold');
    next.holdStart(50, 'default');
    next.finish('sent');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second.holdStartThresholdMs).toBe(50);
    expect(second.holdStartSource).toBe('default');
    expect(second).not.toHaveProperty('holdTaps');
    expect(second).not.toHaveProperty('holdTapsOpen');
    expect(second).not.toHaveProperty('holdTapsW50');
    expect(second).not.toHaveProperty('holdTapsMedianMs');
  });

  it('computes rounded integer median for even click counts and preserves 0 ms status threshold', () => {
    notePageHoldTap({ durationMs: 60, opened: true, holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 61, opened: true, holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 110, opened: true, holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 40, opened: true, holdStart: { ms: 0, source: 'status' } });

    // A non-hold trace (e.g. tap-to-talk) flushes buffered clicks and carries their last threshold.
    const tapTrace = new VoiceCaptureTrace('tap');
    tapTrace.finish('success');
    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      entry: 'tap',
      holdStartThresholdMs: 0,
      holdStartSource: 'status',
      holdTaps: 4,
      holdTapsOpen: 4,
      holdTapsW50: 3,
      holdTapsW80: 1,
      holdTapsW100: 1,
      holdTapsW120: 0,
      // Sorted: [40, 60, 61, 110] -> round((60 + 61) / 2) = 61
      holdTapsMedianMs: 61,
    });

    // A tap trace with no buffered clicks omits both click counts and threshold fields.
    const emptyTap = new VoiceCaptureTrace('tap');
    emptyTap.finish('success');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second).not.toHaveProperty('holdTaps');
    expect(second).not.toHaveProperty('holdStartThresholdMs');
    expect(second).not.toHaveProperty('holdStartSource');
  });

  it('prefers the hold trace own applied threshold over an earlier click threshold', () => {
    notePageHoldTap({ durationMs: 70, opened: true, holdStart: { ms: 50, source: 'default' } });

    const holdTrace = new VoiceCaptureTrace('hold');
    holdTrace.holdStart(100, 'status');
    holdTrace.finish('sent');

    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
      holdTaps: 1,
      holdTapsOpen: 1,
      holdTapsW50: 1,
      holdTapsW80: 0,
      holdTapsMedianMs: 70,
    });
  });

  it('keeps exact counters while bounding median samples across large click volumes', () => {
    for (let i = 0; i < 600; i += 1) {
      notePageHoldTap({ durationMs: i < 100 ? 30 : 90, opened: false, holdStart: { ms: 100, source: 'status' } });
    }

    const trace = new VoiceCaptureTrace('hold');
    trace.holdStart(100, 'status');
    trace.finish('sent');

    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      holdTaps: 600,
      holdTapsOpen: 0,
      holdTapsW50: 500,
      holdTapsW80: 500,
      holdTapsW100: 0,
      holdTapsW120: 0,
      holdTapsMedianMs: 90,
    });
  });

  it('keeps composer and bot_avatar click stats separable and flushes all surfaces on the next trace', () => {
    notePageHoldTap({ durationMs: 60, opened: false, holdSurface: 'composer', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 110, opened: false, holdSurface: 'composer', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 90, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 190, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 130, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });

    expect(telemetry.emit).not.toHaveBeenCalled();

    // Flushing on a composer hold keeps top-level holdTaps pure composer while flushing bot_avatar too.
    const composerHold = new VoiceCaptureTrace('hold');
    composerHold.holdSurface('composer');
    composerHold.holdStart(180, 'mouse_status');
    composerHold.finish('sent');

    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      holdSurface: 'composer',
      holdStartThresholdMs: 180,
      holdStartSource: 'mouse_status',
      holdTaps: 2,
      holdTapsOpen: 0,
      holdTapsW50: 2,
      holdTapsW80: 1,
      holdTapsW100: 1,
      holdTapsW120: 0,
      holdTapsMedianMs: 85,
      holdTapsBySurface: {
        composer: {
          holdTaps: 2,
          holdTapsOpen: 0,
          holdTapsW50: 2,
          holdTapsW80: 1,
          holdTapsW100: 1,
          holdTapsW120: 0,
          holdTapsMedianMs: 85,
          holdStartThresholdMs: 180,
          holdStartSource: 'mouse_status',
        },
        bot_avatar: {
          holdTaps: 3,
          holdTapsOpen: 1,
          holdTapsW50: 3,
          holdTapsW80: 3,
          holdTapsW100: 2,
          holdTapsW120: 2,
          holdTapsMedianMs: 130,
          holdStartThresholdMs: 180,
          holdStartSource: 'mouse_status',
        },
      },
    });

    // Both surfaces were drained; the next hold with no clicks emits no click fields.
    const clean = new VoiceCaptureTrace('hold');
    clean.holdSurface('bot_avatar');
    clean.holdStart(180, 'mouse_status');
    clean.finish('sent');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second.holdSurface).toBe('bot_avatar');
    expect(second).not.toHaveProperty('holdTaps');
    expect(second).not.toHaveProperty('holdTapsBySurface');
  });

  it('on a non-hold trace, names the single surface when one clicked and avoids merging when multiple clicked', () => {
    notePageHoldTap({ durationMs: 75, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 150, source: 'mouse_status' } });
    new VoiceCaptureTrace('tap').finish('success');
    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      entry: 'tap',
      holdSurface: 'bot_avatar',
      holdStartThresholdMs: 150,
      holdStartSource: 'mouse_status',
      holdTaps: 1,
      holdTapsBySurface: {
        bot_avatar: { holdTaps: 1, holdTapsMedianMs: 75, holdStartThresholdMs: 150, holdStartSource: 'mouse_status' },
      },
    });

    notePageHoldTap({ durationMs: 60, opened: false, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 95, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 150, source: 'mouse_status' } });
    new VoiceCaptureTrace('tap').finish('success');
    const multi = telemetry.emit.mock.calls[1]![0];
    expect(multi).not.toHaveProperty('holdSurface');
    expect(multi).not.toHaveProperty('holdTaps');
    expect(multi.holdTapsBySurface).toMatchObject({
      composer: { holdTaps: 1, holdTapsMedianMs: 60, holdStartThresholdMs: 100, holdStartSource: 'status' },
      bot_avatar: { holdTaps: 1, holdTapsMedianMs: 95, holdStartThresholdMs: 150, holdStartSource: 'mouse_status' },
    });
  });
});
