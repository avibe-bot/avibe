/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter, Route, Routes, useParams } from 'react-router-dom';

import type { ApiContextType, WorkbenchProject } from '@/context/ApiContext';
import { ApiContext } from '@/context/apiContextInstance';
import { ToastContext, type ToastContextType } from '@/context/ToastContext';
import { WorkbenchProjectsActionsContext, type WorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { FINGER_HELD_ATTRIBUTE } from '@/lib/fingerHold';
import {
  TopicListHoldProvider,
  useTopicListHoldController,
  type TopicListHoldController,
} from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';

import { SortableProjectList } from '../SortableProjectList';
import { closeActiveSwipe } from '../useCardSwipe';
import { SidebarTopicRow } from './SidebarTopicRow';
import { TopicGroup } from './TopicGroup';
import { TOPIC_LONG_PRESS_MS, TopicRow } from './TopicRow';
import { TopicRowLeaveHost } from './TopicRowLeaveHost';
import { SIDEBAR_TOPIC_ROW_SWIPE_WIDTH, TOPIC_ROW_SWIPE_WIDTH } from './TopicSwipeAction';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
    i18n: { resolvedLanguage: 'en', language: 'en' },
  }),
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => ({
    capabilities: { can_chat: true, can_manage_projects: true },
  }),
}));

vi.mock('@/lib/topicList/useTopicUnread', () => ({
  useTopicUnread: () => ({
    of: () => 0,
    total: () => 0,
    beyond: () => 0,
    all: () => 0,
  }),
}));

function makeTopic(id: string, overrides: Partial<TopicRowData> = {}): TopicRowData {
  return {
    id,
    scope_id: `avibe::topic::${id}`,
    project_id: null,
    title: `Topic ${id}`,
    agent_id: null,
    agent_name: null,
    agent_backend: null,
    agent_variant: null,
    model: null,
    reasoning_effort: null,
    status: 'active',
    visibility: 'topic',
    pinned: false,
    agent_status: 'idle',
    workdir: '/workspace/maple',
    native_session_id: null,
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-20T00:00:00Z',
    last_active_at: '2026-12-20T00:00:00Z',
    partner: 'main',
    sentence: {
      text: 'Latest reply line',
      message_id: `msg_${id}`,
      at: '2026-12-23T09:58:00Z',
    },
    sorted_at: '2026-12-23T09:58:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...overrides,
  };
}

function makeChat(id: string, overrides: Partial<TopicRowData> = {}): TopicRowData {
  return makeTopic(id, {
    scope_id: 'avibe::project::proj_maple',
    project_id: 'proj_maple',
    visibility: 'foreground',
    partner: null,
    agent_id: 'agent_vibey',
    agent_name: 'Vibey',
    agent_backend: 'vibey',
    native_session_id: `native_${id}`,
    ...overrides,
  });
}

function dispatchPointer(
  target: EventTarget,
  type: string,
  x: number,
  y: number,
  at: number,
  opts: { pointerType?: string; pointerId?: number; button?: number } = {},
) {
  const event = new Event(type, { bubbles: true, cancelable: true });
  Object.defineProperties(event, {
    pointerId: { value: opts.pointerId ?? 1 },
    pointerType: { value: opts.pointerType ?? 'touch' },
    isPrimary: { value: true },
    button: { value: opts.button ?? 0 },
    clientX: { value: x },
    clientY: { value: y },
    timeStamp: { value: at },
  });
  act(() => {
    target.dispatchEvent(event);
  });
}

function swipePoints(
  target: EventTarget,
  points: [number, number][],
  { flick = false, pointerType = 'touch', pointerId = 1 } = {},
) {
  const [first, ...rest] = points;
  dispatchPointer(target, 'pointerdown', first[0], first[1], 0, { pointerType, pointerId });
  rest.forEach(([x, y], index) => {
    dispatchPointer(target, 'pointermove', x, y, 16 * (index + 1), { pointerType, pointerId });
  });
  const last = points[points.length - 1];
  dispatchPointer(target, 'pointerup', last[0], last[1], 16 * rest.length + (flick ? 16 : 500), {
    pointerType,
    pointerId,
  });
}

function pullLeft(target: EventTarget, dxAfterLock: number, { flick = false, pointerId = 1 } = {}) {
  swipePoints(
    target,
    [
      [260, 100],
      [248, 100], // 12 px left -> crosses 10 px lock; offset starts from here
      [248 - dxAfterLock, 100],
    ],
    { flick, pointerId },
  );
}

function pullRight(target: EventTarget, dxAfterLock: number, { flick = false, pointerId = 1 } = {}) {
  swipePoints(
    target,
    [
      [120, 100],
      [132, 100], // 12 px right -> crosses 10 px lock
      [132 + dxAfterLock, 100],
    ],
    { flick, pointerId },
  );
}

const ChatDestination = () => <div data-testid="chat-page">{useParams().sessionId}</div>;

const rowOuter = (id: string) => document.querySelector<HTMLElement>(`[data-flip-id="${id}"]`)!;
const rowSlider = (id: string) => rowOuter(id).querySelector<HTMLElement>('[data-swipe-slider]')!;
const rowLink = (id: string) => rowOuter(id).querySelector<HTMLElement>(`[data-topic="${id}"]`)!;
const rowSwipeButton = (id: string) =>
  rowOuter(id).querySelector<HTMLButtonElement>('[data-topic-swipe-action]');

function mockRowWidths(...ids: string[]) {
  for (const id of ids) {
    const el = rowOuter(id);
    if (el) {
      vi.spyOn(el, 'getBoundingClientRect').mockReturnValue({ width: 358, height: 54 } as DOMRect);
    }
  }
}

function HoldProbe({
  onController,
  children,
}: {
  onController: (ctrl: TopicListHoldController) => void;
  children: React.ReactNode;
}) {
  const hold = useTopicListHoldController();
  onController(hold);
  return <TopicListHoldProvider controller={hold}>{children}</TopicListHoldProvider>;
}

describe('TopicRow swipe to end / archive', () => {
  beforeEach(() => {
    closeActiveSwipe();
  });

  afterEach(() => {
    closeActiveSwipe();
    cleanup();
    vi.restoreAllMocks();
    vi.useRealTimers();
    document.documentElement.removeAttribute(FINGER_HELD_ATTRIBUTE);
  });

  it('opens and stays past half width, springs back short of half, opens on flick, and resists a long pull without committing', () => {
    const onLeave = vi.fn();
    const topic = makeTopic('t_end');
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter initialEntries={['/projects']}>
          <Routes>
            <Route path="/projects" element={<TopicRow topic={topic} unread={0} onLeave={onLeave} />} />
            <Route path="/chat/:sessionId" element={<ChatDestination />} />
          </Routes>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_end');

    const link = rowLink('t_end');
    const btn = rowSwipeButton('t_end')!;
    expect(btn).toBeTruthy();
    expect(btn.dataset.topicSwipeAction).toBe('end');
    expect(btn.getAttribute('aria-label')).toBe('topics.menu.end');
    expect(btn.textContent).toContain('topics.swipe.end');
    // Covered: hidden from keyboard & screen readers.
    expect(btn.getAttribute('aria-hidden')).toBe('true');
    expect(btn.tabIndex).toBe(-1);

    // Short slow pull (< half of 78 = 39): springs back closed.
    pullLeft(link, 25);
    expect(rowSlider('t_end').style.transform).toBe('');
    expect(btn.getAttribute('aria-hidden')).toBe('true');
    expect(btn.tabIndex).toBe(-1);
    expect(onLeave).not.toHaveBeenCalled();

    // Past half width (45 >= 39): opens and STAYS at -78px.
    pullLeft(link, 45);
    expect(rowSlider('t_end').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(btn.getAttribute('aria-hidden')).toBeNull();
    expect(btn.tabIndex).toBe(0);
    expect(onLeave).not.toHaveBeenCalled();

    // Pull back to the right past half -> closes.
    pullRight(link, 48);
    expect(rowSlider('t_end').style.transform).toBe('');
    expect(btn.getAttribute('aria-hidden')).toBe('true');

    // Flick left short of half (30px fast): opens and stays.
    pullLeft(link, 30, { flick: true });
    expect(rowSlider('t_end').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);

    // Close again via right flick.
    pullRight(link, 30, { flick: true });
    expect(rowSlider('t_end').style.transform).toBe('');

    // Long pull (260px): follows with rising resistance (< 260px) and NEVER commits on release; rests at -78px.
    dispatchPointer(link, 'pointerdown', 320, 100, 0);
    dispatchPointer(link, 'pointermove', 308, 100, 16);
    dispatchPointer(link, 'pointermove', 48, 100, 32);
    const liveMatch = /translateX\((-?[\d.]+)px\)/.exec(rowSlider('t_end').style.transform);
    expect(liveMatch).toBeTruthy();
    const liveOffset = Number(liveMatch![1]);
    expect(liveOffset).toBeLessThan(-TOPIC_ROW_SWIPE_WIDTH);
    expect(Math.abs(liveOffset)).toBeLessThan(260);
    dispatchPointer(link, 'pointerup', 48, 100, 532);
    expect(rowSlider('t_end').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(onLeave).not.toHaveBeenCalled();
  });

  it('moves ordinary chats to Archive, does not move read-only or archived rows, and never moves to the right from rest', () => {
    const onLeave = vi.fn();
    const chat = makeChat('t_chat');
    const archived = makeTopic('t_archived', { status: 'archived' });
    const readonly = makeTopic('t_ro', { capabilities: { can_chat: false, can_move: true, can_edit: true } });
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter initialEntries={['/projects']}>
          <TopicRow topic={chat} unread={0} onLeave={onLeave} />
          <TopicRow topic={archived} unread={0} onLeave={onLeave} />
          <TopicRow topic={readonly} unread={0} onLeave={onLeave} />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_chat', 't_archived', 't_ro');

    // Ordinary chat moves left and reveals Archive button.
    const chatBtn = rowSwipeButton('t_chat')!;
    expect(chatBtn).toBeTruthy();
    expect(chatBtn.dataset.topicSwipeAction).toBe('archive');
    expect(chatBtn.getAttribute('aria-label')).toBe('workbench.sessionArchive');
    expect(chatBtn.textContent).toContain('topics.swipe.archive');
    expect(chatBtn.parentElement?.className).toContain('bg-pink-soft');
    expect(chatBtn.className).toContain('text-pink-ink');

    // Never moves to the right from rest.
    dispatchPointer(rowLink('t_chat'), 'pointerdown', 100, 100, 0);
    dispatchPointer(rowLink('t_chat'), 'pointermove', 112, 100, 16);
    dispatchPointer(rowLink('t_chat'), 'pointermove', 220, 100, 32);
    expect(rowSlider('t_chat').style.transform).toBe('');
    dispatchPointer(rowLink('t_chat'), 'pointerup', 220, 100, 532);

    // Pull left opens it.
    pullLeft(rowLink('t_chat'), 50);
    expect(rowSlider('t_chat').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);

    // Archived and read-only rows have no swipe button and do not move at all.
    expect(rowSwipeButton('t_archived')).toBeNull();
    expect(rowSwipeButton('t_ro')).toBeNull();
    for (const id of ['t_archived', 't_ro']) {
      dispatchPointer(rowLink(id), 'pointerdown', 260, 100, 0);
      dispatchPointer(rowLink(id), 'pointermove', 248, 100, 16);
      dispatchPointer(rowLink(id), 'pointermove', 160, 100, 32);
      expect(rowSlider(id).style.transform).toBe('');
      dispatchPointer(rowLink(id), 'pointerup', 160, 100, 532);
    }
  });

  it('closes on tap on itself (no chat open, no long press, no finger-held), tap on another row (only closes), tap elsewhere (runs), scroll, second row, Escape, visibilitychange, and unmount, releasing hold every time', () => {
    vi.useFakeTimers();
    const onOpen = vi.fn();
    const onMenu = vi.fn();
    const onOutside = vi.fn();
    const onLeave = vi.fn();
    let holdCtrl!: TopicListHoldController;
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;

    const view = render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter initialEntries={['/projects']}>
          <Routes>
            <Route
              path="/projects"
              element={
                <HoldProbe onController={(c) => { holdCtrl = c; }}>
                  <button type="button" data-testid="outside" onClick={onOutside}>Outside</button>
                  <TopicRow topic={makeTopic('t_a')} unread={0} onMenu={onMenu} onLeave={onLeave} onOpen={onOpen} />
                  <TopicRow topic={makeTopic('t_b')} unread={0} onMenu={onMenu} onLeave={onLeave} onOpen={onOpen} />
                </HoldProbe>
              }
            />
            <Route path="/chat/:sessionId" element={<ChatDestination />} />
          </Routes>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_a', 't_b');

    const releaseAndVerify = () => {
      act(() => {
        vi.advanceTimersByTime(1100);
      });
      expect(holdCtrl.isHeld()).toBe(false);
    };

    // 1. Open row A -> list is held; no lingering finger-held attribute.
    pullLeft(rowLink('t_a'), 50);
    expect(rowSlider('t_a').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(holdCtrl.isHeld()).toBe(true);
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);

    // 2. Tap on row A itself -> closes, does NOT open chat, starts NO long press, sets NO finger-held.
    dispatchPointer(rowLink('t_a'), 'pointerdown', 120, 100, 0, { pointerId: 2 });
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS + 50);
    });
    expect(onMenu).not.toHaveBeenCalled();
    dispatchPointer(rowLink('t_a'), 'pointerup', 120, 100, 600, { pointerId: 2 });
    fireEvent.click(rowLink('t_a'), { detail: 1 });
    expect(rowSlider('t_a').style.transform).toBe('');
    expect(onOpen).not.toHaveBeenCalled();
    expect(screen.queryByTestId('chat-page')).toBeNull();
    releaseAndVerify();

    // 3. Tap on another row (row B) while row A is open -> closes A ONLY, does NOT open B, no long press on B.
    pullLeft(rowLink('t_a'), 50);
    expect(holdCtrl.isHeld()).toBe(true);
    dispatchPointer(rowLink('t_b'), 'pointerdown', 120, 160, 0, { pointerId: 3 });
    expect(rowSlider('t_a').style.transform).toBe('');
    expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);
    act(() => {
      vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS + 50);
    });
    expect(onMenu).not.toHaveBeenCalled();
    dispatchPointer(rowLink('t_b'), 'pointerup', 120, 160, 600, { pointerId: 3 });
    fireEvent.click(rowLink('t_b'), { detail: 1 });
    expect(onOpen).not.toHaveBeenCalled();
    expect(screen.queryByTestId('chat-page')).toBeNull();
    releaseAndVerify();

    // 4. Tap anywhere else -> closes A AND outside button still fires.
    pullLeft(rowLink('t_a'), 50);
    const outside = screen.getByTestId('outside');
    dispatchPointer(outside, 'pointerdown', 20, 20, 0, { pointerId: 4 });
    dispatchPointer(outside, 'pointerup', 20, 20, 50, { pointerId: 4 });
    fireEvent.click(outside, { detail: 1 });
    expect(rowSlider('t_a').style.transform).toBe('');
    expect(onOutside).toHaveBeenCalledTimes(1);
    releaseAndVerify();

    // 5. Scroll closes open row.
    pullLeft(rowLink('t_a'), 50);
    act(() => {
      window.dispatchEvent(new Event('scroll'));
    });
    expect(rowSlider('t_a').style.transform).toBe('');
    releaseAndVerify();

    // 6. Pulling a second row closes the first and opens the second (one open at a time).
    pullLeft(rowLink('t_a'), 50);
    pullLeft(rowLink('t_b'), 50, { pointerId: 5 });
    expect(rowSlider('t_a').style.transform).toBe('');
    expect(rowSlider('t_b').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(holdCtrl.isHeld()).toBe(true);

    // 7. Escape closes open row.
    act(() => {
      window.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    });
    expect(rowSlider('t_b').style.transform).toBe('');
    releaseAndVerify();

    // 8. Background (visibilitychange -> hidden) closes open row.
    pullLeft(rowLink('t_a'), 50);
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(rowSlider('t_a').style.transform).toBe('');
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    releaseAndVerify();

    // 9. Unmount while open releases the hold cleanly.
    pullLeft(rowLink('t_a'), 50);
    expect(holdCtrl.isHeld()).toBe(true);
    view.unmount();
    act(() => {
      vi.advanceTimersByTime(1100);
    });
    expect(holdCtrl.isHeld()).toBe(false);
  });

  it('calls the leave action only once on a double tap of the revealed button', () => {
    const onLeave = vi.fn();
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow topic={makeTopic('t_dbl')} unread={0} onLeave={onLeave} />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_dbl');

    pullLeft(rowLink('t_dbl'), 50);
    const btn = rowSwipeButton('t_dbl')!;
    fireEvent.click(btn);
    fireEvent.click(btn);
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(rowSlider('t_dbl').style.transform).toBe('');
  });

  it('TopicRowLeaveHost ends partner topics with Undo toast and opens ArchiveSessionDialog for ordinary chats while holding the list', async () => {
    const archiveSession = vi.fn().mockResolvedValue(undefined);
    const restoreSession = vi.fn().mockResolvedValue({ session: makeTopic('t_end') });
    const getArchivePreview = vi.fn().mockResolvedValue({ tasks: 0, watches: 0, runs: 0, queued: 0 });
    const showToast = vi.fn();
    let holdCtrl!: TopicListHoldController;

    const partnerTopic = makeTopic('t_end');
    const ordinaryChat = makeChat('t_arch', { title: 'Release notes chat' });
    const api = { restoreSession, getArchivePreview } as unknown as ApiContextType;
    const toast = { showToast } as unknown as ToastContextType;
    const actions = { archiveSession, renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;

    const { rerender } = render(
      <ApiContext.Provider value={api}>
        <ToastContext.Provider value={toast}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <MemoryRouter>
              <HoldProbe onController={(c) => { holdCtrl = c; }}>
                <TopicRowLeaveHost topic={partnerTopic} onDone={vi.fn()} />
              </HoldProbe>
            </MemoryRouter>
          </WorkbenchProjectsActionsContext.Provider>
        </ToastContext.Provider>
      </ApiContext.Provider>,
    );

    await waitFor(() => expect(archiveSession).toHaveBeenCalledWith(null, 't_end'));
    expect(archiveSession).toHaveBeenCalledTimes(1);
    expect(showToast).toHaveBeenCalledWith(
      'topics.ended',
      'success',
      expect.objectContaining({ label: 'common.undo' }),
    );
    // Trigger Undo from the toast action -> calls restoreSession.
    const toastAction = showToast.mock.calls[0][2] as { onClick: () => void };
    toastAction.onClick();
    await waitFor(() => expect(restoreSession).toHaveBeenCalledWith('t_end'));

    // Now test ordinary chat -> opens ArchiveSessionDialog, does NOT archive until confirmed, holds list.
    archiveSession.mockClear();
    const onDone = vi.fn();
    rerender(
      <ApiContext.Provider value={api}>
        <ToastContext.Provider value={toast}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <MemoryRouter>
              <HoldProbe onController={(c) => { holdCtrl = c; }}>
                <TopicRowLeaveHost topic={ordinaryChat} onDone={onDone} />
              </HoldProbe>
            </MemoryRouter>
          </WorkbenchProjectsActionsContext.Provider>
        </ToastContext.Provider>
      </ApiContext.Provider>,
    );

    expect(holdCtrl.isHeld()).toBe(true);
    expect(archiveSession).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByRole('button', { name: 'workbench.archiveSession.confirm' })).toBeTruthy());

    // Closing via Cancel leaves the chat unarchived and notifies onDone.
    fireEvent.click(screen.getByRole('button', { name: 'common.cancel' }));
    expect(archiveSession).not.toHaveBeenCalled();
    expect(onDone).toHaveBeenCalledWith('t_arch');

    // Re-open and confirm -> archives once.
    onDone.mockClear();
    rerender(
      <ApiContext.Provider value={api}>
        <ToastContext.Provider value={toast}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <MemoryRouter>
              <HoldProbe onController={(c) => { holdCtrl = c; }}>
                <TopicRowLeaveHost topic={null} onDone={onDone} />
              </HoldProbe>
            </MemoryRouter>
          </WorkbenchProjectsActionsContext.Provider>
        </ToastContext.Provider>
      </ApiContext.Provider>,
    );
    rerender(
      <ApiContext.Provider value={api}>
        <ToastContext.Provider value={toast}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <MemoryRouter>
              <HoldProbe onController={(c) => { holdCtrl = c; }}>
                <TopicRowLeaveHost topic={ordinaryChat} onDone={onDone} />
              </HoldProbe>
            </MemoryRouter>
          </WorkbenchProjectsActionsContext.Provider>
        </ToastContext.Provider>
      </ApiContext.Provider>,
    );
    const confirmBtn = await screen.findByRole('button', { name: 'workbench.archiveSession.confirm' });
    await waitFor(() => expect((confirmBtn as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(confirmBtn);
    await waitFor(() => expect(archiveSession).toHaveBeenCalledWith('proj_maple', 't_arch'));
  });

  it('supports touch swipe on SidebarTopicRow (iPad) and leaves mouse untouched', () => {
    const onLeave = vi.fn();
    const onNavigate = vi.fn();
    const topic = makeTopic('s_ipad');
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <SidebarTopicRow
            topic={topic}
            inGroup={false}
            unread={0}
            canManageMetadata
            onNavigate={onNavigate}
            onLeave={onLeave}
          />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('s_ipad');

    const row = rowLink('s_ipad');
    // Mouse drag does not move the sidebar row.
    swipePoints(row, [[200, 30], [188, 30], [100, 30]], { pointerType: 'mouse' });
    expect(rowSlider('s_ipad').style.transform).toBe('');

    // Touch drag opens it to SIDEBAR_TOPIC_ROW_SWIPE_WIDTH and tapping the button calls onLeave once.
    pullLeft(row, 48);
    expect(rowSlider('s_ipad').style.transform).toBe(`translateX(-${SIDEBAR_TOPIC_ROW_SWIPE_WIDTH}px)`);
    const btn = rowSwipeButton('s_ipad')!;
    expect(btn.getAttribute('aria-hidden')).toBeNull();
    fireEvent.click(btn);
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(onNavigate).not.toHaveBeenCalled();
  });

  it('does not start a SortableProjectList drag (300ms hold) from a TopicRow inside a TopicGroup', () => {
    vi.useFakeTimers();
    const onReorder = vi.fn().mockResolvedValue(undefined);
    const onLeave = vi.fn();
    const projects: WorkbenchProject[] = [
      {
        id: 'proj_1',
        scope_id: 'avibe::project::proj_1',
        display_name: 'Alpha',
        folder_path: '/w/alpha',
        created_at: '2026-01-01T00:00:00Z',
        last_active_at: '2026-12-23T09:58:00Z',
        archived: false,
        capabilities: { can_chat: true, has_folder: true },
      },
      {
        id: 'proj_2',
        scope_id: 'avibe::project::proj_2',
        display_name: 'Beta',
        folder_path: '/w/beta',
        created_at: '2026-01-01T00:00:00Z',
        last_active_at: '2026-12-23T09:57:00Z',
        archived: false,
        capabilities: { can_chat: true, has_folder: true },
      },
    ];
    const topic = makeChat('t_in_proj', { project_id: 'proj_1' });
    const actions = {
      renameSession: vi.fn(),
      renameProject: vi.fn(),
      archiveProject: vi.fn(),
      createSessionForProject: vi.fn(),
    } as unknown as WorkbenchProjectsActions;

    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <SortableProjectList projects={projects} mobile disabled={false} onReorder={onReorder}>
            {(project, dragHandle) => (
              <TopicGroup
                key={project.id}
                project={project}
                dragHandle={dragHandle}
                open={project.id === 'proj_1'}
                rows={project.id === 'proj_1' ? [topic] : []}
                loading={false}
                loadingMore={false}
                error={false}
                showMore={false}
                onToggle={vi.fn()}
                onReload={vi.fn()}
                onLeaveToChat={vi.fn()}
                onLoadMore={vi.fn()}
                onTopicLeave={onLeave}
              />
            )}
          </SortableProjectList>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_in_proj');

    const link = rowLink('t_in_proj');
    // Touch-hold for 400ms (past SortableProjectList's 300ms TouchSensor delay) on the topic row.
    fireEvent.touchStart(link, { touches: [{ clientX: 200, clientY: 120 }] });
    act(() => {
      vi.advanceTimersByTime(400);
    });
    expect(document.querySelector('[data-project-drag-preview]')).toBeNull();
    fireEvent.touchEnd(link, { touches: [] });
    expect(onReorder).not.toHaveBeenCalled();

    // Swiping left on that row still opens its Archive button cleanly.
    pullLeft(link, 50);
    expect(rowSlider('t_in_proj').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
  });

  it('drops the pending swipe gesture when long press fires so a drifting finger cannot open the row behind the sheet', () => {
    vi.useFakeTimers();
    const onMenu = vi.fn();
    const onLeave = vi.fn();
    let holdCtrl!: TopicListHoldController;
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <HoldProbe onController={(c) => { holdCtrl = c; }}>
            <TopicRow topic={makeTopic('t_lp')} unread={0} onMenu={onMenu} onLeave={onLeave} />
            <SidebarTopicRow
              topic={makeTopic('s_lp')}
              inGroup={false}
              unread={0}
              canManageMetadata
              onNavigate={vi.fn()}
              onMenu={onMenu}
              onLeave={onLeave}
            />
          </HoldProbe>
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_lp', 's_lp');

    // Neither row clips focus rings on itself (surrounding card / scrolling list clips at its edge).
    expect(rowOuter('t_lp').className).not.toContain('overflow-x-clip');
    expect(rowOuter('s_lp').className).not.toContain('overflow-x-clip');

    for (const id of ['t_lp', 's_lp']) {
      onMenu.mockClear();
      const target = id === 't_lp' ? rowLink(id) : rowLink(id).querySelector('button')!;
      dispatchPointer(target, 'pointerdown', 240, 100, 0, { pointerId: 9 });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(onMenu).toHaveBeenCalledTimes(1);

      // Finger stays down and drifts 60 px left, then lifts.
      dispatchPointer(target, 'pointermove', 228, 100, 600, { pointerId: 9 });
      dispatchPointer(target, 'pointermove', 180, 100, 616, { pointerId: 9 });
      dispatchPointer(target, 'pointerup', 180, 100, 700, { pointerId: 9 });

      expect(onMenu).toHaveBeenCalledTimes(1);
      expect(rowSlider(id).style.transform).toBe('');
      expect(rowSwipeButton(id)?.getAttribute('aria-hidden')).toBe('true');
      act(() => {
        vi.advanceTimersByTime(1100);
      });
      expect(holdCtrl.isHeld()).toBe(false);
    }
  });
});
