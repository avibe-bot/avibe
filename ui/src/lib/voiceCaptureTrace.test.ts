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

  it('aggregates plain clicks under holdTapsBySurface, flushes once on trace finish, and does not emit per click', () => {
    notePageHoldTap({ durationMs: 49, opened: false, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 50, opened: false, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 80, opened: false, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 100, opened: true, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    notePageHoldTap({ durationMs: 120, opened: true, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });

    // No per-click telemetry flood.
    expect(telemetry.emit).not.toHaveBeenCalled();

    const trace = new VoiceCaptureTrace('hold');
    trace.holdSurface('composer');
    trace.holdStart(100, 'status');

    const expectedSummary = {
      holdTaps: 5,
      holdTapsOpen: 2,
      holdTapsW50: 4,
      holdTapsW80: 3,
      holdTapsW100: 2,
      holdTapsW120: 1,
      holdTapsMedianMs: 80,
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
    };

    // toEvent() is non-destructive; repeated reads see the same pending batch until finish().
    const preview = trace.toEvent('sent');
    expect(preview).toMatchObject({
      holdSurface: 'composer',
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
      holdTapsBySurface: { composer: expectedSummary },
    });
    expect(preview).not.toHaveProperty('holdTaps');

    trace.finish('sent');
    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    const first = telemetry.emit.mock.calls[0]![0];
    expect(first).toMatchObject({
      event: 'capture_trace',
      holdSurface: 'composer',
      holdStartThresholdMs: 100,
      holdStartSource: 'status',
      holdTapsBySurface: { composer: expectedSummary },
    });
    expect(first).not.toHaveProperty('holdTaps');

    // Flushed: a second trace with no new clicks omits holdTapsBySurface while keeping its own threshold.
    const next = new VoiceCaptureTrace('hold');
    next.holdSurface('composer');
    next.holdStart(50, 'default');
    next.finish('sent');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second.holdSurface).toBe('composer');
    expect(second.holdStartThresholdMs).toBe(50);
    expect(second.holdStartSource).toBe('default');
    expect(second).not.toHaveProperty('holdTapsBySurface');
  });

  it('computes rounded integer median for even click counts, preserves 0 ms status threshold, and never infers holdSurface on non-hold traces', () => {
    notePageHoldTap({ durationMs: 60, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 61, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 110, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 0, source: 'status' } });
    notePageHoldTap({ durationMs: 40, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 0, source: 'status' } });

    // A non-hold trace (e.g. tap-to-talk) flushes buffered clicks under holdTapsBySurface without
    // claiming holdSurface or a press threshold of its own.
    const tapTrace = new VoiceCaptureTrace('tap');
    tapTrace.finish('success');
    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    const first = telemetry.emit.mock.calls[0]![0];
    expect(first).toMatchObject({
      entry: 'tap',
      holdTapsBySurface: {
        bot_avatar: {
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
        },
      },
    });
    expect(first).not.toHaveProperty('holdSurface');
    expect(first).not.toHaveProperty('holdStartThresholdMs');
    expect(first).not.toHaveProperty('holdStartSource');
    expect(first).not.toHaveProperty('holdTaps');

    // A tap trace with no buffered clicks omits holdTapsBySurface as well.
    const emptyTap = new VoiceCaptureTrace('tap');
    emptyTap.finish('success');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second).not.toHaveProperty('holdTapsBySurface');
    expect(second).not.toHaveProperty('holdSurface');
    expect(second).not.toHaveProperty('holdStartThresholdMs');
    expect(second).not.toHaveProperty('holdStartSource');
  });

  it('keeps each click in exactly one surface bucket across composer and bot_avatar flushes', () => {
    notePageHoldTap({ durationMs: 60, opened: false, holdSurface: 'composer', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 110, opened: false, holdSurface: 'composer', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 90, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 190, opened: true, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });
    notePageHoldTap({ durationMs: 130, opened: false, holdSurface: 'bot_avatar', holdStart: { ms: 180, source: 'mouse_status' } });

    expect(telemetry.emit).not.toHaveBeenCalled();

    const composerHold = new VoiceCaptureTrace('hold');
    composerHold.holdSurface('composer');
    composerHold.holdStart(180, 'mouse_status');
    composerHold.finish('sent');

    expect(telemetry.emit).toHaveBeenCalledTimes(1);
    const flushed = telemetry.emit.mock.calls[0]![0];
    expect(flushed).toMatchObject({
      holdSurface: 'composer',
      holdStartThresholdMs: 180,
      holdStartSource: 'mouse_status',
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
    expect(flushed).not.toHaveProperty('holdTaps');

    // Both surfaces were drained; the next hold with no clicks emits no click fields.
    const clean = new VoiceCaptureTrace('hold');
    clean.holdSurface('bot_avatar');
    clean.holdStart(180, 'mouse_status');
    clean.finish('sent');
    const second = telemetry.emit.mock.calls[1]![0];
    expect(second.holdSurface).toBe('bot_avatar');
    expect(second).not.toHaveProperty('holdTapsBySurface');
    expect(second).not.toHaveProperty('holdTaps');
  });

  it('keeps exact counters while bounding median samples across large click volumes', () => {
    for (let i = 0; i < 600; i += 1) {
      notePageHoldTap({ durationMs: i < 100 ? 30 : 90, opened: false, holdSurface: 'composer', holdStart: { ms: 100, source: 'status' } });
    }

    const trace = new VoiceCaptureTrace('hold');
    trace.holdSurface('composer');
    trace.holdStart(100, 'status');
    trace.finish('sent');

    expect(telemetry.emit.mock.calls[0]![0]).toMatchObject({
      holdSurface: 'composer',
      holdTapsBySurface: {
        composer: {
          holdTaps: 600,
          holdTapsOpen: 0,
          holdTapsW50: 500,
          holdTapsW80: 500,
          holdTapsW100: 0,
          holdTapsW120: 0,
          holdTapsMedianMs: 90,
        },
      },
    });
  });
});
