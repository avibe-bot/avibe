/* @vitest-environment jsdom */

import { useRef } from 'react';
import { act, cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { useDesktopShellScroll } from './useDesktopShellScroll';
import { APP_SHELL_SCROLL_ID } from '../lib/mobileProjectsListMemory';
import { useInboxScrollRestoration } from './workbench/useInboxScrollRestoration';

let testCounter = 0;
function uniqueKey(prefix: string): string {
  testCounter += 1;
  return `${prefix}-${testCounter}-${Math.random().toString(36).slice(2, 7)}`;
}

const resizeCallbacks = new Set<ResizeObserverCallback>();
class MockResizeObserver {
  private cb: ResizeObserverCallback;
  constructor(cb: ResizeObserverCallback) {
    this.cb = cb;
  }
  observe = vi.fn(() => {
    resizeCallbacks.add(this.cb);
  });
  unobserve = vi.fn();
  disconnect = vi.fn(() => {
    resizeCallbacks.delete(this.cb);
  });
}

function setScrollMetrics(el: HTMLElement, { scrollHeight, clientHeight }: { scrollHeight: number; clientHeight: number }) {
  Object.defineProperty(el, 'scrollHeight', { configurable: true, value: scrollHeight });
  Object.defineProperty(el, 'clientHeight', { configurable: true, value: clientHeight });
}

interface HarnessProps {
  active?: boolean;
  isDesktop?: boolean;
  settingsOpen?: boolean;
  historyKey: string;
  pathname: string;
  hash?: string;
  scrollHeight?: number;
  clientHeight?: number;
  children?: React.ReactNode;
}

function ShellHarness({
  active = true,
  isDesktop = true,
  settingsOpen = false,
  historyKey,
  pathname,
  hash = '',
  scrollHeight = 2400,
  clientHeight = 800,
  children,
}: HarnessProps) {
  const mainRef = useRef<HTMLElement | null>(null);
  const dragRegionRef = useRef<HTMLDivElement | null>(null);

  useDesktopShellScroll({
    mainRef,
    dragRegionRef,
    active,
    isDesktop,
    settingsOpen,
    historyKey,
    pathname,
    hash,
  });

  return (
    <div>
      <aside data-testid="sidebar">
        <button type="button" data-testid="sidebar-btn">Sidebar</button>
      </aside>
      <div ref={dragRegionRef} data-testid="drag-region" />
      <main
        ref={(node) => {
          mainRef.current = node;
          if (node) setScrollMetrics(node, { scrollHeight, clientHeight });
        }}
        id={APP_SHELL_SCROLL_ID}
        style={{ overflowY: 'auto' }}
      >
        {children}
      </main>
    </div>
  );
}

beforeEach(() => {
  resizeCallbacks.clear();
  vi.stubGlobal('ResizeObserver', MockResizeObserver);
});

afterEach(() => {
  cleanup();
  document.documentElement.removeAttribute('data-desktop-shell-scroll');
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('useDesktopShellScroll', () => {
  it('restores scroll position on Back keyed by surfaceLocation.key and resets new pages to 0', () => {
    const skillsKey1 = uniqueKey('skills-1');
    const vaultsKey = uniqueKey('vaults');
    const skillsKey2 = uniqueKey('skills-2');

    const view = render(<ShellHarness historyKey={skillsKey1} pathname="/skills" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;

    // Scroll Skills halfway down.
    main.scrollTop = 640;
    fireEvent.scroll(main);

    // Navigate forward to a fresh page (/vaults) -> resets shared <main> to 0.
    view.rerender(<ShellHarness historyKey={vaultsKey} pathname="/vaults" />);
    expect(main.scrollTop).toBe(0);

    // Scroll Vaults to 920.
    main.scrollTop = 920;
    fireEvent.scroll(main);

    // Open a second distinct /skills entry (same URL, new historyKey) -> starts at 0, not 640!
    view.rerender(<ShellHarness historyKey={skillsKey2} pathname="/skills" />);
    expect(main.scrollTop).toBe(0);

    // Press Back to original Skills entry -> restores 640!
    view.rerender(<ShellHarness historyKey={skillsKey1} pathname="/skills" />);
    expect(main.scrollTop).toBe(640);

    // Press Forward to Vaults entry -> restores 920!
    view.rerender(<ShellHarness historyKey={vaultsKey} pathname="/vaults" />);
    expect(main.scrollTop).toBe(920);
  });

  it('recovers exact scrollTop after Settings overlay hides the background route with display:none and closes', () => {
    const skillsKey = uniqueKey('skills-settings');
    const view = render(<ShellHarness historyKey={skillsKey} pathname="/skills" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;

    main.scrollTop = 640;
    fireEvent.scroll(main);

    // Settings opens: SettingsOverlayRouteSurface applies display:none to the
    // retained route wrapper, collapsing scrollHeight to clientHeight and
    // clamping main.scrollTop to 0 with a synthetic scroll event.
    view.rerender(<ShellHarness historyKey={skillsKey} pathname="/skills" settingsOpen scrollHeight={800} clientHeight={800} />);
    main.scrollTop = 0;
    fireEvent.scroll(main);

    // Settings closes: retained route becomes visible again -> restores exact 640.
    view.rerender(<ShellHarness historyKey={skillsKey} pathname="/skills" settingsOpen={false} scrollHeight={2400} clientHeight={800} />);
    expect(main.scrollTop).toBe(640);
  });

  it('waits for async rows via ResizeObserver on Back, preserves target if left while clamped, and cancels on user input', () => {
    const agentsKey = uniqueKey('agents');
    const otherKey = uniqueKey('vaults');

    const view = render(<ShellHarness historyKey={agentsKey} pathname="/agents" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;
    main.scrollTop = 780;
    fireEvent.scroll(main);

    // Navigate away.
    view.rerender(<ShellHarness historyKey={otherKey} pathname="/vaults" />);
    expect(main.scrollTop).toBe(0);

    // Return to Agents while skeleton is still short (clamped maxScroll = 200).
    view.rerender(<ShellHarness historyKey={agentsKey} pathname="/agents" scrollHeight={1000} clientHeight={800} />);
    expect(main.scrollTop).toBe(200);

    // Leave before rows finish loading -> must preserve original 780 target, not clamped 200!
    view.rerender(<ShellHarness historyKey={otherKey} pathname="/vaults" />);
    expect(main.scrollTop).toBe(0);

    // Return again while short, then rows arrive -> restores exact 780.
    view.rerender(<ShellHarness historyKey={agentsKey} pathname="/agents" scrollHeight={1000} clientHeight={800} />);
    expect(main.scrollTop).toBe(200);
    setScrollMetrics(main, { scrollHeight: 2400, clientHeight: 800 });
    act(() => {
      resizeCallbacks.forEach((cb) => cb([], {} as ResizeObserver));
    });
    expect(main.scrollTop).toBe(780);

    // User pressing a key on document.body cancels a pending async restore immediately.
    view.rerender(<ShellHarness historyKey={otherKey} pathname="/vaults" />);
    view.rerender(<ShellHarness historyKey={agentsKey} pathname="/agents" scrollHeight={1000} clientHeight={800} />);
    expect(main.scrollTop).toBe(200);
    fireEvent.keyDown(document.body, { key: 'PageDown', bubbles: true });
    setScrollMetrics(main, { scrollHeight: 2400, clientHeight: 800 });
    act(() => {
      resizeCallbacks.forEach((cb) => cb([], {} as ResizeObserver));
    });
    expect(main.scrollTop).toBe(200);
  });

  it('yields to useInboxScrollRestoration on Inbox -> Chat -> Back without overwriting it, while restoring Inbox -> Skills -> Back', () => {
    const inboxKey = uniqueKey('inbox');
    const skillsKey = uniqueKey('skills');

    function InboxChild({ entryKey }: { entryKey: string }) {
      const rootRef = useRef<HTMLDivElement | null>(null);
      const capture = useInboxScrollRestoration(rootRef, entryKey, 'unread', 1);
      return (
        <div ref={rootRef}>
          <button type="button" data-testid="open-inbox-row" onClick={capture}>Open</button>
          <div data-inbox-session-id="ses-1" data-testid="inbox-row-1" />
        </div>
      );
    }

    let rowTop = 120;
    const origGetRect = HTMLElement.prototype.getBoundingClientRect;
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this.id === APP_SHELL_SCROLL_ID) {
        return { top: 0, bottom: 800, left: 0, right: 1000, width: 1000, height: 800, x: 0, y: 0, toJSON: () => ({}) } as DOMRect;
      }
      if (this.dataset?.inboxSessionId === 'ses-1') {
        return { top: rowTop, bottom: rowTop + 80, left: 0, right: 800, width: 800, height: 80, x: 0, y: rowTop, toJSON: () => ({}) } as DOMRect;
      }
      return origGetRect.call(this);
    });

    const view = render(
      <ShellHarness historyKey={inboxKey} pathname="/inbox">
        <InboxChild entryKey={inboxKey} />
      </ShellHarness>,
    );
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;

    main.scrollTop = 500;
    fireEvent.scroll(main);
    // Simulate clicking an Inbox row -> Chat (useInboxScrollRestoration captures row anchor).
    fireEvent.click(view.getByTestId('open-inbox-row'));
    view.rerender(<ShellHarness active={false} historyKey={uniqueKey('chat')} pathname="/chat/ses-1" />);

    // Return to Inbox where row shifted +40px down -> Inbox restores 540, AppShell MUST yield (not overwrite back to 500!).
    main.scrollTop = 0;
    rowTop = 660;
    view.rerender(
      <ShellHarness historyKey={inboxKey} pathname="/inbox">
        <InboxChild entryKey={inboxKey} />
      </ShellHarness>,
    );
    expect(main.scrollTop).toBe(540);

    // Now leave Inbox via sidebar to /skills (no Inbox snapshot!) and return -> AppShell restores 540!
    fireEvent.scroll(main);
    view.rerender(<ShellHarness historyKey={skillsKey} pathname="/skills" />);
    expect(main.scrollTop).toBe(0);
    view.rerender(
      <ShellHarness historyKey={inboxKey} pathname="/inbox">
        <InboxChild entryKey={inboxKey} />
      </ShellHarness>,
    );
    expect(main.scrollTop).toBe(540);
  });

  it('lands on a #hash row link below the titlebar inset, including asynchronously mounted rows', () => {
    const hashKey = uniqueKey('skills-hash');
    const view = render(<ShellHarness historyKey={hashKey} pathname="/skills" hash="#skill-row-42" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;
    main.style.setProperty('--shell-titlebar-inset', '34px');
    vi.spyOn(main, 'getBoundingClientRect').mockReturnValue({ top: 0, bottom: 800, left: 0, right: 1000, width: 1000, height: 800, x: 0, y: 0, toJSON: () => ({}) });

    // Row mounts asynchronously after initial render.
    view.rerender(
      <ShellHarness historyKey={hashKey} pathname="/skills" hash="#skill-row-42">
        <div id="skill-row-42" data-testid="hash-target" />
      </ShellHarness>,
    );
    const target = view.getByTestId('hash-target');
    vi.spyOn(target, 'getBoundingClientRect').mockReturnValue({ top: 1100, bottom: 1160, left: 0, right: 800, width: 800, height: 60, x: 0, y: 1100, toJSON: () => ({}) });
    act(() => {
      resizeCallbacks.forEach((cb) => cb([], {} as ResizeObserver));
    });

    // 1100 - (34 titlebar + 12 gap) = 1054
    expect(main.scrollTop).toBe(1054);
  });

  it('scrolls with Space / Shift+Space / PageDown / PageUp / Arrow / Home / End without a prior click', () => {
    render(<ShellHarness historyKey={uniqueKey('vaults-keys')} pathname="/vaults" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;
    expect(document.activeElement).toBe(document.body);

    // PageDown / Space -> +Math.round(800 * 0.85) = +680
    fireEvent.keyDown(window, { key: ' ' });
    expect(main.scrollTop).toBe(680);

    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(1360);

    fireEvent.keyDown(window, { key: 'ArrowDown' });
    expect(main.scrollTop).toBe(1432);

    fireEvent.keyDown(window, { key: 'ArrowUp' });
    expect(main.scrollTop).toBe(1360);

    fireEvent.keyDown(window, { key: 'End' });
    expect(main.scrollTop).toBe(1600);

    fireEvent.keyDown(window, { key: 'Shift', shiftKey: true });
    fireEvent.keyDown(window, { key: ' ', shiftKey: true });
    expect(main.scrollTop).toBe(920);

    fireEvent.keyDown(window, { key: 'PageUp' });
    expect(main.scrollTop).toBe(240);

    fireEvent.keyDown(window, { key: 'Home' });
    expect(main.scrollTop).toBe(0);
  });

  it('ignores keyboard scrolling inside fields, buttons, dialogs, menus, app windows, Settings, sidebar, nested scrollers, split shells, and mobile', () => {
    const key = uniqueKey('guards');
    const view = render(
      <ShellHarness historyKey={key} pathname="/skills">
        <input data-testid="field" />
        <button type="button" data-testid="btn">Action</button>
        <div data-testid="nested-scroll" style={{ overflowY: 'auto' }}>
          <div tabIndex={0} data-testid="nested-focus">Inside nested</div>
        </div>
      </ShellHarness>,
    );
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;

    // 1. Field focus
    const field = view.getByTestId('field');
    field.focus();
    fireEvent.keyDown(field, { key: ' ' });
    expect(main.scrollTop).toBe(0);

    // 2. Button focus
    const btn = view.getByTestId('btn');
    btn.focus();
    fireEvent.keyDown(btn, { key: ' ' });
    expect(main.scrollTop).toBe(0);

    // 3. Sidebar focus
    const sidebarBtn = view.getByTestId('sidebar-btn');
    sidebarBtn.focus();
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);

    // 4. Nested scrollable container inside <main>
    const nestedScroll = view.getByTestId('nested-scroll');
    setScrollMetrics(nestedScroll, { scrollHeight: 600, clientHeight: 200 });
    const nestedFocus = view.getByTestId('nested-focus');
    nestedFocus.focus();
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);

    // Clear focus back to body for global overlay guards.
    (document.activeElement as HTMLElement | null)?.blur();

    // 5. Open dialog
    const dialog = document.createElement('div');
    dialog.setAttribute('role', 'dialog');
    document.body.appendChild(dialog);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);
    dialog.remove();

    // 6. Open menu (+ menu)
    const menu = document.createElement('div');
    menu.setAttribute('role', 'menu');
    document.body.appendChild(menu);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);
    menu.remove();

    // 7. Focused foreground app window blocks, minimized inert app window does NOT block
    const appWin = document.createElement('div');
    appWin.setAttribute('data-window-id', 'win-1');
    const winBody = document.createElement('div');
    winBody.tabIndex = 0;
    appWin.appendChild(winBody);
    document.body.appendChild(appWin);
    winBody.focus();
    fireEvent.keyDown(winBody, { key: 'PageDown', bubbles: true });
    expect(main.scrollTop).toBe(0);
    winBody.blur();
    appWin.setAttribute('inert', '');
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(680);
    appWin.remove();
    main.scrollTop = 0;
    fireEvent.scroll(main);

    // 8. Under Settings overlay
    view.rerender(<ShellHarness historyKey={key} pathname="/skills" settingsOpen />);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);

    // 9. Inside WorkbenchSplitShell (never double-handles)
    view.rerender(
      <ShellHarness historyKey={key} pathname="/skills">
        <div data-split-shell="true" />
      </ShellHarness>,
    );
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);

    // 10. Mobile width (isDesktop = false) stays untouched
    view.rerender(<ShellHarness historyKey={key} pathname="/skills" isDesktop={false} />);
    fireEvent.keyDown(window, { key: 'PageDown' });
    expect(main.scrollTop).toBe(0);
  });

  it('forwards vertical wheel over DesktopDragRegion to <main> while ignoring pinch-zoom and horizontal gestures', () => {
    const view = render(<ShellHarness historyKey={uniqueKey('drag-wheel')} pathname="/skills" />);
    const main = document.getElementById(APP_SHELL_SCROLL_ID)!;
    const dragRegion = view.getByTestId('drag-region');

    fireEvent.wheel(dragRegion, { deltaY: 120, deltaX: 0 });
    expect(main.scrollTop).toBe(120);

    // Pinch-zoom (ctrlKey) and horizontal trackpad swipes must not scroll vertically.
    fireEvent.wheel(dragRegion, { deltaY: 120, ctrlKey: true });
    expect(main.scrollTop).toBe(120);
    fireEvent.wheel(dragRegion, { deltaY: 20, deltaX: 90 });
    expect(main.scrollTop).toBe(120);
  });
});
