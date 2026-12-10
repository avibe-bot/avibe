// @vitest-environment jsdom
// Helpers of the motion tokens (docs/plans/web-ui-motion.md §4).
import { createElement } from 'react';
import { act, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { curveOf, MotionPreferenceContext, timeToProgress, useDisclosure, useMotionPreference, useReducedMotion } from './motion';

describe('timeToProgress', () => {
  it('finds when an accelerating exit has faded a copy to 30% and to 10%', () => {
    // `--motion-ease-exit` on `instant`: slow at first, so the copy is still above 30% at 70 ms.
    const exit = { duration: 100, easing: 'cubic-bezier(0.4, 0, 1, 1)' };
    expect(timeToProgress(exit, 0.7)).toBeGreaterThan(78);
    expect(timeToProgress(exit, 0.7)).toBeLessThan(82);
    expect(timeToProgress(exit, 0.9)).toBeGreaterThan(90);
    expect(timeToProgress(exit, 0.9)).toBeLessThan(95);
  });

  it('is early on a decelerating curve, and proportional on any other easing', () => {
    expect(timeToProgress({ duration: 200, easing: 'cubic-bezier(0.22, 1, 0.36, 1)' }, 0.7)).toBeLessThan(50);
    expect(timeToProgress({ duration: 200, easing: 'linear' }, 0.7)).toBe(140);
    expect(timeToProgress({ duration: 200, easing: 'ease-out' }, 0.5)).toBe(100);
  });
});

describe('curveOf', () => {
  it('follows a cubic-bezier from 0 to 1, and agrees with timeToProgress', () => {
    const move = 'cubic-bezier(0.32, 0.72, 0, 1)';
    const curve = curveOf(move);
    expect(curve(0)).toBe(0);
    expect(curve(1)).toBe(1);
    const samples = Array.from({ length: 21 }, (_, index) => curve(index / 20));
    samples.forEach((value, index) => { if (index > 0) expect(value).toBeGreaterThanOrEqual(samples[index - 1]); });
    // Decelerating: well past half way at half the time.
    expect(curve(0.5)).toBeGreaterThan(0.8);
    expect(curve(timeToProgress({ duration: 1, easing: move }, 0.6))).toBeCloseTo(0.6, 3);
  });

  it('counts any other easing as linear, clamped', () => {
    expect(curveOf('linear')(0.3)).toBeCloseTo(0.3);
    expect(curveOf('ease-out')(1.4)).toBe(1);
    expect(curveOf('ease-out')(-0.2)).toBe(0);
  });
});

describe('useDisclosure', () => {
  afterEach(() => {
    document.documentElement.style.removeProperty('--motion-disclose-close-duration');
    vi.useRealTimers();
  });

  it('keeps what closes for `--motion-disclose-close-duration`, closing, then lets it go', () => {
    vi.useFakeTimers();
    document.documentElement.style.setProperty('--motion-disclose-close-duration', '100ms');
    const { result, rerender } = renderHook(({ open }) => useDisclosure(open), { initialProps: { open: true } });
    expect(result.current).toEqual({ present: true, closing: false, closed: false });
    rerender({ open: false });
    expect(result.current).toEqual({ present: true, closing: true, closed: false });
    act(() => { vi.advanceTimersByTime(99); });
    expect(result.current.present).toBe(true);
    act(() => { vi.advanceTimersByTime(1); });
    // Gone, and what stands for it closed comes in until it opens again.
    expect(result.current).toEqual({ present: false, closing: false, closed: true });
    // Opened again while closing, it is simply open.
    rerender({ open: true });
    rerender({ open: false });
    rerender({ open: true });
    expect(result.current).toEqual({ present: true, closing: false, closed: false });
  });

  it('lets go at once where there is no token to time it by', () => {
    const { result, rerender } = renderHook(({ open }) => useDisclosure(open), { initialProps: { open: true } });
    rerender({ open: false });
    expect(result.current).toEqual({ present: false, closing: false, closed: false });
  });
});

describe('useReducedMotion and useMotionPreference', () => {
  const originalMatchMedia = window.matchMedia;

  afterEach(() => {
    window.matchMedia = originalMatchMedia;
  });

  it('tracks (prefers-reduced-motion: reduce) changes reactively and respects context override', () => {
    let matches = false;
    const listeners = new Set<() => void>();
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query === '(prefers-reduced-motion: reduce)' ? matches : false,
      media: query,
      addEventListener: (_event: string, cb: () => void) => listeners.add(cb),
      removeEventListener: (_event: string, cb: () => void) => listeners.delete(cb),
    })) as unknown as typeof window.matchMedia;

    const { result, unmount } = renderHook(() => useReducedMotion());
    expect(result.current).toBe(false);

    act(() => {
      matches = true;
      for (const listener of listeners) listener();
    });
    expect(result.current).toBe(true);

    const { result: forced, unmount: unmountForced } = renderHook(() => useMotionPreference(), {
      wrapper: ({ children }) => createElement(MotionPreferenceContext.Provider, { value: false }, children),
    });
    expect(forced.current.reduced).toBe(false);

    unmount();
    unmountForced();
    expect(listeners.size).toBe(0);
  });

  it('safely returns false when window.matchMedia returns undefined in partial jsdom mocks', () => {
    window.matchMedia = vi.fn(() => undefined) as unknown as typeof window.matchMedia;
    const { result } = renderHook(() => useReducedMotion());
    expect(result.current).toBe(false);
  });
});
