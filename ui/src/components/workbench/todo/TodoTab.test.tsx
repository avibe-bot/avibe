/* @vitest-environment jsdom */
import { StrictMode } from 'react';
import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import zh from '../../../i18n/zh.json';
import { ApiContext } from '../../../context/apiContextInstance';
import { ApiError, type ApiContextType, type KeepItem, type StruckTodoItem, type TodoItem, type WorkbenchEventHandlers, type WorkbenchMessage } from '../../../context/ApiContext';
import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import { ToastProvider } from '../../../context/ToastProvider';
import { DENIED_INSTANCE_CAPABILITIES, OWNER_INSTANCE_CAPABILITIES } from '../../../lib/sessionInfo';
import { InboxPage } from '../InboxPage';
import { SearchPage } from '../SearchPage';
import { LazyKeptList } from './LazyKeptList';
import { FINGER_HELD_ATTRIBUTE, releaseFingerHold } from '../../../lib/fingerHold';
import { keepInboxTab } from '../../../lib/inboxFilterMemory';
import { LONG_PRESS_CLICK_GRACE_MS } from '../topics/longPressGuard';
import { TOPIC_LONG_PRESS_MS } from '../topics/topicMenuTypes';
import { TodoBarItems, TodoMarks, type TodoChatPlace } from './TodoMarks';
import { KeptList, TodoTab } from './TodoTab';
import { TodosContext, type TodosContextValue } from './TodosContext';
import { createSessionsApi } from '../../../lib/apiClient/domains/sessionsApi';
import { TodosProvider } from './TodosProvider';
import { TodoStore } from './todoStore';

const inboxFeed = vi.hoisted(() => ({
  inboxSessions: [],
  unreadBySession: {},
  categoryBySession: {},
  markedUnread: new Set<string>(),
  unreadLoaded: true,
  totalUnread: 0,
  unreadSessions: 0,
  nextCursor: null,
  loading: false,
  loadingMore: false,
  feedStatus: 'loaded' as const,
  refresh: vi.fn(),
  loadMore: vi.fn(),
  markRead: vi.fn(),
  markUnread: vi.fn(),
  markAllRead: vi.fn(),
}));

vi.mock('../../../context/WorkbenchInboxContext', () => ({
  useWorkbenchInbox: () => inboxFeed,
}));

vi.mock('../search/useAppSearch', () => ({
  useAppSearchResults: () => ({ results: [], loading: false }),
  useOpenSearchApp: () => () => {},
}));

function makeI18n(lng: 'en' | 'zh' = 'zh') {
  const inst = createInstance();
  void inst.use(initReactI18next).init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst;
}

const botsState: BotsState = {
  bots: [
    {
      handle: 'main',
      display_name: '奶酪包',
      role: 'Main',
      avatar: { kind: 'mascot' },
      agent_name: 'main',
      session_id: 'ses_main',
      builtin: true,
    },
    {
      handle: 'planner',
      display_name: '计划伙伴',
      role: 'Planner',
      avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
      agent_name: 'planner',
      session_id: 'ses_planner',
      builtin: false,
    },
  ],
  enabled: true,
  listed: true,
  loading: false,
  statusBySession: {},
  limit: { used: 1, max: 8 },
  mainBotUnavailable: null,
  refresh: vi.fn(),
  botForHandle: (handle) => botsState.bots.find((b) => b.handle === handle),
  botForSession: (sid) => botsState.bots.find((b) => b.session_id === sid),
  displayName: (b) => b.display_name || b.handle,
};

function contextFor(store: TodoStore, overrides: Partial<TodosContextValue> = {}): TodosContextValue {
  return {
    store,
    canManageTodos: true,
    addTodo: (input) => store.addTodo(input),
    strikeTodo: (todo) => store.strikeTodo(todo),
    putBackTodo: (crossed) => store.putBackTodo(crossed),
    setTodoHurry: (todo, hurry) => store.setTodoHurry(todo, hurry),
    answerEnding: vi.fn(async (input) => store.answerEnding(input)),
    setKeep: (input) => store.setKeep(input),
    unkeepWithUndo: vi.fn((keep) => store.setKeep({ sessionId: keep.session_id ?? '', messageId: keep.message_id, kept: false })),
    refreshTodos: vi.fn(),
    refreshKeeps: vi.fn(),
    ...overrides,
  };
}

const sampleTodo = (overrides: Partial<TodoItem> = {}): TodoItem => ({
  id: 'm1:0',
  message_id: 'm1',
  n: 0,
  session_id: 'top_1',
  partner: 'planner',
  topic: '登录：两步验证',
  title: '登录：两步验证',
  kind: 'message',
  line: '定下两步验证方案',
  words: null,
  hurry: 'urgent',
  by: { kind: 'partner' },
  at: new Date().toISOString(),
  answered_at: null,
  answered_by: null,
  ...overrides,
});

const sampleStruck = (overrides: Partial<StruckTodoItem> = {}): StruckTodoItem => ({
  ...sampleTodo(),
  struck_by: { kind: 'me' },
  struck_at: new Date().toISOString(),
  why: null,
  ...overrides,
});

const sampleKeep = (overrides: Partial<KeepItem> = {}): KeepItem => ({
  id: 'm_k1',
  message_id: 'm_k1',
  session_id: 'ses_ord',
  partner: null,
  topic: null,
  title: '构建脚本',
  agent_backend: 'codex',
  line: '保留最近两份安装包',
  words: null,
  at: new Date().toISOString(),
  ...overrides,
});

beforeAll(async () => { await LazyKeptList.preload(); });

beforeEach(() => {
  vi.clearAllMocks();
  keepInboxTab('default', 'unread');
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('TodoTab and CrossedRow', () => {
  it('shows skeleton on initial load, error + Retry (never empty) on failure, and 都办完了。 only after loaded empty', () => {
    const store = new TodoStore();
    store.seed({ todosStatus: 'loading', todosLoadedOnce: false });
    const ctx = contextFor(store);
    const i18n = makeI18n('zh');

    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    expect(screen.queryByText('都办完了。')).toBeNull();
    expect(document.querySelector('[data-todo-load-error]')).toBeNull();

    // Initial load failed -> inline alert + Retry, NEVER "都办完了。".
    act(() => store.seed({ todosStatus: 'failed', todosLoadedOnce: false }));
    expect(screen.getByRole('alert').textContent).toContain('读不到待办。');
    expect(screen.queryByText('都办完了。')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(ctx.refreshTodos).toHaveBeenCalledOnce();

    // Server answers empty -> now shows "都办完了。".
    act(() => store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true, todosRefreshFailed: false }));
    expect(screen.getByText('都办完了。')).toBeTruthy();

    // Refresh failed while loaded -> keeps rows visible and shows alert above them.
    act(() => store.seed({
      todos: [sampleTodo()],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
      todosRefreshFailed: true,
    }));
    rerender(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    expect(screen.getByRole('alert').textContent).toContain('读不到待办。');
    expect(screen.getByText('定下两步验证方案')).toBeTruthy();

    // The same for a list that was empty when it was last read: nobody knows now that all is done.
    act(() => store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true, todosRefreshFailed: true }));
    expect(screen.getByRole('alert').textContent).toContain('读不到待办。');
    expect(screen.queryByText('都办完了。')).toBeNull();
    act(() => store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true, todosRefreshFailed: false }));
    expect(screen.getByText('都办完了。')).toBeTruthy();
  });

  it('renders urgent word alone, answered-by labels (you / person / owner), and crossed rows (no 放回来 on ended)', () => {
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 't_urgent:0', hurry: 'urgent', line: '急件' }),
        sampleTodo({ id: 't_me:0', hurry: null, line: '确认发布时间', answered_at: new Date().toISOString(), answered_by: { kind: 'me' } }),
        sampleTodo({ id: 't_sam:0', hurry: null, line: '确认域名方案', answered_at: new Date().toISOString(), answered_by: { kind: 'person', name: 'Sam' } }),
        sampleTodo({ id: 't_owner:0', hurry: null, line: '确认备份策略', answered_at: new Date().toISOString(), answered_by: { kind: 'owner' } }),
      ],
      struckToday: [
        sampleStruck({ id: 'x_partner:0', line: '伙伴划掉的事项', struck_by: { kind: 'partner' }, why: '已有空机器' }),
        sampleStruck({ id: 'x_person:1', n: 1, line: '他人划掉的事项', struck_by: { kind: 'person', name: 'Alex' }, why: 'ignored' }),
        sampleStruck({ id: 'x_owner:1', n: 1, line: '所有者划掉的事项', struck_by: { kind: 'owner' }, why: null }),
        sampleStruck({ id: 'x_ended:0', line: '结束话题的事项', struck_by: { kind: 'ended' }, why: null }),
      ],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    const ctx = contextFor(store);
    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    // 急 is a plain word, not a chip/border.
    const urgent = document.querySelector('[data-hurry="urgent"]')!;
    expect(urgent.textContent).toBe('急');
    expect(urgent.className).not.toContain('border');

    // Pale answered rows show the right actor.
    expect(document.querySelector('[data-todo="t_me:0"] [data-todo-answered-word]')?.textContent).toBe('你回过了');
    expect(document.querySelector('[data-todo="t_sam:0"] [data-todo-answered-word]')?.textContent).toBe('Sam回过了');
    expect(document.querySelector('[data-todo="t_owner:0"] [data-todo-answered-word]')?.textContent).toBe('所有者回过了');

    // Open 今天划掉的 fold.
    fireEvent.click(screen.getByRole('button', { name: /今天划掉的/ }));
    expect(document.querySelector('[data-crossed="x_partner:0"] [data-crossed-why]')?.textContent).toBe('计划伙伴划掉的：已有空机器');
    expect(document.querySelector('[data-crossed="x_partner:0"] [data-put-back]')).toBeTruthy();

    // Another person: name only, never a reason behind it.
    expect(document.querySelector('[data-crossed="x_person:1"] [data-crossed-why]')?.textContent).toBe('Alex划掉的');
    expect(document.querySelector('[data-crossed="x_person:1"] [data-put-back]')).toBeTruthy();

    // Owner fallback when chat has no name.
    expect(document.querySelector('[data-crossed="x_owner:1"] [data-crossed-why]')?.textContent).toBe('所有者划掉的');

    // Ended topic: reason 「话题结束了」, NO 「放回来」 button!
    expect(document.querySelector('[data-crossed="x_ended:0"] [data-crossed-why]')?.textContent).toBe('话题结束了');
    expect(document.querySelector('[data-crossed="x_ended:0"] [data-put-back]')).toBeNull();
  });

  it('shows one ending proposal as the last row with 结束「topic」？ and folds 2+ into N 个话题可以结束', () => {
    const store = new TodoStore();
    const end1 = sampleTodo({ id: 'e1:0', message_id: 'e1', n: 0, kind: 'ending', topic: '社区 PR', note: '已经合进去了。', hurry: 'later' });
    const end2 = sampleTodo({ id: 'e2:0', message_id: 'e2', n: 0, kind: 'ending', topic: '周报格式', note: '每周五发。', hurry: 'later' });
    store.seed({ todos: [sampleTodo({ id: 'w1:0', line: '先办的事' }), end1], todosStatus: 'loaded', todosLoadedOnce: true });
    const ctx = contextFor(store);
    const i18n = makeI18n('zh');

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    // Single ending stands in the main list as 「结束「社区 PR」？」 with partner's note on line 2.
    expect(screen.getByText('结束「社区 PR」？')).toBeTruthy();
    expect(screen.getByText('已经合进去了。')).toBeTruthy();
    expect(document.querySelector('[data-folded="endings"]')).toBeNull();

    // Two endings fold into 「2 个话题可以结束」, and expanding shows topic names without 「结束「…」？」.
    act(() => store.seed({ todos: [sampleTodo({ id: 'w1:0', line: '先办的事' }), end1, end2], todosStatus: 'loaded', todosLoadedOnce: true }));
    expect(screen.queryByText('结束「社区 PR」？')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: '2 个话题可以结束' }));
    expect(screen.getByText('社区 PR')).toBeTruthy();
    expect(screen.getByText('周报格式')).toBeTruthy();
    // Hover action on ending row sends answerEnding('stay').
    fireEvent.click(document.querySelector('[data-todo="e1:0"] [data-todo-cross]')!);
    expect(ctx.answerEnding).toHaveBeenCalledWith({ sessionId: 'top_1', messageId: 'e1', answer: 'stay' });
  });
});

describe('KeptList', () => {
  it('hides during first load, shows heading + alert on first failure, and triggers unkeepWithUndo on click', () => {
    const store = new TodoStore();
    store.seed({ keepsStatus: 'loading', keepsLoadedOnce: false });
    const ctx = contextFor(store);
    const i18n = makeI18n('zh');

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <KeptList finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    // First read in flight: draw nothing (no heading, no skeleton).
    expect(document.querySelector('[data-kept-list]')).toBeNull();

    // First read failed: heading + inline alert + retry.
    act(() => store.seed({ keepsStatus: 'failed', keepsLoadedOnce: false }));
    expect(screen.getByText('收藏')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('读不到收藏。');
    fireEvent.click(screen.getByRole('button', { name: '重试' }));
    expect(ctx.refreshKeeps).toHaveBeenCalledOnce();

    // Loaded with one item -> desktop hover unkeep button triggers unkeepWithUndo.
    const item = sampleKeep();
    act(() => store.seed({ keeps: [item], keepsStatus: 'loaded', keepsLoadedOnce: true }));
    expect(screen.getByText('保留最近两份安装包')).toBeTruthy();
    fireEvent.click(document.querySelector('[data-kept-unkeep]')!);
    expect(ctx.unkeepWithUndo).toHaveBeenCalledWith(item);
  });

  it('renders one top notice for unavailable archives and renders not_found keeps without broken links', () => {
    const store = new TodoStore();
    store.seed({
      keepsStatus: 'loaded',
      keepsLoadedOnce: true,
      keepsArchiveUnavailable: {
        code: 'archive_unavailable',
        affected_session_ids: ['ses_old_1', 'ses_old_2'],
        recovery_action: 'restore_matching_archive',
      },
      keeps: [
        sampleKeep({
          id: 'keep_missing',
          message_id: 'm_missing',
          session_id: null,
          partner: null,
          topic: null,
          title: null,
          line: null,
          not_found: true,
        }),
        sampleKeep({
          id: 'keep_archived',
          message_id: 'm_archived',
          session_id: 'ses_old_1',
          title: '旧架构讨论',
          line: null,
          archive_unavailable: true,
        }),
      ],
    });
    const ctx = contextFor(store);
    const i18n = makeI18n('zh');

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <KeptList finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const notices = document.querySelectorAll('[data-archive-unavailable-notice]');
    expect(notices.length).toBe(1);
    expect(notices[0].textContent).toBe(
      '有 2 段旧对话现在读不到：存放它们的文件不见了或者坏了。可以请伙伴从备份里找回来。',
    );

    const missingRow = document.querySelector('[data-kept="keep_missing"]')!;
    expect(missingRow.getAttribute('data-kept-not-found')).toBe('');
    expect(missingRow.className).toContain('hover:bg-transparent');
    expect(missingRow.querySelector('a')).toBeNull();
    expect(missingRow.textContent).toContain('这条收藏的消息现在找不到了。');
    expect(missingRow.querySelector('[data-kept-unkeep]')).toBeNull();

    const archivedRow = document.querySelector('[data-kept="keep_archived"]')!;
    expect(archivedRow.getAttribute('data-kept-archive-unavailable')).toBe('');
    const link = archivedRow.querySelector<HTMLAnchorElement>('a');
    expect(link?.getAttribute('href')).toBe('/chat/ses_old_1?msg=m_archived');
    expect(link?.textContent).toBe('旧架构讨论');
    // Line 1 fell back to the title because line is null; line 2 must not repeat the title.
    expect(archivedRow.textContent?.match(/旧架构讨论/g)?.length).toBe(1);
  });
});

describe('TodoTab with archive_unavailable server row', () => {
  it('renders the exact minimal server payload without crashing or duplicating the title', () => {
    const store = new TodoStore();
    store.seed({
      todosStatus: 'loaded',
      todosLoadedOnce: true,
      todosArchiveUnavailable: {
        code: 'archive_unavailable',
        affected_session_ids: ['ses_cold_todo'],
        recovery_action: 'restore_matching_archive',
      },
      // Exact 8-field payload returned by storage/message_todos.py:_render_rows
      // when archive.sqlite is missing (no partner, topic, agent_backend, kind, words, hurry, by, answered_at).
      todos: [
        {
          id: 'm_cold:0',
          message_id: 'm_cold',
          n: 0,
          session_id: 'ses_cold_todo',
          title: '封存的计划',
          at: new Date().toISOString(),
          line: null,
          archive_unavailable: true,
        },
      ],
    });
    const ctx = contextFor(store);
    const i18n = makeI18n('zh');

    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={ctx}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const notices = document.querySelectorAll('[data-archive-unavailable-notice]');
    expect(notices.length).toBe(1);
    expect(notices[0].textContent).toBe(
      '这段旧对话现在读不到：存放它的文件不见了或者坏了。可以请伙伴从备份里找回来。',
    );
    const row = document.querySelector('[data-todo="m_cold:0"]')!;
    expect(row).toBeTruthy();
    expect(row.textContent?.match(/封存的计划/g)?.length).toBe(1);
  });
});

describe('InboxPage third tab and bar permissions', () => {
  it('shows the third tab with waiting count for managers, and hides it for viewers', () => {
    keepInboxTab('default', 'todo');
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 't1:0', answered_at: null }),
        sampleTodo({ id: 't2:0', answered_at: new Date().toISOString() }),
      ],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    const i18n = makeI18n('en');

    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/inbox']}>
          <InstanceAuthorizationContext.Provider
            value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
          >
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={contextFor(store, { canManageTodos: true })}>
                <InboxPage onOpenSearch={() => {}} />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(document.querySelector('[data-inbox-filter="todo"]')).toBeTruthy();
    // Waiting count is 1 (pale row not counted).
    expect(document.querySelector('[data-todo-count]')?.textContent).toBe('1');

    // Viewer: no third tab even when this visit was left on 'todo'.
    rerender(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/inbox']}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: true,
              instanceKind: 'organization',
              instanceRole: 'viewer',
              capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
            }}
          >
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={contextFor(store, { canManageTodos: false })}>
                <InboxPage onOpenSearch={() => {}} />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(document.querySelector('[data-inbox-filter="todo"]')).toBeNull();
    expect(document.querySelector('[data-todo-tab]')).toBeNull();
  });

  it('selects nothing on the page while a finger is held on any row of 待办, crossed ones and folds included', () => {
    keepInboxTab('default', 'todo');
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 't_wait:0', line: '等老板拍板', answered_at: null }),
        sampleTodo({ id: 't_pale:0', line: '已回过的行', answered_at: new Date().toISOString() }),
      ],
      struckToday: [sampleStruck({ id: 't_struck:0', line: '今天划掉的那条' })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter initialEntries={['/inbox']}>
          <InstanceAuthorizationContext.Provider
            value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
          >
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={contextFor(store, { canManageTodos: true })}>
                <InboxPage onOpenSearch={() => {}} />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    const fold = document.querySelector<HTMLElement>('[data-folded="crossed"] button')!;
    fireEvent.click(fold);
    const held = () => document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE);
    const pointer = (pointerType: string) => ({ pointerType, pointerId: 5, button: 0, isPrimary: true });
    for (const place of [screen.getByText('等老板拍板'), screen.getByText('已回过的行'), screen.getByText('今天划掉的那条'), fold]) {
      fireEvent.pointerDown(place, pointer('touch'));
      expect(held()).toBe(true);
      fireEvent.touchEnd(place, { touches: [] });
      expect(held()).toBe(false);
      fireEvent.pointerDown(place, pointer('mouse'));
      expect(held()).toBe(false);
    }
  });

  it('shows waiting to-dos under Unread when caught up, swaps immediately when idle, and holds only while a finger/pointer is pressing or pulling', async () => {
    vi.useFakeTimers();
    try {
      keepInboxTab('default', 'unread');
      const store = new TodoStore();
      store.seed({
        todos: [
          sampleTodo({ id: 't_wait:0', session_id: 'top_wait', message_id: 'm_wait', line: '等老板拍板', answered_at: null }),
          sampleTodo({ id: 't_pale:0', line: '已回过的行', answered_at: new Date().toISOString() }),
        ],
        struckToday: [sampleStruck({ id: 't_struck:0', line: '今天划掉的' })],
        todosStatus: 'loaded',
        todosLoadedOnce: true,
      });
      const i18n = makeI18n('zh');
      const unreadSession = {
        session_id: 'ses_new',
        scope_id: null,
        project_id: null,
        project_name: null,
        title: '刚到的新消息',
        last_activity_at: new Date().toISOString(),
        last_message_author: 'agent',
        preview_text: '新回复',
        preview_at: new Date().toISOString(),
        unread_count: 1,
        unread: true,
      };
      const strikeTodo = vi.fn();
      function LocationProbe() {
        const loc = useLocation();
        return <span data-loc="">{`${loc.pathname}${loc.search}`}</span>;
      }

      const renderInbox = () => (
        <I18nextProvider i18n={i18n}>
          <MemoryRouter initialEntries={['/inbox']}>
            <LocationProbe />
            <InstanceAuthorizationContext.Provider
              value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
            >
              <BotsContext.Provider value={botsState}>
                <TodosContext.Provider value={{ ...contextFor(store, { canManageTodos: true }), strikeTodo }}>
                  <InboxPage onOpenSearch={() => {}} />
                </TodosContext.Provider>
              </BotsContext.Provider>
            </InstanceAuthorizationContext.Provider>
          </MemoryRouter>
        </I18nextProvider>
      );

      // 1. Open on Unread with 0 unread -> shows "都看完了，还有这些在等你" + ONLY waiting row (no pale, no crossed).
      inboxFeed.inboxSessions = [];
      inboxFeed.unreadBySession = {};
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
      const { rerender, unmount } = render(renderInbox());

      expect(screen.getByText('都看完了，还有这些在等你')).toBeTruthy();
      expect(screen.getByText('等老板拍板')).toBeTruthy();
      expect(screen.queryByText('已回过的行')).toBeNull();
      expect(screen.queryByText('今天划掉的')).toBeNull();
      expect(document.querySelector('[data-inbox-filter="unread"]')?.textContent?.trim()).toBe('未读');

      // 2. While idle (no finger pressing), new unread arrives -> immediately swaps to normal Unread list + Mark all read,
      //    and moves keyboard focus from the unmounted waiting row to the Unread tab instead of body.
      const focusedWaitLink = document.querySelector<HTMLAnchorElement>('[data-todo="t_wait:0"] a[href]')!;
      focusedWaitLink.focus();
      expect(document.activeElement).toBe(focusedWaitLink);

      inboxFeed.inboxSessions = [unreadSession] as never;
      inboxFeed.unreadBySession = { ses_new: 1 };
      inboxFeed.unreadSessions = 1;
      inboxFeed.totalUnread = 1;
      rerender(renderInbox());

      expect(document.querySelector('[data-inbox-unread-waiting]')).toBeNull();
      expect(screen.getByText('刚到的新消息')).toBeTruthy();
      expect(document.querySelector('[data-inbox-markall]')).toBeTruthy();
      expect(document.activeElement).toBe(document.querySelector('[data-inbox-filter="unread"]'));

      // 3. Clear unread (read / Mark all read) -> waiting to-dos connect back in place.
      inboxFeed.inboxSessions = [];
      inboxFeed.unreadBySession = {};
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
      rerender(renderInbox());
      expect(screen.getByText('都看完了，还有这些在等你')).toBeTruthy();

      // 4. Finger/pointer is pressed on a waiting row when new unread arrives -> stays put until release,
      //    and lifting to tap counts on the original waiting row (never the newly arrived unread row).
      const waitRow = document.querySelector<HTMLElement>('[data-todo="t_wait:0"]')!;
      const waitLink = waitRow.querySelector<HTMLAnchorElement>('a[href]')!;
      fireEvent.pointerDown(waitLink, { pointerId: 1, pointerType: 'touch', clientX: 80, clientY: 220 });

      inboxFeed.inboxSessions = [unreadSession] as never;
      inboxFeed.unreadBySession = { ses_new: 1 };
      inboxFeed.unreadSessions = 1;
      inboxFeed.totalUnread = 1;
      rerender(renderInbox());

      // Still holding the waiting row while pressed.
      expect(document.querySelector('[data-todo="t_wait:0"]')).toBe(waitRow);
      expect(screen.queryByText('刚到的新消息')).toBeNull();

      // Release and click: original waiting row opens its chat, and then the hold clears.
      fireEvent.pointerUp(waitLink, { pointerId: 1, pointerType: 'touch', clientX: 80, clientY: 220 });
      expect(document.querySelector('[data-todo="t_wait:0"]')).toBe(waitRow);
      fireEvent.click(waitLink, { detail: 1 });
      expect(document.querySelector('[data-loc]')?.textContent).toBe('/chat/top_wait?msg=m_wait');
      expect(document.querySelector('[data-inbox-unread-waiting]')).toBeNull();
      expect(screen.getByText('刚到的新消息')).toBeTruthy();

      // 5. Touch scroll / swipe release without click: pointercancel during active touch keeps holding
      //    until touchend; after release it swaps to Unread, and any late stray synthetic click is swallowed.
      unmount();
      inboxFeed.inboxSessions = [];
      inboxFeed.unreadBySession = {};
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
      const second = render(renderInbox());
      expect(screen.getByText('都看完了，还有这些在等你')).toBeTruthy();

      const waitRow2 = document.querySelector<HTMLElement>('[data-todo="t_wait:0"]')!;
      fireEvent.touchStart(waitRow2, { touches: [{ identifier: 1 }] });
      fireEvent.pointerDown(waitRow2, { pointerId: 2, pointerType: 'touch', clientX: 200, clientY: 220 });
      // Native scroll cancels pointer while finger is still touching the screen -> stays held.
      fireEvent.pointerCancel(waitRow2, { pointerId: 2, pointerType: 'touch' });

      inboxFeed.inboxSessions = [unreadSession] as never;
      inboxFeed.unreadBySession = { ses_new: 1 };
      inboxFeed.unreadSessions = 1;
      inboxFeed.totalUnread = 1;
      second.rerender(renderInbox());
      expect(document.querySelector('[data-inbox-unread-waiting]')).toBeTruthy();

      // Lift finger (no click emitted) -> swaps after post-lift grace and swallows any stray delayed click.
      fireEvent.touchEnd(waitRow2, { touches: [] });
      act(() => {
        vi.advanceTimersByTime(185);
      });
      expect(document.querySelector('[data-inbox-unread-waiting]')).toBeNull();
      const arrivedLink = document.querySelector<HTMLAnchorElement>('[data-inbox-session-id="ses_new"] a[href]')!;
      expect(arrivedLink).toBeTruthy();
      fireEvent.click(arrivedLink, { detail: 1 });
      expect(document.querySelector('[data-loc]')?.textContent).toBe('/inbox');

      // A genuine new press + click after the swap opens the unread row normally.
      fireEvent.pointerDown(arrivedLink, { pointerId: 3, pointerType: 'touch' });
      fireEvent.pointerUp(arrivedLink, { pointerId: 3, pointerType: 'touch' });
      fireEvent.click(arrivedLink, { detail: 1 });
      expect(document.querySelector('[data-loc]')?.textContent).toBe('/chat/ses_new');

      // 5b. Touch swipe-off where pointerup unmounts the row so touchend never reaches window:
      //     touchDown must still clear on pointerup so a later unread message replaces the remaining waiting row.
      inboxFeed.inboxSessions = [];
      inboxFeed.unreadBySession = {};
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
      second.rerender(renderInbox());
      const swipeRowEl = document.querySelector<HTMLElement>('[data-todo="t_wait:0"]')!;
      fireEvent.touchStart(swipeRowEl, { touches: [{ identifier: 10 }] });
      fireEvent.pointerDown(swipeRowEl, { pointerId: 10, pointerType: 'touch', clientX: 220, clientY: 220 });
      fireEvent.pointerUp(swipeRowEl, { pointerId: 10, pointerType: 'touch', clientX: 40, clientY: 220 });
      // No window touchend fires (emulating detached-node touchend); post-lift grace clears the hold.
      act(() => {
        vi.advanceTimersByTime(185);
      });
      inboxFeed.inboxSessions = [unreadSession] as never;
      inboxFeed.unreadBySession = { ses_new: 1 };
      inboxFeed.unreadSessions = 1;
      inboxFeed.totalUnread = 1;
      second.rerender(renderInbox());
      expect(document.querySelector('[data-inbox-unread-waiting]')).toBeNull();
      expect(screen.getByText('刚到的新消息')).toBeTruthy();

      // 6. While todos failed / not loaded -> only "都看完了。", never "还有这些".
      inboxFeed.inboxSessions = [];
      inboxFeed.unreadBySession = {};
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
      second.rerender(renderInbox());
      act(() => store.seed({ todos: [], todosStatus: 'failed', todosLoadedOnce: false }));
      expect(screen.getByText('都看完了。')).toBeTruthy();
      expect(screen.queryByText('都看完了，还有这些在等你')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('lists under empty Unread the exact same rows counted in the To-do tab badge (including a lone ending proposal, never 2+ folded endings)', async () => {
    keepInboxTab('default', 'unread');
    inboxFeed.inboxSessions = [];
    inboxFeed.unreadBySession = {};
    inboxFeed.unreadSessions = 0;
    inboxFeed.totalUnread = 0;

    const w1 = sampleTodo({ id: 'w1:0', line: '普通待办 1', answered_at: null });
    const pale = sampleTodo({ id: 'p1:0', line: '已回过', answered_at: new Date().toISOString() });
    const end1 = sampleTodo({
      id: 'e1:0',
      message_id: 'e1',
      session_id: 'top_hotel',
      topic: '订酒店',
      kind: 'ending',
      line: '两处都订好了。',
      note: '两处都订好了。',
    });
    const end2 = sampleTodo({
      id: 'e2:0',
      message_id: 'e2',
      session_id: 'top_flight',
      topic: '订机票',
      kind: 'ending',
      line: '航班已经出票。',
      note: '航班已经出票。',
    });

    const cases: Array<{ name: string; todos: TodoItem[]; expectedIds: string[] }> = [
      { name: 'empty', todos: [], expectedIds: [] },
      { name: 'answered only', todos: [pale], expectedIds: [] },
      { name: '1 ordinary + 1 ending', todos: [w1, end1, pale], expectedIds: ['w1:0', 'e1:0'] },
      { name: '1 ending alone', todos: [end1], expectedIds: ['e1:0'] },
      { name: '2 endings alone (folded, uncounted)', todos: [end1, end2], expectedIds: [] },
      { name: '1 ordinary + 2 endings (only ordinary counted)', todos: [w1, end1, end2], expectedIds: ['w1:0'] },
    ];

    const i18n = makeI18n('zh');
    const store = new TodoStore();
    const answerEnding = vi.fn(async () => ({ outcome: 'accepted' as const, choice: '还要聊' }));
    const renderInbox = () => (
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/inbox']}>
          <InstanceAuthorizationContext.Provider
            value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
          >
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={{ ...contextFor(store, { canManageTodos: true }), answerEnding }}>
                <InboxPage onOpenSearch={() => {}} />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>
    );

    store.seed({ todos: [], todosStatus: 'loaded', todosLoadedOnce: true });
    render(renderInbox());

    for (const c of cases) {
      act(() => store.seed({ todos: c.todos, todosStatus: 'loaded', todosLoadedOnce: true }));
      const badgeText = document.querySelector('[data-todo-count]')?.textContent?.trim();
      const badgeCount = badgeText ? Number(badgeText) : 0;
      const renderedRows = Array.from(document.querySelectorAll<HTMLElement>('[data-inbox-unread-waiting] [data-todo]'));
      expect(renderedRows.length, c.name).toBe(badgeCount);
      expect(renderedRows.map((el) => el.dataset.todo), c.name).toEqual(c.expectedIds);
    }

    // With 1 ending proposal alone under Unread:
    // 1. Menu offers both 结束 and 还要聊 and dispatches answerEnding.
    act(() => store.seed({ todos: [end1], todosStatus: 'loaded', todosLoadedOnce: true }));
    expect(screen.getByText('都看完了，还有这些在等你')).toBeTruthy();
    fireEvent.click(document.querySelector('[data-flip-id="e1:0"] [data-todo-menu]')!);
    const stayChoice = await screen.findByRole('button', { name: '还要聊' });
    expect(screen.getByRole('button', { name: '结束' })).toBeTruthy();
    fireEvent.click(stayChoice);
    expect(answerEnding).toHaveBeenCalledWith({ sessionId: 'top_hotel', messageId: 'e1', answer: 'stay' });

    fireEvent.click(document.querySelector('[data-flip-id="e1:0"] [data-todo-menu]')!);
    const endChoice = await screen.findByRole('button', { name: '结束' });
    fireEvent.click(endChoice);
    expect(answerEnding).toHaveBeenCalledWith({ sessionId: 'top_hotel', messageId: 'e1', answer: 'end' });

    // 2. Desktop hover button on the lone ending row sends "stay" (还要聊).
    const origMatchMedia = window.matchMedia;
    vi.stubGlobal('matchMedia', (query: string) => ({
      matches: query.includes('pointer: fine'),
      media: query,
      addEventListener: () => {},
      removeEventListener: () => {},
    }));
    try {
      const desk = render(renderInbox());
      const crossBtns = desk.container.querySelectorAll<HTMLButtonElement>('[data-todo="e1:0"] [data-todo-cross]');
      expect(crossBtns.length).toBeGreaterThan(0);
      expect(crossBtns[0].textContent).toContain('还要聊');
      fireEvent.click(crossBtns[0]);
      expect(answerEnding).toHaveBeenLastCalledWith({ sessionId: 'top_hotel', messageId: 'e1', answer: 'stay' });
      desk.unmount();
    } finally {
      window.matchMedia = origMatchMedia;
    }
  });

  it('names an ordinary chat by its title, and whoever answers there by its program', () => {
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 'm_o:1', message_id: 'm_o', n: 1, session_id: 'ses_ord', partner: null, topic: null, title: '构建脚本', agent_backend: 'claude', line: '安装包留几份', by: { kind: 'me' } }),
        sampleTodo({ id: 'm_u:1', message_id: 'm_u', n: 1, session_id: 'ses_none', partner: null, topic: null, title: null, agent_backend: null, line: '没有标题的那个' }),
      ],
      struckToday: [
        sampleStruck({ id: 'x_o:0', session_id: 'ses_ord', partner: null, topic: null, title: '构建脚本', agent_backend: 'claude', line: '它自己划掉的', struck_by: { kind: 'partner' }, why: '已经删了' }),
      ],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    render(
      <I18nextProvider i18n={makeI18n('zh')}>
        <MemoryRouter>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={contextFor(store)}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );
    const row = document.querySelector('[data-todo="m_o:1"]')!;
    expect(row.textContent).toContain('安装包留几份');
    expect(row.textContent).toContain('构建脚本');
    expect(row.querySelector('a')?.getAttribute('href')).toBe('/chat/ses_ord?msg=m_o');
    expect(document.querySelector('[data-todo="m_u:1"]')?.textContent).toMatch(/未命名|新/);
    fireEvent.click(screen.getByRole('button', { name: /今天划掉的/ }));
    expect(document.querySelector('[data-crossed="x_o:0"] [data-crossed-why]')?.textContent).toBe('Claude Code划掉的：已经删了');
  });

  it('draws 待办 in every chat that is not read-only for managers, while 收藏 is drawn everywhere', () => {
    const store = new TodoStore();
    store.seed({ todosStatus: 'loaded', todosLoadedOnce: true, keepsStatus: 'loaded', keepsLoadedOnce: true });
    const msg = {
      id: 'm_bar',
      session_id: 'ses_ord',
      text: 'Some text',
      created_at: new Date().toISOString(),
    } as WorkbenchMessage;
    const i18n = makeI18n('en');

    const renderBar = (place: TodoChatPlace, canManageTodos: boolean) => render(
      <I18nextProvider i18n={i18n}>
        <TodosContext.Provider value={contextFor(store, { canManageTodos })}>
          <TodoBarItems message={msg} place={place} itemClass="" onDone={() => {}} />
        </TodosContext.Provider>
      </I18nextProvider>,
    );

    // 1. Ordinary (non-partner) chat for owner: HAS BOTH; archived, only 收藏.
    const ordinary = renderBar({ sessionId: 'ses_ord', partner: null, topic: null, title: 'Build', readOnly: false }, true);
    expect(document.querySelector('[data-bar-todo]')?.textContent).toContain('To-do');
    expect(document.querySelector('[data-bar-keep]')?.textContent).toContain('Save');
    ordinary.unmount();
    const archived = renderBar({ sessionId: 'ses_ord', partner: null, topic: null, title: 'Build', readOnly: true }, true);
    expect(document.querySelector('[data-bar-todo]')).toBeNull();
    expect(document.querySelector('[data-bar-keep]')?.textContent).toContain('Save');
    archived.unmount();

    // 2. Partner chat for Viewer: NO 待办, HAS 收藏.
    const viewerBar = renderBar({ sessionId: 'top_1', partner: 'planner', topic: 'Login', title: 'Login', readOnly: true }, false);
    expect(document.querySelector('[data-bar-todo]')).toBeNull();
    expect(document.querySelector('[data-bar-keep]')?.textContent).toContain('Save');
    viewerBar.unmount();

    // 3. Active partner chat for manager: HAS BOTH 待办 (add icon) and 收藏; once waiting, switches to 划掉 (dashed-check icon).
    const managerBar = renderBar({ sessionId: 'top_1', partner: 'planner', topic: 'Login', title: 'Login', readOnly: false }, true);
    expect(document.querySelector('[data-bar-todo]')?.textContent).toContain('To-do');
    expect(document.querySelector('[data-bar-todo] [data-todo-icon="add"]')).toBeTruthy();
    expect(document.querySelector('[data-bar-keep]')?.textContent).toContain('Save');
    act(() => store.seed({
      todos: [sampleTodo({ id: 'm_bar:0', message_id: 'm_bar', words: null })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    }));
    expect(document.querySelector('[data-bar-todo]')?.textContent).toContain('Cross off');
    expect(document.querySelector('[data-bar-todo] [data-todo-icon="cross"]')).toBeTruthy();
    expect(store.todoOfWords('m_bar', { text: 'hello', nth: 0 })).toBeUndefined();
    act(() => store.seed({
      todos: [sampleTodo({ id: 'm_bar:1', message_id: 'm_bar', n: 1, words: { text: 'hello', nth: 0, of: 1, stands: true } })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    }));
    expect(store.todoOfWords('m_bar', { text: 'hello', nth: 0 })?.id).toBe('m_bar:1');
    managerBar.unmount();
  });

  it('shows active 待办 mark if any passage on a message still waits, and hides 待办 marks for viewers', () => {
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 'm1:1', message_id: 'm1', n: 1, answered_at: new Date().toISOString() }),
        sampleTodo({ id: 'm1:2', message_id: 'm1', n: 2, answered_at: null }),
      ],
      keeps: [sampleKeep({ message_id: 'm1' })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    const i18n = makeI18n('zh');

    const { rerender } = render(
      <I18nextProvider i18n={i18n}>
        <TodosContext.Provider value={contextFor(store, { canManageTodos: true })}>
          <MemoryRouter><TodoMarks messageId="m1" /></MemoryRouter>
        </TodosContext.Provider>
      </I18nextProvider>,
    );
    expect(document.querySelector('[data-todo-mark]')?.textContent).toContain('待办');
    expect(screen.getByRole('button', { name: '待办，打开列表' })).toBeTruthy();
    expect(document.querySelector('[data-kept-mark]')).toBeTruthy();

    rerender(
      <I18nextProvider i18n={i18n}>
        <TodosContext.Provider value={contextFor(store, { canManageTodos: false })}>
          <MemoryRouter><TodoMarks messageId="m1" /></MemoryRouter>
        </TodosContext.Provider>
      </I18nextProvider>,
    );
    expect(document.querySelector('[data-todo-mark]')).toBeNull();
    expect(document.querySelector('[data-kept-mark]')).toBeTruthy();
  });
});

describe('TodosProvider live SSE and Undo toast', () => {
  it('reads both lists again at the first connection when the read at the start failed', async () => {
    let handlers: WorkbenchEventHandlers | null = null;
    const getTodos = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ todos: [], struck_today: [], server_time: '' });
    const getKeeps = vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue({ keeps: [] });
    const api = {
      getTodos, getKeeps, putMessageTodo: vi.fn(), putMessageKeep: vi.fn(),
      connectWorkbenchEvents: (next: WorkbenchEventHandlers) => { handlers = next; return () => {}; },
    } as unknown as ApiContextType;
    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <ToastProvider>
          <ApiContext.Provider value={api}>
            <InstanceAuthorizationContext.Provider
              value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
            >
              <TodosProvider><div /></TodosProvider>
            </InstanceAuthorizationContext.Provider>
          </ApiContext.Provider>
        </ToastProvider>
      </I18nextProvider>,
    );
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect([getTodos.mock.calls.length, getKeeps.mock.calls.length]).toEqual([1, 1]);
    await act(async () => { handlers!.onConnected?.(); await Promise.resolve(); });
    expect([getTodos.mock.calls.length, getKeeps.mock.calls.length]).toEqual([2, 2]);
  });

  it('coalesces message.updated / message.new for known rooms within 300ms and refreshes on todos.changed / reconnect', async () => {
    vi.useFakeTimers();
    let handlers: WorkbenchEventHandlers | null = null;
    const getTodos = vi.fn(async () => ({
      todos: [sampleTodo({ session_id: 'top_known' })],
      struck_today: [],
      server_time: '2026-12-28T12:00:00.000Z',
    }));
    const getKeeps = vi.fn(async () => ({ keeps: [sampleKeep({ session_id: 'ses_kept' })] }));
    const mockApi = {
      getTodos,
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: true })),
      getKeeps,
      putMessageKeep: vi.fn(async () => ({ kept: false })),
      connectWorkbenchEvents: vi.fn((h: WorkbenchEventHandlers) => {
        handlers = h;
        return () => {};
      }),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <ToastProvider>
          <ApiContext.Provider value={mockApi}>
            <InstanceAuthorizationContext.Provider
              value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
            >
              <TodosProvider>
                <div />
              </TodosProvider>
            </InstanceAuthorizationContext.Provider>
          </ApiContext.Provider>
        </ToastProvider>
      </I18nextProvider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getTodos).toHaveBeenCalledTimes(1);
    expect(getKeeps).toHaveBeenCalledTimes(1);

    // Unrelated room message.new does NOT trigger refresh.
    act(() => {
      handlers?.onMessageNew?.({ id: 'm_other', session_id: 'top_other' } as WorkbenchMessage);
      vi.advanceTimersByTime(400);
    });
    expect(getTodos).toHaveBeenCalledTimes(1);

    // Multiple events on known room coalesce into ONE GET within 300ms.
    act(() => {
      handlers?.onMessageNew?.({ id: 'm_a', session_id: 'top_known' } as WorkbenchMessage);
      handlers?.onMessageUpdated?.({ id: 'm_b', session_id: 'top_known' } as WorkbenchMessage);
      vi.advanceTimersByTime(299);
    });
    expect(getTodos).toHaveBeenCalledTimes(1);

    await act(async () => {
      vi.advanceTimersByTime(2);
      await Promise.resolve();
    });
    expect(getTodos).toHaveBeenCalledTimes(2);

    // queue.updated on a known room refreshes to-dos (queued quoted replies and cancellations).
    await act(async () => {
      handlers?.onQueueUpdated?.({ session_id: 'top_known' });
      vi.advanceTimersByTime(305);
      await Promise.resolve();
    });
    expect(getTodos).toHaveBeenCalledTimes(3);

    // todos.changed refreshes immediately.
    await act(async () => {
      handlers?.onTodosChanged?.({ session_id: 'top_known' });
      await Promise.resolve();
    });
    expect(getTodos).toHaveBeenCalledTimes(4);

    // Reconnect (second onConnected) refreshes both lists.
    await act(async () => {
      handlers?.onConnected?.();
      await Promise.resolve();
    });
    const beforeReconnectTodos = getTodos.mock.calls.length;
    const beforeReconnectKeeps = getKeeps.mock.calls.length;
    await act(async () => {
      handlers?.onConnected?.();
      await Promise.resolve();
    });
    expect(getTodos.mock.calls.length).toBe(beforeReconnectTodos + 1);
    expect(getKeeps.mock.calls.length).toBe(beforeReconnectKeeps + 1);

    // Non-order-only bots.changed refreshes both lists; order_only does not.
    const beforeBotsTodos = getTodos.mock.calls.length;
    const beforeBotsKeeps = getKeeps.mock.calls.length;
    act(() => {
      handlers?.onBotsChanged?.({ handle: 'planner', order_only: true });
      vi.advanceTimersByTime(400);
    });
    expect(getTodos.mock.calls.length).toBe(beforeBotsTodos);
    expect(getKeeps.mock.calls.length).toBe(beforeBotsKeeps);

    await act(async () => {
      handlers?.onBotsChanged?.({ handle: 'planner', order_only: false });
      vi.advanceTimersByTime(310);
      await Promise.resolve();
    });
    expect(getTodos.mock.calls.length).toBe(beforeBotsTodos + 1);
    expect(getKeeps.mock.calls.length).toBe(beforeBotsKeeps + 1);
  });

  it('shows Removed from Saved toast with Undo that restores the kept item at its old time and place', async () => {
    const keep1 = sampleKeep({ id: 'm_k1', message_id: 'm_k1', line: 'Newest keep', at: '2026-12-28T12:00:00.000Z' });
    const keep2 = sampleKeep({ id: 'm_k2', message_id: 'm_k2', line: 'Middle keep', at: '2026-12-28T11:00:00.000Z' });
    const keep3 = sampleKeep({ id: 'm_k3', message_id: 'm_k3', line: 'Oldest keep', at: '2026-12-28T10:00:00.000Z' });
    let serverKeeps = [keep1, keep2, keep3];
    const putMessageKeep = vi.fn(async (_s, mid: string, body: { kept: boolean; at?: string }) => {
      if (body.kept) {
        const target = [keep1, keep2, keep3].find((k) => k.message_id === mid)!;
        const restored = { ...target, at: body.at ?? '2026-12-28T13:00:00.000Z' };
        serverKeeps = [...serverKeeps.filter((k) => k.message_id !== mid), restored].sort((a, b) => (a.at < b.at ? 1 : -1));
      } else {
        serverKeeps = serverKeeps.filter((k) => k.message_id !== mid);
      }
      return { kept: body.kept };
    });
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '2026-12-28T12:00:00.000Z' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: true })),
      getKeeps: vi.fn(async () => ({ keeps: serverKeeps })),
      putMessageKeep,
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <BotsContext.Provider value={botsState}>
                  <TodosProvider>
                    <KeptList finePointer />
                  </TodosProvider>
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    await screen.findByText('Middle keep');
    const rowIds = () => Array.from(document.querySelectorAll<HTMLElement>('[data-kept]')).map((el) => el.dataset.kept);
    expect(rowIds()).toEqual(['m_k1', 'm_k2', 'm_k3']);

    // Unsave middle row -> Removed from Saved toast appears.
    fireEvent.click(document.querySelector('[data-kept="m_k2"] [data-kept-unkeep]')!);
    await screen.findByText('Removed from Saved');
    expect(rowIds()).toEqual(['m_k1', 'm_k3']);

    // Undo restores m_k2 in the middle at once and sends its original `at` to PUT .../keep.
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }));
    expect(rowIds()).toEqual(['m_k1', 'm_k2', 'm_k3']);
    await waitFor(() =>
      expect(putMessageKeep).toHaveBeenCalledWith('ses_ord', 'm_k2', { kept: true, at: '2026-12-28T11:00:00.000Z' }),
    );
    await waitFor(() => expect(rowIds()).toEqual(['m_k1', 'm_k2', 'm_k3']));

    // sessionsApi.putMessageKeep forwards `at` only on kept:true with at, and omits `at` on plain keep & unkeep.
    const requestJson = vi.fn(async () => ({
      res: { ok: true, status: 200 } as Response,
      payloadJson: { kept: true },
    }));
    const sessionsApi = createSessionsApi({
      transport: {
        requestJson,
        getJson: vi.fn(),
        getCachedJson: vi.fn(),
        postJson: vi.fn(),
        patchJson: vi.fn(),
        putJson: vi.fn(),
        deleteJson: vi.fn(),
        apiFetch: vi.fn(),
        clearReadCacheMatching: vi.fn(),
      },
      drafts: { persistence: { peek: vi.fn() } },
    } as never);
    await sessionsApi.api.putMessageKeep('ses_ord', 'm_k2', { kept: true });
    await sessionsApi.api.putMessageKeep('ses_ord', 'm_k2', { kept: true, at: '2026-12-28T11:00:00.000Z' });
    await sessionsApi.api.putMessageKeep('ses_ord', 'm_k2', { kept: false, at: '2026-12-28T11:00:00.000Z' });
    const sentBodies = requestJson.mock.calls.map((call) => JSON.parse((call[1] as { body: string }).body));
    expect(sentBodies).toEqual([
      { kept: true },
      { kept: true, at: '2026-12-28T11:00:00.000Z' },
      { kept: false },
    ]);
  });

  it('survives React StrictMode effect remount and still loads GET /api/todos', async () => {
    const getTodos = vi.fn(async () => ({
      todos: [sampleTodo({ id: 'm_strict:0', line: 'Loaded under StrictMode' })],
      struck_today: [],
      server_time: '2026-12-28T12:00:00.000Z',
    }));
    const mockApi = {
      getTodos,
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: true })),
      getKeeps: vi.fn(async () => ({ keeps: [] })),
      putMessageKeep: vi.fn(async () => ({ kept: true })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    render(
      <StrictMode>
        <I18nextProvider i18n={makeI18n('en')}>
          <MemoryRouter>
            <ToastProvider>
              <ApiContext.Provider value={mockApi}>
                <InstanceAuthorizationContext.Provider
                  value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
                >
                  <BotsContext.Provider value={botsState}>
                    <TodosProvider>
                      <TodoTab finePointer />
                    </TodosProvider>
                  </BotsContext.Provider>
                </InstanceAuthorizationContext.Provider>
              </ApiContext.Provider>
            </ToastProvider>
          </MemoryRouter>
        </I18nextProvider>
      </StrictMode>,
    );

    await screen.findByText('Loaded under StrictMode');
  });

  it('desktop row menu choices never navigate, keep row unfocused after pointer choice, and restore focus after keyboard choice', async () => {
    const urgentRow = sampleTodo({ id: 'm1:0', line: 'Review schema', hurry: 'urgent' });
    const laterRow = sampleTodo({ id: 'm1:0', line: 'Review schema', hurry: 'later' });
    let current = sampleTodo({ id: 'm1:0', line: 'Review schema', hurry: null });
    const store = new TodoStore({
      getTodos: async () => ({ todos: [current], struck_today: [], server_time: '' }),
      putMessageTodo: async (_s, _m, body) => {
        current = body.hurry === 'urgent' ? urgentRow : laterRow;
        return { todo: current, changed: true };
      },
      getKeeps: async () => ({ keeps: [] }),
      putMessageKeep: async () => ({ kept: false }),
    });
    store.seed({
      todos: [current],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    const setTodoHurry = vi.fn((todo: TodoItem, hurry: TodoItem['hurry']) => store.setTodoHurry(todo, hurry));
    function LocationProbe() {
      const loc = useLocation();
      return <span data-loc="">{loc.pathname}</span>;
    }

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/inbox']}>
          <LocationProbe />
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={{ ...contextFor(store), setTodoHurry }}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    // 1. Mouse click (detail: 1) on Urgent: updates hurry, does NOT navigate, and leaves row link unfocused
    // so group-focus-within does not keep hiding the chosen Urgent word and time.
    const moreBtn = document.querySelector<HTMLButtonElement>('[data-todo-menu]')!;
    fireEvent.click(moreBtn, { detail: 1 });
    const urgentChoice = await screen.findByRole('button', { name: 'Urgent' });
    fireEvent.click(urgentChoice, { detail: 1 });

    expect(setTodoHurry).toHaveBeenCalledWith(expect.objectContaining({ id: 'm1:0' }), 'urgent');
    expect(document.querySelector('[data-loc]')?.textContent).toBe('/inbox');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Urgent' })).toBeNull());
    expect(document.activeElement).not.toBe(document.querySelector('[data-todo="m1:0"] a[href]'));

    // 2. Keyboard choice (detail: 0) on No rush: restores focus to the visible row link.
    fireEvent.click(document.querySelector<HTMLButtonElement>('[data-todo-menu]')!, { detail: 0 });
    const laterChoice = await screen.findByRole('button', { name: 'No rush' });
    fireEvent.click(laterChoice, { detail: 0 });

    expect(document.querySelector('[data-loc]')?.textContent).toBe('/inbox');
    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-todo="m1:0"] a[href]'));
    });
  });

  it('sideways drag on the open touch sheet does not strike the to-do behind it', async () => {
    const store = new TodoStore();
    store.seed({
      todos: [sampleTodo({ id: 'm1:0', line: 'Touch sheet row' })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });
    const strikeTodo = vi.fn();

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/inbox']}>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={{ ...contextFor(store), strikeTodo }}>
              <TodoTab finePointer={false} />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    // Open the touch sheet via the accessible More button.
    fireEvent.click(document.querySelector('[data-todo-menu]')!);
    const dialog = await screen.findByRole('dialog');
    // Simulate a wide left pointer drag directly on the open sheet.
    fireEvent.pointerDown(dialog, { pointerId: 1, pointerType: 'touch', clientX: 300, clientY: 200 });
    fireEvent.pointerMove(dialog, { pointerId: 1, pointerType: 'touch', clientX: 60, clientY: 202 });
    fireEvent.pointerUp(dialog, { pointerId: 1, pointerType: 'touch', clientX: 60, clientY: 202 });

    expect(strikeTodo).not.toHaveBeenCalled();
  });

  it('moves keyboard focus to the next row after Cross off and back to the search input after Unsave of the last saved item', async () => {
    const store = new TodoStore();
    store.seed({
      todos: [
        sampleTodo({ id: 'm1:0', line: 'First waiting' }),
        sampleTodo({ id: 'm2:0', line: 'Second waiting' }),
      ],
      keeps: [sampleKeep({ id: 'k1', line: 'Only saved' })],
      todosStatus: 'loaded',
      todosLoadedOnce: true,
      keepsStatus: 'loaded',
      keepsLoadedOnce: true,
    });
    const i18n = makeI18n('en');

    const { unmount } = render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/inbox']}>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={contextFor(store)}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const firstCross = document.querySelector<HTMLButtonElement>('[data-todo="m1:0"] [data-todo-cross]')!;
    firstCross.focus();
    // detail: 0 marks keyboard activation (Enter / Space).
    fireEvent.click(firstCross, { detail: 0 });
    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-todo="m2:0"] a[href]'));
    });
    unmount();

    // Render through real SearchPage so KeptList unmounts on the exact update the last saved item leaves.
    const mockApi = {
      searchMessages: vi.fn(async () => ({ sessions: [] })),
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;
    render(
      <I18nextProvider i18n={i18n}>
        <MemoryRouter initialEntries={['/search']}>
          <ApiContext.Provider value={mockApi}>
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={contextFor(store)}>
                <SearchPage />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </ApiContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    const unkeepBtn = document.querySelector<HTMLButtonElement>('[data-flip-id="k1"] [data-kept-unkeep]')!;
    unkeepBtn.focus();
    fireEvent.click(unkeepBtn, { detail: 0 });
    await waitFor(() => {
      expect(document.querySelector('[data-kept-list]')).toBeNull();
      expect(document.activeElement).toBe(screen.getByRole('textbox', { name: en.workbench.search.placeholder }));
    });
  });

  it('gives Viewers with stored todo tab the Unread allClearTitle and compacts Mark all read on narrow English phones', async () => {
    keepInboxTab('default', 'todo');
    inboxFeed.inboxSessions = [];
    inboxFeed.unreadBySession = {};
    inboxFeed.unreadSessions = 0;
    inboxFeed.totalUnread = 0;
    const store = new TodoStore();
    store.seed({ todosStatus: 'forbidden' });

    const { unmount } = render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/inbox']}>
          <InstanceAuthorizationContext.Provider
            value={{
              remote: true,
              instanceKind: 'organization',
              instanceRole: 'viewer',
              capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
            }}
          >
            <BotsContext.Provider value={botsState}>
              <TodosContext.Provider value={contextFor(store, { canManageTodos: false })}>
                <InboxPage onOpenSearch={() => {}} />
              </TodosContext.Provider>
            </BotsContext.Provider>
          </InstanceAuthorizationContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    expect(screen.getByText(en.workbench.inbox.allClearTitle)).toBeTruthy();
    unmount();

    // Narrow 360px English phone with 12 unread and 12 to-dos: Mark all read collapses to icon-only with aria-label.
    keepInboxTab('default', 'unread');
    inboxFeed.inboxSessions = [];
    inboxFeed.unreadSessions = 12;
    inboxFeed.totalUnread = 12;
    const managerStore = new TodoStore();
    managerStore.seed({
      todos: Array.from({ length: 12 }, (_, i) => sampleTodo({ id: `t_${i}:0`, line: `Task ${i}` })),
      todosStatus: 'loaded',
      todosLoadedOnce: true,
    });

    const origClientWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientWidth');
    const origOffsetWidth = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetWidth');
    Object.defineProperty(HTMLElement.prototype, 'clientWidth', {
      configurable: true,
      get(this: HTMLElement) {
        return this.hasAttribute('data-inbox-row') ? 328 : 0;
      },
    });
    Object.defineProperty(HTMLElement.prototype, 'offsetWidth', {
      configurable: true,
      get(this: HTMLElement) {
        if (this.getAttribute('role') === 'tablist') return 208;
        if (this.getAttribute('aria-hidden') === 'true' && this.textContent?.includes('Mark all read')) return 106;
        return 32;
      },
    });
    try {
      render(
        <I18nextProvider i18n={makeI18n('en')}>
          <MemoryRouter initialEntries={['/inbox']}>
            <InstanceAuthorizationContext.Provider
              value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
            >
              <BotsContext.Provider value={botsState}>
                <TodosContext.Provider value={contextFor(managerStore, { canManageTodos: true })}>
                  <InboxPage onOpenSearch={() => {}} />
                </TodosContext.Provider>
              </BotsContext.Provider>
            </InstanceAuthorizationContext.Provider>
          </MemoryRouter>
        </I18nextProvider>,
      );

      await waitFor(() => {
        const btn = document.querySelector<HTMLButtonElement>('[data-inbox-markall]');
        expect(btn).toBeTruthy();
        expect(btn?.getAttribute('data-compact')).toBe('true');
        expect(btn?.getAttribute('aria-label')).toBe('Mark all read');
        expect(btn?.textContent?.trim()).toBe('');
      });
    } finally {
      if (origClientWidth) Object.defineProperty(HTMLElement.prototype, 'clientWidth', origClientWidth);
      if (origOffsetWidth) Object.defineProperty(HTMLElement.prototype, 'offsetWidth', origOffsetWidth);
      inboxFeed.unreadSessions = 0;
      inboxFeed.totalUnread = 0;
    }
  });

  it('shows chat.react.changed when a keep write fails with message_changed', async () => {
    const putMessageKeep = vi.fn(async () => {
      throw new ApiError('Message changed', 409, 'message_changed');
    });
    const mockApi = {
      getTodos: vi.fn(async () => ({ todos: [], struck_today: [], server_time: '' })),
      putMessageTodo: vi.fn(async () => ({ todo: null, changed: false })),
      getKeeps: vi.fn(async () => ({ keeps: [sampleKeep({ id: 'm_k1', message_id: 'm_k1', line: 'Stale keep' })] })),
      putMessageKeep,
      connectWorkbenchEvents: vi.fn(() => () => {}),
    } as unknown as ApiContextType;

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter>
          <ToastProvider>
            <ApiContext.Provider value={mockApi}>
              <InstanceAuthorizationContext.Provider
                value={{ remote: false, instanceKind: 'personal', instanceRole: 'owner', capabilities: OWNER_INSTANCE_CAPABILITIES }}
              >
                <BotsContext.Provider value={botsState}>
                  <TodosProvider>
                    <KeptList finePointer />
                  </TodosProvider>
                </BotsContext.Provider>
              </InstanceAuthorizationContext.Provider>
            </ApiContext.Provider>
          </ToastProvider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    await screen.findByText('Stale keep');
    fireEvent.click(document.querySelector('[data-kept-unkeep]')!);
    await screen.findByText(en.chat.react.changed);
  });

  it('moves keyboard focus cleanly when answering a topic ending from the row menu or the endings fold (2 -> 1 promotion)', async () => {
    const p1 = sampleTodo({
      id: 'e1:0',
      message_id: 'e1',
      session_id: 'top_e1',
      kind: 'ending',
      topic: 'First ending',
      line: 'End this topic?',
      note: 'All merged.',
    });
    const p2 = sampleTodo({
      id: 'e2:0',
      message_id: 'e2',
      session_id: 'top_e2',
      kind: 'ending',
      topic: 'Second ending',
      line: 'End this topic?',
      note: 'Docs updated.',
    });
    const waiting = sampleTodo({ id: 'w1:0', line: 'Still waiting' });
    let serverTodos = [waiting, p1, p2];
    const store = new TodoStore({
      getTodos: async () => ({ todos: serverTodos, struck_today: [], server_time: '' }),
      putMessageTodo: async () => ({ todo: null, changed: true }),
      getKeeps: async () => ({ keeps: [] }),
      putMessageKeep: async () => ({ kept: false }),
      answerEndTopic: async (sid, _mid, choice) => {
        serverTodos = serverTodos.filter((each) => each.session_id !== sid);
        return { outcome: 'accepted', choice };
      },
      getSessionMessages: async (_sid, _p) => ({
        messages: [
          {
            id: 'e1',
            content: { quick_replies: ['End it', 'Not yet'], end_topic: { why: 'All merged.' } },
          } as never,
          {
            id: 'e2',
            content: { quick_replies: ['End it', 'Not yet'], end_topic: { why: 'Docs updated.' } },
          } as never,
        ],
      }),
    });
    store.seed({ todos: serverTodos, todosStatus: 'loaded', todosLoadedOnce: true });

    render(
      <I18nextProvider i18n={makeI18n('en')}>
        <MemoryRouter initialEntries={['/inbox']}>
          <BotsContext.Provider value={botsState}>
            <TodosContext.Provider value={contextFor(store)}>
              <TodoTab finePointer />
            </TodosContext.Provider>
          </BotsContext.Provider>
        </MemoryRouter>
      </I18nextProvider>,
    );

    // 1. Expand the "2 topics ready to end" fold and answer e1 via keyboard ("Not yet" in row menu).
    const foldBtn = screen.getByRole('button', { name: /2 topics ready to end/ });
    fireEvent.click(foldBtn);
    const e1Menu = document.querySelector<HTMLButtonElement>('[data-todo="e1:0"] [data-todo-menu]')!;
    fireEvent.click(e1Menu, { detail: 0 });
    await waitFor(() => expect(document.querySelector('[data-todo-ending-choice="stay"]')).toBeTruthy());
    fireEvent.click(document.querySelector('[data-todo-ending-choice="stay"]')!, { detail: 0 });

    // Going from 2 proposals to 1 promotes e2 into the main list; focus must land on e2's link.
    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-todo="e2:0"] a[href]'));
    });

    // 2. Answer the single remaining ending row e2 from its menu ("End it") via keyboard -> focus moves to w1.
    const e2Menu = document.querySelector<HTMLButtonElement>('[data-todo="e2:0"] [data-todo-menu]')!;
    fireEvent.click(e2Menu, { detail: 0 });
    const endChoice = await screen.findByRole('button', { name: 'End it' });
    fireEvent.click(endChoice, { detail: 0 });

    await waitFor(() => {
      expect(document.activeElement).toBe(document.querySelector('[data-todo="w1:0"] a[href]'));
    });
  });

  it('touch long press on TodoRow guards selection, gives way to scroll, clears selection, and swallows the lift click', () => {
    vi.useFakeTimers();
    try {
      const store = new TodoStore();
      store.seed({
        todos: [sampleTodo({ id: 'lp1:0', line: '长按测试事项', hurry: null })],
        todosStatus: 'loaded',
        todosLoadedOnce: true,
      });
      const setTodoHurry = vi.fn();
      function LocationProbe() {
        const loc = useLocation();
        return <span data-loc="">{loc.pathname}</span>;
      }

      render(
        <I18nextProvider i18n={makeI18n('zh')}>
          <MemoryRouter initialEntries={['/inbox']}>
            <LocationProbe />
            <div data-testid="scroll-wrap">
              <div data-testid="other-text">页面上的其他文字</div>
              <BotsContext.Provider value={botsState}>
                <TodosContext.Provider value={{ ...contextFor(store), setTodoHurry }}>
                  <TodoTab finePointer={false} />
                </TodosContext.Provider>
              </BotsContext.Provider>
            </div>
          </MemoryRouter>
        </I18nextProvider>,
      );

      const row = document.querySelector<HTMLElement>('[data-todo="lp1:0"]')!;
      const scrollWrap = screen.getByTestId('scroll-wrap');

      // 1. Scroll (capture phase on a nested scroll box) cancels a pending hold before 480ms.
      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 1, button: 0, clientX: 80, clientY: 120 });
      expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
      act(() => {
        vi.advanceTimersByTime(200);
      });
      act(() => {
        scrollWrap.dispatchEvent(new Event('scroll', { bubbles: false }));
      });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(screen.queryByRole('dialog')).toBeNull();
      fireEvent.pointerUp(window, { pointerType: 'touch', pointerId: 1 });
      expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(false);

      // 2. Full touch hold sets finger-held guard (even standalone without InboxPage), clears any DOM
      //    selection on fire, opens the sheet, and swallows a synthetic lift click on a sheet choice.
      const textNode = screen.getByTestId('other-text').firstChild!;
      const range = document.createRange();
      range.selectNodeContents(textNode);
      const selection = window.getSelection()!;
      selection.removeAllRanges();
      selection.addRange(range);
      expect(selection.toString()).toBe('页面上的其他文字');
      const removeAllRanges = vi.spyOn(selection, 'removeAllRanges');

      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 2, button: 0, clientX: 80, clientY: 120 });
      expect(document.documentElement.hasAttribute(FINGER_HELD_ATTRIBUTE)).toBe(true);
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });

      expect(screen.getByRole('dialog')).toBeTruthy();
      expect(removeAllRanges).toHaveBeenCalledTimes(1);
      expect(window.getSelection()!.toString()).toBe('');

      // Trailing contextmenu and synthetic lift click on a sheet button are suppressed.
      fireEvent.contextMenu(row);
      const urgentChoice = document.querySelector<HTMLButtonElement>('[data-hurry-choice="urgent"]')!;
      fireEvent.click(urgentChoice);
      expect(setTodoHurry).not.toHaveBeenCalled();

      // Deliberate next tap activates the choice without navigating.
      fireEvent.pointerDown(urgentChoice, { pointerType: 'touch', pointerId: 3, button: 0 });
      fireEvent.click(urgentChoice);
      expect(setTodoHurry).toHaveBeenCalledWith(expect.objectContaining({ id: 'lp1:0' }), 'urgent');
      expect(document.querySelector('[data-loc]')?.textContent).toBe('/inbox');

      // 3. After a hold + lift + closing the sheet, a keyboard context-menu request (no pointerdown)
      //    reopens the sheet, and a click without a preceding pointerdown (Enter / screen reader) opens the chat.
      fireEvent.pointerDown(row, { pointerType: 'touch', pointerId: 4, button: 0, clientX: 80, clientY: 120 });
      act(() => {
        vi.advanceTimersByTime(TOPIC_LONG_PRESS_MS);
      });
      expect(screen.getByRole('dialog')).toBeTruthy();
      fireEvent.pointerUp(window, { pointerType: 'touch', pointerId: 4 });
      act(() => {
        vi.advanceTimersByTime(LONG_PRESS_CLICK_GRACE_MS);
      });
      fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
      expect(screen.queryByRole('dialog')).toBeNull();

      // Keyboard context-menu request on the row link without any pointerdown reopens the sheet.
      const rowLink = row.querySelector<HTMLAnchorElement>('a[href]')!;
      fireEvent.contextMenu(rowLink);
      expect(screen.getByRole('dialog')).toBeTruthy();
      fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' });
      expect(screen.queryByRole('dialog')).toBeNull();

      fireEvent.click(rowLink);
      expect(document.querySelector('[data-loc]')?.textContent).toBe('/chat/top_1');
    } finally {
      releaseFingerHold();
      document.documentElement.removeAttribute(FINGER_HELD_ATTRIBUTE);
      window.getSelection?.()?.removeAllRanges?.();
      vi.useRealTimers();
    }
  });
});
