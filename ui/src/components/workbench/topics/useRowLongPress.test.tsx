/* @vitest-environment jsdom */

import { useState } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { FINGER_HELD_ATTRIBUTE, releaseFingerHold } from '@/lib/fingerHold';

import { closeActiveSwipe, useCardSwipe } from '../useCardSwipe';
import { LONG_PRESS_CLICK_GRACE_MS } from './longPressGuard';
import { TOPIC_LONG_PRESS_MS } from './topicMenuTypes';
import { useRowLongPress, type RowLongPressOptions, type RowLongPressSwipe } from './useRowLongPress';

function makeSwipe(overrides: Partial<RowLongPressSwipe> = {}): RowLongPressSwipe {
  return {
    open: false,
    dragging: false,
    isOpenNow: () => false,
    cancel: vi.fn(),
    ...overrides,
  };
}

function Harness({
  options,
  onRowClick = vi.fn(),
  onContextMenuAction = vi.fn(),
  onSheetAction = vi.fn(),
  showSheet = false,
}: {
  options: RowLongPressOptions;
  onRowClick?: () => void;
  onContextMenuAction?: () => void;
  onSheetAction?: () => void;
  showSheet?: boolean;
}) {
  const longPress = useRowLongPress(options);
  return (
    <div data-testid="scroll-box">
      <div data-testid="selectable">Some selectable text on the page</div>
      <button
        type="button"
        data-testid="row"
        {...longPress.handlers}
        onClick={(event) => {
          if (longPress.consumeClick(event)) return;
          onRowClick();
        }}
        onContextMenu={(event) => {
          event.preventDefault();
          if (longPress.shouldIgnoreContextMenu()) return;
          onContextMenuAction();
        }}
      >
        Row
      </button>
      {showSheet && (
        <button type="button" data-testid="sheet-btn" onClick={onSheetAction}>
          Pin
        </button>
      )}
    </div>
  );
}

describe('useRowLongPress', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    closeActiveSwipe();
    releaseFingerHold();
  });

  afterEach(() => {
    closeActiveSwipe();
    releaseFingerHold();
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
    document.documentElement.removeAttribute(FINGER_HELD_ATTRIBUTE);
    window.getSelection?.()?.removeAllRanges?.();
  });

  it('guards selection with selectNothingWhileHeld until finger lift, and clears any active DOM selection on fire', () => {
    const onLongPress = vi.fn();
    render(<Harness options={{ onLongPress, pointer: 'touch' }} />);

    // Put a real DOM range into window.getSelection before the hold fires.
    const textNode = screen.getByTestId('selectable').firstChild!;
    const range = document.createRange();
    range.selectNodeContents(textNode);
    const selection = window.getSelection()!;
    selection.removeAllRanges();
    selection.addRange(range);
    expect(selection.rangeCount).toBe(1);

    const row = screen.getByTestId('row');
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 7, button: 0, clientX: 20, clientY: 20 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);

    // Must not fire 1ms early.
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS - 1);
    });
    expect(onLongPress).not.toHaveBeenCalled();

    // Fires at TOPIC_LONG_PRESS_MS, keeps finger-held guard until lift, and clears the DOM selection.
    act(() => {
      vi.advanceTimersByTime(1);
    });
    expect(onLongPress).toHaveBeenCalledTimes(1);
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    expect(window.getSelection()!.rangeCount).toBe(0);

    fireEvent.pointerUp(window, { pointerType: 'touch', pointerId: 7 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
  });

  it('cancels a pending hold on any window or nested container scroll (capture phase) and cleans up listener', () => {
    const onLongPress = vi.fn();
    render(<Harness options={{ onLongPress, pointer: 'touch' }} />);
    const row = screen.getByTestId('row');
    const scrollBox = screen.getByTestId('scroll-box');

    // Window scroll cancels hold.
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 1, button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    fireEvent.scroll(window);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).not.toHaveBeenCalled();

    // Nested scroll container (non-bubbling scroll caught in capture phase) also cancels hold.
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 2, button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    act(() => {
      scrollBox.dispatchEvent(new Event('scroll', { bubbles: false }));
    });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).not.toHaveBeenCalled();
  });

  it('swallows a synthetic lift click on a newly opened sibling control and disarms on unmount or after grace', () => {
    const onSheetAction = vi.fn();
    function SheetHarness() {
      const [open, setOpen] = useState(false);
      return (
        <Harness
          options={{ onLongPress: () => setOpen(true), pointer: 'touch' }}
          showSheet={open}
          onSheetAction={onSheetAction}
        />
      );
    }

    const view = render(<SheetHarness />);
    const row = screen.getByTestId('row');

    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 3, button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });

    // Synthetic click landing on a DIFFERENT element (newly mounted sheet button) is swallowed.
    const sheetBtn = screen.getByTestId('sheet-btn');
    fireEvent.click(sheetBtn);
    expect(onSheetAction).not.toHaveBeenCalled();

    // A deliberate press after that succeeds.
    fireEvent.pointerDown(sheetBtn, { pointerType: 'touch', pointerId: 4, button: 0 });
    fireEvent.click(sheetBtn);
    expect(onSheetAction).toHaveBeenCalledTimes(1);

    // Unmounting while swallow guard is still armed disarms it cleanly so outside clicks land immediately.
    const onOutside = vi.fn();
    const outside = document.createElement('button');
    outside.addEventListener('click', onOutside);
    document.body.appendChild(outside);
    try {
      view.unmount();
      const view2 = render(<Harness options={{ onLongPress: vi.fn(), pointer: 'touch' }} />);
      fireEvent.pointerDown(screen.getByTestId('row'), {
        pointerType: 'touch',
        pointerId: 5,
        button: 0,
        clientX: 20,
        clientY: 20,
      });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      view2.unmount();

      fireEvent.click(outside);
      expect(onOutside).toHaveBeenCalledTimes(1);
    } finally {
      outside.remove();
    }
  });

  it('respects the 8 px travel tolerance and pointerup/pointercancel', () => {
    const onLongPress = vi.fn();
    render(<Harness options={{ onLongPress, pointer: 'touch' }} />);
    const row = screen.getByTestId('row');

    // <= 8 px tremble (hypot(5, 5) ≈ 7.07 <= 8) still fires.
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 1, button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerMove(row, { pointerType: 'touch', pointerId: 1, clientX: 25, clientY: 25 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).toHaveBeenCalledTimes(1);

    // > 8 px drag cancels.
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 2, button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerMove(row, { pointerType: 'touch', pointerId: 2, clientX: 29, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).toHaveBeenCalledTimes(1);

    // pointerup and pointercancel before 480 ms cancel.
    for (const endType of ['pointerUp', 'pointerCancel'] as const) {
      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 3, button: 0, clientX: 20, clientY: 20 });
      act(() => {
        vi.advanceTimersByTime(200);
      });
      fireEvent[endType](row, { pointerType: 'touch', pointerId: 3 });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(onLongPress).toHaveBeenCalledTimes(1);
    }
  });

  it('filters pointers: touch mode ignores mouse (but allows coarse non-mouse), any mode accepts primary mouse and ignores button 2', () => {
    const onLongPress = vi.fn();
    const view = render(<Harness options={{ onLongPress, pointer: 'touch' }} />);
    const row = screen.getByTestId('row');

    // touch mode ignores mouse.
    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).not.toHaveBeenCalled();

    // touch mode accepts non-mouse pointer on coarse device (e.g. pointerType: '').
    const origMatchMedia = window.matchMedia;
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: query === '(pointer: coarse)',
      media: query,
      onchange: null,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    }));
    try {
      fireEvent.pointerDown(row, { pointerType: '', button: 0, clientX: 20, clientY: 20 });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(onLongPress).toHaveBeenCalledTimes(1);
    } finally {
      window.matchMedia = origMatchMedia;
    }

    // any mode accepts mouse primary button (without setting data-finger-held) and ignores button 2.
    view.rerender(<Harness options={{ onLongPress, pointer: 'any' }} />);
    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 2, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).toHaveBeenCalledTimes(1);

    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).toHaveBeenCalledTimes(2);
  });

  it('resets longPressFired at EVERY pointerdown before any early return (mouse, disabled, or open swipe)', () => {
    const onLongPress = vi.fn();
    const onRowClick = vi.fn();
    const onContextMenuAction = vi.fn();
    const view = render(
      <Harness
        options={{ onLongPress, pointer: 'touch', enabled: true }}
        onRowClick={onRowClick}
        onContextMenuAction={onContextMenuAction}
      />,
    );
    const row = screen.getByTestId('row');

    const triggerTouchHold = (waitGrace = false) => {
      const ctxBefore = onContextMenuAction.mock.calls.length;
      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 10, button: 0, clientX: 20, clientY: 20 });
      // While timer is pending, contextmenu is suppressed.
      fireEvent.contextMenu(row);
      expect(onContextMenuAction).toHaveBeenCalledTimes(ctxBefore);
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      // Right after firing (while still holding), contextmenu is still suppressed.
      fireEvent.contextMenu(row);
      expect(onContextMenuAction).toHaveBeenCalledTimes(ctxBefore);
      if (waitGrace) {
        // Lift and wait out the window click-swallow grace so only local longPressFired remains.
        fireEvent.pointerUp(window, { pointerType: 'touch', pointerId: 10 });
        act(() => {
          vi.advanceTimersByTime(LONG_PRESS_CLICK_GRACE_MS);
        });
      }
    };

    // 1. Subsequent mouse right-click / click resets the hold markers even though touch mode returns early.
    triggerTouchHold(false);
    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 2, clientX: 20, clientY: 20 });
    fireEvent.contextMenu(row);
    expect(onContextMenuAction).toHaveBeenCalledTimes(1);

    triggerTouchHold(true);
    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    fireEvent.click(row);
    expect(onRowClick).toHaveBeenCalledTimes(1);

    // 2. Subsequent pointerdown while enabled=false still resets longPressFired so clicks are not lost.
    triggerTouchHold(true);
    view.rerender(
      <Harness
        options={{ onLongPress, pointer: 'touch', enabled: false }}
        onRowClick={onRowClick}
        onContextMenuAction={onContextMenuAction}
      />,
    );
    fireEvent.pointerDown(row, { pointerType: 'mouse', button: 0, clientX: 20, clientY: 20 });
    fireEvent.click(row);
    expect(onRowClick).toHaveBeenCalledTimes(2);

    // 3. Subsequent pointerdown while swipe.isOpenNow() is true still resets markers (and starts no hold).
    view.rerender(
      <Harness
        options={{ onLongPress, pointer: 'touch', enabled: true }}
        onRowClick={onRowClick}
        onContextMenuAction={onContextMenuAction}
      />,
    );
    triggerTouchHold(false);
    const holdsBeforeOpenSwipe = onLongPress.mock.calls.length;
    const openSwipe = makeSwipe({ isOpenNow: () => true });
    view.rerender(
      <Harness
        options={{ onLongPress, pointer: 'touch', enabled: true, swipe: openSwipe }}
        onRowClick={onRowClick}
        onContextMenuAction={onContextMenuAction}
      />,
    );
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 11, isPrimary: true, button: 0, clientX: 20, clientY: 20 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
    fireEvent.contextMenu(row);
    expect(onContextMenuAction).toHaveBeenCalledTimes(2);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPress).toHaveBeenCalledTimes(holdsBeforeOpenSwipe);

    // 4. Trailing contextmenu suppression expires on keydown (e.g. Escape / Shift+F10) and after lift grace,
    //    so keyboard context-menu requests work without another pointerdown.
    view.rerender(
      <Harness
        options={{ onLongPress, pointer: 'touch', enabled: true }}
        onRowClick={onRowClick}
        onContextMenuAction={onContextMenuAction}
      />,
    );
    triggerTouchHold(false);
    fireEvent.keyDown(window, { key: 'Escape' });
    fireEvent.contextMenu(row);
    expect(onContextMenuAction).toHaveBeenCalledTimes(3);

    triggerTouchHold(true);
    fireEvent.contextMenu(row);
    expect(onContextMenuAction).toHaveBeenCalledTimes(4);
  });

  it('cancels on swipe dragging/open/disabled mid-hold, blocks hold on swipe-dismiss tap, and reads newest onLongPress and swipe on fire', () => {
    const onLongPressA = vi.fn();
    const onLongPressB = vi.fn();
    const swipeA = makeSwipe();
    const swipeB = makeSwipe();

    // 1. Re-rendering during the 480ms hold calls the NEWEST onLongPress and NEWEST swipe.cancel.
    const view = render(<Harness options={{ onLongPress: onLongPressA, pointer: 'touch', swipe: swipeA }} />);
    const row = screen.getByTestId('row');
    fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 20, button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    view.rerender(<Harness options={{ onLongPress: onLongPressB, pointer: 'touch', swipe: swipeB }} />);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onLongPressA).not.toHaveBeenCalled();
    expect(swipeA.cancel).not.toHaveBeenCalled();
    expect(onLongPressB).toHaveBeenCalledTimes(1);
    expect(swipeB.cancel).toHaveBeenCalledTimes(1);

    // 2. swipe.dragging, swipe.open, or enabled=false mid-hold cancels pending hold.
    for (const next of [
      { swipe: makeSwipe({ dragging: true }), enabled: true },
      { swipe: makeSwipe({ open: true }), enabled: true },
      { swipe: makeSwipe(), enabled: false },
    ]) {
      view.rerender(<Harness options={{ onLongPress: onLongPressB, pointer: 'touch', swipe: makeSwipe(), enabled: true }} />);
      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 21, button: 0, clientX: 20, clientY: 20 });
      act(() => {
        vi.advanceTimersByTime(200);
      });
      view.rerender(<Harness options={{ onLongPress: onLongPressB, pointer: 'touch', ...next }} />);
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(onLongPressB).toHaveBeenCalledTimes(1);
    }
    view.unmount();

    // 3. A tap on another row that closes an open swipe starts no hold and sets no data-finger-held.
    const onOtherLongPress = vi.fn();
    function TwoRows() {
      const swipe1 = useCardSwipe({ end: { mode: 'open', width: 78 } });
      const { row: row1, actionRef: action1, sliderRef: slider1 } = swipe1;
      const swipe2 = useCardSwipe({ end: { mode: 'open', width: 78 } });
      const { row: row2, actionRef: action2, sliderRef: slider2 } = swipe2;
      const lp2 = useRowLongPress({ onLongPress: onOtherLongPress, pointer: 'touch', swipe: swipe2 });
      return (
        <div>
          <div data-testid="row-a" {...row1}>
            <div ref={action1} />
            <div ref={slider1} data-topic="a">Row A</div>
          </div>
          <div data-testid="row-b" {...row2}>
            <div ref={action2} />
            <div ref={slider2} data-topic="b" {...lp2.handlers}>Row B</div>
          </div>
        </div>
      );
    }
    render(<TwoRows />);
    const rowA = screen.getByTestId('row-a');
    vi.spyOn(rowA, 'getBoundingClientRect').mockReturnValue({ width: 320, height: 54 } as DOMRect);

    // Open row A via left swipe.
    const dispatch = (target: EventTarget, type: string, x: number, at: number, pointerId: number) => {
      const ev = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperties(ev, {
        pointerId: { value: pointerId },
        pointerType: { value: 'touch' },
        isPrimary: { value: true },
        button: { value: 0 },
        clientX: { value: x },
        clientY: { value: 100 },
        timeStamp: { value: at },
      });
      act(() => {
        target.dispatchEvent(ev);
      });
    };
    dispatch(rowA, 'pointerdown', 260, 0, 30);
    dispatch(rowA, 'pointermove', 248, 16, 30);
    dispatch(rowA, 'pointermove', 190, 32, 30);
    dispatch(rowA, 'pointerup', 190, 532, 30);

    // Now press row B while row A is open -> closes A, sets no finger-held, starts no hold on B.
    const rowBTopic = document.querySelector<HTMLElement>('[data-topic="b"]')!;
    dispatch(rowBTopic, 'pointerdown', 120, 600, 31);
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS + 50);
    });
    expect(onOtherLongPress).not.toHaveBeenCalled();
  });
});
