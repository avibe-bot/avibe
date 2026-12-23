/** @vitest-environment jsdom */

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { createRef, type ComponentProps } from 'react';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { count?: number }) => (options?.count === undefined ? key : `${key}:${options.count}`),
  }),
}));
vi.mock('../../context/ApiContext', () => ({ useApi: () => ({}) }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast: vi.fn() }) }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_chat: true, can_manage_instance: false, can_use_show_pages: false, can_use_vault_secrets: false },
  }),
}));
vi.mock('../../context/WindowManagerContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/WindowManagerContext')>()),
  useWindowManager: () => ({ focusedId: null, focusCanvas: vi.fn() }),
}));
vi.mock('../../lib/useIsDesktop', () => ({ isDesktopViewport: () => false, useIsDesktop: () => false }));
vi.mock('./Composer', () => ({ Composer: () => null }));

import { Transcript } from './ChatPage';
import type { WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { createLiveActivityStore, type ActivityGroup } from '../../lib/agentActivity';

type Props = ComponentProps<typeof Transcript>;

let clock = 0;
const makeMessage = (id: string, over: Partial<WorkbenchMessage>): WorkbenchMessage =>
  ({
    id,
    session_id: 'session-1',
    platform: 'avibe',
    content: {},
    metadata: {},
    created_at: new Date(Date.UTC(2026, 11, 7, 0, 0, clock++)).toISOString(),
    ...over,
  }) as WorkbenchMessage;

const userMessage = (id: string) =>
  makeMessage(id, { author: 'user', source: 'user', type: 'user', text: `User ${id}` });
const reply = (id: string) =>
  makeMessage(id, { author: 'agent', source: 'agent', type: 'result', text: `Reply ${id}` });
const failureNotice = (id: string, text = `Failure notice ${id}`) =>
  makeMessage(id, {
    author: 'agent',
    source: 'agent',
    type: 'notify',
    text,
    metadata: { event: 'backend_failure', backend: 'vibey', failure_id: `turn:${id}`, turn_id: id },
  });
const plainNotice = (id: string, text = `Notice ${id}`) =>
  makeMessage(id, { author: 'system', source: 'system', type: 'notify', text });

const renderTranscript = (over: Partial<Props>) => {
  const followingTailRef = createRef<boolean>() as React.MutableRefObject<boolean>;
  followingTailRef.current = true;
  const props: Props = {
    messages: [],
    session: { id: 'session-1', title: 'Session', agent_name: null, archived_at: null } as WorkbenchSession,
    agentDisplayName: null,
    working: false,
    hasOlder: false,
    loadingOlder: false,
    onLoadOlder: vi.fn().mockResolvedValue(true),
    needsLatestReload: false,
    onReloadLatest: vi.fn().mockResolvedValue(true),
    jumpTarget: null,
    onJumpHandled: vi.fn(),
    highlightedId: null,
    messageFontSize: 14,
    onQuickReply: vi.fn(),
    onFailureRetry: vi.fn(),
    provisionRequestsByMessage: new Map(),
    onVaultRequestResolved: vi.fn(),
    onQuoteSelection: vi.fn(),
    onAskInNewSession: vi.fn(),
    readOnly: false,
    followingTailRef,
    ...over,
  };
  const view = render(<MemoryRouter><Transcript {...props} /></MemoryRouter>);
  const rerender = (next: Partial<Props>) => {
    Object.assign(props, next);
    view.rerender(<MemoryRouter><Transcript {...props} /></MemoryRouter>);
  };
  return { ...view, rerender, followingTailRef };
};

const rendered = (id: string) => document.querySelector(`[data-message-id="${id}"]`);
const foldButton = (count: number) => screen.getByRole('button', { name: `chat.noticeGroup.earlier:${count}` });

describe('transcript consecutive notice folding', () => {
  beforeEach(() => {
    clock = 0;
    vi.stubGlobal('CSS', { escape: (value: string) => value });
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} });
    vi.stubGlobal('IntersectionObserver', class { observe() {} disconnect() {} unobserve() {} });
    vi.stubGlobal('requestAnimationFrame', () => 0);
    vi.stubGlobal('cancelAnimationFrame', () => {});
  });

  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it('shows only the newest notice with its Retry action, opens earlier notices above it, and folds back', () => {
    const notices = Array.from({ length: 10 }, (_, i) => failureNotice(`n${i + 1}`));
    renderTranscript({ messages: [userMessage('u1'), ...notices] });

    // Folded by default: only n10 is rendered, with a quiet fold line above it.
    for (let i = 1; i <= 9; i += 1) expect(rendered(`n${i}`)).toBeNull();
    expect(rendered('n10')).toBeTruthy();
    expect(rendered('n10')!.textContent).toContain('common.retry');
    const toggle = foldButton(9);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');

    // Open upward: n1..n9 appear above the fold line, which stays directly above n10.
    fireEvent.click(toggle);
    expect(foldButton(9).getAttribute('aria-expanded')).toBe('true');
    for (let i = 1; i <= 10; i += 1) expect(rendered(`n${i}`)).toBeTruthy();
    const order = [...document.querySelectorAll('[data-message-id], [data-notice-group]')].map(
      (el) => el.getAttribute('data-message-id') ?? 'FOLD',
    );
    expect(order).toEqual(['u1', 'n1', 'n2', 'n3', 'n4', 'n5', 'n6', 'n7', 'n8', 'n9', 'FOLD', 'n10']);

    // Fold back again.
    fireEvent.click(foldButton(9));
    expect(foldButton(9).getAttribute('aria-expanded')).toBe('false');
    for (let i = 1; i <= 9; i += 1) expect(rendered(`n${i}`)).toBeNull();
    expect(rendered('n10')).toBeTruthy();
  });

  it('keeps the newest notice at the same viewport position when opening and folding upward', () => {
    const history = Array.from({ length: 12 }, (_, i) => reply(`r${i + 1}`));
    const notices = Array.from({ length: 5 }, (_, i) => failureNotice(`n${i + 1}`));
    const view = renderTranscript({ messages: [...history, ...notices] });

    const scroller = view.getByTestId('chat-transcript');
    const column = scroller.firstElementChild!.firstElementChild!;
    let scrollTop = (column.children.length * 100) - 800; // at the bottom (600)
    Object.defineProperties(scroller, {
      clientHeight: { configurable: true, get: () => 800 },
      scrollHeight: { configurable: true, get: () => column.children.length * 100 },
      scrollTop: {
        configurable: true,
        get: () => scrollTop,
        set: (value: number) => {
          const max = Math.max(0, column.children.length * 100 - 800);
          scrollTop = Math.max(0, Math.min(max, value));
        },
      },
    });
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this === scroller) return { top: 0, bottom: 800, height: 800 } as DOMRect;
      if (this === column) return { top: -scrollTop, bottom: column.children.length * 100 - scrollTop, height: column.children.length * 100 } as DOMRect;
      const ancestor = [...column.children].find((child) => child === this || child.contains(this));
      const index = ancestor ? Array.prototype.indexOf.call(column.children, ancestor) : -1;
      const top = index < 0 ? 0 : index * 100 - scrollTop;
      return { top, bottom: top + 90, height: 90 } as DOMRect;
    });

    const newestTopBefore = rendered('n5')!.getBoundingClientRect().top;

    // Opening inserts 4 notices (400px) above the fold line and compensates scrollTop by +400px.
    fireEvent.click(foldButton(4));
    expect(rendered('n1')).toBeTruthy();
    expect(scrollTop).toBe(1000);
    expect(rendered('n5')!.getBoundingClientRect().top).toBe(newestTopBefore);

    // Closing removes those 4 notices (-400px) and restores scrollTop to 600px.
    fireEvent.click(foldButton(4));
    expect(rendered('n1')).toBeNull();
    expect(scrollTop).toBe(600);
    expect(rendered('n5')!.getBoundingClientRect().top).toBe(newestTopBefore);
  });

  it('keeps holding the fold bar after a bottom clamp when expanded notices grow asynchronously', () => {
    // Short chat that starts below viewport height (scrollTop = 0), then clamps at
    // the bottom when opened, and later grows as async FailureDetails load above the bar.
    let resizeCallback: (() => void) | null = null;
    vi.stubGlobal('ResizeObserver', class {
      constructor(cb: () => void) { resizeCallback = cb; }
      observe() {}
      unobserve() {}
      disconnect() {}
    });

    const notices = Array.from({ length: 10 }, (_, i) => failureNotice(`n${i + 1}`));
    const view = renderTranscript({ messages: [userMessage('u1'), ...notices], hasOlder: true });
    const scroller = view.getByTestId('chat-transcript');
    const column = scroller.firstElementChild!.firstElementChild!;

    let extraAbove = 0;
    let scrollTop = 0;
    const totalHeight = () => column.children.length * 100 + extraAbove;
    Object.defineProperties(scroller, {
      clientHeight: { configurable: true, get: () => 700 },
      scrollHeight: { configurable: true, get: totalHeight },
      scrollTop: {
        configurable: true,
        get: () => scrollTop,
        set: (value: number) => {
          const max = Math.max(0, totalHeight() - 700);
          scrollTop = Math.max(0, Math.min(max, value));
        },
      },
    });
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      if (this === scroller) return { top: 0, bottom: 700, height: 700 } as DOMRect;
      if (this === column) return { top: -scrollTop, bottom: totalHeight() - scrollTop, height: totalHeight() } as DOMRect;
      const ancestor = [...column.children].find((child) => child === this || child.contains(this));
      const index = ancestor ? Array.prototype.indexOf.call(column.children, ancestor) : -1;
      const foldIdx = [...column.children].findIndex((child) => child.hasAttribute('data-notice-group'));
      const shifted = foldIdx >= 0 && index >= foldIdx ? extraAbove : 0;
      const top = index < 0 ? 0 : index * 100 + shifted - scrollTop;
      return { top, bottom: top + 90, height: 90 } as DOMRect;
    });

    // Open: clamps scrollTop from 0 to maxScrollTop (1300 - 700 = 600), keeping n10 at the bottom.
    fireEvent.click(foldButton(9));
    expect(scrollTop).toBe(600);
    const newestTopAfterOpen = rendered('n10')!.getBoundingClientRect().top;

    // Async FailureDetails add 160px across the opened earlier notices above the fold bar.
    extraAbove = 160;
    resizeCallback?.();
    expect(scrollTop).toBe(760);
    expect(rendered('n10')!.getBoundingClientRect().top).toBe(newestTopAfterOpen);

    // If the browser delivers the queued scroll event for our own tail-pin write
    // after another async detail batch already grew scrollHeight, stay pinned and
    // catch up to the new bottom rather than detaching the reader from n10.
    fireEvent.scroll(scroller); // distance === 0 -> resumes following the tail
    extraAbove = 220;
    resizeCallback?.(); // pins scrollTop to 820
    expect(scrollTop).toBe(820);
    extraAbove = 360; // 140px more grows before the queued scroll event fires
    fireEvent.scroll(scroller);
    expect(scrollTop).toBe(960);
    expect(rendered('n10')!.getBoundingClientRect().top).toBe(newestTopAfterOpen);
  });

  it('grows a closed run cleanly when a new notice joins, and keeps an open run open', () => {
    const n1 = failureNotice('n1');
    const n2 = failureNotice('n2');
    const n3 = plainNotice('n3', 'Repeated delivery');
    const n4 = failureNotice('n4');
    const view = renderTranscript({ messages: [userMessage('u1'), n1, n2] });

    const barRow = foldButton(1).closest('[data-transcript-row]');
    expect(rendered('n1')).toBeNull();
    expect(rendered('n2')).toBeTruthy();

    // Closed run: n3 becomes visible, n2 moves into fold, count grows to 2, bar element survives.
    view.rerender({ messages: [userMessage('u1'), n1, n2, n3] });
    expect(rendered('n1')).toBeNull();
    expect(rendered('n2')).toBeNull();
    expect(rendered('n3')).toBeTruthy();
    expect(foldButton(2).closest('[data-transcript-row]')).toBe(barRow);

    // Open the run, then append n4: run stays open and all 4 notices are visible.
    fireEvent.click(foldButton(2));
    view.rerender({ messages: [userMessage('u1'), n1, n2, n3, n4] });
    expect(foldButton(3).getAttribute('aria-expanded')).toBe('true');
    for (const id of ['n1', 'n2', 'n3', 'n4']) expect(rendered(id)).toBeTruthy();
  });

  it('opens a folded notice run when Chat Find targets a match inside a folded notice', () => {
    const n1 = failureNotice('n1', 'Rate limit exceeded on relay-alpha');
    const n2 = failureNotice('n2', 'Model unavailable');
    const n3 = failureNotice('n3', 'Model unavailable');
    const view = renderTranscript({ messages: [userMessage('u1'), n1, n2, n3] });

    expect(rendered('n1')).toBeNull();

    // Targeting the visible newest notice leaves the fold closed.
    view.rerender({
      find: {
        query: 'Model',
        activeMatch: { messageId: 'n3', occurrenceInMessage: 0, globalIndex: 2 },
        matchedMessageIds: new Set(['n2', 'n3']),
        scrollNonce: 1,
      },
    });
    expect(rendered('n1')).toBeNull();
    expect(foldButton(2).getAttribute('aria-expanded')).toBe('false');

    // Stepping Find into folded notice n1 opens the run and highlights the match.
    view.rerender({
      find: {
        query: 'relay-alpha',
        activeMatch: { messageId: 'n1', occurrenceInMessage: 0, globalIndex: 1 },
        matchedMessageIds: new Set(['n1']),
        scrollNonce: 2,
      },
    });
    expect(foldButton(2).getAttribute('aria-expanded')).toBe('true');
    expect(rendered('n1')).toBeTruthy();
    expect(rendered('n1')!.querySelector('mark[data-chat-find-mark="active"]')?.textContent).toBe('relay-alpha');

    // The reader can still manually fold the run again without Find trapping it open.
    fireEvent.click(foldButton(2));
    expect(foldButton(2).getAttribute('aria-expanded')).toBe('false');
    expect(rendered('n1')).toBeNull();
  });

  it('leaves a single notice untouched and resets open state on session switch', () => {
    const n1 = failureNotice('n1');
    const n2 = failureNotice('n2');
    const view = renderTranscript({ messages: [userMessage('u1'), n1] });

    expect(document.querySelector('[data-notice-fold]')).toBeNull();
    expect(rendered('n1')).toBeTruthy();

    view.rerender({ messages: [userMessage('u1'), n1, n2] });
    fireEvent.click(foldButton(1));
    expect(foldButton(1).getAttribute('aria-expanded')).toBe('true');

    // Switching sessions clears in-memory open state so runs start folded again.
    view.rerender({
      session: { id: 'session-2', title: 'Other', agent_name: null, archived_at: null } as WorkbenchSession,
      messages: [userMessage('u2'), failureNotice('m1'), failureNotice('m2')],
    });
    expect(foldButton(1).getAttribute('aria-expanded')).toBe('false');
    expect(rendered('m1')).toBeNull();
    expect(rendered('m2')).toBeTruthy();
  });

  it('does not fold notices in the Workspace Notices system feed', () => {
    renderTranscript({
      session: { id: 'ses-workspace-notices', title: '工作区通知', visibility: 'system', agent_name: null, archived_at: null } as WorkbenchSession,
      messages: [failureNotice('w1'), failureNotice('w2'), failureNotice('w3')],
    });

    expect(document.querySelector('[data-notice-fold]')).toBeNull();
    expect(rendered('w1')).toBeTruthy();
    expect(rendered('w2')).toBeTruthy();
    expect(rendered('w3')).toBeTruthy();
  });

  it('keeps an Activity chip anchored before the first notice visible while folded and never duplicates it when opened', () => {
    const leadingChip: ActivityGroup = {
      id: 'act_failed_1',
      anchorMessageId: 'n1',
      anchorPosition: 'before',
      open: false,
      status: 'failed',
      steps: 2,
      durationMs: 1200,
    };
    const beforeAnchor = new Map<string, ActivityGroup[]>([['n1', [leadingChip]]]);
    renderTranscript({
      messages: [userMessage('u1'), failureNotice('n1'), plainNotice('n2', 'Repeated delivery')],
      activity: {
        enabled: true,
        beforeAnchor,
        afterAnchor: new Map(),
        topGroups: [],
        liveStore: createLiveActivityStore(),
        hasLiveRows: false,
        cardExpanded: false,
        onToggleCard: vi.fn(),
        expanded: {},
        loading: {},
        error: {},
        onToggleGroup: vi.fn(),
        onRetryGroup: vi.fn(),
        showToolCalls: false,
        onToggleTools: vi.fn(),
      },
    });

    // Folded: n1 is hidden, n2 is visible, and the leading Activity chip stays visible above the fold bar.
    expect(rendered('n1')).toBeNull();
    expect(rendered('n2')).toBeTruthy();
    const chipFolded = document.querySelectorAll('[data-transcript-key="activity:act_failed_1"]');
    expect(chipFolded).toHaveLength(1);
    const chipEl = chipFolded[0];

    // Opened: chip stays mounted once right above n1 (no duplicate, same element).
    fireEvent.click(foldButton(1));
    expect(rendered('n1')).toBeTruthy();
    const chipOpened = document.querySelectorAll('[data-transcript-key="activity:act_failed_1"]');
    expect(chipOpened).toHaveLength(1);
    expect(chipOpened[0]).toBe(chipEl);

    const order = [
      ...document.querySelectorAll('[data-message-id], [data-notice-group], [data-transcript-key="activity:act_failed_1"]'),
    ].map((el) => el.getAttribute('data-message-id') ?? el.getAttribute('data-transcript-key') ?? 'FOLD');
    expect(order).toEqual(['u1', 'activity:act_failed_1', 'n1', 'notice-group:n1', 'n2']);
  });
});
