/* @vitest-environment jsdom */

import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { useMinute } from './useMinute';

afterEach(() => {
  vi.useRealTimers();
  cleanup();
  Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
});

describe('useMinute', () => {
  it('pauses while the document is hidden and catches up immediately when visible again', () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-10T10:00:00Z'));
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });

    const { result, unmount } = renderHook(() => useMinute());
    const initial = result.current;

    act(() => {
      vi.advanceTimersByTime(60_000);
    });
    expect(result.current).toBe(initial + 1);

    // Hide the document — timers must stop waking while hidden.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
      vi.advanceTimersByTime(120_000);
    });
    expect(result.current).toBe(initial + 1);

    // Returning to visible immediately catches up to the current minute.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(result.current).toBe(initial + 3);
    unmount();
  });
});
