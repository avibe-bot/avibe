// @vitest-environment jsdom
import * as React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import '@/i18n';
import i18n from '@/i18n';
import type { WorkbenchProject } from '@/context/ApiContext';
import { TopicListHoldProvider, type TopicListHoldController } from '@/lib/topicList/heldOrder';
import type { MoveResult, TopicList, TopicRowData } from '@/lib/topicList/types';
import { NOTHING_UNREAD, TopicUnreadContext } from '@/lib/topicList/useTopicUnread';
import { TopicRowMenu, type TopicRowMenuProps } from './TopicRowMenu';

const mocks = vi.hoisted(() => ({
  setSessionPinned: vi.fn(),
  archiveSession: vi.fn(),
  forkSession: vi.fn(),
  showToast: vi.fn(),
  setSessionVisibility: vi.fn(),
  markRead: vi.fn(async () => true),
  markUnread: vi.fn(async () => true),
  useSessionActionsCalls: 0,
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({
    setSessionVisibility: mocks.setSessionVisibility,
    getArchivePreview: vi.fn(async () => ({
      active_tasks: 0,
      active_watches: 0,
      active_runs: 0,
    })),
  }),
}));

vi.mock('@/context/ToastContext', () => ({
  useToast: () => ({
    showToast: mocks.showToast,
  }),
}));

vi.mock('@/context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => ({ markRead: mocks.markRead, markUnread: mocks.markUnread }),
}));

vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsActions: () => ({
    forkSession: mocks.forkSession,
    setSessionPinned: mocks.setSessionPinned,
    archiveSession: mocks.archiveSession,
  }),
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({
    runNavigation: (fn: () => void) => fn(),
  }),
}));

vi.mock('@/context/ComposerBridgeContext', () => ({
  useComposerInsertTarget: () => ({
    sessionId: 'ses_other',
    insertSessionReference: vi.fn(),
  }),
}));

vi.mock('@/lib/routeSurfaceActivity', () => ({
  useRouteSurfaceActive: () => true,
}));

vi.mock('@/lib/useIsMobile', () => ({
  useIsMobile: () => false,
}));

vi.mock('@/lib/sheetDrag', () => ({
  useSheetDrag: () => undefined,
}));

function tap(element: Element) {
  fireEvent.pointerDown(element);
  fireEvent.click(element);
}

function makeProject(
  id: string,
  displayName: string,
  canChat = true,
): WorkbenchProject {
  return {
    id,
    scope_id: `avibe::project::${id}`,
    display_name: displayName,
    folder_path: `/tmp/${id}`,
    created_at: '2026-12-20T00:00:00Z',
    last_active_at: '2026-12-23T00:00:00Z',
    archived: false,
    capabilities: { can_chat: canChat, has_folder: true },
  };
}

function makeTopic(overrides: Partial<TopicRowData> = {}): TopicRowData {
  return {
    id: 'ses_demo_1',
    scope_id: 'avibe::project::proj_alpha',
    project_id: 'proj_alpha',
    title: 'Weekly design notes',
    agent_id: 'agent_vibey',
    agent_name: 'vibey',
    agent_backend: 'vibey',
    agent_variant: 'vibey',
    model: 'gpt-demo',
    reasoning_effort: 'medium',
    status: 'active',
    visibility: 'foreground',
    pinned: false,
    agent_status: 'idle',
    workdir: '/tmp/proj_alpha',
    native_session_id: 'nat_1',
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-23T00:00:00Z',
    last_active_at: '2026-12-23T00:00:00Z',
    metadata: {},
    partner: null,
    sentence: { text: 'Draft summary ready.', message_id: 'msg_1', at: '2026-12-23T00:00:00Z' },
    sorted_at: '2026-12-23T00:00:00Z',
    capabilities: { can_chat: true, can_move: true, can_edit: true },
    ...overrides,
  };
}

const PROJECTS: WorkbenchProject[] = [
  makeProject('proj_alpha', 'Alpha Studio'),
  makeProject('proj_beta', 'Beta Lab'),
  makeProject('proj_gamma', 'Gamma Docs'),
];

function renderMenu(props: Partial<TopicRowMenuProps> = {}) {
  const anchorEl = document.createElement('button');
  anchorEl.textContent = 'Row trigger';
  document.body.appendChild(anchorEl);

  const move = vi.fn<TopicList['move']>(async () => 'moved');
  const onClose = vi.fn();
  const onOpenSession = vi.fn();
  const onRenameStart = vi.fn();
  const onArchived = vi.fn();
  const onMoved = vi.fn();
  const onOpenChange = vi.fn();
  const onOwnAction = vi.fn();

  const merged: TopicRowMenuProps = {
    topic: makeTopic(),
    anchorEl,
    mode: 'sheet',
    projects: PROJECTS,
    move,
    onClose,
    onRenameStart,
    onOpenSession,
    onArchived,
    onMoved,
    onOpenChange,
    onOwnAction,
    ...props,
  };

  const utils = render(
    <MemoryRouter>
      <TopicRowMenu {...merged} />
    </MemoryRouter>,
  );

  return {
    ...utils,
    anchorEl,
    move: merged.move,
    onClose: merged.onClose,
    onRenameStart: merged.onRenameStart,
    onOpenSession: merged.onOpenSession,
    onArchived: merged.onArchived,
    onMoved: merged.onMoved,
    onOpenChange: merged.onOpenChange,
    onOwnAction: merged.onOwnAction,
    rerenderMenu: (next: Partial<TopicRowMenuProps>) =>
      utils.rerender(
        <MemoryRouter>
          <TopicRowMenu {...merged} {...next} />
        </MemoryRouter>,
      ),
  };
}

describe('TopicRowMenu', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    window.history.replaceState({}, '', window.location.href);
    mocks.setSessionPinned.mockResolvedValue(undefined);
    mocks.archiveSession.mockResolvedValue(undefined);
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
    document.body.innerHTML = '';
  });

  it.each([
    ['Mark unread', 0, mocks.markUnread],
    ['Mark read', 3, mocks.markRead],
  ] as const)('names %s first and marks with the Inbox’s own write', (label, count, write) => {
    const onClose = vi.fn();
    render(
      <MemoryRouter>
        <TopicUnreadContext.Provider value={{ ...NOTHING_UNREAD, of: () => count }}>
          <TopicRowMenu topic={makeTopic()} anchorEl={null} mode="sheet" projects={PROJECTS} move={vi.fn()} onClose={onClose} onOpenSession={vi.fn()} />
        </TopicUnreadContext.Provider>
      </MemoryRouter>,
    );
    const first = document.querySelector<HTMLElement>('[data-topic-action]')!;
    expect(first.textContent).toBe(label);
    fireEvent.click(first);
    expect(write).toHaveBeenCalledExactlyOnceWith('ses_demo_1');
    expect(onClose).toHaveBeenCalled();
  });

  it.each([
    ['who may write but not edit', { capabilities: { can_chat: true, can_move: false, can_edit: false } }, ['mark']],
    ['the same, and no word stands in it yet', { sentence: null, capabilities: { can_chat: true, can_move: false, can_edit: false } }, []],
    ['no word stands in it yet', { sentence: null }, ['move', 'rename', 'pin', 'archive', 'fork', 'visibility']],
  ] as const)('offers the mark where it can be written: %s', (_, overrides, expected) => {
    renderMenu({ topic: makeTopic(overrides) });
    expect([...document.querySelectorAll<HTMLElement>('[data-topic-action]')].map((entry) => entry.dataset.topicAction)).toEqual(expected);
  });

  it('renders its entries in order: Mark, Move to…, Rename, Pin, Archive, then Fork and Hide, and no chat-only action', () => {
    renderMenu({ mode: 'sheet' });

    const buttons = screen
      .getAllByRole('button')
      .filter((el) => el.hasAttribute('data-topic-action'));
    expect(buttons.map((el) => el.getAttribute('data-topic-action'))).toEqual([
      'mark',
      'move',
      'rename',
      'pin',
      'archive',
      'fork',
      'visibility',
    ]);
    expect(screen.queryByText(/reference/i)).toBeNull();
  });

  it.each(['sheet', 'popover'] as const)('ends a topic with a partner without asking (%s)', async (mode) => {
    const { onArchived, onClose } = renderMenu({ mode, topic: makeTopic({ visibility: 'topic', partner: 'product' }) });
    const entries = [...document.querySelectorAll<HTMLElement>('[data-topic-action]')];
    expect(entries.map((entry) => entry.dataset.topicAction)).toEqual(['mark', 'end', 'move', 'rename', 'pin']);
    expect(entries[1].textContent).toBe('End topic');
    expect(entries[1].className).toContain('text-mint-ink');
    fireEvent.click(entries[1]);
    expect(onClose).toHaveBeenCalled();
    await waitFor(() => expect(onArchived).toHaveBeenCalledTimes(1));
    expect(mocks.archiveSession).toHaveBeenCalledWith('proj_alpha', 'ses_demo_1');
    expect(screen.queryByText(/archive/i)).toBeNull();
  });

  it('keeps Fork in reach where there is nothing to fork yet, and says why when it is pressed', () => {
    renderMenu({ mode: 'sheet', topic: makeTopic({ native_session_id: null }) });
    const fork = document.querySelector<HTMLButtonElement>('[data-topic-action="fork"]')!;
    const reason = document.getElementById(fork.getAttribute('aria-describedby')!)!;
    expect(reason.className).toBe('sr-only');
    fireEvent.click(fork);
    expect(mocks.forkSession).not.toHaveBeenCalled();
    expect(reason.className).not.toContain('sr-only');
    document.querySelector<HTMLElement>('[data-topic-action="archive"]')!.focus();
    fireEvent.keyDown(document.activeElement!, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(fork);
  });

  it('forks from the row and opens the copy, as the row menu always did', async () => {
    mocks.forkSession.mockResolvedValue({ id: 'ses_copy' });
    const { onOpenSession, onClose } = renderMenu({ mode: 'sheet' });
    fireEvent.click(document.querySelector('[data-topic-action="fork"]')!);
    expect(onClose).toHaveBeenCalled();
    await waitFor(() => expect(onOpenSession).toHaveBeenCalledWith('ses_copy'));
  });

  it('lists "No project" first then writable Projects in order, omitting read-only Projects and disabling current place', async () => {
    const { move } = renderMenu({
      mode: 'sheet',
      topic: makeTopic({ project_id: 'proj_alpha' }),
      projects: [...PROJECTS, makeProject('proj_readonly', 'Readonly Team', false)],
    });

    tap(screen.getByRole('button', { name: 'Move to…' }));

    const placeButtons = screen
      .getAllByRole('button')
      .filter((el) => el.hasAttribute('data-topic-place'));
    expect(placeButtons.map((el) => el.getAttribute('data-topic-place'))).toEqual([
      'root',
      'proj_alpha',
      'proj_beta',
      'proj_gamma',
    ]);
    expect(screen.queryByText('Readonly Team')).toBeNull();
    expect(placeButtons[0].textContent).toContain('No project');
    expect(placeButtons[1].textContent).toContain('Alpha Studio');
    expect((placeButtons[1] as HTMLButtonElement).disabled).toBe(true);
    expect(placeButtons[1].getAttribute('aria-current')).toBe('true');

    tap(placeButtons[1]);
    expect(move).not.toHaveBeenCalled();

    // Moving out to root ("No project") asks nothing and succeeds directly.
    tap(placeButtons[0]);
    await waitFor(() => expect(move).toHaveBeenCalledWith('ses_demo_1', null));
  });

  it('shows Product’s exact shared-Project confirmation on ask-shared (en and zh) and only resends with confirmShared on confirm', async () => {
    const results: MoveResult[] = ['ask-shared', 'moved'];
    const move = vi.fn<TopicList['move']>(async () => results.shift() ?? 'moved');
    const { onMoved, onClose } = renderMenu({
      mode: 'sheet',
      topic: makeTopic({ project_id: null }),
      move,
    });

    tap(screen.getByRole('button', { name: 'Move to…' }));
    tap(screen.getByRole('button', { name: 'Beta Lab' }));

    expect(await screen.findByText('Move to Beta Lab?')).toBeTruthy();
    expect(
      screen.getByText(
        'Other members of this project will be able to see this topic, including earlier messages.',
      ),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Move' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeTruthy();
    expect(move).toHaveBeenCalledTimes(1);
    expect(move).toHaveBeenCalledWith('ses_demo_1', 'proj_beta');

    // Confirm sends confirmShared: true
    tap(screen.getByRole('button', { name: 'Move' }));
    await waitFor(() =>
      expect(move).toHaveBeenNthCalledWith(2, 'ses_demo_1', 'proj_beta', { confirmShared: true }),
    );
    expect(onMoved).toHaveBeenCalledWith('ses_demo_1', 'proj_beta');
    expect(onClose).toHaveBeenCalled();
  });

  it('uses Product’s exact Chinese wording on ask-shared and does not resend on Cancel', async () => {
    await i18n.changeLanguage('zh');
    const move = vi.fn<TopicList['move']>(async () => 'ask-shared');
    const { onClose } = renderMenu({
      mode: 'sheet',
      topic: makeTopic({ project_id: null }),
      move,
    });

    tap(screen.getByRole('button', { name: '移到…' }));
    tap(screen.getByRole('button', { name: 'Alpha Studio' }));

    expect(await screen.findByText('移到「Alpha Studio」？')).toBeTruthy();
    expect(
      screen.getByText('这个项目的其他成员能看到这个话题，包括以前的内容。'),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: '移过去' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '取消' })).toBeTruthy();

    tap(screen.getByRole('button', { name: '取消' }));
    expect(move).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalled();
  });

  it('transitions in-place inside the desktop popover when Move to… is chosen and supports keyboard back', async () => {
    const { move } = renderMenu({
      mode: 'popover',
      topic: makeTopic({ project_id: 'proj_alpha' }),
    });

    const moveBtn = screen.getByRole('button', { name: 'Move to…' });
    fireEvent.click(moveBtn);

    // Submenu shows back button and places list in the same popover.
    const backBtn = screen.getByRole('button', { name: 'Move to…' });
    expect(backBtn).toBeTruthy();
    const betaBtn = screen.getByRole('button', { name: 'Beta Lab' });
    expect(betaBtn).toBeTruthy();

    // ArrowLeft returns to the 4-entry menu.
    fireEvent.keyDown(betaBtn, { key: 'ArrowLeft' });
    expect(screen.getByRole('button', { name: 'Rename' })).toBeTruthy();

    // ArrowRight on Move re-enters places list and picks Gamma Docs.
    fireEvent.keyDown(screen.getByRole('button', { name: 'Move to…' }), { key: 'ArrowRight' });
    fireEvent.click(screen.getByRole('button', { name: 'Gamma Docs' }));
    await waitFor(() => expect(move).toHaveBeenCalledWith('ses_demo_1', 'proj_gamma'));
  });

  it('puts the focus on the sheet itself after a press, and on its first action when the keyboard opened it', () => {
    const pressed = renderMenu({ mode: 'sheet' });
    expect(document.activeElement).toBe(screen.getByRole('dialog'));
    pressed.unmount();
    const row = document.createElement('a');
    row.href = '/chat/ses_demo_1';
    document.body.appendChild(row);
    row.focus();
    // jsdom has no notion of which input moved the focus.
    vi.spyOn(row, 'matches').mockImplementation((selector) => selector === ':focus-visible');
    renderMenu({ mode: 'sheet' });
    expect(document.activeElement?.hasAttribute('data-topic-action')).toBe(true);
    row.remove();
  });

  it('closes an open sheet on browser Back without leaving the page and returns focus to the row', async () => {
    const initialHref = window.location.href;
    const { anchorEl, onClose, rerenderMenu } = renderMenu({ mode: 'sheet' });

    expect(screen.getByRole('dialog')).toBeTruthy();

    // Simulate browser Back popping the sheet's synthetic history entry.
    act(() => {
      window.history.replaceState({ idx: 0 }, '', initialHref);
      window.dispatchEvent(new PopStateEvent('popstate', { state: { idx: 0 } }));
    });

    expect(onClose).toHaveBeenCalledTimes(1);
    expect(window.location.href).toBe(initialHref);

    rerenderMenu({ topic: null });
    await waitFor(() => expect(document.activeElement).toBe(anchorEl));
  });

  it('routes Pin, Rename, and Archive through shipped useSessionActions and signals heldOrder', async () => {
    const { onRenameStart, onOpenChange, onOwnAction, onClose, rerenderMenu } = renderMenu({
      mode: 'sheet',
    });

    expect(onOpenChange).toHaveBeenCalledWith(true);

    // Pin calls setSessionPinned and commits own action ONLY after the async write settles.
    tap(screen.getByRole('button', { name: /Pin/i }));
    expect(mocks.setSessionPinned).toHaveBeenCalledWith('proj_alpha', 'ses_demo_1', true);
    await waitFor(() => expect(onOwnAction).toHaveBeenCalledWith('ses_demo_1'));
    expect(onClose).toHaveBeenCalled();

    // Reopen and test Rename.
    onClose.mockClear();
    rerenderMenu({ topic: makeTopic({ id: 'ses_demo_2' }) });
    tap(screen.getByRole('button', { name: 'Rename' }));
    expect(onRenameStart).toHaveBeenCalledWith(expect.objectContaining({ id: 'ses_demo_2' }));
    expect(onClose).toHaveBeenCalled();

    // Reopen and test Archive: opens shipped ArchiveSessionDialog without closing prematurely.
    onClose.mockClear();
    rerenderMenu({ topic: makeTopic({ id: 'ses_demo_3', title: 'Draft notes' }) });
    tap(screen.getByRole('button', { name: /Archive/i }));
    expect(onClose).not.toHaveBeenCalled();
    expect(await screen.findByRole('dialog')).toBeTruthy();

    // Closing topic clears heldOrder.
    rerenderMenu({ topic: null });
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it('acquires TopicListHoldProvider external hold while open and commits own actions immediately', async () => {
    const releaseHold = vi.fn();
    const acquireExternalHold = vi.fn(() => releaseHold);
    const commitOwnAction = vi.fn();
    const fakeController = {
      acquireExternalHold,
      commitOwnAction,
      commitLoadMore: vi.fn(),
      bind: {},
      subscribe: vi.fn(() => () => undefined),
      getSnapshot: vi.fn(() => ({
        held: false,
        ownActionSeq: 0,
        loadMoreSeq: 0,
        loadMorePlace: null,
      })),
    } as unknown as TopicListHoldController;

    const anchorEl = document.createElement('button');
    document.body.appendChild(anchorEl);
    const move = vi.fn<TopicList['move']>(async () => 'moved');
    const onClose = vi.fn();

    const { rerender } = render(
      <MemoryRouter>
        <TopicListHoldProvider controller={fakeController}>
          <TopicRowMenu
            topic={makeTopic()}
            anchorEl={anchorEl}
            mode="sheet"
            projects={PROJECTS}
            move={move}
            onClose={onClose}
            onOpenSession={vi.fn()}
          />
        </TopicListHoldProvider>
      </MemoryRouter>,
    );

    expect(acquireExternalHold).toHaveBeenCalledTimes(1);

    // Move commits own action ONLY after the async move succeeds, with the surgical topic id.
    tap(screen.getByRole('button', { name: 'Move to…' }));
    tap(screen.getByRole('button', { name: 'Beta Lab' }));
    await waitFor(() => expect(move).toHaveBeenCalledWith('ses_demo_1', 'proj_beta'));
    expect(commitOwnAction).toHaveBeenCalledTimes(1);
    expect(commitOwnAction).toHaveBeenCalledWith({ topic: 'ses_demo_1' });

    rerender(
      <MemoryRouter>
        <TopicListHoldProvider controller={fakeController}>
          <TopicRowMenu
            topic={null}
            anchorEl={null}
            mode="sheet"
            projects={PROJECTS}
            move={move}
            onClose={onClose}
            onOpenSession={vi.fn()}
          />
        </TopicListHoldProvider>
      </MemoryRouter>,
    );

    expect(releaseHold).toHaveBeenCalledTimes(1);
  });

  it('stays open under React StrictMode effect replay without self-dismissing on stale history.back()', async () => {
    const backSpy = vi.spyOn(window.history, 'back');
    const pushSpy = vi.spyOn(window.history, 'pushState');
    const anchorEl = document.createElement('button');
    document.body.appendChild(anchorEl);
    const onClose = vi.fn();

    render(
      <React.StrictMode>
        <MemoryRouter>
          <TopicRowMenu
            topic={makeTopic()}
            anchorEl={anchorEl}
            mode="sheet"
            projects={PROJECTS}
            move={vi.fn<TopicList['move']>(async () => 'moved')}
            onClose={onClose}
            onOpenSession={vi.fn()}
          />
        </MemoryRouter>
      </React.StrictMode>,
    );

    // Let any scheduled macrotask run: StrictMode replay must adopt the single
    // history entry rather than scheduling a stray history.back().
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(pushSpy).toHaveBeenCalledTimes(1);
    expect(backSpy).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeTruthy();

    backSpy.mockRestore();
    pushSpy.mockRestore();
  });

  it('releases menu state without acquiring hold or pushing history when a topic has no available actions', async () => {
    const acquireExternalHold = vi.fn(() => vi.fn());
    const pushSpy = vi.spyOn(window.history, 'pushState');
    const fakeController = {
      acquireExternalHold,
      commitOwnAction: vi.fn(),
      commitLoadMore: vi.fn(),
      bind: {},
      subscribe: vi.fn(() => () => undefined),
      getSnapshot: vi.fn(() => ({
        held: false,
        ownActionSeq: 0,
        loadMoreSeq: 0,
        loadMorePlace: null,
      })),
    } as unknown as TopicListHoldController;

    const onClose = vi.fn();
    const onOpenChange = vi.fn();

    render(
      <MemoryRouter>
        <TopicListHoldProvider controller={fakeController}>
          <TopicRowMenu
            topic={makeTopic({
              capabilities: { can_chat: false, can_move: false, can_edit: false },
            })}
            anchorEl={null}
            mode="sheet"
            projects={PROJECTS}
            move={vi.fn<TopicList['move']>(async () => 'moved')}
            onClose={onClose}
            onOpenChange={onOpenChange}
            onOpenSession={vi.fn()}
          />
        </TopicListHoldProvider>
      </MemoryRouter>,
    );

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(acquireExternalHold).not.toHaveBeenCalled();
    expect(pushSpy).not.toHaveBeenCalled();
    expect(onOpenChange).not.toHaveBeenCalledWith(true);
    expect(screen.queryByRole('dialog')).toBeNull();

    pushSpy.mockRestore();
  });

  it('re-commits held order after an async Pin write resolves even after the menu closes', async () => {
    let resolvePin!: () => void;
    mocks.setSessionPinned.mockImplementation(
      () =>
        new Promise<void>((resolve) => {
          resolvePin = resolve;
        }),
    );
    const commitOwnAction = vi.fn();
    const fakeController = {
      acquireExternalHold: vi.fn(() => vi.fn()),
      commitOwnAction,
      commitLoadMore: vi.fn(),
      bind: {},
      subscribe: vi.fn(() => () => undefined),
      getSnapshot: vi.fn(() => ({
        held: false,
        ownActionSeq: 0,
        loadMoreSeq: 0,
        loadMorePlace: null,
      })),
    } as unknown as TopicListHoldController;

    const anchorEl = document.createElement('button');
    document.body.appendChild(anchorEl);
    const { rerender } = render(
      <MemoryRouter>
        <TopicListHoldProvider controller={fakeController}>
          <TopicRowMenu
            topic={makeTopic()}
            anchorEl={anchorEl}
            mode="sheet"
            projects={PROJECTS}
            move={vi.fn<TopicList['move']>(async () => 'moved')}
            onClose={() => {
              rerender(
                <MemoryRouter>
                  <TopicListHoldProvider controller={fakeController}>
                    <TopicRowMenu
                      topic={null}
                      anchorEl={null}
                      mode="sheet"
                      projects={PROJECTS}
                      move={vi.fn<TopicList['move']>(async () => 'moved')}
                      onClose={vi.fn()}
                      onOpenSession={vi.fn()}
                    />
                  </TopicListHoldProvider>
                </MemoryRouter>,
              );
            }}
            onOpenSession={vi.fn()}
          />
        </TopicListHoldProvider>
      </MemoryRouter>,
    );

    tap(screen.getByRole('button', { name: /Pin/i }));
    // Never commits before the async write finishes (avoids jumping unrelated rows under finger).
    expect(commitOwnAction).not.toHaveBeenCalled();

    // Resolve the async pin after the menu has already closed and unmounted its inner session.
    await act(async () => {
      resolvePin();
    });
    expect(commitOwnAction).toHaveBeenCalledTimes(1);
    expect(commitOwnAction).toHaveBeenCalledWith({ topic: 'ses_demo_1' });
  });

  it('allows an immediate click without a preceding pointerdown (e.g. screen reader) since rows arm the long-press guard themselves', async () => {
    renderMenu({ mode: 'sheet' });

    fireEvent.click(screen.getByRole('button', { name: /Pin/i }));
    expect(mocks.setSessionPinned).toHaveBeenCalledTimes(1);
  });

  it('restores focus to the moved row via [data-topic] when the original row element unmounted', async () => {
    const movedRow = document.createElement('a');
    movedRow.href = '#';
    movedRow.setAttribute('data-topic', 'ses_demo_1');
    movedRow.textContent = 'Moved row';
    document.body.appendChild(movedRow);

    const { anchorEl, move, rerenderMenu } = renderMenu({
      mode: 'sheet',
      topic: makeTopic({ id: 'ses_demo_1', project_id: 'proj_alpha' }),
      move: vi.fn<TopicList['move']>(async () => {
        // Simulate old row element unmounting as topic moves to Beta Lab.
        anchorEl.remove();
        return 'moved';
      }),
    });

    tap(screen.getByRole('button', { name: 'Move to…' }));
    tap(screen.getByRole('button', { name: 'Beta Lab' }));
    await waitFor(() => expect(move).toHaveBeenCalledWith('ses_demo_1', 'proj_beta'));

    rerenderMenu({ topic: null });
    await waitFor(() => expect(document.activeElement).toBe(movedRow));
  });

  it('re-pushes the sheet history entry when Back fires mid-move so a subsequent Back closes the shared confirm', async () => {
    let resolveMove!: (result: MoveResult) => void;
    const move = vi.fn<TopicList['move']>(
      () =>
        new Promise<MoveResult>((resolve) => {
          resolveMove = resolve;
        }),
    );
    const { onClose } = renderMenu({
      mode: 'sheet',
      topic: makeTopic({ project_id: null }),
      move,
    });

    tap(screen.getByRole('button', { name: 'Move to…' }));
    tap(screen.getByRole('button', { name: 'Beta Lab' }));

    // First Back while move is still in flight: sheet stays open and re-pushes its history token.
    act(() => {
      window.history.replaceState({ idx: 0 }, '', window.location.href);
      window.dispatchEvent(new PopStateEvent('popstate', { state: { idx: 0 } }));
    });
    expect(onClose).not.toHaveBeenCalled();

    // Move returns ask-shared -> shared confirm dialog opens.
    await act(async () => {
      resolveMove('ask-shared');
    });
    expect(await screen.findByText('Move to Beta Lab?')).toBeTruthy();

    // Second Back closes the shared confirm cleanly without leaving the page.
    act(() => {
      window.history.replaceState({ idx: 0 }, '', window.location.href);
      window.dispatchEvent(new PopStateEvent('popstate', { state: { idx: 0 } }));
    });
    expect(onClose).toHaveBeenCalledTimes(1);
  });
});
