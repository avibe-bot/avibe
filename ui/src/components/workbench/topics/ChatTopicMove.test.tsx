// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';

import '@/i18n';
import i18n from '@/i18n';
import type { WorkbenchProject, WorkbenchSession } from '@/context/ApiContext';
import { TopicListContext, type TopicListStore } from '@/lib/topicList/useTopicList';
import { useSessionActions } from '../useSessionActions';
import { ChatTopicMoveHost } from './ChatTopicMoveHost';
import { isMovableTopicSession } from './topicMenuPolicy';
import { prefersLongPressSheet } from './topicMenuDevice';

vi.mock('@/context/ApiContext', () => ({
  useApi: () => ({ setSessionVisibility: vi.fn() }),
}));

vi.mock('@/context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('@/context/WorkbenchProjectsContext', () => ({
  useWorkbenchProjectsActions: () => ({
    forkSession: vi.fn(),
    setSessionPinned: vi.fn(),
    archiveSession: vi.fn(),
  }),
}));

vi.mock('@/context/useUnsavedChangesActionGuard', () => ({
  useUnsavedChangesActionGuard: () => () => ({ runNavigation: (fn: () => void) => fn() }),
}));

vi.mock('@/context/ComposerBridgeContext', () => ({
  useComposerInsertTarget: () => null,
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

function makeSession(overrides: Partial<WorkbenchSession> = {}): WorkbenchSession {
  return {
    id: 'ses_chat_1',
    scope_id: 'avibe::project::proj_a',
    project_id: 'proj_a',
    title: 'Design sync',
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
    workdir: '/tmp/proj_a',
    native_session_id: 'nat_1',
    created_at: '2026-12-20T00:00:00Z',
    updated_at: '2026-12-23T00:00:00Z',
    last_active_at: '2026-12-23T00:00:00Z',
    metadata: {},
    ...overrides,
  };
}

const PROJECTS: WorkbenchProject[] = [
  {
    id: 'proj_a',
    scope_id: 'avibe::project::proj_a',
    display_name: 'Project Alpha',
    folder_path: '/tmp/proj_a',
    created_at: '2026-12-20T00:00:00Z',
    last_active_at: null,
    archived: false,
    capabilities: { can_chat: true, has_folder: true },
  },
  {
    id: 'proj_b',
    scope_id: 'avibe::project::proj_b',
    display_name: 'Project Beta',
    folder_path: '/tmp/proj_b',
    created_at: '2026-12-20T00:00:00Z',
    last_active_at: null,
    archived: false,
    capabilities: { can_chat: true, has_folder: true },
  },
];

describe('Chat topic move & switch-off parity', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    await i18n.changeLanguage('en');
  });

  afterEach(() => {
    cleanup();
  });

  it('switch off: useSessionActions without onMoveStart produces zero move action (identical to master)', () => {
    const session = makeSession();
    const { result } = renderHook(() =>
      useSessionActions({
        session,
        writable: true,
        lifecycleWritable: true,
        onOpenSession: vi.fn(),
      }),
    );

    expect(result.current.actions.map((a) => a.id)).toEqual(['pin', 'fork', 'visibility', 'archive']);
    expect(result.current.actions.find((a) => a.id === 'move')).toBeUndefined();
  });

  it('switch on: useSessionActions with onMoveStart adds Move to… alongside shipped chat actions', () => {
    const onMoveStart = vi.fn();
    const session = makeSession();
    const { result } = renderHook(() =>
      useSessionActions({
        session,
        writable: true,
        lifecycleWritable: true,
        onMoveStart,
        onOpenSession: vi.fn(),
      }),
    );

    expect(result.current.actions.map((a) => a.id)).toEqual([
      'move',
      'pin',
      'fork',
      'visibility',
      'archive',
    ]);
    result.current.actions[0].onSelect();
    expect(onMoveStart).toHaveBeenCalledTimes(1);
  });

  it('isMovableTopicSession allows foreground & root topics and rejects bot, IM, background, and read-only chats', () => {
    expect(isMovableTopicSession(makeSession(), false)).toBe(true);
    expect(isMovableTopicSession(makeSession({ project_id: null, scope_id: null }), false)).toBe(true);
    expect(isMovableTopicSession(makeSession(), true)).toBe(false);
    expect(isMovableTopicSession(makeSession({ visibility: 'background' }), false)).toBe(false);
    expect(isMovableTopicSession(makeSession({ visibility: 'system' }), false)).toBe(false);
    expect(isMovableTopicSession(makeSession({ status: 'archived' }), false)).toBe(false);
    expect(isMovableTopicSession(makeSession({ scope_id: 'slack::C123' }), false)).toBe(false);
  });

  it('ChatTopicMoveHost activates topic list only while mounted and commits ask-shared move', async () => {
    const activate = vi.fn(() => vi.fn());
    const move = vi
      .fn<TopicListStore['move']>()
      .mockResolvedValueOnce('ask-shared')
      .mockResolvedValueOnce('moved');
    const store: TopicListStore = {
      projects: PROJECTS,
      projectsLoaded: true,
      projectsError: null,
      group: () => ({
        rows: [],
        total: 0,
        hasMore: false,
        loading: false,
        loadingMore: false,
        error: false,
      }),
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload: vi.fn(),
      move,
      activate,
    };
    const onClose = vi.fn();
    const onMoved = vi.fn();

    render(
      <TopicListContext.Provider value={store}>
        <ChatTopicMoveHost session={makeSession()} onClose={onClose} onMoved={onMoved} />
      </TopicListContext.Provider>,
    );

    expect(activate).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole('button', { name: 'Project Beta' }));

    expect(await screen.findByText('Move to Project Beta?')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Move' }));

    await waitFor(() =>
      expect(move).toHaveBeenNthCalledWith(2, 'ses_chat_1', 'proj_b', { confirmShared: true }),
    );
    expect(onMoved).toHaveBeenCalledWith('ses_chat_1', 'proj_b');
    expect(onClose).toHaveBeenCalled();
  });

  it('ChatTopicMoveHost shows loading skeleton while projects are null and retry on error', () => {
    const reload = vi.fn();
    const loadingStore: TopicListStore = {
      projects: null,
      projectsLoaded: false,
      projectsError: null,
      group: () => ({
        rows: null,
        total: 0,
        hasMore: false,
        loading: true,
        loadingMore: false,
        error: false,
      }),
      isOpen: () => false,
      toggle: vi.fn(),
      loadMore: vi.fn(),
      reload,
      move: vi.fn(),
      activate: () => () => undefined,
    };

    const { rerender } = render(
      <TopicListContext.Provider value={loadingStore}>
        <ChatTopicMoveHost session={makeSession()} onClose={vi.fn()} onMoved={vi.fn()} />
      </TopicListContext.Provider>,
    );

    expect(document.querySelector('[data-topic-move-skeleton]')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'No project' })).toBeNull();

    rerender(
      <TopicListContext.Provider
        value={{
          ...loadingStore,
          projectsError: 'load failed',
        }}
      >
        <ChatTopicMoveHost session={makeSession()} onClose={vi.fn()} onMoved={vi.fn()} />
      </TopicListContext.Provider>,
    );

    const retry = document.querySelector('[data-topic-move-retry]')!;
    expect(retry).toBeTruthy();
    fireEvent.click(retry);
    expect(reload).toHaveBeenCalledWith(null);
  });

  it('prefersLongPressSheet detects devices without hover (e.g. iPad)', () => {
    const touchWin = {
      matchMedia: (query: string) => ({ matches: query === '(hover: none)' }) as MediaQueryList,
    };
    const mouseWin = {
      matchMedia: () => ({ matches: false }) as MediaQueryList,
    };
    expect(prefersLongPressSheet(touchWin)).toBe(true);
    expect(prefersLongPressSheet(mouseWin)).toBe(false);
  });
});
