/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter, Route, Routes, useParams } from 'react-router-dom';

import { WorkbenchProjectsActionsContext, type WorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import type { TopicRowData } from '@/lib/topicList/types';
import { FINGER_HELD_ATTRIBUTE } from '@/lib/fingerHold';
import { LONG_PRESS_CLICK_GRACE_MS } from './longPressGuard';
import { TOPIC_LONG_PRESS_MS, TopicRow } from './TopicRow';
import { TopicRowsSkeleton } from './TopicRowsSkeleton';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'topics.unreadCount') return `${opts?.count} unread`;
      if (key === 'topics.summary.image') return 'Image';
      if (key === 'topics.summary.imageNamed') return `Image: ${opts?.name}`;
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

  it('shows 24px face, running dot on face, title on line 1, and summary + tabular time on line 2', () => {
    renderRow({
      topic: makeTopic({ agent_status: 'running', pinned: true, context_edited: true }),
      unread: 0,
    });

    const link = screen.getByRole('link');
    expect(link.getAttribute('href')).toBe('/chat/ses_maple');
    expect(link.className).toContain('min-h-[3.375rem]');
    expect(link.className).toContain('select-none');
    expect(link.querySelectorAll('[data-topic-running]').length).toBe(1);

    const textColumn = link.children[1] as HTMLElement;
    const [line1, line2] = Array.from(textColumn.children) as HTMLElement[];
    expect(line1.textContent).toContain('Design notes for spring release');
    expect(line1.querySelector('[data-session-context-edited]')).toBeTruthy();
    expect(line1.textContent).not.toContain('2m ago');

    // Line 2: items-baseline gap-4 with summary on the left and tabular-nums time on the right.
    expect(line2.className).toContain('items-baseline');
    expect(line2.className).toContain('gap-4');
    const summaryEl = screen.getByText('Drafted the three milestone options for review.');
    const timeEl = screen.getByText('2m ago');
    expect(line2.contains(summaryEl)).toBe(true);
    expect(line2.contains(timeEl)).toBe(true);
    expect(summaryEl.className).toContain('text-muted');
    expect(timeEl.className).toContain('tabular-nums');
    expect(timeEl.className).toContain('text-muted');

    // Everything inside the link is pointer-events-none so touches always target the link itself.
    expect(timeEl.closest('.pointer-events-none')).toBeTruthy();
    expect(link.firstElementChild?.className).toContain('pointer-events-none');
    expect(link.getAttribute('aria-label')).toContain('Design notes for spring release');
    expect(link.getAttribute('aria-label')).toContain('Vibey');
    expect(link.getAttribute('aria-label')).toContain('workbench.sessionStatus.running');
    expect(link.getAttribute('aria-label')).toContain('2m ago');
  });

  it('keeps the time on line 2 beside an unread count, keeps muted summary ink, and keeps height when sentence is null', () => {
    const view = renderRow({
      topic: makeTopic({ sentence: { text: 'CI is green.', message_id: 'm2', at: '2026-12-23T09:58:00Z' } }),
      unread: 4,
    });

    const link = screen.getByRole('link');
    const [line1, line2] = Array.from((link.children[1] as HTMLElement).children) as HTMLElement[];
    expect(line1.querySelector('[data-unread-count]')?.textContent).toBe('4');
    expect(line1.textContent).not.toContain('2m ago');
    expect(line2.textContent).toContain('2m ago');
    expect(screen.getByText('CI is green.').className).toContain('text-muted');
    view.unmount();

    renderRow({
      topic: makeTopic({ sentence: null }),
      unread: 128,
    });

    const emptyLink = screen.getByRole('link');
    expect(emptyLink.className).toContain('min-h-[3.375rem]');
    expect(emptyLink.querySelector('[data-unread-count]')?.textContent).toBe('99+');
    const [, emptyLine2] = Array.from((emptyLink.children[1] as HTMLElement).children) as HTMLElement[];
    expect(emptyLine2.children[0].textContent).toBe('');
    expect(emptyLine2.children[1].textContent).toBe('2m ago');
    expect(emptyLink.getAttribute('aria-label')).toContain('128 unread');
    expect(emptyLink.getAttribute('aria-label')).toContain('2m ago');
  });

  it('renders localized image summaries for named and unnamed pictures and works when kind is absent', () => {
    const view = renderRow({
      topic: makeTopic({
        sentence: { kind: 'image', text: 'Onboarding, step two', message_id: 'm_img', at: '2026-12-23T09:58:00Z' },
      }),
      unread: 0,
    });
    expect(screen.getByText('Image: Onboarding, step two')).toBeTruthy();
    view.unmount();

    const unnamed = renderRow({
      topic: makeTopic({
        sentence: { kind: 'image', text: '', message_id: 'm_img2', at: '2026-12-23T09:58:00Z' },
      }),
      unread: 0,
    });
    expect(screen.getByText('Image')).toBeTruthy();
    unnamed.unmount();

    renderRow({
      topic: makeTopic({
        sentence: { text: 'Legacy server answer', message_id: 'm_old', at: '2026-12-23T09:58:00Z' },
      }),
      unread: 0,
    });
    expect(screen.getByText('Legacy server answer')).toBeTruthy();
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

  it('starts selectNothingWhileHeld across the whole width of the row, including a touch at the far right', () => {
    renderRow({ topic: makeTopic(), unread: 0, onMenu: vi.fn() });
    const link = screen.getByRole('link');
    const row = link.parentElement as HTMLElement;
    const trigger = screen.getByRole('button', { name: 'workbench.sessionActions' });
    const root = document.documentElement;

    // The hidden action button takes no layout space and no pointer events, so the link spans the whole row.
    expect(row.className).toContain('relative');
    expect(link.className).toContain('flex-1');
    expect(trigger.className).toContain('sr-only');
    expect(trigger.className).toContain('pointer-events-none');

    // Touch near the far right edge (e.g. x=382 of a 390px phone row) starts finger-hold selection guard.
    fireEvent.pointerDown(link, { button: 0, pointerType: 'touch', pointerId: 7, clientX: 382, clientY: 28 });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    act(() => { vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS + 1_000); });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
    fireEvent.pointerUp(document.body, { pointerType: 'touch', pointerId: 7 });
    expect(root.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
  });

  it('keeps the action button sr-only until keyboard focus for VoiceOver/keyboard, and omits it when read-only', () => {
    const onMenu = vi.fn();
    const topic = makeTopic();
    const view = renderRow({ topic, unread: 0, onMenu });
    const trigger = screen.getByRole('button', { name: 'workbench.sessionActions' });
    expect(trigger.className).toContain('sr-only');
    expect(trigger.className).toContain('pointer-events-none');
    expect(trigger.className).toContain('focus-visible:not-sr-only');
    expect(trigger.className).toContain('focus-visible:pointer-events-auto');
    expect(trigger.className).toContain('focus-visible:absolute');
    fireEvent.click(trigger);
    expect(onMenu).toHaveBeenCalledWith(topic, trigger, 'sheet');
    view.unmount();
    renderRow({ topic: makeTopic({ capabilities: { can_chat: false, can_move: false, can_edit: false } }), unread: 0, onMenu });
    expect(screen.queryByRole('button', { name: 'workbench.sessionActions' })).toBeNull();
  });

  it('draws TopicRowsSkeleton with title alone on line 1 and summary + time on line 2', () => {
    const { container } = render(<TopicRowsSkeleton rows={2} />);
    const rowEls = Array.from(container.querySelectorAll('.min-h-\\[3\\.375rem\\]'));
    expect(rowEls).toHaveLength(2);
    const col = rowEls[0].children[1] as HTMLElement;
    const [line1, line2] = Array.from(col.children) as HTMLElement[];
    expect(line1.children).toHaveLength(1);
    expect(line2.className).toContain('items-baseline');
    expect(line2.children).toHaveLength(2);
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
