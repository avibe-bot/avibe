import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  createLettersGatheredRefresh,
  LETTERS_GATHER_INTERVAL_MS,
  LETTERS_GATHER_SETTLE_MS,
} from './lettersRefresh';

afterEach(() => {
  vi.useRealTimers();
});

describe('createLettersGatheredRefresh', () => {
  it('gathers a burst into one read, enforces at most one in 5s, and never loses a trailing event', () => {
    vi.useFakeTimers();
    const run = vi.fn();
    let hidden = false;

    const gather = createLettersGatheredRefresh(run, {
      intervalMs: LETTERS_GATHER_INTERVAL_MS,
      settleMs: LETTERS_GATHER_SETTLE_MS,
      isHidden: () => hidden,
      now: () => Date.now(),
    });

    // Rapid burst of 5 events settles into a single read after settleMs (250 ms).
    for (let i = 0; i < 5; i += 1) {
      gather.request();
      vi.advanceTimersByTime(30);
    }
    expect(run).toHaveBeenCalledTimes(0);
    vi.advanceTimersByTime(100);
    expect(run).toHaveBeenCalledTimes(1);

    // Further events right after that read wait for the full 5s interval,
    // and the trailing read still fires even if bursts keep arriving.
    vi.advanceTimersByTime(500);
    gather.request();
    vi.advanceTimersByTime(2_000);
    gather.request();
    vi.advanceTimersByTime(2_499);
    expect(run).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(1);
    expect(run).toHaveBeenCalledTimes(2);

    // Hidden suppresses scheduled and new reads; returning to visible runs one immediately.
    hidden = true;
    gather.request();
    vi.advanceTimersByTime(10_000);
    expect(run).toHaveBeenCalledTimes(2);

    hidden = false;
    gather.onVisible(true);
    expect(run).toHaveBeenCalledTimes(3);

    // Coming back to visible without prior events still performs one read when force=true.
    hidden = true;
    vi.advanceTimersByTime(2_000);
    hidden = false;
    gather.onVisible(true);
    expect(run).toHaveBeenCalledTimes(4);

    gather.dispose();
    gather.request();
    vi.advanceTimersByTime(10_000);
    expect(run).toHaveBeenCalledTimes(4);
  });

  it('respects noteDirectRun() so an event right after initial load waits the 5s window without being lost', () => {
    vi.useFakeTimers();
    const run = vi.fn();
    const gather = createLettersGatheredRefresh(run, {
      intervalMs: 5_000,
      settleMs: 250,
      isHidden: () => false,
      now: () => Date.now(),
    });

    gather.noteDirectRun();
    vi.advanceTimersByTime(100);
    gather.request();
    vi.advanceTimersByTime(4_899);
    expect(run).toHaveBeenCalledTimes(0);
    vi.advanceTimersByTime(1);
    expect(run).toHaveBeenCalledTimes(1);
    gather.dispose();
  });
});
