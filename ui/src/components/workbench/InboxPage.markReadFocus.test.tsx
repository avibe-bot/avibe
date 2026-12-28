/* @vitest-environment jsdom */

import { useEffect, useState } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { InboxSession } from '../../context/ApiContext';
import { writeInboxFilter } from '../../lib/inboxFilterMemory';
import { InboxPage } from './InboxPage';

const harness = vi.hoisted(() => ({
  sessions: [] as InboxSession[],
  unreadBySession: {} as Record<string, number>,
  setUnread: null as null | ((next: Record<string, number>) => void),
  markRead: vi.fn(),
  finePointer: true,
}));

vi.mock('../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => {
    const [unreadBySession, setUnreadBySession] = useState<Record<string, number>>(() => harness.unreadBySession);
    useEffect(() => {
      harness.setUnread = setUnreadBySession;
    }, []);
    return {
      inboxSessions: harness.sessions,
      unreadBySession,
      unreadLoaded: true,
      feedStatus: 'loaded' as const,
      loading: false,
      loadingMore: false,
      nextCursor: null,
      totalUnread: Object.values(unreadBySession).reduce((sum, n) => sum + n, 0),
      unreadSessions: Object.values(unreadBySession).filter((n) => n > 0).length,
      badgeTotal: Object.values(unreadBySession).reduce((sum, n) => sum + n, 0),
      refresh: vi.fn(),
      loadMore: vi.fn(),
      markRead: (sessionId: string) => {
        harness.markRead(sessionId);
        setUnreadBySession((prev) => {
          const next = { ...prev };
          delete next[sessionId];
          return next;
        });
        return Promise.resolve(true);
      },
      markAllRead: vi.fn(),
      commitMarkAllRead: vi.fn(),
      activateFeed: () => () => undefined,
    };
  },
}));

vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({ capabilities: { can_chat: true, can_read_instance: false } }),
}));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));
vi.mock('../ui/markdown', () => ({ Markdown: ({ content }: { content: string }) => <p>{content}</p> }));

const makeRow = (id: string): InboxSession => ({
  session_id: id,
  title: `Chat ${id}`,
  scope_id: null,
  project_id: null,
  project_name: null,
  last_activity_at: '2026-12-28T01:00:00Z',
  last_message_author: 'agent',
  preview_text: `Reply ${id}`,
  preview_at: null,
  unread_count: 1,
  unread: true,
});

function rowLink(sessionId: string): HTMLAnchorElement {
  const link = document.querySelector<HTMLAnchorElement>(
    `[data-inbox-session-id="${sessionId}"]:not([data-flip-ghost] *) a[href]`,
  );
  if (!link) throw new Error(`Missing row link for ${sessionId}`);
  return link;
}

function rowMarkButton(sessionId: string): HTMLButtonElement {
  const row = document.querySelector<HTMLElement>(`[data-flip-id="${sessionId}"]:not([data-flip-ghost])`);
  const btn = row?.querySelector<HTMLButtonElement>('[data-inbox-mark]');
  if (!btn) throw new Error(`Missing mark button for ${sessionId}`);
  return btn;
}

function mountUnreadPage(ids: string[], finePointer = true) {
  harness.finePointer = finePointer;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn(() => ({
      matches: finePointer,
      media: '(hover: hover) and (pointer: fine)',
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    })),
  });
  harness.sessions = ids.map(makeRow);
  harness.unreadBySession = Object.fromEntries(ids.map((id) => [id, 1]));
  writeInboxFilter('unread');
  return render(
    <MemoryRouter initialEntries={['/inbox']}>
      <InboxPage onOpenSearch={() => {}} />
    </MemoryRouter>,
  );
}

beforeEach(() => {
  harness.markRead.mockClear();
  harness.setUnread = null;
});

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
});

describe('InboxPage keyboard focus after marking a row read on the Unread tab', () => {
  it.each([
    ['desktop fine pointer', true],
    ['touch VoiceOver / keyboard', false],
  ])('moves focus on Enter to the next row link, then previous row link at the end, then Unread tab when empty (%s)', async (_label, finePointer) => {
    const user = userEvent.setup();
    mountUnreadPage(['s1', 's2', 's3'], finePointer);

    // 1. Middle row -> next row's link (s3)
    const btn2 = rowMarkButton('s2');
    btn2.focus();
    await user.keyboard('{Enter}');
    expect(harness.markRead).toHaveBeenCalledWith('s2');
    expect(document.activeElement).toBe(rowLink('s3'));

    // 2. Last row -> row before's link (s1)
    const btn3 = rowMarkButton('s3');
    btn3.focus();
    await user.keyboard('{Enter}');
    expect(harness.markRead).toHaveBeenCalledWith('s3');
    expect(document.activeElement).toBe(rowLink('s1'));

    // 3. Only row left -> Unread tab
    const btn1 = rowMarkButton('s1');
    btn1.focus();
    await user.keyboard('{Enter}');
    expect(harness.markRead).toHaveBeenCalledWith('s1');
    const unreadTab = screen.getByRole('tab', { name: /workbench.inbox.filterUnread/ });
    expect(document.activeElement).toBe(unreadTab);
  });

  it('does not move focus when a row is read elsewhere (another device)', () => {
    mountUnreadPage(['s1', 's2', 's3']);

    // Focus sits on s2's link while another device reads s1: focus stays on s2's link.
    const s2Link = rowLink('s2');
    s2Link.focus();
    act(() => {
      harness.setUnread?.({ s2: 1, s3: 1 });
    });
    expect(document.activeElement).toBe(s2Link);

    // Even if focus was inside s2 when another device reads s2, our handler never jumps focus to s3.
    const s2Btn = rowMarkButton('s2');
    s2Btn.focus();
    act(() => {
      harness.setUnread?.({ s3: 1 });
    });
    expect(document.activeElement).not.toBe(rowLink('s3'));
    expect(document.activeElement).not.toBe(screen.getByRole('tab', { name: /workbench.inbox.filterUnread/ }));
  });

  it('does not move focus after a mouse click on the mark-read button (even when focus was inside the row)', async () => {
    const user = userEvent.setup();
    mountUnreadPage(['s1', 's2']);

    rowLink('s1').focus();
    const btn1 = rowMarkButton('s1');
    await user.click(btn1);
    expect(harness.markRead).toHaveBeenCalledWith('s1');
    expect(document.activeElement).not.toBe(rowLink('s2'));
  });

  it('does not move focus after a finger swipe on touch', () => {
    mountUnreadPage(['s1', 's2'], false);

    rowLink('s1').focus();
    const row = document.querySelector<HTMLElement>('[data-flip-id="s1"]:not([data-flip-ghost])')!;
    const card = row.querySelector<HTMLElement>('[data-inbox-session-id="s1"]')!;
    vi.spyOn(row, 'getBoundingClientRect').mockReturnValue({
      top: 0, bottom: 54, left: 0, right: 300, width: 300, height: 54, x: 0, y: 0, toJSON: () => ({}),
    });
    const dispatchPointer = (type: string, x: number, at: number) => {
      const event = new Event(type, { bubbles: true, cancelable: true });
      Object.defineProperties(event, {
        pointerId: { value: 1 },
        pointerType: { value: 'touch' },
        isPrimary: { value: true },
        button: { value: 0 },
        clientX: { value: x },
        clientY: { value: 20 },
        timeStamp: { value: at },
      });
      act(() => {
        card.dispatchEvent(event);
      });
    };
    dispatchPointer('pointerdown', 260, 0);
    dispatchPointer('pointermove', 240, 16);
    dispatchPointer('pointermove', 140, 32);
    dispatchPointer('pointerup', 140, 532);

    expect(harness.markRead).toHaveBeenCalledWith('s1');
    expect(document.activeElement).not.toBe(rowLink('s2'));
  });

  it('does not move focus when click fires while focus is outside the leaving row', () => {
    mountUnreadPage(['s1', 's2']);

    const unreadTab = screen.getByRole('tab', { name: /workbench.inbox.filterUnread/ });
    unreadTab.focus();
    // Synthetic click on s1's button while focus is outside s1 -> focus stays on the tab, not s2's link.
    fireEvent.click(rowMarkButton('s1'));
    expect(document.activeElement).toBe(unreadTab);
  });

  it('uses preventScroll: true when the next row is in sight and false when out of sight', async () => {
    const user = userEvent.setup();
    Object.defineProperty(window, 'innerHeight', { configurable: true, value: 800 });
    mountUnreadPage(['s1', 's2', 's3']);

    const link2 = rowLink('s2');
    vi.spyOn(link2, 'getBoundingClientRect').mockReturnValue({
      top: 120, bottom: 174, left: 0, right: 400, width: 400, height: 54, x: 0, y: 120, toJSON: () => ({}),
    });
    const focus2 = vi.spyOn(link2, 'focus');

    rowMarkButton('s1').focus();
    await user.keyboard('{Enter}');
    expect(focus2).toHaveBeenCalledWith({ preventScroll: true });

    const link3 = rowLink('s3');
    vi.spyOn(link3, 'getBoundingClientRect').mockReturnValue({
      top: 950, bottom: 1004, left: 0, right: 400, width: 400, height: 54, x: 0, y: 950, toJSON: () => ({}),
    });
    const focus3 = vi.spyOn(link3, 'focus');

    rowMarkButton('s2').focus();
    await user.keyboard('{Enter}');
    expect(focus3).toHaveBeenCalledWith({ preventScroll: false });
  });
});
