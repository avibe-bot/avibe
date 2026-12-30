// @vitest-environment jsdom
// Dragging a phone sheet (docs/plans/web-ui-motion.md M6) as its listeners see a finger: what a release
// does depends on how far and how fast the finger was going as it let go, and a drag survives its owner
// re-rendering. jsdom has no touch input, so the events carry their touches as plain properties.
import { useState, type ReactNode } from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { DRAG_HANDLE_HOLD, DRAGGING_ATTRIBUTE } from './dragCursor';
import { useSheetDrag } from './sheetDrag';

function Sheet({ onDismiss, enabled = true, children }: { onDismiss: () => void; enabled?: boolean; children?: ReactNode }) {
  const [node, setNode] = useState<HTMLDivElement | null>(null);
  useSheetDrag(node, { enabled, onDismiss });
  return <div ref={setNode} data-state="open"><h2>Every Bot</h2>{children}</div>;
}
let sheet: HTMLElement;

/** A touch event at `y`, `t` ms into the gesture. */
function touch(type: string, y: number, t: number, target: Element = screen.getByRole('heading')) {
  const event = new Event(type, { bubbles: true, cancelable: true });
  const point = { identifier: 1, clientX: 100, clientY: y };
  Object.defineProperties(event, {
    touches: { value: type === 'touchend' ? [] : [point] },
    changedTouches: { value: [point] },
    timeStamp: { value: t },
  });
  act(() => {
    target.dispatchEvent(event);
  });
}

function mount(onDismiss: () => void, children?: ReactNode) {
  const view = render(<Sheet onDismiss={onDismiss}>{children}</Sheet>);
  sheet = screen.getByRole('heading').parentElement!;
  vi.spyOn(sheet, 'getBoundingClientRect').mockReturnValue({ height: 600 } as DOMRect);
  return view;
}

afterEach(() => {
  cleanup();
  document.documentElement.removeAttribute(DRAGGING_ATTRIBUTE);
  vi.restoreAllMocks();
});

describe('dragging a phone sheet', () => {
  it('springs back when the finger stopped before letting go, however fast it moved first', () => {
    const onDismiss = vi.fn();
    mount(onDismiss);
    touch('touchstart', 100, 0);
    touch('touchmove', 110, 8);
    touch('touchmove', 150, 16);
    touch('touchmove', 180, 24);
    // Held still for half a second, 70 px down (under 30% of 600), then let go.
    touch('touchend', 180, 524);
    expect(onDismiss).not.toHaveBeenCalled();
    expect(sheet.style.translate).toBe('');
  });

  it('dismisses a flick that is still moving as it lets go', () => {
    const onDismiss = vi.fn();
    mount(onDismiss);
    touch('touchstart', 100, 0);
    touch('touchmove', 110, 8);
    touch('touchmove', 150, 16);
    touch('touchmove', 180, 24);
    touch('touchend', 180, 30);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('opens again at rest when it is reopened while still leaving from a drag', () => {
    const onDismiss = vi.fn();
    const view = mount(onDismiss);
    touch('touchstart', 100, 0);
    touch('touchmove', 110, 8);
    touch('touchmove', 400, 16);
    touch('touchend', 400, 20);
    expect(onDismiss).toHaveBeenCalledTimes(1);
    // Leaving: the closing animation starts where the finger let go.
    view.rerender(<Sheet onDismiss={onDismiss} enabled={false} />);
    expect(sheet.style.getPropertyValue('--sheet-drag')).toBe('290px');
    // Reopened on the same element before that ended.
    view.rerender(<Sheet onDismiss={onDismiss} enabled />);
    expect(sheet.style.translate).toBe('');
    expect(sheet.style.getPropertyValue('--sheet-drag')).toBe('');
    expect(sheet.style.getPropertyValue('--sheet-exit-duration')).toBe('');
  });

  it('keeps a drag going when its owner re-renders with a new close, and closes with the newest', () => {
    const first = vi.fn();
    const latest = vi.fn();
    const view = mount(first);
    touch('touchstart', 100, 0);
    touch('touchmove', 110, 16);
    touch('touchmove', 200, 200);
    view.rerender(<Sheet onDismiss={latest} />);
    touch('touchmove', 400, 400);
    expect(sheet.style.translate).toBe('0 290px');
    touch('touchend', 400, 410);
    expect(first).not.toHaveBeenCalled();
    expect(latest).toHaveBeenCalledTimes(1);
  });

  it('pulls the sheet when a finger moves immediately on a hold-to-drag handle, but yields once data-dragging activates', () => {
    const onDismiss = vi.fn();
    mount(
      onDismiss,
      <button type="button" data-drag-handle={DRAG_HANDLE_HOLD} style={{ cursor: 'grab', touchAction: 'manipulation' }}>
        Handle
      </button>,
    );
    const handle = screen.getByRole('button', { name: 'Handle' });

    // Finger rests until TouchSensor activates data-dragging, then drags down: sheet stays put.
    touch('touchstart', 100, 0, handle);
    document.documentElement.setAttribute(DRAGGING_ATTRIBUTE, '');
    touch('touchmove', 110, 320, handle);
    touch('touchmove', 400, 350, handle);
    expect(sheet.style.translate).toBe('');
    touch('touchend', 400, 360, handle);
    expect(onDismiss).not.toHaveBeenCalled();
    document.documentElement.removeAttribute(DRAGGING_ATTRIBUTE);

    // Finger moves down immediately before drag activates: sheet pulls and dismisses as today.
    touch('touchstart', 100, 500, handle);
    touch('touchmove', 110, 508, handle);
    touch('touchmove', 400, 516, handle);
    expect(sheet.style.translate).toBe('0 290px');
    touch('touchend', 400, 520, handle);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('recognizes a hold handle through its descendant ordinal and pre-activation active cursor', () => {
    const onDismiss = vi.fn();
    mount(
      onDismiss,
      <button type="button" data-drag-handle={DRAG_HANDLE_HOLD} style={{ cursor: 'grabbing', touchAction: 'manipulation' }}>
        <span data-testid="ordinal" style={{ cursor: 'grab' }}>1</span>
      </button>,
    );
    const ordinal = screen.getByTestId('ordinal');
    touch('touchstart', 100, 0, ordinal);
    touch('touchmove', 110, 8, ordinal);
    touch('touchmove', 400, 16, ordinal);
    expect(sheet.style.translate).toBe('0 290px');
    touch('touchend', 400, 20, ordinal);
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it('still blocks sheet pull on an immediate-drag grab handle', () => {
    const onDismiss = vi.fn();
    mount(
      onDismiss,
      <button type="button" style={{ cursor: 'grab' }}>
        Immediate grip
      </button>,
    );
    const grip = screen.getByRole('button', { name: 'Immediate grip' });
    touch('touchstart', 100, 0, grip);
    touch('touchmove', 110, 8, grip);
    touch('touchmove', 400, 16, grip);
    expect(sheet.style.translate).toBe('');
    touch('touchend', 400, 20, grip);
    expect(onDismiss).not.toHaveBeenCalled();
  });
});
