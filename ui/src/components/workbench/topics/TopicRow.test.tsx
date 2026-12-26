/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useParams } from 'react-router-dom';

import { WorkbenchProjectsActionsContext, type WorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import type { TopicRowData } from '@/lib/topicList/types';
import { FINGER_HELD_ATTRIBUTE } from '@/lib/fingerHold';
import { LONG_PRESS_CLICK_GRACE_MS } from './longPressGuard';
import { TOPIC_LONG_PRESS_MS, TopicRow } from './TopicRow';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'topics.unreadCount') return `${opts?.count} unread`;
      if (key === 'common.relative.justNow') return 'just now';
      if (key === 'common.relative.minutesAgo') return `${opts?.count}m ago`;
      if (key === 'common.relative.hoursAgo') return `${opts?.count}h ago`;
      if (key === 'workbench.untitledSession') return 'Untitled topic';
      return key;
    },
  }),
}));

function makeTopic(overrides: Partial<TopicRowData> = {}): TopicRowData {
  return {
    id: 'ses_maple',
    scope_id: 'avibe::project::proj_maple',
    project_id: 'proj_maple',
    title: 'Design notes for spring release',
    agent_id: 'agent_vibey',
    agent_name: 'Vibey',
    agent_backend: 'vibey',
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    pinned: false,
    agent_status: 'idle',
    workdir: '/workspace/maple',
    native_session_id: 'native_maple',
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-20T00:00:00Z',
    last_active_at: '2026-12-01T00:00:00Z',
    partner: null,
    sentence: {
      text: 'Drafted the three milestone options for review.',
      message_id: 'msg_1',
      at: '2026-12-23T09:58:00Z',
    },
    sorted_at: '2026-12-23T09:58:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...overrides,
  };
}

const ChatDestination = () => <div data-testid="chat-page">{useParams().sessionId}</div>;

function renderRow(props: React.ComponentProps<typeof TopicRow>, renameSession = vi.fn().mockResolvedValue(undefined)) {
  const actions = { renameSession } as unknown as WorkbenchProjectsActions;
  return render(
    <WorkbenchProjectsActionsContext.Provider value={actions}>
      <MemoryRouter initialEntries={['/projects']}>
        <Routes>
          <Route path="/projects" element={<TopicRow {...props} />} />
          <Route path="/chat/:sessionId" element={<ChatDestination />} />
        </Routes>
      </MemoryRouter>
    </WorkbenchProjectsActionsContext.Provider>,
  );
}

describe('TopicRow (phone)', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-23T10:00:00Z'));
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('shows 24px face, running dot on face (no second dot), title, sentence, and relative time from sorted_at', () => {
    renderRow({
      topic: makeTopic({ agent_status: 'running' }),
      unread: 0,
    });

    const link = screen.getByRole('link');
    expect(link.getAttribute('href')).toBe('/chat/ses_maple');
    expect(link.className).toContain('min-h-[3.375rem]');
    expect(link.className).toContain('select-none');
    expect(link.querySelectorAll('[data-topic-running]').length).toBe(1);
    expect(screen.getByText('Design notes for spring release')).toBeTruthy();
    expect(screen.getByText('Drafted the three milestone options for review.')).toBeTruthy();
    // sorted_at is 2 minutes ago (not last_active_at from Dec 1).
    const timeEl = screen.getByText('2m ago');
    expect(timeEl).toBeTruthy();
    // Everything inside the link is pointer-events-none so Presence replacing the timestamp
    // with an unread badge never orphans a touch target in real browsers.
    expect(timeEl.closest('.pointer-events-none')).toBeTruthy();
    expect(link.firstElementChild?.className).toContain('pointer-events-none');
    expect(link.getAttribute('aria-label')).toContain('Design notes for spring release');
    expect(link.getAttribute('aria-label')).toContain('Vibey');
    expect(link.getAttribute('aria-label')).toContain('workbench.sessionStatus.running');
    expect(link.getAttribute('aria-label')).toContain('2m ago');
  });

  it('keeps the same row height when sentence is null and shows unread badge instead of time', () => {
    renderRow({
      topic: makeTopic({ sentence: null }),
      unread: 4,
    });

    const link = screen.getByRole('link');
    expect(link.className).toContain('min-h-[3.375rem]');
    expect(link.querySelector('[data-unread-count]')?.textContent).toBe('4');
    expect(screen.queryByText('2m ago')).toBeNull();
    expect(link.getAttribute('aria-label')).toContain('4 unread');
    expect(link.getAttribute('aria-label')).toContain('2m ago');
  });

  it('opens onMenu on long press without navigating to the chat', () => {
    const onMenu = vi.fn();
    const onOpen = vi.fn();
    renderRow({ topic: makeTopic(), unread: 0, onMenu, onOpen });

    const link = screen.getByRole('link');
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });

    expect(onMenu).toHaveBeenCalledTimes(1);
    expect(onMenu).toHaveBeenCalledWith(expect.objectContaining({ id: 'ses_maple' }), link, 'sheet');

    // Releasing the long press must NOT open the chat.
    fireEvent.pointerUp(link);
    fireEvent.click(link);
    expect(onOpen).not.toHaveBeenCalled();
    expect(screen.queryByTestId('chat-page')).toBeNull();
  });

  it('lets nothing be selected from a finger\'s press until it is lifted, the opened sheet included', () => {
    renderRow({ topic: makeTopic(), unread: 0, onMenu: vi.fn() });
    const link = screen.getByRole('link');
    const root = document.documentElement;
    fireEvent.pointerDown(link, { button: 0, pointerType: 'touch', clientX: 20, clientY: 20 });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    act(() => { vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS + 1_000); });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    fireEvent.pointerUp(document.body, { pointerType: 'touch' });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
  });

  it('opens the same menu by the ⋯ at the end of the row, and has none where there is nothing to do', () => {
    const onMenu = vi.fn();
    const topic = makeTopic();
    const view = renderRow({ topic, unread: 0, onMenu });
    const trigger = screen.getByRole('button', { name: 'workbench.sessionActions' });
    fireEvent.click(trigger);
    expect(onMenu).toHaveBeenCalledWith(topic, trigger, 'sheet');
    view.unmount();
    renderRow({ topic: makeTopic({ capabilities: { can_chat: false, can_move: false, can_edit: false } }), unread: 0, onMenu });
    expect(screen.queryByRole('button', { name: 'workbench.sessionActions' })).toBeNull();
  });

  it('cancels long press on pointer move or scroll, and lets normal tap open the chat', () => {
    const onMenu = vi.fn();
    const onOpen = vi.fn();
    renderRow({ topic: makeTopic(), unread: 0, onMenu, onOpen });

    const link = screen.getByRole('link');
    // Scroll cancels pending long press.
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(200);
    });
    fireEvent.scroll(window);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onMenu).not.toHaveBeenCalled();

    // Drag > 8px cancels pending long press.
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerMove(link, { clientX: 20, clientY: 36 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onMenu).not.toHaveBeenCalled();

    // Normal quick tap opens the chat.
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    fireEvent.pointerUp(link);
    fireEvent.click(link);
    expect(onOpen).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId('chat-page').textContent).toBe('ses_maple');
  });

  it('supports inline rename when renaming is true', async () => {
    const renameSession = vi.fn().mockResolvedValue(undefined);
    const onRenameDone = vi.fn();
    renderRow({ topic: makeTopic(), unread: 0, renaming: true, onRenameDone }, renameSession);

    const input = screen.getByRole('textbox') as HTMLInputElement;
    fireEvent.change(input, { target: { value: 'Updated spring notes' } });
    fireEvent.keyDown(input, { key: 'Enter' });

    expect(onRenameDone).toHaveBeenCalledTimes(1);
    expect(renameSession).toHaveBeenCalledWith('proj_maple', 'ses_maple', 'Updated spring notes');
  });

  it('draws a still red dot on the face for a failed topic (no ping, no second dot)', () => {
    renderRow({
      topic: makeTopic({ agent_status: 'failed' }),
      unread: 0,
    });

    const link = screen.getByRole('link');
    const failedMark = link.querySelector('[data-topic-failed]');
    expect(failedMark).toBeTruthy();
    expect(link.querySelector('[data-topic-running]')).toBeNull();
    expect(failedMark?.querySelector('.animate-ping')).toBeNull();
    expect(link.getAttribute('aria-label')).toContain('workbench.sessionStatus.failed');
  });

  it('opens onMenu via Shift+F10, ContextMenu key, and right-click without double-firing on touch long press', () => {
    const onMenu = vi.fn();
    renderRow({ topic: makeTopic(), unread: 0, onMenu });

    const link = screen.getByRole('link');
    fireEvent.keyDown(link, { key: 'F10', shiftKey: true });
    fireEvent.keyDown(link, { key: 'ContextMenu' });
    fireEvent.contextMenu(link);
    expect(onMenu).toHaveBeenCalledTimes(3);
  });

  it('swallows the lift click on a newly opened sheet button after long press until the next pointerdown', () => {
    const onPin = vi.fn();
    let sheetOpen = false;
    const onMenu = vi.fn(() => {
      sheetOpen = true;
    });
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    const renderWithSheet = () => (
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter initialEntries={['/projects']}>
          <Routes>
            <Route
              path="/projects"
              element={
                <>
                  <TopicRow topic={makeTopic()} unread={0} onMenu={onMenu} />
                  {sheetOpen && (
                    <button type="button" data-testid="sheet-pin" onClick={onPin}>
                      Pin
                    </button>
                  )}
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>
    );

    const view = render(renderWithSheet());
    const link = screen.getByRole('link');
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    expect(onMenu).toHaveBeenCalledTimes(1);
    view.rerender(renderWithSheet());

    // Synthetic click on lift hitting the newly mounted Pin button is swallowed!
    const pinBtn = screen.getByTestId('sheet-pin');
    fireEvent.click(pinBtn);
    expect(onPin).not.toHaveBeenCalled();

    // A deliberate second press + click succeeds.
    fireEvent.pointerDown(pinBtn, { button: 0 });
    fireEvent.click(pinBtn);
    expect(onPin).toHaveBeenCalledTimes(1);
  });

  it('disarms the long-press click guard 100ms after lift so a screen-reader click without pointerdown works on first try', () => {
    const onPin = vi.fn();
    let sheetOpen = false;
    const onMenu = vi.fn(() => {
      sheetOpen = true;
    });
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    const renderWithSheet = () => (
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter initialEntries={['/projects']}>
          <Routes>
            <Route
              path="/projects"
              element={
                <>
                  <TopicRow topic={makeTopic()} unread={0} onMenu={onMenu} />
                  {sheetOpen && (
                    <button type="button" data-testid="sheet-pin" onClick={onPin}>
                      Pin
                    </button>
                  )}
                </>
              }
            />
          </Routes>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>
    );

    const view = render(renderWithSheet());
    const link = screen.getByRole('link');
    fireEvent.pointerDown(link, { button: 0, clientX: 20, clientY: 20 });
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
    });
    view.rerender(renderWithSheet());

    // User lifts finger (no stray click emitted by engine); 100ms later guard disarms.
    fireEvent.pointerUp(window);
    act(() => {
      vi.advanceTimersByTime(LONG_PRESS_CLICK_GRACE_MS);
    });

    // Screen reader activates Pin directly via click() with no preceding pointerdown -> works on first try!
    fireEvent.click(screen.getByTestId('sheet-pin'));
    expect(onPin).toHaveBeenCalledTimes(1);
  });
});
