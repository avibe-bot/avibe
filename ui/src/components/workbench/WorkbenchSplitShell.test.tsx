/** @vitest-environment jsdom */
import { useState } from 'react';
import { act, cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { RouteSurfaceActiveContext } from '@/lib/routeSurfaceActivity';

import {
  WorkbenchSplitShell,
  type SplitAnchorTarget,
} from './WorkbenchSplitShell';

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
  });

  it('resets detail scroll to top when selecting another item while preserving left list scroll', () => {
    function Harness() {
      const [detailKey, setDetailKey] = useState<string>('a');
      const [historyKey, setHistoryKey] = useState<string>('switch-k1');
      return (
        <>
          <button
            type="button"
            data-testid="switch-b"
            onClick={() => {
              setDetailKey('b');
              setHistoryKey('switch-k2');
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
      const [route, setRoute] = useState<{ key: string; detail: string; mounted: boolean }>({
        key: 'pop-k1',
        detail: 'a',
        mounted: true,
      });
      return (
        <>
          <button type="button" data-testid="go-b" onClick={() => setRoute({ key: 'pop-k2', detail: 'b', mounted: true })}>
            Go B
          </button>
          <button type="button" data-testid="leave" onClick={() => setRoute({ key: 'pop-chat', detail: 'none', mounted: false })}>
            Leave
          </button>
          <button type="button" data-testid="back-a" onClick={() => setRoute({ key: 'pop-k1', detail: 'a', mounted: true })}>
            Back A
          </button>
          <button type="button" data-testid="fwd-b" onClick={() => setRoute({ key: 'pop-k2', detail: 'b', mounted: true })}>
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

    listEl.scrollTop = 280;
    detailEl.scrollTop = 460;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    fireEvent.click(getByTestId('go-b'));
    expect(listEl.scrollTop).toBe(280);
    expect(detailEl.scrollTop).toBe(0);
    listEl.scrollTop = 520;
    detailEl.scrollTop = 190;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    fireEvent.click(getByTestId('leave'));
    expect(document.querySelector('[data-split-list-scroll]')).toBeNull();

    fireEvent.click(getByTestId('back-a'));
    listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 1500 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });
    expect(listEl.scrollTop).toBe(280);
    expect(detailEl.scrollTop).toBe(460);

    fireEvent.click(getByTestId('fwd-b'));
    expect(listEl.scrollTop).toBe(520);
    expect(detailEl.scrollTop).toBe(190);
  });

  it('preserves outgoing detail scroll even when the incoming route skeleton clamps detail scrollTop to 0 before layout effects run', () => {
    function Harness() {
      const [route, setRoute] = useState<{ key: string; detail: string }>({
        key: 'clamp-k1',
        detail: 'a',
      });
      return (
        <>
          <button
            type="button"
            data-testid="go-b-short"
            onClick={() => {
              const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
              setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 500 });
              detailEl.scrollTop = 0;
              setRoute({ key: 'clamp-k2', detail: 'b' });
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
              setRoute({ key: 'clamp-k1', detail: 'a' });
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

  it('does not reset a 0-offset pane back to 0 when the user scrolls it while the sibling pane is still loading on POP', async () => {
    function Harness() {
      const [route, setRoute] = useState<{ key: string; detail: string; loaded: boolean }>({
        key: 'zero-k1',
        detail: 'a',
        loaded: true,
      });
      return (
        <>
          <button type="button" data-testid="go-b" onClick={() => setRoute({ key: 'zero-k2', detail: 'b', loaded: true })}>
            Go B
          </button>
          <button type="button" data-testid="back-a-loading" onClick={() => setRoute({ key: 'zero-k1', detail: 'a', loaded: false })}>
            Back A loading
          </button>
          <button type="button" data-testid="finish-a" onClick={() => setRoute({ key: 'zero-k1', detail: 'a', loaded: true })}>
            Finish A
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="equal"
            maxWidth="5xl"
            isSplit
            header={<h1>Contacts</h1>}
            list={<div>List</div>}
            detail={route.loaded ? <div data-detail-body="loaded">Full detail</div> : <div>Skeleton</div>}
            detailOpen
            historyKey={route.key}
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

    // On A: list stays at 0, detail scrolled to 300
    listEl.scrollTop = 0;
    detailEl.scrollTop = 300;
    fireEvent.scroll(detailEl);

    // Move to B
    fireEvent.click(getByTestId('go-b'));
    // Simulate returning to A while detail skeleton is short (maxScroll = 0)
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 500 });
    fireEvent.click(getByTestId('back-a-loading'));

    // User manually scrolls the left list to 180 while detail is still loading
    fireEvent.wheel(listEl, { deltaY: 180 });
    listEl.scrollTop = 180;
    fireEvent.scroll(listEl);

    // Detail finishes loading and mutates the DOM -> MutationObserver fires
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });
    await act(async () => {
      fireEvent.click(getByTestId('finish-a'));
      await Promise.resolve();
    });

    expect(detailEl.scrollTop).toBe(300);
    expect(listEl.scrollTop).toBe(180);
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

    const leftEvent = new WheelEvent('wheel', { deltaY: 120, clientX: 200, cancelable: true });
    headerEl.dispatchEvent(leftEvent);
    expect(leftEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(120);
    expect(detailEl.scrollTop).toBe(0);

    const rightEvent = new WheelEvent('wheel', { deltaY: 180, clientX: 650, cancelable: true });
    headerEl.dispatchEvent(rightEvent);
    expect(rightEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(120);
    expect(detailEl.scrollTop).toBe(180);

    const listHeaderEvent = new WheelEvent('wheel', { deltaY: 80, clientX: 250, cancelable: true });
    listHeaderEl.dispatchEvent(listHeaderEvent);
    expect(listHeaderEvent.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(200);
    expect(detailEl.scrollTop).toBe(180);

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

    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(detailEl.scrollTop).toBe(425);
    expect(listEl.scrollTop).toBe(0);

    fireEvent.pointerDown(listEl);
    fireEvent.keyDown(window, { key: 'ArrowDown' });
    expect(listEl.scrollTop).toBe(48);
    expect(detailEl.scrollTop).toBe(425);

    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(473);
    fireEvent.keyDown(window, { key: ' ', shiftKey: true });
    expect(listEl.scrollTop).toBe(48);

    getByTestId('search-input').focus();
    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(48);

    getByTestId('add-btn').focus();
    fireEvent.keyDown(window, { key: ' ' });
    expect(listEl.scrollTop).toBe(48);
    getByTestId('add-btn').blur();

    rerender(<Harness active={false} />);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(listEl.scrollTop).toBe(48);
  });

  it('keeps deep-link detail anchoring pending across slow async thread loads until the target letter mounts', async () => {
    vi.useFakeTimers();
    try {
      const anchor: SplitAnchorTarget = { attr: 'data-letter', value: 'l9' };
      function Harness() {
        const [loaded, setLoaded] = useState(false);
        return (
          <>
            <button type="button" data-testid="mount-letter" onClick={() => setLoaded(true)}>
              Load
            </button>
            <WorkbenchSplitShell
              splitAt="md"
              columns="mail"
              maxWidth="6xl"
              isSplit
              header={<h1>Mail</h1>}
              list={<div>List</div>}
              detail={
                loaded ? (
                  <div>
                    <div data-letter="l1">First</div>
                    <div data-letter="l9">Target</div>
                  </div>
                ) : (
                  <div>Loading skeleton…</div>
                )
              }
              detailOpen
              historyKey="deep-slow-k1"
              detailKey="l9"
              detailAnchor={anchor}
            />
          </>
        );
      }

      const { getByTestId } = render(<Harness />);
      const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
      setScrollMetrics(detailEl, { clientHeight: 400, scrollHeight: 1600, top: 100 });

      // Simulate a 3-second multi-page thread load before the target letter arrives.
      await act(async () => {
        vi.advanceTimersByTime(3000);
      });

      // Now mount the target letter off-screen below the fold at y = 920.
      const origGetBounding = Element.prototype.getBoundingClientRect;
      const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
        if (this === detailEl) {
          return { top: 100, bottom: 500, left: 420, right: 900, width: 480, height: 400, x: 420, y: 100, toJSON: () => ({}) };
        }
        if (this.getAttribute('data-letter') === 'l9') {
          return { top: 920, bottom: 1080, left: 420, right: 900, width: 480, height: 160, x: 420, y: 920, toJSON: () => ({}) };
        }
        return origGetBounding.call(this);
      });
      try {
        await act(async () => {
          fireEvent.click(getByTestId('mount-letter'));
          await Promise.resolve();
        });
        // 920 - 100 (pane top) - 12 (breathing room) = 808
        expect(detailEl.scrollTop).toBe(808);
      } finally {
        rectSpy.mockRestore();
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps pending detail anchoring alive when listAnchor resolves from letter id to thread id before the detail loads', async () => {
    function Harness() {
      const [listLoaded, setListLoaded] = useState(false);
      const [detailLoaded, setDetailLoaded] = useState(false);
      return (
        <>
          <button type="button" data-testid="load-list" onClick={() => setListLoaded(true)}>
            Load list
          </button>
          <button type="button" data-testid="load-detail" onClick={() => setDetailLoaded(true)}>
            Load detail
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="mail"
            maxWidth="6xl"
            isSplit
            header={<h1>Mail</h1>}
            list={listLoaded ? <div data-thread="t_42">Thread 42</div> : <div>Loading list…</div>}
            detail={
              detailLoaded ? (
                <div>
                  <div data-letter="l_older">Older</div>
                  <div data-letter="l_newest">Newest</div>
                </div>
              ) : (
                <div>Loading thread…</div>
              )
            }
            detailOpen
            historyKey="deep-list-first-k1"
            detailKey="l_newest"
            detailAnchor={{ attr: 'data-letter', value: 'l_newest' }}
            listAnchor={{ attr: 'data-thread', value: listLoaded ? 't_42' : 'l_newest' }}
          />
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 400, scrollHeight: 1600, top: 100 });
    setScrollMetrics(detailEl, { clientHeight: 400, scrollHeight: 1600, top: 100 });

    const origGetBounding = Element.prototype.getBoundingClientRect;
    const rectSpy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this === listEl || this === detailEl) {
        return { top: 100, bottom: 500, left: 0, right: 400, width: 400, height: 400, x: 0, y: 100, toJSON: () => ({}) };
      }
      if (this.getAttribute('data-thread') === 't_42') {
        return { top: 760, bottom: 820, left: 0, right: 400, width: 400, height: 60, x: 0, y: 760, toJSON: () => ({}) };
      }
      if (this.getAttribute('data-letter') === 'l_newest') {
        return { top: 920, bottom: 1080, left: 420, right: 900, width: 480, height: 160, x: 420, y: 920, toJSON: () => ({}) };
      }
      return origGetBounding.call(this);
    });

    try {
      // List finishes first and swaps listAnchor from letter id -> thread id.
      await act(async () => {
        fireEvent.click(getByTestId('load-list'));
        await Promise.resolve();
      });
      // Row t_42 (bottom 820 vs visibleBottom 492) scrolls into view in listEl.
      expect(listEl.scrollTop).toBe(328);

      // Detail finishes afterwards: pending detail anchor MUST still run!
      await act(async () => {
        fireEvent.click(getByTestId('load-detail'));
        await Promise.resolve();
      });
      expect(detailEl.scrollTop).toBe(808);
    } finally {
      rectSpy.mockRestore();
    }
  });

  it('ignores minimized inert app windows while still blocking keyboard scroll behind open modal dialogs', () => {
    const { rerender } = render(
      <>
        <div role="dialog" data-window-id="app-1" inert aria-hidden="true">
          Minimized app window
        </div>
        <WorkbenchSplitShell
          splitAt="md"
          columns="equal"
          maxWidth="5xl"
          isSplit
          header={<h1>Contacts</h1>}
          list={<div>List</div>}
          detail={<div>Detail</div>}
          detailOpen
          detailKey="m1"
        />
      </>,
    );

    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000 });

    // Minimized inert app window must NOT block keyboard scrolling on Contacts.
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(detailEl.scrollTop).toBe(425);

    // An active modal dialog MUST block keyboard scrolling.
    rerender(
      <>
        <div role="dialog" aria-modal="true" data-state="open">
          Open modal
        </div>
        <WorkbenchSplitShell
          splitAt="md"
          columns="equal"
          maxWidth="5xl"
          isSplit
          header={<h1>Contacts</h1>}
          list={<div>List</div>}
          detail={<div>Detail</div>}
          detailOpen
          detailKey="m1"
        />
      </>,
    );
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(detailEl.scrollTop).toBe(425);
  });

  it('cancels pending POP restoration when the user scrolls via the pinned header wheel or keyboard shortcuts', async () => {
    function Harness() {
      const [route, setRoute] = useState<{ key: string; detail: string; loaded: boolean }>({
        key: 'fwd-cancel-k1',
        detail: 'a',
        loaded: true,
      });
      return (
        <>
          <button type="button" data-testid="go-b" onClick={() => setRoute({ key: 'fwd-cancel-k2', detail: 'b', loaded: true })}>
            Go B
          </button>
          <button type="button" data-testid="back-a-loading" onClick={() => setRoute({ key: 'fwd-cancel-k1', detail: 'a', loaded: false })}>
            Back A loading
          </button>
          <button type="button" data-testid="finish-a" onClick={() => setRoute({ key: 'fwd-cancel-k1', detail: 'a', loaded: true })}>
            Finish A
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="equal"
            maxWidth="5xl"
            isSplit
            header={<h1>Contacts</h1>}
            list={<div>List</div>}
            detail={route.loaded ? <div data-detail-body="loaded">Full detail</div> : <div>Partial detail</div>}
            detailOpen
            historyKey={route.key}
            detailKey={route.detail}
          />
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    const headerEl = document.querySelector<HTMLElement>('[data-split-header]')!;
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000, left: 0, width: 400 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000, left: 400, width: 400 });

    // On A: detail saved at 900, list at 0
    detailEl.scrollTop = 900;
    fireEvent.scroll(detailEl);

    fireEvent.click(getByTestId('go-b'));
    // Returning to A while detail can only scroll to 400 so restoration stays pending
    // (jsdom doesn't auto-clamp scrollTop to scrollHeight - clientHeight, so clamp manually).
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 900, left: 400, width: 400 });
    fireEvent.click(getByTestId('back-a-loading'));
    detailEl.scrollTop = 400;

    // User scrolls UP via header wheel over right half (clientX = 600) while restoration is pending
    const upWheel = new WheelEvent('wheel', { deltaY: -250, clientX: 600, cancelable: true });
    headerEl.dispatchEvent(upWheel);
    expect(detailEl.scrollTop).toBe(150);

    // Now full detail finishes loading (scrollHeight grows to 2000) -> MUST NOT snap back to 900!
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000, left: 400, width: 400 });
    await act(async () => {
      fireEvent.click(getByTestId('finish-a'));
      await Promise.resolve();
    });
    expect(detailEl.scrollTop).toBe(150);
  });

  it('forwards right-half wheel (body and header) to the list when nothing is open or the right pane cannot scroll', () => {
    // 1. Contacts empty right half (no detail node)
    const { rerender } = render(
      <WorkbenchSplitShell
        splitAt="md"
        columns="equal"
        maxWidth="5xl"
        isSplit
        header={<h1>Contacts</h1>}
        list={<div>List</div>}
        detail={null}
        detailOpen={false}
      />,
    );

    const headerEl = document.querySelector<HTMLElement>('[data-split-header]')!;
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const emptyRightEl = document.querySelector<HTMLElement>('[data-split-empty-right]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000, left: 0, width: 450 });

    const emptyWheel = new WheelEvent('wheel', { deltaY: 160, clientX: 700, cancelable: true });
    emptyRightEl.dispatchEvent(emptyWheel);
    expect(emptyWheel.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(160);

    const headerRightWheel = new WheelEvent('wheel', { deltaY: 90, clientX: 700, cancelable: true });
    headerEl.dispatchEvent(headerRightWheel);
    expect(headerRightWheel.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(250);

    // 2. Mail empty placeholder (right pane exists, scrollHeight === clientHeight -> cannot scroll)
    rerender(
      <WorkbenchSplitShell
        splitAt="md"
        columns="mail"
        maxWidth="6xl"
        isSplit
        header={<h1>Mail</h1>}
        list={<div>Threads</div>}
        detail={<div>Nothing open</div>}
        detailOpen={false}
        detailKey={null}
      />,
    );
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 500, left: 450, width: 550 });

    const placeholderWheel = new WheelEvent('wheel', { deltaY: 140, clientX: 700, cancelable: true });
    detailEl.dispatchEvent(placeholderWheel);
    expect(placeholderWheel.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(390);

    const mailHeaderRightWheel = new WheelEvent('wheel', { deltaY: 60, clientX: 700, cancelable: true });
    headerEl.dispatchEvent(mailHeaderRightWheel);
    expect(mailHeaderRightWheel.defaultPrevented).toBe(true);
    expect(listEl.scrollTop).toBe(450);

    // 3. Once the right pane becomes scrollable, wheel over it MUST NOT forward to the list
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1600, left: 450, width: 550 });
    const scrollableDetailWheel = new WheelEvent('wheel', { deltaY: 120, clientX: 700, cancelable: true });
    detailEl.dispatchEvent(scrollableDetailWheel);
    expect(scrollableDetailWheel.defaultPrevented).toBe(false);
    expect(listEl.scrollTop).toBe(450);
  });

  it('resets the list to top when settled search scope changes on the same history entry, and again when cleared', () => {
    function Harness() {
      const [searched, setSearched] = useState('');
      return (
        <>
          <button type="button" data-testid="settle-a" onClick={() => setSearched('bill')}>
            Settle bill
          </button>
          <button type="button" data-testid="clear-search" onClick={() => setSearched('')}>
            Clear
          </button>
          <WorkbenchSplitShell
            splitAt="md"
            columns="mail"
            maxWidth="6xl"
            isSplit
            header={<h1>Mail</h1>}
            list={<div>Results for {searched}</div>}
            detail={<div>Nothing open</div>}
            detailOpen={false}
            historyKey="mail-search-k1"
            listScopeKey={JSON.stringify(['all', null, null, null, null, searched])}
          />
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 3000 });

    listEl.scrollTop = 1200;
    fireEvent.scroll(listEl);

    // Settled search arrives on the SAME historyKey -> list jumps to top (0)
    fireEvent.click(getByTestId('settle-a'));
    expect(listEl.scrollTop).toBe(0);

    // Scroll search results, then clear search -> list jumps back to top (0)
    listEl.scrollTop = 480;
    fireEvent.scroll(listEl);
    fireEvent.click(getByTestId('clear-search'));
    expect(listEl.scrollTop).toBe(0);
  });

  it('restores BOTH 900 / 500 on Back across all three async arrival shapes (present from start, detail mounts 250ms later, detailKey changes after 250ms)', async () => {
    vi.useFakeTimers();
    try {
      for (const mode of ['from-start', 'detail-later', 'detail-key-changes'] as const) {
        const entryKey = `arrival-${mode}-k1`;
        function Harness() {
          const [mounted, setMounted] = useState(true);
          const [listGrown, setListGrown] = useState(true);
          const [showDetail, setShowDetail] = useState(true);
          const [detailKey, setDetailKey] = useState('friend:1');
          return (
            <>
              <button type="button" data-testid="leave" onClick={() => setMounted(false)}>Leave</button>
              <button
                type="button"
                data-testid="back"
                onClick={() => {
                  setListGrown(false);
                  setShowDetail(mode !== 'detail-later');
                  setDetailKey('friend:1');
                  setMounted(true);
                }}
              >
                Back
              </button>
              <button
                type="button"
                data-testid="tick-250"
                onClick={() => {
                  if (mode === 'detail-later') setShowDetail(true);
                  if (mode === 'detail-key-changes') setDetailKey('own:1');
                }}
              >
                250ms
              </button>
              <button type="button" data-testid="tick-500" onClick={() => setListGrown(true)}>500ms</button>
              {mounted ? (
                <WorkbenchSplitShell
                  splitAt="md"
                  columns="equal"
                  maxWidth="5xl"
                  isSplit
                  header={<h1>Contacts</h1>}
                  list={listGrown ? <div data-list-grown="1">Tall list</div> : <div>Short list</div>}
                  detail={showDetail ? <div data-detail-key={detailKey}>Card {detailKey}</div> : null}
                  detailOpen={showDetail}
                  historyKey={entryKey}
                  detailKey={showDetail ? detailKey : null}
                />
              ) : null}
            </>
          );
        }

        const { getByTestId, unmount } = render(<Harness />);
        let listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
        let detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
        setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
        setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });

        listEl.scrollTop = 900;
        detailEl.scrollTop = 500;
        fireEvent.scroll(listEl);
        fireEvent.scroll(detailEl);

        fireEvent.click(getByTestId('leave'));
        fireEvent.click(getByTestId('back'));

        listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
        setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 500 });
        const initialDetail = document.querySelector<HTMLElement>('[data-split-detail-scroll]');
        if (initialDetail) setScrollMetrics(initialDetail, { clientHeight: 500, scrollHeight: 500 });

        await act(async () => {
          vi.advanceTimersByTime(250);
          fireEvent.click(getByTestId('tick-250'));
          await Promise.resolve();
        });
        detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
        setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1500 });

        await act(async () => {
          vi.advanceTimersByTime(250);
          fireEvent.click(getByTestId('tick-500'));
          await Promise.resolve();
        });
        setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
        await act(async () => {
          listEl.firstElementChild?.appendChild(document.createElement('span'));
          detailEl.firstElementChild?.appendChild(document.createElement('span'));
          await Promise.resolve();
        });

        expect(listEl.scrollTop, `mode=${mode} listTop`).toBe(900);
        expect(detailEl.scrollTop, `mode=${mode} detailTop`).toBe(500);
        unmount();
      }
    } finally {
      vi.useRealTimers();
    }
  });

  it('preserves saved offsets if the user leaves again while pending restoration is still clamped', async () => {
    function Harness() {
      const [mounted, setMounted] = useState(true);
      const [loaded, setLoaded] = useState(true);
      return (
        <>
          <button type="button" data-testid="leave" onClick={() => setMounted(false)}>Leave</button>
          <button type="button" data-testid="back-partial" onClick={() => { setLoaded(false); setMounted(true); }}>Back partial</button>
          <button type="button" data-testid="back-full" onClick={() => { setLoaded(true); setMounted(true); }}>Back full</button>
          {mounted ? (
            <WorkbenchSplitShell
              splitAt="md"
              columns="equal"
              maxWidth="5xl"
              isSplit
              header={<h1>Contacts</h1>}
              list={loaded ? <div>Full list</div> : <div>Partial list</div>}
              detail={loaded ? <div>Full detail</div> : <div>Partial detail</div>}
              detailOpen
              historyKey="unmount-restore-k1"
              detailKey="d1"
            />
          ) : null}
        </>
      );
    }

    const { getByTestId } = render(<Harness />);
    let listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    let detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000 });

    listEl.scrollTop = 1000;
    detailEl.scrollTop = 700;
    fireEvent.scroll(listEl);
    fireEvent.scroll(detailEl);

    // Leave, return while partially loaded (max scroll only 100), then immediately leave again
    fireEvent.click(getByTestId('leave'));
    fireEvent.click(getByTestId('back-partial'));
    listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 600 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 600 });
    listEl.scrollTop = 100;
    detailEl.scrollTop = 100;
    fireEvent.click(getByTestId('leave'));

    // Next return with full content MUST still restore 1000 / 700, not clamped 100 / 100!
    fireEvent.click(getByTestId('back-full'));
    listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    setScrollMetrics(listEl, { clientHeight: 500, scrollHeight: 2000 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 2000 });
    await act(async () => {
      listEl.firstElementChild?.appendChild(document.createElement('span'));
      detailEl.firstElementChild?.appendChild(document.createElement('span'));
      await Promise.resolve();
    });
    expect(listEl.scrollTop).toBe(1000);
    expect(detailEl.scrollTop).toBe(700);
  });

  it('forwards pinned header wheel to detail when list is hidden in narrow single-column lg mode, and renders single-column mode without empty right pane', () => {
    const { rerender } = render(
      <WorkbenchSplitShell
        splitAt="lg"
        columns="detail-400"
        maxWidth="1200"
        isSplit
        header={<h1>Skills</h1>}
        list={<div>List</div>}
        detail={<div>Detail</div>}
        detailOpen
        collapseRightWhenEmpty
      />,
    );

    const headerEl = document.querySelector<HTMLElement>('[data-split-header]')!;
    const listEl = document.querySelector<HTMLElement>('[data-split-list-scroll]')!;
    const detailEl = document.querySelector<HTMLElement>('[data-split-detail-scroll]')!;
    // Simulate narrow desktop (768–1023px): list hidden (`max-lg:hidden`), detail fills width.
    setScrollMetrics(listEl, { clientHeight: 0, scrollHeight: 0, width: 0 });
    setScrollMetrics(detailEl, { clientHeight: 500, scrollHeight: 1600, left: 0, width: 640 });

    const wheelEvent = new WheelEvent('wheel', { deltaY: 140, clientX: 120, cancelable: true });
    headerEl.dispatchEvent(wheelEvent);
    expect(wheelEvent.defaultPrevented).toBe(true);
    expect(detailEl.scrollTop).toBe(140);

    // `columns="single"` renders one full-width inner scroller with no empty right column.
    rerender(
      <WorkbenchSplitShell
        splitAt="md"
        columns="single"
        maxWidth="1200"
        isSplit
        header={<h1>Vaults</h1>}
        list={<div>Secrets</div>}
      />,
    );
    expect(document.querySelector('[data-split-empty-right]')).toBeNull();
    expect(document.querySelector('[data-split-detail-scroll]')).toBeNull();
    expect(document.querySelector('[data-split-shell]')?.getAttribute('data-split-single')).toBe('true');
  });
});
