/* @vitest-environment jsdom */

import { act, cleanup, render } from '@testing-library/react';
import { useRef } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useKeepComposerAboveKeyboard } from './nativeKeyboard';

class FakeViewport extends EventTarget {
  height = 956;
  width = 440;
  offsetTop = 0;
  offsetLeft = 0;
  pageTop = 0;
  pageLeft = 0;
  scale = 1;
}

const mockRect = (top: number, bottom: number, width = 440): DOMRect => ({
  x: 0,
  y: top,
  top,
  bottom,
  left: 0,
  right: width,
  width,
  height: bottom - top,
  toJSON: () => ({}),
});

let viewport: FakeViewport;
let mobileMatches = true;
let reducedMotionMatches = false;

beforeEach(() => {
  vi.useFakeTimers();
  viewport = new FakeViewport();
  mobileMatches = true;
  reducedMotionMatches = false;
  Object.defineProperty(window, 'visualViewport', { configurable: true, value: viewport });
  Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: 5 });
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => ({
      matches: query.includes('reduced-motion') ? reducedMotionMatches : mobileMatches,
      addEventListener: () => undefined,
      removeEventListener: () => undefined,
    }),
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  Reflect.deleteProperty(window, 'avibeNative');
  Reflect.deleteProperty(window, 'visualViewport');
  Reflect.deleteProperty(navigator, 'maxTouchPoints');
  Reflect.deleteProperty(window, 'matchMedia');
});

function ScrollableComposerHarness({
  withTabBar = false,
  insideFixed = false,
}: {
  withTabBar?: boolean;
  insideFixed?: boolean;
}) {
  const composerRef = useRef<HTMLDivElement | null>(null);
  useKeepComposerAboveKeyboard(composerRef);

  if (insideFixed) {
    return (
      <div data-testid="fixed-surface" style={{ position: 'fixed', inset: 0 }}>
        <div ref={composerRef} data-testid="composer">
          <div contentEditable suppressContentEditableWarning data-testid="input" />
        </div>
      </div>
    );
  }

  return (
    <>
      <main data-testid="scroll-container" style={{ overflowY: 'auto' }}>
        <div ref={composerRef} data-testid="composer">
          <textarea data-testid="input" />
        </div>
      </main>
      {withTabBar && <nav data-mobile-tab-bar data-testid="tab-bar" />}
    </>
  );
}

describe('useKeepComposerAboveKeyboard', () => {
  it('scrolls the ancestor container on direct focus and viewport shrink (native WKWebView)', () => {
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      value: {
        contract: 1,
        platform: 'ios',
        shellVersion: '85.1',
        capabilities: { keyboardResizesViewport: 1 },
        call: vi.fn(async () => null),
        on: vi.fn(() => () => undefined),
      },
    });
    const { getByTestId } = render(<ScrollableComposerHarness />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    main.getBoundingClientRect = () => mockRect(44, 609);
    // Composer bottom (643) extends 34px below the 609px shrunk WebView.
    composer.getBoundingClientRect = () => mockRect(549, 643);

    act(() => {
      input.focus();
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });

    // Desired bottom is 609 - 8 = 601 -> delta = 643 - 601 = 42px.
    expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 42 }));
  });

  it('adds temporary bottom scroll padding for mobile Safari keyboard overlap and restores it on blur', () => {
    const { getByTestId } = render(<ScrollableComposerHarness />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    // Safari keeps layout container at 956px while visualViewport shrinks to 609px.
    main.getBoundingClientRect = () => mockRect(44, 956);
    composer.getBoundingClientRect = () => mockRect(549, 643);

    act(() => {
      input.focus();
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });

    // Keyboard overlap = 956 - 609 = 347px -> paddingBottom = 347 + 8 = 355px.
    expect(main.style.paddingBottom).toBe('355px');
    expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 42 }));

    act(() => {
      input.blur();
      vi.advanceTimersByTime(150);
    });
    expect(main.style.paddingBottom).toBe('');
  });

  it('handles Safari visualViewport pan (offsetTop > 0) and clears inline padding on unmount while focused', () => {
    const { getByTestId, unmount } = render(<ScrollableComposerHarness />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    main.getBoundingClientRect = () => mockRect(44, 956);
    // Visible band is [80, 689]; composer bottom (720) extends past desiredBottom (681).
    composer.getBoundingClientRect = () => mockRect(626, 720);

    act(() => {
      input.focus();
      viewport.offsetTop = 80;
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });

    // Keyboard overlap = 956 - (80 + 609) = 267px -> paddingBottom = 267 + 8 = 275px.
    expect(main.style.paddingBottom).toBe('275px');
    // Delta = 720 - (689 - 8) = 39px.
    expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 39 }));

    // Unmounting while focused must still clear the temporary inline padding.
    unmount();
    expect(main.style.paddingBottom).toBe('');
  });

  it('does not call document scrollIntoView without a scroll container outside the native shell', () => {
    function BareComposer() {
      const composerRef = useRef<HTMLDivElement | null>(null);
      useKeepComposerAboveKeyboard(composerRef);
      return (
        <div ref={composerRef} data-testid="composer">
          <textarea data-testid="input" />
        </div>
      );
    }
    const { getByTestId } = render(<BareComposer />);
    const composer = getByTestId('composer');
    const input = getByTestId('input');
    const scrollIntoView = vi.fn();
    composer.scrollIntoView = scrollIntoView;
    composer.getBoundingClientRect = () => mockRect(520, 640);

    act(() => {
      input.focus();
      viewport.height = 500;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(200);
    });

    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('clears a visible fixed mobile tab bar in mobile browser resize mode', () => {
    const { getByTestId } = render(<ScrollableComposerHarness withTabBar />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const tabBar = getByTestId('tab-bar');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    main.getBoundingClientRect = () => mockRect(44, 609);
    composer.getBoundingClientRect = () => mockRect(520, 614);
    tabBar.getBoundingClientRect = () => mockRect(529, 609);

    act(() => {
      input.focus();
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });

    // Safe bottom = tabBar.top (529) - 16 = 513 -> delta = 614 - 513 = 101px.
    expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 101 }));
  });

  it('bounds downward scroll so the top of a tall composer is never pushed above the visible area', () => {
    const { getByTestId } = render(<ScrollableComposerHarness />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    main.getBoundingClientRect = () => mockRect(44, 240);
    // Composer is 220px tall (top: 64, bottom: 284) in a 196px scroll area.
    composer.getBoundingClientRect = () => mockRect(64, 284);

    act(() => {
      input.focus();
      viewport.height = 240;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });

    // Max downward scroll without clipping top (64 -> 44) is 20px.
    expect(scrollTo).toHaveBeenCalledWith(expect.objectContaining({ top: 20 }));
  });

  it('is a no-op on non-touch desktop viewports', () => {
    Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: 0 });
    mobileMatches = false;
    const { getByTestId } = render(<ScrollableComposerHarness />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');

    const scrollTo = vi.fn();
    main.scrollTo = scrollTo;
    main.getBoundingClientRect = () => mockRect(44, 600);
    composer.getBoundingClientRect = () => mockRect(520, 640);

    act(() => {
      input.focus();
      viewport.height = 500;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(200);
    });

    expect(scrollTo).not.toHaveBeenCalled();
    expect(main.style.paddingBottom).toBe('');
  });

  it('does not call scrollIntoView when the composer lives inside a non-scrolling fixed surface', () => {
    const scrollIntoView = vi.fn();
    const { getByTestId } = render(<ScrollableComposerHarness insideFixed />);
    const composer = getByTestId('composer');
    const input = getByTestId('input');
    composer.scrollIntoView = scrollIntoView;
    composer.getBoundingClientRect = () => mockRect(520, 640);
    Object.defineProperty(input, 'isContentEditable', { configurable: true, value: true });

    act(() => {
      input.focus();
      viewport.height = 500;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(200);
    });

    expect(scrollIntoView).not.toHaveBeenCalled();
  });

  it('keeps Safari scroll padding intact while pressing or focusing a button inside the composer', () => {
    const ComposerWithAction = () => {
      const ref = useRef<HTMLDivElement | null>(null);
      useKeepComposerAboveKeyboard(ref);
      return (
        <main data-testid="scroll-container" style={{ overflowY: 'auto' }}>
          <div ref={ref} data-testid="composer">
            <textarea data-testid="input" />
            <button type="button" data-testid="send">Send</button>
          </div>
        </main>
      );
    };

    const { getByTestId } = render(<ComposerWithAction />);
    const main = getByTestId('scroll-container');
    const composer = getByTestId('composer');
    const input = getByTestId('input');
    const send = getByTestId('send');

    main.scrollTo = vi.fn();
    main.getBoundingClientRect = () => mockRect(44, 956);
    composer.getBoundingClientRect = () => mockRect(540, 660);

    act(() => {
      input.focus();
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });
    expect(main.style.paddingBottom).toBe('355px');

    // Simulate WebKit tap on Send: pointerdown inside composer, then blur with null relatedTarget.
    act(() => {
      send.dispatchEvent(new Event('pointerdown', { bubbles: true }));
      input.blur();
      vi.advanceTimersByTime(150);
    });
    expect(main.style.paddingBottom).toBe('355px');

    // Focus moving onto the Send button itself also preserves padding while keyboard is open.
    act(() => {
      send.focus();
      window.dispatchEvent(new Event('pointerup'));
      vi.advanceTimersByTime(150);
    });
    expect(main.style.paddingBottom).toBe('355px');

    // If Safari closes the keyboard while focus stays on an in-composer button
    // (e.g. voice finish), the expanded viewport releases the temporary bottom padding.
    act(() => {
      viewport.height = 956;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });
    expect(main.style.paddingBottom).toBe('');

    // Re-open keyboard on textarea, focus Send, then blur outside composer -> padding clears too.
    act(() => {
      input.focus();
      viewport.height = 609;
      viewport.dispatchEvent(new Event('resize'));
      vi.advanceTimersByTime(160);
    });
    expect(main.style.paddingBottom).toBe('355px');

    act(() => {
      send.focus();
      send.blur();
      vi.advanceTimersByTime(150);
    });
    expect(main.style.paddingBottom).toBe('');
  });
});
