/** @vitest-environment jsdom */
import { useState } from 'react';
import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';

import {
  WorkbenchSplitShell,
  type SplitAnchorTarget,
} from './WorkbenchSplitShell';
import { resetWorkbenchSplitScrollMemory } from './workbenchSplitScrollMemory';

function setScrollMetrics(el: HTMLElement, { clientHeight, scrollHeight, top = 0, left = 0, width = 400 }: {
  clientHeight: number;
  scrollHeight: number;
  top?: number;
  left?: number;
  width?: number;
}) {
  Object.defineProperty(el, 'clientHeight', { configurable: true, value: clientHeight });
  Object.defineProperty(el, 'scrollHeight', { configurable: true, value: scrollHeight });
  el.getBoundingClientRect = () => ({
    top,
    left,
    right: left + width,
    bottom: top + clientHeight,
    width,
    height: clientHeight,
    x: left,
    y: top,
    toJSON: () => ({}),
  });
}

describe('WorkbenchSplitShell', () => {
  afterEach(() => {
    cleanup();
    resetWorkbenchSplitScrollMemory();
  });

  it('resets detail scroll to top when selecting another item while preserving left list scroll', () => {
    function Harness() {
      const [detailKey, setDetailKey] = useState<string>('a');
      const [historyKey, setHistoryKey] = useState<string>('k1');
      return (
        <>
          <button
            type="button"
            data-testid="switch-b"
            onClick={() => {
              setDetailKey('b');
              setHistoryKey('k2');
            }}
          >
            B
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="equal"
            maxWidth="5xl"
            isSplit
            header={<h1>Contacts</h1>}
            list={<div>List</div>}
            detail={<div>Detail {detailKey}</div>}
            detailOpen
            historyKey={historyKey}
            isPop={false}
            detailKey={detailKey}
          />
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 1500 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });

    listEl.scrollTop = 320;
    detailEl.scrollTop = 410;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    fireEvent.click(getByTestId('switch-b'));

    expect(listEl.scrollTop).toBe(320);
    expect(detailEl.scrollTop).toBe(0);
  });

  it('restores BOTH list and detail scroll positions on Back and Forward (POP), even across unmount/remount', () => {
    function Harness() {
      const [route, setRoute] = useState<{ key: string; detail: string; isPop: boolean; mounted: boolean }>({
        key: 'k1',
        detail: 'a',
        isPop: false,
        mounted: true,
      });
      return (
        <>
          <button type="button" data-testid="go-b" onClick={() => setRoute({ key: 'k2', detail: 'b', isPop: false, mounted: true })}>
            Go B
          </button>
          <button type="button" data-testid="leave" onClick={() => setRoute({ key: 'chat', detail: 'none', isPop: false, mounted: false })}>
            Leave
          </button>
          <button type="button" data-testid="back-a" onClick={() => setRoute({ key: 'k1', detail: 'a', isPop: true, mounted: true })}>
            Back A
          </button>
          <button type="button" data-testid="fwd-b" onClick={() => setRoute({ key: 'k2', detail: 'b', isPop: true, mounted: true })}>
            Fwd B
          </button>
          {route.mounted ? (
            <WorkbenchSplitShell
              splitAt="md"
              columns="equal"
              maxWidth="5xl"
              isSplit
              header={<h1>Contacts</h1>}
              list={<div>List</div>}
              detail={<div>Detail {route.detail}</div>}
              detailOpen
              historyKey={route.key}
              isPop={route.isPop}
              detailKey={route.detail}
            />
          ) : null}
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    let listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    let detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 1500 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });

    // Scroll A to (280, 460)
    listEl.scrollTop = 280;
    detailEl.scrollTop = 460;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    // Push B -> list stays 280, detail resets to 0; then scroll B to (520, 190)
    fireEvent.click(getByTestId('go-b'));
    expect(listEl.scrollTop).toBe(280);
    expect(detailEl.scrollTop).toBe(0);
    listEl.scrollTop = 520;
    detailEl.scrollTop = 190;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    // Leave the page completely (unmount)
    fireEvent.click(getByTestId('leave'));
    expect(document.querySelector('[data-split-list-scroll]')).toBeNull();

    // Back to A (POP + remount): restores A's (280, 460)
    fireEvent.click(getByTestId('back-a'));
    listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 1500 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });
    expect(listEl.scrollTop).toBe(280);
    expect(detailEl.scrollTop).toBe(460);

    // Forward to B (POP): restores B's (520, 190)
    fireEvent.click(getByTestId('fwd-b'));
    expect(listEl.scrollTop).toBe(520);
    expect(detailEl.scrollTop).toBe(190);
  });

  it('preserves outgoing detail scroll even when the incoming route skeleton clamps detail scrollTop to 0 before layout effects run', () => {
    function Harness() {
      const [route, setRoute] = useState<{ key: string; detail: string; isPop: boolean }>({
        key: 'k1',
        detail: 'a',
        isPop: false,
      });
      return (
        <>
          <button
            type="button"
            data-testid="go-b-short"
            onClick={() => {
              // Simulate the browser clamping detailEl.scrollTop to 0 as soon as a short loading skeleton commits.
              const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
              setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 500 });
              detailEl.scrollTop = 0;
              setRoute({ key: 'k2', detail: 'b', isPop: false });
            }}
          >
            Go B
          </button>
          <button
            type="button"
            data-testid="back-a"
            onClick={() => {
              const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
              setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });
              setRoute({ key: 'k1', detail: 'a', isPop: true });
            }}
          >
            Back A
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="equal"
            maxWidth="5xl"
            isSplit
            header={<h1>Contacts</h1>}
            list={<div>List</div>}
            detail={<div>Detail {route.detail}</div>}
            detailOpen
            historyKey={route.key}
            isPop={route.isPop}
            detailKey={route.detail}
          />
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 1500 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });

    listEl.scrollTop = 210;
    detailEl.scrollTop = 340;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    fireEvent.click(getByTestId('go-b-short'));
    expect(listEl.scrollTop).toBe(210);
    expect(detailEl.scrollTop).toBe(0);

    fireEvent.click(getByTestId('back-a'));
    expect(listEl.scrollTop).toBe(210);
    expect(detailEl.scrollTop).toBe(340);
  });

  it('forwards header wheel events to the column beneath clientX and listHeader wheel to the left column', () => {
    render(
      <WorkbenchSplitShell
        splitAt="md"
        columns="mail"
        maxWidth="6xl"
        isSplit
        header={<h1>Mail</h1>}
        listHeader={<div>Search & tabs</div>}
        list={<div>Threads</div>}
        detail={<div>Thread body</div>}
        detailOpen
      />,
    );

    const headerEl = document.querySelector<HTMLElement>('[data-split-header]')!;
    const listHeaderEl = document.querySelector<HTMLElement>('[data-split-list-header]')!;
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;

    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000, left: 0, width: 420 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000, left: 420, width: 600 });

    // Wheel over left side of header -> scrolls left column only
    const leftEvent = new WheelEvent('wheel', { deltaY: 120, clientX: 200, cancelable: true });
    headerEl.dispatchEvent(leftEvent);
    expect(leftEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(120);
    expect(detailEl.scrollTop).toBe(0);

    // Wheel over right side of header -> scrolls detail column only
    const rightEvent = new WheelEvent('wheel', { deltaY: 180, clientX: 650, cancelable: true });
    headerEl.dispatchEvent(rightEvent);
    expect(rightEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(120);
    expect(detailEl.scrollTop).toBe(180);

    // Wheel over pinned listHeader -> scrolls left column
    const listHeaderEvent = new WheelEvent('wheel', { deltaY: 80, clientX: 250, cancelable: true });
    listHeaderEl.dispatchEvent(listHeaderEvent);
    expect(listHeaderEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(200);
    expect(detailEl.scrollTop).toBe(180);

    // Pinch-to-zoom (ctrlKey) -> ignored
    const pinch = new WheelEvent('wheel', { deltaY: 50, clientX: 200, ctrlKey: true, cancelable: true });
    headerEl.dispatchEvent(pinch);
    expect(pinch.defaultPrevented).toBe(false);
    expect(listEl.scrollTop).toBe(200);
  });

  it('routes keyboard scrolling without clicking a column first, respects interactive controls and route activity', () => {
    function Harness({ active }: { active: boolean }) {
      return (
        <RouteSurfaceActiveContext.Provider value={active}>
          <WorkbenchSplitShell
            splitAt="md"
            columns="equal"
            maxWidth="5xl"
            isSplit
            header={
              <div>
                <input data-testid="search-input" type="text" />
                <button type="button" data-testid="add-btn">Add</button>
              </div>
            }
            list={<div>List</div>}
            detail={<div>Detail</div>}
            detailOpen
            detailKey="p1"
          />
        </RouteSurfaceActiveContext.Provider>
      );
    }

    const { getByTestId, rerender } = render(<Harness active />);
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000 });

    // Default active pane is detail when detailOpen is true
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(detailEl.scrollTop).toBe(425);
    expect(listEl.scrollTop).toBe(0);

    // Clicking / interacting with list shifts keyboard scrolling to list
    fireEvent.pointerDown(listEl);
    fireEvent.keyDown(window, { key: 'ArrowDown' });
    expect(listEl.scrollTop).toBe(48);
    expect(detailEl.scrollTop).toBe(425);

    // Space scrolls down, Shift+Space scrolls up
    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(473);
    fireEvent.keyDown(window, { key: ' ', shiftKey: true });
    expect(listEl.scrollTop).toBe(48);

    // Focus in an input or button MUST NOT be hijacked
    getByTestId('search-input').focus();
    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(48);

    getByTestId('add-btn').focus();
    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(48);
    getByTestId('add-btn').blur();

    // Backgrounded route surface (e.g., behind Settings) MUST NOT handle keys
    rerender(<Harness active={false} />);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(listEl.scrollTop).toBe(48);
  });

  it('scrolls an off-screen deep-linked detail anchor into view without moving an already-visible head', () => {
    const rafSpy = vi.spyOn(window, 'requestAnimationFrame').mockImplementation(() => 0);
    try {
      const anchor: SplitAnchorTarget = { attr: 'data-letter', value: 'l9' };
      const { rerender } = render(
        <WorkbenchSplitShell
          splitAt="md"
          columns="mail"
          maxWidth="6xl"
          isSplit
          header={<h1>Mail</h1>}
          list={<div>List</div>}
          detail={
            <div>
              <div data-letter="l1">First</div>
              <div data-letter="l9">Target</div>
            </div>
          }
          detailOpen
          historyKey="k-deep"
          detailKey="l9"
          detailAnchor={anchor}
        />,
      );

      const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
      const targetEl = document.querySelector<HTMLElement>('[data-letter="l9"]')!;
      setScrollMetrics(detailEl, { clientHeight: 400, scrollHeight: 1600, top: 100 });
      // Target head sits below the fold at y = 920
      targetEl.getBoundingClientRect = () => ({
        top: 920,
        bottom: 1080,
        left: 420,
        right: 900,
        width: 480,
        height: 160,
        x: 420,
        y: 920,
        toJSON: () => ({}),
      });

      // Re-trigger with a new deep-link key once metrics exist
      rerender(
        <WorkbenchSplitShell
          splitAt="md"
          columns="mail"
          maxWidth="6xl"
          isSplit
          header={<h1>Mail</h1>}
          list={<div>List</div>}
          detail={
            <div>
              <div data-letter="l1">First</div>
              <div data-letter="l9">Target</div>
            </div>
          }
          detailOpen
          historyKey="k-deep-2"
          detailKey="l9-deep"
          detailAnchor={anchor}
        />,
      );

      // 920 - 100 (pane top) - 12 (breathing room) = 808
      expect(detailEl.scrollTop).toBe(808);
    } finally {
      rafSpy.mockRestore();
    }
  });
});
