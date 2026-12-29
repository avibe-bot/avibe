/* @vitest-environment jsdom */

import { useState } from 'react';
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
import { SIDEBAR_TOPIC_ROW_SWIPE_WIDTH, TOPIC_ROW_SWIPE_WIDTH, type TopicSwipeButton } from './TopicSwipeAction';
import type { TopicMark } from './useMarkTopic';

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
const swipeButton = (id: string, action: TopicSwipeButton) =>
  rowOuter(id).querySelector<HTMLButtonElement>(`[data-topic-swipe-action="${action}"]`);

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

describe('TopicRow swipe: marking to the left, end / archive to the right', () => {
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

  it.each([
    { to: 'left', sign: -1, pull: pullLeft, back: pullRight, far: [320, 308, 48], action: 'unread', full: 'workbench.inbox.markUnread', short: 'workbench.inbox.markUnread', fill: 'bg-wash' },
    { to: 'right', sign: 1, pull: pullRight, back: pullLeft, far: [60, 72, 332], action: 'end', full: 'topics.menu.end', short: 'topics.swipe.end', fill: 'bg-mint-soft' },
  ] as const)('pulled to the $to opens and stays past half width, springs back short of half, opens on flick, and resists a long pull without committing', ({ sign, pull, back, far, action, full, short, fill }) => {
    const onLeave = vi.fn();
    const onMark = vi.fn();
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow topic={makeTopic('t_pull')} unread={0} onLeave={onLeave} onMark={onMark} />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_pull');

    const link = rowLink('t_pull');
    const btn = swipeButton('t_pull', action)!;
    const open = `translateX(${sign * TOPIC_ROW_SWIPE_WIDTH}px)`;
    expect(btn.getAttribute('aria-label')).toBe(full);
    expect(btn.textContent).toContain(short);
    expect(btn.parentElement?.className).toContain(fill);
    // Covered: hidden from keyboard & screen readers.
    expect(btn.getAttribute('aria-hidden')).toBe('true');
    expect(btn.tabIndex).toBe(-1);

    // Short slow pull (< half of 78 = 39): springs back closed.
    pull(link, 25);
    expect(rowSlider('t_pull').style.transform).toBe('');
    expect(btn.getAttribute('aria-hidden')).toBe('true');

    // Past half width (45 >= 39): opens and STAYS, and only this side is there to press.
    pull(link, 45);
    expect(rowSlider('t_pull').style.transform).toBe(open);
    expect(btn.getAttribute('aria-hidden')).toBeNull();
    expect(btn.tabIndex).toBe(0);
    expect(rowOuter('t_pull').querySelectorAll('[data-topic-swipe-action][tabindex="0"]')).toHaveLength(1);

    // Pulled back past half -> closes.
    back(link, 48);
    expect(rowSlider('t_pull').style.transform).toBe('');
    expect(btn.getAttribute('aria-hidden')).toBe('true');

    // Flicked short of half (30px fast): opens and stays. Flicked back: closes.
    pull(link, 30, { flick: true });
    expect(rowSlider('t_pull').style.transform).toBe(open);
    back(link, 30, { flick: true });
    expect(rowSlider('t_pull').style.transform).toBe('');

    // Long pull (260px): follows with rising resistance (< 260px) and NEVER commits on release.
    dispatchPointer(link, 'pointerdown', far[0], 100, 0);
    dispatchPointer(link, 'pointermove', far[1], 100, 16);
    dispatchPointer(link, 'pointermove', far[2], 100, 32);
    const live = Number(/translateX\((-?[\d.]+)px\)/.exec(rowSlider('t_pull').style.transform)![1]) * sign;
    expect(live).toBeGreaterThan(TOPIC_ROW_SWIPE_WIDTH);
    expect(live).toBeLessThan(260);
    dispatchPointer(link, 'pointerup', far[2], 100, 532);
    expect(rowSlider('t_pull').style.transform).toBe(open);
    expect(onLeave).not.toHaveBeenCalled();
    expect(onMark).not.toHaveBeenCalled();
  });

  it.each([
    ['marking', pullLeft, pullRight, -1],
    ['ending', pullRight, pullLeft, 1],
  ] as const)('an open row (%s) pulled far back only closes; its other side takes a stroke of its own', (_, pull, back, sign) => {
    render(
      <MemoryRouter>
        <TopicRow topic={makeTopic('t_back')} unread={0} onLeave={vi.fn()} onMark={vi.fn()} />
      </MemoryRouter>,
    );
    mockRowWidths('t_back');
    const link = rowLink('t_back');

    for (const flick of [false, true]) {
      pull(link, 60);
      expect(rowSlider('t_back').style.transform).toBe(`translateX(${sign * TOPIC_ROW_SWIPE_WIDTH}px)`);
      back(link, 200, { flick });
      expect(rowSlider('t_back').style.transform).toBe('');
      expect(rowOuter('t_back').querySelector('[data-topic-swipe-action][tabindex="0"]')).toBeNull();
    }
    back(link, 60);
    expect(rowSlider('t_back').style.transform).toBe(`translateX(${-sign * TOPIC_ROW_SWIPE_WIDTH}px)`);
  });

  it.each([
    ['marking', pullLeft, pullRight, -1],
    ['ending', pullRight, pullLeft, 1],
  ] as const)('a row caught while it springs shut (%s) stops at rest as well', (_, pull, back, sign) => {
    // jsdom has no animations and settles at once; here the spring stays under way.
    const animate = vi.fn(() => ({ finished: new Promise(() => {}), cancel: vi.fn() }));
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
    Object.defineProperty(HTMLElement.prototype, 'animate', { configurable: true, value: animate });
    try {
      render(
        <MemoryRouter>
          <TopicRow topic={makeTopic('t_caught')} unread={0} onLeave={vi.fn()} onMark={vi.fn()} />
        </MemoryRouter>,
      );
      mockRowWidths('t_caught');
      const link = rowLink('t_caught');
      pull(link, 60);
      act(() => closeActiveSwipe());
      expect(rowOuter('t_caught').querySelector('[data-topic-swipe-action][tabindex="0"]')).toBeNull();
      expect(animate).toHaveBeenCalled();
      // Half way back when the finger takes it.
      rowSlider('t_caught').style.transform = `translateX(${sign * 40}px)`;

      const x = sign > 0 ? 300 : 60;
      dispatchPointer(link, 'pointerdown', x, 100, 0);
      dispatchPointer(link, 'pointermove', x - sign * 12, 100, 16);
      dispatchPointer(link, 'pointermove', x - sign * 200, 100, 32);
      expect(rowSlider('t_caught').style.transform).toBe('translateX(0px)');
      dispatchPointer(link, 'pointerup', x - sign * 200, 100, 48);
      expect(rowSlider('t_caught').style.transform).toBe('');
      expect(rowOuter('t_caught').querySelector('[data-topic-swipe-action][tabindex="0"]')).toBeNull();
      back(link, 60);
      expect(rowSlider('t_caught').style.transform).toBe(`translateX(${-sign * TOPIC_ROW_SWIPE_WIDTH}px)`);
    } finally {
      Reflect.deleteProperty(HTMLElement.prototype, 'animate');
      vi.unstubAllGlobals();
    }
  });

  it.each(['phone', 'sidebar'] as const)('marks unread and takes it back with one more pull, and nothing else happens (%s)', (surface) => {
    const onLeave = vi.fn();
    const onOpen = vi.fn();
    const marks: TopicMark[] = [];
    function Marked() {
      const [unread, setUnread] = useState(0);
      const onMark = (_: TopicRowData, mark: TopicMark) => {
        marks.push(mark);
        setUnread(mark === 'unread' ? 1 : 0);
      };
      const row = { topic: makeTopic('t_mark'), unread, onLeave, onMark };
      return surface === 'phone'
        ? <TopicRow {...row} onOpen={onOpen} />
        : <SidebarTopicRow {...row} inGroup={false} canManageMetadata onNavigate={onOpen} />;
    }
    render(<MemoryRouter><Marked /></MemoryRouter>);
    mockRowWidths('t_mark');
    const row = rowLink('t_mark');
    const count = () => rowOuter('t_mark').querySelector('[data-unread-count]')?.textContent ?? '';

    pullLeft(row, 60);
    fireEvent.click(swipeButton('t_mark', 'unread')!);
    expect(rowSlider('t_mark').style.transform).toBe('');
    expect(count()).toBe('1');
    // The button keeps its word while it slides away, and turns when the row is pulled again.
    expect(swipeButton('t_mark', 'read')).toBeNull();

    pullLeft(row, 60);
    expect(swipeButton('t_mark', 'unread')).toBeNull();
    fireEvent.click(swipeButton('t_mark', 'read')!);
    expect(rowSlider('t_mark').style.transform).toBe('');
    expect(marks).toEqual(['unread', 'read']);

    pullLeft(row, 60);
    expect(swipeButton('t_mark', 'unread')).toBeTruthy();
    expect(onLeave).not.toHaveBeenCalled();
    expect(onOpen).not.toHaveBeenCalled();
  });

  it('turns the word also for a flick that begins and ends within one render', () => {
    const onMark = vi.fn();
    const row = (unread: number) => (
      <MemoryRouter><TopicRow topic={makeTopic('t_flick')} unread={unread} onMark={onMark} /></MemoryRouter>
    );
    const { rerender } = render(row(0));
    mockRowWidths('t_flick');
    pullLeft(rowLink('t_flick'), 60);
    fireEvent.click(swipeButton('t_flick', 'unread')!);
    rerender(row(1));

    act(() => pullLeft(rowLink('t_flick'), 30, { flick: true }));
    expect(rowSlider('t_flick').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(swipeButton('t_flick', 'unread')).toBeNull();
    fireEvent.click(swipeButton('t_flick', 'read')!);
    expect(onMark.mock.calls.map(([, mark]) => mark)).toEqual(['unread', 'read']);
  });

  it.each(['phone', 'sidebar'] as const)('after a mark, a finger leaves no focus in the row and a keyboard goes on from it, the new number in place (%s)', async (surface) => {
    function Marked() {
      const [unread, setUnread] = useState(0);
      const row = { topic: makeTopic('t_focus'), unread, onMark: (_: TopicRowData, mark: TopicMark) => setUnread(mark === 'unread' ? 1 : 0) };
      return surface === 'phone' ? <TopicRow {...row} /> : <SidebarTopicRow {...row} inGroup={false} canManageMetadata onNavigate={vi.fn()} />;
    }
    render(<MemoryRouter><Marked /></MemoryRouter>);
    mockRowWidths('t_focus');
    const row = rowLink('t_focus');
    const press = surface === 'phone' ? row : row.querySelector('button')!;
    const focused = vi.fn(() => rowOuter('t_focus').querySelector('[data-unread-count]')?.textContent ?? '');
    press.addEventListener('focus', focused);

    pullLeft(row, 60);
    swipeButton('t_focus', 'unread')!.focus();
    fireEvent.click(swipeButton('t_focus', 'unread')!, { detail: 1 });
    await act(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    expect(rowOuter('t_focus').contains(document.activeElement)).toBe(false);

    pullLeft(row, 60);
    fireEvent.click(swipeButton('t_focus', 'read')!, { detail: 1 });
    pullLeft(row, 60);
    swipeButton('t_focus', 'unread')!.focus();
    fireEvent.click(swipeButton('t_focus', 'unread')!, { detail: 0 });
    await waitFor(() => expect(document.activeElement).toBe(press));
    expect(focused.mock.results.map(({ value }) => value)).toEqual(['1']);
  });

  it.each([
    ['a partner’s topic', makeTopic('t_right'), ['end', 'unread']],
    ['an ordinary chat', makeChat('t_right'), ['archive', 'unread']],
    ['who may write but not end', makeTopic('t_right', { capabilities: { can_chat: true, can_move: false, can_edit: false } }), ['unread']],
    ['no word in it yet', makeTopic('t_right', { sentence: null }), ['end']],
    ['who may only read', makeTopic('t_right', { capabilities: { can_chat: false, can_move: true, can_edit: true } }), []],
    ['an archived chat', makeTopic('t_right', { status: 'archived' }), []],
  ] as const)('moves only toward what the reader may do: %s', (_, topic, expected) => {
    for (const surface of ['phone', 'sidebar'] as const) {
      const row = { topic, unread: 0, onLeave: vi.fn(), onMark: vi.fn() };
      const { unmount } = render(
        <MemoryRouter>
          {surface === 'phone'
            ? <TopicRow {...row} />
            : <SidebarTopicRow {...row} inGroup={false} canManageMetadata onNavigate={vi.fn()} />}
        </MemoryRouter>,
      );
      mockRowWidths('t_right');
      const shown = [...rowOuter('t_right').querySelectorAll<HTMLElement>('[data-topic-swipe-action]')];
      expect(shown.map((button) => button.dataset.topicSwipeAction)).toEqual(expected);

      const width = surface === 'phone' ? TOPIC_ROW_SWIPE_WIDTH : SIDEBAR_TOPIC_ROW_SWIPE_WIDTH;
      pullRight(rowLink('t_right'), 60);
      expect(rowSlider('t_right').style.transform).toBe(expected.some((action) => action !== 'unread') ? `translateX(${width}px)` : '');
      act(() => closeActiveSwipe());
      pullLeft(rowLink('t_right'), 60);
      expect(rowSlider('t_right').style.transform).toBe(expected.some((action) => action === 'unread') ? `translateX(-${width}px)` : '');
      unmount();
    }
  });

  it('closes on tap on itself (no chat open, no long press, no finger-held), tap on another row (only closes), tap elsewhere (runs), scroll, second row, Escape, visibilitychange, and unmount, releasing hold every time', () => {
    vi.useFakeTimers();
    const onOpen = vi.fn();
    const onMenu = vi.fn();
    const onOutside = vi.fn();
    const onMark = vi.fn();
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
                  <TopicRow topic={makeTopic('t_a')} unread={0} onMenu={onMenu} onMark={onMark} onOpen={onOpen} />
                  <TopicRow topic={makeTopic('t_b')} unread={0} onMenu={onMenu} onMark={onMark} onOpen={onOpen} />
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

    pullRight(rowLink('t_dbl'), 50);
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
    await waitFor(() => expect(restoreSession).toHaveBeenCalledWith('t_end', { undo: true }));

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

  it.each(['phone', 'sidebar'] as const)('gives the focus to the row, not to the covered button, once Archive is cancelled (%s)', async (surface) => {
    const api = { getArchivePreview: vi.fn().mockResolvedValue({ tasks: 0, watches: 0, runs: 0, queued: 0 }) } as unknown as ApiContextType;
    const actions = { archiveSession: vi.fn(), renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    function List() {
      const [leaving, setLeaving] = useState<TopicRowData | null>(null);
      const row = { topic: makeChat('t_cancel'), unread: 0, onLeave: setLeaving };
      return (
        <>
          {surface === 'phone'
            ? <TopicRow {...row} />
            : <SidebarTopicRow {...row} inGroup={false} canManageMetadata onNavigate={vi.fn()} />}
          <TopicRowLeaveHost topic={leaving} onDone={() => setLeaving(null)} />
        </>
      );
    }
    render(
      <ApiContext.Provider value={api}>
        <ToastContext.Provider value={{ showToast: vi.fn() } as unknown as ToastContextType}>
          <WorkbenchProjectsActionsContext.Provider value={actions}>
            <MemoryRouter><List /></MemoryRouter>
          </WorkbenchProjectsActionsContext.Provider>
        </ToastContext.Provider>
      </ApiContext.Provider>,
    );
    mockRowWidths('t_cancel');
    pullRight(rowLink('t_cancel'), 60);
    const archive = swipeButton('t_cancel', 'archive')!;
    archive.focus();
    fireEvent.click(archive, { detail: 1 });
    fireEvent.click(await screen.findByRole('button', { name: 'common.cancel' }));

    const press = surface === 'phone' ? rowLink('t_cancel') : rowLink('t_cancel').querySelector('button')!;
    await waitFor(() => expect(document.activeElement).toBe(press));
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
    pullRight(row, 48);
    expect(rowSlider('s_ipad').style.transform).toBe(`translateX(${SIDEBAR_TOPIC_ROW_SWIPE_WIDTH}px)`);
    const btn = rowSwipeButton('s_ipad')!;
    expect(btn.getAttribute('aria-hidden')).toBeNull();
    fireEvent.click(btn);
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(onNavigate).not.toHaveBeenCalled();
  });

  it('does not start a SortableProjectList drag (300ms hold) from a TopicRow inside a TopicGroup', () => {
    vi.useFakeTimers();
    const onReorder = vi.fn().mockResolvedValue(undefined);
    const onMark = vi.fn();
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
                onTopicMark={onMark}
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
    const onMark = vi.fn();
    let holdCtrl!: TopicListHoldController;
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <HoldProbe onController={(c) => { holdCtrl = c; }}>
            <TopicRow topic={makeTopic('t_lp')} unread={0} onMenu={onMenu} onMark={onMark} />
            <SidebarTopicRow
              topic={makeTopic('s_lp')}
              inGroup={false}
              unread={0}
              canManageMetadata
              onNavigate={vi.fn()}
              onMenu={onMenu}
              onMark={onMark}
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

  it('decides swipe vs scroll once on the first non-zero touchmove (dy <= 1.2 * dx), handles disabled sides, non-cancelable moves, event order, downward turns, pinch, and listener lifecycle', () => {
    const dispatchTouch = (
      target: EventTarget,
      type: 'touchstart' | 'touchmove' | 'touchend' | 'touchcancel',
      touches: Array<{ identifier?: number; clientX: number; clientY: number }>,
      { cancelable = true } = {},
    ) => {
      const event = new Event(type, { bubbles: true, cancelable });
      const items = touches.map((t, index) => ({
        identifier: t.identifier ?? index + 1,
        clientX: t.clientX,
        clientY: t.clientY,
        target,
      }));
      const touchList = Object.assign([...items], {
        item: (i: number) => items[i] ?? null,
      });
      Object.defineProperties(event, {
        touches: { value: type === 'touchend' || type === 'touchcancel' ? Object.assign([], { item: () => null }) : touchList },
        changedTouches: { value: touchList },
      });
      act(() => {
        target.dispatchEvent(event);
      });
      return event;
    };

    const addSpy = vi.spyOn(HTMLElement.prototype, 'addEventListener');
    const removeSpy = vi.spyOn(HTMLElement.prototype, 'removeEventListener');
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;

    // 1. Row WITHOUT an action attaches NO touchmove listener; toggling action attaches and removes it.
    const makeTree = (withMark: boolean) => (
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow
            topic={makeTopic('t_angle')}
            unread={0}
            onMark={withMark ? vi.fn() : undefined}
          />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>
    );
    const view = render(makeTree(false));
    const outer = rowOuter('t_angle');
    const addedToOuter = () =>
      addSpy.mock.calls.filter(([type], idx) => type === 'touchmove' && addSpy.mock.instances[idx] === outer);
    const removedFromOuter = () =>
      removeSpy.mock.calls.filter(([type], idx) => type === 'touchmove' && removeSpy.mock.instances[idx] === outer);
    expect(addedToOuter().length).toBe(0);

    // Enabling action attaches passive: false touchmove on the outer element.
    view.rerender(makeTree(true));
    expect(addedToOuter().length).toBe(1);
    expect(addedToOuter()[0]?.[2]).toEqual({ passive: false });

    // Disabling action removes it again.
    view.rerender(makeTree(false));
    expect(removedFromOuter().length).toBe(1);

    // Re-enable for gesture tests.
    view.rerender(makeTree(true));
    mockRowWidths('t_angle');
    const link = rowLink('t_angle');

    // 2. Angles up to ~50 deg left-down (0, 30, 45, 50 deg) prevent default once travel reaches LOCK (8 px) AND open;
    //    even if the finger later curves straight downward, every subsequent touchmove stays prevented.
    for (const [label, dx1, dy1] of [
      ['0deg', -9, 0],
      ['30deg', -8, 4.6],
      ['45deg', -6, 6],
      ['50deg', -6, 7.1],
    ] as const) {
      closeActiveSwipe();
      dispatchTouch(link, 'touchstart', [{ clientX: 300, clientY: 100 }]);
      dispatchPointer(link, 'pointerdown', 300, 100, 0);

      const move1 = dispatchTouch(link, 'touchmove', [{ clientX: 300 + dx1, clientY: 100 + dy1 }]);
      expect(move1.defaultPrevented, `${label} first move prevented`).toBe(true);
      dispatchPointer(link, 'pointermove', 300 + dx1, 100 + dy1, 16);

      // Cross horizontal LOCK (8px) at same angle, then turn steeply downward: STILL prevented until finger lifts!
      const move2 = dispatchTouch(link, 'touchmove', [{ clientX: 288, clientY: 112 }]);
      expect(move2.defaultPrevented, `${label} second move prevented`).toBe(true);
      dispatchPointer(link, 'pointermove', 288, 112, 32);

      const move3 = dispatchTouch(link, 'touchmove', [{ clientX: 230, clientY: 260 }]);
      expect(move3.defaultPrevented, `${label} downward turn still prevented`).toBe(true);
      dispatchPointer(link, 'pointermove', 230, 260, 48);

      dispatchPointer(link, 'pointerup', 230, 260, 548);
      dispatchTouch(link, 'touchend', [{ clientX: 230, clientY: 260 }]);
      expect(rowSlider('t_angle').style.transform, `${label} opens`).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    }

    // 3. Open row pulled right (closing) prevents default and closes smoothly.
    dispatchTouch(link, 'touchstart', [{ clientX: 200, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 200, 100, 0);
    const closeMove1 = dispatchTouch(link, 'touchmove', [{ clientX: 208, clientY: 104 }]);
    expect(closeMove1.defaultPrevented).toBe(true);
    dispatchPointer(link, 'pointermove', 212, 106, 16);
    dispatchPointer(link, 'pointermove', 270, 120, 32);
    dispatchPointer(link, 'pointerup', 270, 120, 532);
    dispatchTouch(link, 'touchend', [{ clientX: 270, clientY: 120 }]);
    expect(rowSlider('t_angle').style.transform).toBe('');

    // 4. Steep angles (60, 70, 90 deg) are scrolling: never prevented, never move even if finger later goes left.
    for (const [label, dx1, dy1] of [
      ['60deg', -5, 8.7],
      ['70deg', -3, 8.3],
      ['90deg', 0, 9],
    ] as const) {
      dispatchTouch(link, 'touchstart', [{ clientX: 300, clientY: 100 }]);
      dispatchPointer(link, 'pointerdown', 300, 100, 0);
      const m1 = dispatchTouch(link, 'touchmove', [{ clientX: 300 + dx1, clientY: 100 + dy1 }]);
      expect(m1.defaultPrevented, `${label} first move not prevented`).toBe(false);
      dispatchPointer(link, 'pointermove', 300 + dx1, 100 + dy1, 16);
      const m2 = dispatchTouch(link, 'touchmove', [{ clientX: 200, clientY: 100 + dy1 }]);
      expect(m2.defaultPrevented, `${label} later horizontal move not prevented`).toBe(false);
      dispatchPointer(link, 'pointermove', 200, 100 + dy1, 32);
      dispatchPointer(link, 'pointerup', 200, 100 + dy1, 532);
      dispatchTouch(link, 'touchend', [{ clientX: 200, clientY: 100 + dy1 }]);
      expect(rowSlider('t_angle').style.transform, `${label} never opens`).toBe('');
    }

    // 5. Toward a disabled side from rest (pulling right on closed TopicRow): never prevented, never moved.
    dispatchTouch(link, 'touchstart', [{ clientX: 150, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 150, 100, 0);
    const rightMove = dispatchTouch(link, 'touchmove', [{ clientX: 162, clientY: 100 }]);
    expect(rightMove.defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 220, 100, 16);
    dispatchPointer(link, 'pointerup', 220, 100, 516);
    dispatchTouch(link, 'touchend', [{ clientX: 220, clientY: 100 }]);
    expect(rowSlider('t_angle').style.transform).toBe('');

    // 6. First touchmove NOT cancelable (rolling list): dropped immediately, never swipes — even in Chromium
    //    order where pointermove arrived before the first touchmove!
    dispatchPointer(link, 'pointerdown', 300, 100, 0);
    dispatchTouch(link, 'touchstart', [{ clientX: 300, clientY: 100 }]);
    dispatchPointer(link, 'pointermove', 286, 102, 16);
    const uncancelable = dispatchTouch(link, 'touchmove', [{ clientX: 286, clientY: 102 }], { cancelable: false });
    expect(uncancelable.defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 220, 105, 32);
    dispatchPointer(link, 'pointerup', 220, 105, 532);
    dispatchTouch(link, 'touchend', [{ clientX: 220, clientY: 105 }]);
    expect(rowSlider('t_angle').style.transform).toBe('');

    // 7. Two-finger pinch: hands off, never prevents default and drops any pending swipe.
    dispatchTouch(link, 'touchstart', [{ identifier: 1, clientX: 300, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 300, 100, 0);
    const pinchMove = dispatchTouch(link, 'touchmove', [
      { identifier: 1, clientX: 280, clientY: 100 },
      { identifier: 2, clientX: 120, clientY: 100 },
    ]);
    expect(pinchMove.defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 220, 100, 16);
    dispatchPointer(link, 'pointerup', 220, 100, 516);
    dispatchTouch(link, 'touchend', []);
    expect(rowSlider('t_angle').style.transform).toBe('');
  });

  it('does not kill long press on a small sideways tremble under tolerance, and cancels long press once swipe activates', () => {
    vi.useFakeTimers();
    const onMenu = vi.fn();
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow topic={makeTopic('t_tremble')} unread={0} onMenu={onMenu} onMark={vi.fn()} />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_tremble');
    const link = rowLink('t_tremble');

    // Small 3px sideways tremble: stays under LOCK and LONG_PRESS_MOVE_TOLERANCE_PX -> long press still fires!
    const touchStart = new Event('touchstart', { bubbles: true, cancelable: true });
    Object.defineProperty(touchStart, 'touches', {
      value: Object.assign([{ identifier: 1, clientX: 240, clientY: 100, target: link }], {
        item: (i: number) => (i === 0 ? { identifier: 1, clientX: 240, clientY: 100, target: link } : null),
      }),
    });
    act(() => { link.dispatchEvent(touchStart); });
    dispatchPointer(link, 'pointerdown', 240, 100, 0, { pointerId: 11 });

    const touchMove = new Event('touchmove', { bubbles: true, cancelable: true });
    Object.defineProperty(touchMove, 'touches', {
      value: Object.assign([{ identifier: 1, clientX: 237, clientY: 101, target: link }], {
        item: (i: number) => (i === 0 ? { identifier: 1, clientX: 237, clientY: 101, target: link } : null),
      }),
    });
    act(() => { link.dispatchEvent(touchMove); });
    dispatchPointer(link, 'pointermove', 237, 101, 16, { pointerId: 11 });

    act(() => { vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS); });
    expect(onMenu).toHaveBeenCalledTimes(1);
    expect(rowSlider('t_tremble').style.transform).toBe('');
  });

  it('reattaches the passive: false touchmove listener to the new outer element after exiting inline rename', () => {
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    const makeTree = (renaming: boolean) => (
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow
            topic={makeTopic('t_rename')}
            unread={0}
            renaming={renaming}
            onRenameDone={vi.fn()}
            onMark={vi.fn()}
          />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>
    );

    const view = render(makeTree(false));
    const firstOuter = rowOuter('t_rename');

    // Enter inline rename (unmounts outer swipe div while TopicRow stays mounted), then exit.
    view.rerender(makeTree(true));
    view.rerender(makeTree(false));
    const restoredOuter = rowOuter('t_rename');
    expect(restoredOuter).not.toBe(firstOuter);

    mockRowWidths('t_rename');
    const link = rowLink('t_rename');
    const touchStart = new Event('touchstart', { bubbles: true, cancelable: true });
    Object.defineProperty(touchStart, 'touches', {
      value: Object.assign([{ identifier: 1, clientX: 300, clientY: 100, target: link }], {
        item: (i: number) => (i === 0 ? { identifier: 1, clientX: 300, clientY: 100, target: link } : null),
      }),
    });
    act(() => { link.dispatchEvent(touchStart); });

    const touchMove = new Event('touchmove', { bubbles: true, cancelable: true });
    Object.defineProperty(touchMove, 'touches', {
      value: Object.assign([{ identifier: 1, clientX: 294, clientY: 106, target: link }], {
        item: (i: number) => (i === 0 ? { identifier: 1, clientX: 294, clientY: 106, target: link } : null),
      }),
    });
    act(() => { link.dispatchEvent(touchMove); });

    expect(touchMove.defaultPrevented).toBe(true);
  });

  it('waits LOCK (8 px) before deciding (real-thumb jitter and <8 px taps stay unprevented) and suppresses click when an open row closes on drift', () => {
    const dispatchTouch = (
      target: EventTarget,
      type: 'touchstart' | 'touchmove' | 'touchend',
      touches: Array<{ identifier?: number; clientX: number; clientY: number }>,
    ) => {
      const event = new Event(type, { bubbles: true, cancelable: true });
      const items = touches.map((t, index) => ({
        identifier: t.identifier ?? index + 1,
        clientX: t.clientX,
        clientY: t.clientY,
        target,
      }));
      const touchList = Object.assign([...items], { item: (i: number) => items[i] ?? null });
      Object.defineProperties(event, {
        touches: { value: type === 'touchend' ? Object.assign([], { item: () => null }) : touchList },
        changedTouches: { value: touchList },
      });
      act(() => {
        target.dispatchEvent(event);
      });
      return event;
    };

    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    const mountAtProjects = () => {
      const view = render(
        <WorkbenchProjectsActionsContext.Provider value={actions}>
          <MemoryRouter initialEntries={['/projects']}>
            <Routes>
              <Route path="/projects" element={<TopicRow topic={makeTopic('t_thumb')} unread={0} onMark={vi.fn()} />} />
              <Route path="/chat/:sessionId" element={<ChatDestination />} />
            </Routes>
          </MemoryRouter>
        </WorkbenchProjectsActionsContext.Provider>,
      );
      mockRowWidths('t_thumb');
      return view;
    };

    // 1. First move (-0.3, 0), then straight down 60 px: nothing prevented, row stays still.
    const view = mountAtProjects();
    const link = rowLink('t_thumb');
    dispatchTouch(link, 'touchstart', [{ clientX: 240, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 240, 100, 0);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 239.7, clientY: 100 }]).defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 239.7, 100, 16);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 239.7, clientY: 160 }]).defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 239.7, 160, 32);
    dispatchPointer(link, 'pointerup', 239.7, 160, 48);
    dispatchTouch(link, 'touchend', [{ clientX: 239.7, clientY: 160 }]);
    expect(rowSlider('t_thumb').style.transform).toBe('');

    // 2. First move (-1, 1), then straight down 60 px: nothing prevented, row stays still.
    dispatchTouch(link, 'touchstart', [{ clientX: 240, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 240, 100, 0);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 239, clientY: 101 }]).defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 239, 101, 16);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 239, clientY: 161 }]).defaultPrevented).toBe(false);
    dispatchPointer(link, 'pointermove', 239, 161, 32);
    dispatchPointer(link, 'pointerup', 239, 161, 48);
    dispatchTouch(link, 'touchend', [{ clientX: 239, clientY: 161 }]);
    expect(rowSlider('t_thumb').style.transform).toBe('');

    // 3. First move (-6, 6) (distance 8.5 >= 8): prevented immediately and opens cleanly.
    dispatchTouch(link, 'touchstart', [{ clientX: 260, clientY: 100 }]);
    dispatchPointer(link, 'pointerdown', 260, 100, 0);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 254, clientY: 106 }]).defaultPrevented).toBe(true);
    dispatchPointer(link, 'pointermove', 254, 106, 16);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 248, clientY: 112 }]).defaultPrevented).toBe(true);
    dispatchPointer(link, 'pointermove', 248, 112, 32);
    expect(dispatchTouch(link, 'touchmove', [{ clientX: 190, clientY: 170 }]).defaultPrevented).toBe(true);
    dispatchPointer(link, 'pointermove', 190, 170, 48);
    dispatchPointer(link, 'pointerup', 190, 170, 548);
    dispatchTouch(link, 'touchend', [{ clientX: 190, clientY: 170 }]);
    expect(rowSlider('t_thumb').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);

    // 4. Open row tapped with small drifts (1 px down, 7 px left, (-6, 5), and 10 px down past LOCK):
    //    every one closes the row and NEVER opens the chat.
    for (const [dx, dy] of [
      [0, 1],
      [-7, 0],
      [-6, 5],
      [0, 10],
    ] as const) {
      if (rowSlider('t_thumb').style.transform === '') {
        pullLeft(link, 50);
        expect(rowSlider('t_thumb').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
      }
      dispatchTouch(link, 'touchstart', [{ clientX: 160, clientY: 100 }]);
      dispatchPointer(link, 'pointerdown', 160, 100, 0);
      expect(dispatchTouch(link, 'touchmove', [{ clientX: 160 + dx, clientY: 100 + dy }]).defaultPrevented).toBe(false);
      dispatchPointer(link, 'pointermove', 160 + dx, 100 + dy, 16);
      dispatchPointer(link, 'pointerup', 160 + dx, 100 + dy, 60);
      dispatchTouch(link, 'touchend', [{ clientX: 160 + dx, clientY: 100 + dy }]);
      fireEvent.click(link, { clientX: 160 + dx, clientY: 100 + dy, detail: 1 });
      expect(rowSlider('t_thumb').style.transform).toBe('');
      expect(screen.queryByTestId('chat-page')).toBeNull();
    }
    view.unmount();

    // 5. Row at rest tapped with 3 px left, 7 px left, or (-6, 5) drift (< 8 px): nothing prevented, chat OPENS.
    for (const [dx, dy] of [
      [-3, 0],
      [-7, 0],
      [-6, 5],
    ] as const) {
      const restView = mountAtProjects();
      const restLink = rowLink('t_thumb');
      dispatchTouch(restLink, 'touchstart', [{ clientX: 160, clientY: 100 }]);
      dispatchPointer(restLink, 'pointerdown', 160, 100, 0);
      expect(dispatchTouch(restLink, 'touchmove', [{ clientX: 160 + dx, clientY: 100 + dy }]).defaultPrevented).toBe(false);
      dispatchPointer(restLink, 'pointermove', 160 + dx, 100 + dy, 16);
      dispatchPointer(restLink, 'pointerup', 160 + dx, 100 + dy, 60);
      dispatchTouch(restLink, 'touchend', [{ clientX: 160 + dx, clientY: 100 + dy }]);
      fireEvent.click(restLink, { clientX: 160 + dx, clientY: 100 + dy, detail: 1 });
      expect(screen.getByTestId('chat-page').textContent).toBe('t_thumb');
      restView.unmount();
    }
  });

  it('settles on window capture pointerup/pointercancel elsewhere, ignores foreign pointerIds, recovers from a missing pointerup, and removes window listeners on unmount', () => {
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    const view = render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          <TopicRow topic={makeTopic('t_top')} unread={0} onMark={vi.fn()} />
          <TopicRow topic={makeTopic('t_below')} unread={0} onMark={vi.fn()} />
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_top', 't_below');

    const topLink = rowLink('t_top');
    const belowLink = rowLink('t_below');

    // 1. Open row pulled past half, foreign pointerId's pointerup does nothing, then real pointerup on t_below opens at width.
    dispatchPointer(topLink, 'pointerdown', 330, 100, 0, { pointerId: 21 });
    dispatchPointer(topLink, 'pointermove', 318, 107, 16, { pointerId: 21 });
    dispatchPointer(topLink, 'pointermove', 250, 147, 32, { pointerId: 21 });
    const midPullTransform = rowSlider('t_top').style.transform;
    expect(midPullTransform).not.toBe('');

    dispatchPointer(belowLink, 'pointerup', 250, 147, 40, { pointerId: 99 });
    expect(rowSlider('t_top').style.transform).toBe(midPullTransform);

    dispatchPointer(belowLink, 'pointerup', 250, 147, 540, { pointerId: 21 });
    expect(rowSlider('t_top').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    expect(rowSlider('t_below').style.transform).toBe('');
    closeActiveSwipe();

    // 2. pointercancel dispatched elsewhere returns the row to rest.
    dispatchPointer(topLink, 'pointerdown', 330, 100, 0, { pointerId: 22 });
    dispatchPointer(topLink, 'pointermove', 318, 107, 16, { pointerId: 22 });
    dispatchPointer(topLink, 'pointermove', 250, 147, 32, { pointerId: 22 });
    expect(rowSlider('t_top').style.transform).not.toBe('');
    dispatchPointer(belowLink, 'pointercancel', 250, 147, 48, { pointerId: 22 });
    expect(rowSlider('t_top').style.transform).toBe('');

    // 3. No pointerup/pointercancel at all, then a new primary touch (new pointerId): row resets and swipes again.
    dispatchPointer(topLink, 'pointerdown', 330, 100, 0, { pointerId: 23 });
    dispatchPointer(topLink, 'pointermove', 318, 100, 16, { pointerId: 23 });
    dispatchPointer(topLink, 'pointermove', 240, 100, 32, { pointerId: 23 });
    expect(rowSlider('t_top').style.transform).not.toBe('');

    dispatchPointer(topLink, 'pointerdown', 330, 100, 500, { pointerId: 24 });
    expect(rowSlider('t_top').style.transform).toBe('');
    dispatchPointer(topLink, 'pointermove', 318, 100, 516, { pointerId: 24 });
    dispatchPointer(topLink, 'pointermove', 260, 100, 532, { pointerId: 24 });
    dispatchPointer(topLink, 'pointerup', 260, 100, 1032, { pointerId: 24 });
    expect(rowSlider('t_top').style.transform).toBe(`translateX(-${TOPIC_ROW_SWIPE_WIDTH}px)`);
    closeActiveSwipe();

    // 4. Unmount in the middle of a pull leaves no pointerup/pointercancel listener on window.
    const addWinSpy = vi.spyOn(window, 'addEventListener');
    const removeWinSpy = vi.spyOn(window, 'removeEventListener');
    dispatchPointer(topLink, 'pointerdown', 330, 100, 0, { pointerId: 25 });
    dispatchPointer(topLink, 'pointermove', 318, 100, 16, { pointerId: 25 });
    const addedEnd = addWinSpy.mock.calls.filter(([type]) => type === 'pointerup' || type === 'pointercancel');
    expect(addedEnd.length).toBe(2);

    view.unmount();
    for (const [type, handler, capture] of addedEnd) {
      expect(removeWinSpy).toHaveBeenCalledWith(type, handler, capture);
    }
  });

  it.each(['phone', 'sidebar'] as const)('End releases focus off the covered button before the row leaves (%s)', (surface) => {
    const onLeave = vi.fn();
    const topic = makeTopic('t_end_blur', { agent_status: 'running' });
    const actions = { renameSession: vi.fn() } as unknown as WorkbenchProjectsActions;
    render(
      <WorkbenchProjectsActionsContext.Provider value={actions}>
        <MemoryRouter>
          {surface === 'phone' ? (
            <TopicRow topic={topic} unread={0} onLeave={onLeave} />
          ) : (
            <SidebarTopicRow
              topic={topic}
              inGroup={false}
              unread={0}
              canManageMetadata
              onNavigate={vi.fn()}
              onLeave={onLeave}
            />
          )}
        </MemoryRouter>
      </WorkbenchProjectsActionsContext.Provider>,
    );
    mockRowWidths('t_end_blur');

    if (surface === 'sidebar') {
      const runningDot = rowOuter('t_end_blur').querySelector('[data-topic-running]');
      expect(runningDot?.className).toContain('bg-[var(--sidebar-background)]');
      expect(runningDot?.className).not.toContain('bg-sidebar');
    }

    const row = rowLink('t_end_blur');
    pullRight(row, 60);
    const endBtn = swipeButton('t_end_blur', 'end')!;
    endBtn.focus();
    expect(document.activeElement).toBe(endBtn);

    fireEvent.click(endBtn, { detail: 1 });
    expect(onLeave).toHaveBeenCalledTimes(1);
    expect(rowOuter('t_end_blur').contains(document.activeElement)).toBe(false);
  });
});
