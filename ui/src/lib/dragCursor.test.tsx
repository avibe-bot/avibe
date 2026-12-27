// @vitest-environment jsdom
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  DRAGGING_ATTRIBUTE,
  beginWindowDrag,
  cancelActiveDndKitDrag,
  useWindowDragCursor,
} from './dragCursor';

afterEach(() => {
  cleanup();
  document.documentElement.removeAttribute(DRAGGING_ATTRIBUTE);
  vi.restoreAllMocks();
});

describe('window drag cursor attribute', () => {
  it('sets data-dragging on start and removes it on drop/cancel release', () => {
    const release = beginWindowDrag();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);
    release();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
    // Releasing twice is a safe no-op.
    release();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
  });

  it('removes data-dragging on unmount while dragging', () => {
    const { result, unmount } = renderHook(() => useWindowDragCursor());
    act(() => result.current.start());
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);
    unmount();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
  });

  it('removes data-dragging and notifies onLost when the window loses focus or pointer', () => {
    for (const trigger of [
      () => window.dispatchEvent(new Event('blur')),
      () => window.dispatchEvent(new Event('pointercancel')),
      () => window.dispatchEvent(new Event('touchcancel')),
      () => {
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
        document.dispatchEvent(new Event('visibilitychange'));
        Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
      },
    ]) {
      const onLost = vi.fn();
      const release = beginWindowDrag(onLost);
      expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);
      trigger();
      expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
      expect(onLost).toHaveBeenCalledTimes(1);
      release();
    }
  });

  it('keeps data-dragging until every active drag releases', () => {
    const first = beginWindowDrag();
    const second = beginWindowDrag();
    first();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(true);
    second();
    expect(document.documentElement.hasAttribute(DRAGGING_ATTRIBUTE)).toBe(false);
  });

  it('cancels dnd-kit sensors via window visibilitychange without firing document listeners', () => {
    const winListener = vi.fn();
    const docListener = vi.fn();
    window.addEventListener('visibilitychange', winListener);
    document.addEventListener('visibilitychange', docListener);
    try {
      cancelActiveDndKitDrag();
      expect(winListener).toHaveBeenCalledTimes(1);
      expect(docListener).not.toHaveBeenCalled();
    } finally {
      window.removeEventListener('visibilitychange', winListener);
      document.removeEventListener('visibilitychange', docListener);
    }
  });
});
