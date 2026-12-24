/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import zh from '../../../i18n/zh.json';
import type {
  HarnessRun,
  HarnessTask,
  HarnessWaitRow,
  HarnessWaitsResult,
  HarnessWatch,
  WorkbenchEventHandlers,
} from '../../../context/ApiContext';
import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import type { Bot } from '@/lib/bots';
import { OWNER_INSTANCE_CAPABILITIES, type InstanceCapabilities } from '../../../lib/sessionInfo';
import { USE_WITHOUT_MANAGE_CAPABILITIES } from '../../../lib/testing/instanceRoleCapabilities';
import { WaitsPage } from './WaitsPage';

type FakeApi = {
  listHarnessWaits: ReturnType<typeof vi.fn>;
  getHarnessTask: ReturnType<typeof vi.fn>;
  getHarnessWatch: ReturnType<typeof vi.fn>;
  listHarnessRuns: ReturnType<typeof vi.fn>;
  runHarnessTaskNow: ReturnType<typeof vi.fn>;
  setHarnessTaskEnabled: ReturnType<typeof vi.fn>;
  setHarnessWatchEnabled: ReturnType<typeof vi.fn>;
  deleteHarnessTask: ReturnType<typeof vi.fn>;
  deleteHarnessWatch: ReturnType<typeof vi.fn>;
  listVibeAgents: ReturnType<typeof vi.fn>;
  getWorkbenchPrefs: ReturnType<typeof vi.fn>;
  setBackgroundWorkBannerEnabled: ReturnType<typeof vi.fn>;
  listProjects: ReturnType<typeof vi.fn>;
  createSession: ReturnType<typeof vi.fn>;
  connectWorkbenchEvents: ReturnType<typeof vi.fn>;
};

const apiRef = vi.hoisted(() => ({ current: null as FakeApi | null }));
const eventHandlersRef = vi.hoisted(() => ({ current: null as WorkbenchEventHandlers | null }));

vi.mock('../../../context/ApiContext', async () => {
  const actual = await vi.importActual<typeof import('../../../context/ApiContext')>(
    '../../../context/ApiContext',
  );
  return { ...actual, useApi: () => apiRef.current };
});

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'zh',
  fallbackLng: 'zh',
  resources: { zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const pmBot: Bot = {
  handle: 'pm',
  display_name: '产品经理',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: '需求整理',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: true,
};

const botsState: BotsState = {
  enabled: true,
  canManage: true,
  bots: [pmBot],
  loaded: true,
  listed: true,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: (id) => (id === pmBot.session_id ? pmBot : undefined),
  botForAgent: (name) => (name === pmBot.agent_name ? pmBot : undefined),
  botForHandle: (h) => (h === pmBot.handle ? pmBot : undefined),
  displayName: (b) => b.display_name || b.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => true,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

function makeWaitRow(overrides: Partial<HarnessWaitRow> = {}): HarnessWaitRow {
  return {
    kind: 'task',
    id: 'task_1',
    name: '每日同步检查',
    owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
    lifecycle_state: 'waiting',
    health: 'healthy',
    consecutive_failures: 0,
    problem: false,
    next_run_at: '2026-12-24T15:00:00+08:00',
    waiting_since: null,
    finished_at: null,
    runtime: null,
    ...overrides,
  };
}

function makeTaskDetail(overrides: Partial<HarnessTask> = {}): HarnessTask {
  return {
    id: 'task_1',
    name: '每日同步检查',
    owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: 'pm',
    session_policy: 'existing',
    session_id: pmBot.session_id,
    session_key: pmBot.session_id,
    session_title: pmBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: pmBot.display_name,
    session_is_workbench: true,
    session_openable: true,
    prompt: '核对今日状态',
    message: '核对今日状态',
    message_payload: null,
    schedule_type: 'cron',
    cron: '0 9 * * *',
    run_at: null,
    timezone: 'Asia/Shanghai',
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: '2026-12-20T09:00:00+08:00',
    updated_at: '2026-12-24T09:00:00+08:00',
    last_run_at: '2026-12-24T09:00:00+08:00',
    last_run_id: 'run_1',
    last_error: null,
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: '2026-12-25T09:00:00+08:00',
    waiting_since: null,
    running_since: null,
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    ...overrides,
  };
}

function makeWatchDetail(overrides: Partial<HarnessWatch> = {}): HarnessWatch {
  return {
    id: 'watch_1',
    name: '等待 CI 结束',
    owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
    wait_group: 'finished',
    agent_name: 'pm',
    session_policy: 'existing',
    session_id: pmBot.session_id,
    session_key: pmBot.session_id,
    session_title: pmBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: pmBot.display_name,
    session_is_workbench: true,
    session_openable: true,
    command: ['python3', 'wait.py'],
    shell_command: null,
    prefix: null,
    message: 'CI 已完成',
    message_payload: null,
    cwd: '/workspace',
    mode: 'once',
    timeout_seconds: 60,
    lifetime_timeout_seconds: 3600,
    retry_exit_codes: [75],
    retry_delay_seconds: 10,
    post_to: null,
    deliver_key: null,
    enabled: false,
    created_at: '2026-12-20T09:00:00+08:00',
    updated_at: '2026-12-24T09:00:00+08:00',
    last_started_at: '2026-12-24T08:00:00+08:00',
    last_finished_at: '2026-12-24T08:30:00+08:00',
    retired_at: null,
    last_event_at: null,
    last_error: null,
    last_exit_code: 0,
    metadata: null,
    runtime: { running: false },
    process_alive: false,
    lifecycle_state: 'paused',
    lifecycle_detail: null,
    next_run_at: null,
    waiting_since: null,
    running_since: null,
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    ...overrides,
  };
}

function makeWaitsResult(waits: HarnessWaitRow[], overrides: Partial<HarnessWaitsResult> = {}): HarnessWaitsResult {
  return {
    ok: true,
    waits,
    counts: { waiting: waits.length, problem: 0, paused: 0, finished: 0 },
    page: 1,
    limit: 30,
    total: waits.length,
    ...overrides,
  };
}

function createFakeApi(initialResult?: HarnessWaitsResult): FakeApi {
  return {
    listHarnessWaits: vi.fn().mockResolvedValue(initialResult ?? makeWaitsResult([makeWaitRow()])),
    getHarnessTask: vi.fn().mockResolvedValue({ ok: true, task: makeTaskDetail() }),
    getHarnessWatch: vi.fn().mockResolvedValue({ ok: true, watch: makeWatchDetail() }),
    listHarnessRuns: vi.fn().mockResolvedValue({
      ok: true,
      runs: [
        {
          id: 'run_1',
          status: 'succeeded',
          started_at: '2026-12-24T09:00:00+08:00',
          created_at: '2026-12-24T09:00:00+08:00',
        } as HarnessRun,
      ],
      counts: { all: 1, queued: 0, running: 0, succeeded: 1, failed: 0, canceled: 0 },
      total: 1,
      page: 1,
      limit: 5,
      has_more: false,
    }),
    runHarnessTaskNow: vi.fn().mockResolvedValue({ ok: true, run: { id: 'run_now_1' }, queued: false }),
    setHarnessTaskEnabled: vi.fn().mockResolvedValue({ ok: true }),
    setHarnessWatchEnabled: vi.fn().mockResolvedValue({ ok: true }),
    deleteHarnessTask: vi.fn().mockResolvedValue({ ok: true, id: 'task_1' }),
    deleteHarnessWatch: vi.fn().mockResolvedValue({ ok: true, id: 'watch_1' }),
    listVibeAgents: vi.fn().mockResolvedValue({ ok: true, agents: [] }),
    getWorkbenchPrefs: vi.fn().mockResolvedValue({ ok: true, background_work_banner_enabled: true }),
    setBackgroundWorkBannerEnabled: vi.fn().mockResolvedValue({ ok: true, background_work_banner_enabled: false }),
    listProjects: vi.fn().mockResolvedValue({
      projects: [
        {
          id: 'proj_1',
          display_name: 'avibe',
          created_at: '2026-12-20T00:00:00Z',
          last_active_at: '2026-12-24T00:00:00Z',
          capabilities: { can_chat: true },
        },
      ],
    }),
    createSession: vi.fn().mockResolvedValue({ id: 'ses_new_1' }),
    connectWorkbenchEvents: vi.fn((handlers: WorkbenchEventHandlers) => {
      eventHandlersRef.current = handlers;
      return () => {
        if (eventHandlersRef.current === handlers) eventHandlersRef.current = null;
      };
    }),
  };
}

function renderWaitsPage(opts?: {
  route?: string;
  capabilities?: InstanceCapabilities;
}) {
  const capabilities = opts?.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
  return render(
    <I18nextProvider i18n={i18n}>
      <InstanceAuthorizationContext.Provider
        value={{
          remote: false,
          instanceKind: 'personal',
          instanceRole: capabilities.is_instance_owner ? 'owner' : 'member',
          capabilities,
        }}
      >
        <BotsContext.Provider value={botsState}>
          <MemoryRouter initialEntries={[opts?.route ?? '/harness']}>
            <WaitsPage />
          </MemoryRouter>
        </BotsContext.Provider>
      </InstanceAuthorizationContext.Provider>
    </I18nextProvider>,
  );
}

beforeEach(() => {
  eventHandlersRef.current = null;
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: 'visible',
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('WaitsPage', () => {
  it('shows skeleton on first load, never empty copy, and keeps last rows when a later read fails', async () => {
    let resolveFirst!: (value: HarnessWaitsResult) => void;
    const firstPromise = new Promise<HarnessWaitsResult>((resolve) => {
      resolveFirst = resolve;
    });
    const api = createFakeApi();
    api.listHarnessWaits.mockReturnValueOnce(firstPromise);
    apiRef.current = api;

    renderWaitsPage();
    expect(screen.getByRole('status', { name: '加载中...' })).toBeTruthy();
    expect(screen.queryByText('还没有约过什么。要约，直接告诉一位伙伴。')).toBeNull();

    await act(async () => {
      resolveFirst(makeWaitsResult([makeWaitRow({ id: 'task_keep', name: '保留的行' })]));
    });
    expect(await screen.findByText('保留的行')).toBeTruthy();

    // Trigger a failing refresh via definitions.updated after the 5s throttle window
    api.listHarnessWaits.mockRejectedValueOnce(new Error('network down'));
    vi.useFakeTimers();
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
    });
    vi.useRealTimers();

    expect(await screen.findByRole('alert')).toBeTruthy();
    // Previously loaded row must remain visible.
    expect(screen.getByText('保留的行')).toBeTruthy();
  });

  it('maps ?session= to owner= on GET /api/harness/waits, paginates server-side, and keeps page 2 rows across background events', async () => {
    const api = createFakeApi(
      makeWaitsResult([makeWaitRow({ id: 'task_p1', name: '第 1 页任务' })], {
        total: 65,
        has_more: true,
        counts: { waiting: 65, problem: 0, paused: 0, finished: 0 },
      }),
    );
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?tab=tasks&session=ses_pm' });
    expect(await screen.findByText('第 1 页任务')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenCalledWith(
      { group: 'waiting', owner: 'ses_pm', q: undefined, page: 1, limit: 30 },
      { handleError: false, cache: false },
    );

    // Clicking Next requests page 2 from server.
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([makeWaitRow({ id: 'task_p2', name: '第 2 页任务' })], {
        page: 2,
        total: 65,
        has_more: true,
        counts: { waiting: 65, problem: 0, paused: 0, finished: 0 },
      }),
    );
    fireEvent.click(screen.getByRole('button', { name: '下一页' }));
    expect(await screen.findByText('第 2 页任务')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenLastCalledWith(
      { group: 'waiting', owner: 'ses_pm', q: undefined, page: 2, limit: 30 },
      { handleError: false, cache: false },
    );

    // On page 2, background definitions.updated must not replace the user's rows.
    const callsBefore = api.listHarnessWaits.mock.calls.length;
    vi.useFakeTimers();
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(6000);
    });
    vi.useRealTimers();
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(callsBefore);
    expect(screen.getByText('第 2 页任务')).toBeTruthy();
  });

  it('throttles definitions.updated to at most one read per 5s, follows the last event with a trailing read, skips while hidden, and reads once on return', async () => {
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    vi.useFakeTimers();
    // Storm of events right after load: no read before 5s, then exactly one read.
    act(() => {
      for (let i = 0; i < 12; i += 1) {
        eventHandlersRef.current?.onDefinitionsUpdated?.();
      }
      vi.advanceTimersByTime(4500);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    await act(async () => {
      vi.advanceTimersByTime(600);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);

    // Another event shortly after gets one trailing read once 5s elapses.
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(4500);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);

    await act(async () => {
      vi.advanceTimersByTime(600);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(3);

    // While hidden, events must not trigger fetches even past 5s.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(6000);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(3);

    // Returning to visible triggers one read.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(4);
  });

  it('debounces search by ~300ms and ignores a late response from an earlier query', async () => {
    let resolveSlow!: (value: HarnessWaitsResult) => void;
    let resolveFast!: (value: HarnessWaitsResult) => void;
    const api = createFakeApi(makeWaitsResult([makeWaitRow({ id: 'init', name: '初始行' })]));
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('初始行')).toBeTruthy();

    vi.useFakeTimers();
    const input = screen.getByPlaceholderText('搜索…');

    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveSlow = resolve;
      }),
    );
    fireEvent.change(input, { target: { value: '旧词' } });
    // Before 300ms: no search request yet.
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    // Past 300ms: first search fires.
    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);

    // User types a newer query whose response arrives first.
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveFast = resolve;
      }),
    );
    fireEvent.change(input, { target: { value: '新词' } });
    act(() => {
      vi.advanceTimersByTime(350);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(3);
    vi.useRealTimers();

    await act(async () => {
      resolveFast(makeWaitsResult([makeWaitRow({ id: 'fast', name: '最新查询结果' })]));
    });
    expect(await screen.findByText('最新查询结果')).toBeTruthy();

    // Late answer from the earlier query must NOT overwrite the newer result.
    await act(async () => {
      resolveSlow(makeWaitsResult([makeWaitRow({ id: 'slow', name: '过期查询结果' })]));
    });
    expect(screen.getByText('最新查询结果')).toBeTruthy();
    expect(screen.queryByText('过期查询结果')).toBeNull();
  });

  it('holds row order while a pointer is on the list and flushes on leave', async () => {
    const rowA = makeWaitRow({ id: 'a', name: '排第一的任务' });
    const rowB = makeWaitRow({ id: 'b', name: '排第二的任务' });
    const api = createFakeApi(makeWaitsResult([rowA, rowB]));
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('排第一的任务')).toBeTruthy();

    const listButton = screen.getByRole('button', { name: /排第一的任务/ });
    const listContainer = listButton.closest('[data-wait-row]')?.parentElement?.parentElement;
    expect(listContainer).toBeTruthy();

    // Pointer enters list -> background update arrives with swapped order.
    fireEvent.pointerEnter(listContainer!);
    api.listHarnessWaits.mockResolvedValueOnce(makeWaitsResult([rowB, rowA]));

    vi.useFakeTimers();
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    vi.useRealTimers();

    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);
    const orderedWhileHeld = Array.from(document.querySelectorAll('[data-wait-row]')).map((el) =>
      el.getAttribute('data-wait-row'),
    );
    expect(orderedWhileHeld).toEqual(['task:a', 'task:b']);

    // Pointer leaves -> buffered snapshot applies immediately.
    fireEvent.pointerLeave(listContainer!);
    const orderedAfterLeave = Array.from(document.querySelectorAll('[data-wait-row]')).map((el) =>
      el.getAttribute('data-wait-row'),
    );
    expect(orderedAfterLeave).toEqual(['task:b', 'task:a']);
  });

  it('guards double-press on 现在跑一次, reports queued vs started, and uses 暂停/继续 (never 禁用/启用)', async () => {
    let resolveRun!: (v: { ok: boolean; run: { id: string }; queued: boolean }) => void;
    const api = createFakeApi();
    api.runHarnessTaskNow.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveRun = resolve;
      }),
    );
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /每日同步检查/ }));
    expect(await screen.findByRole('button', { name: '暂停' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '禁用' })).toBeNull();
    expect(screen.queryByRole('button', { name: '启用' })).toBeNull();

    expect(api.listHarnessRuns).toHaveBeenCalledWith(
      { definitionId: 'task_1', limit: 5 },
      { handleError: false },
    );

    const runBtn = screen.getByRole('button', { name: '现在跑一次' });
    fireEvent.click(runBtn);
    fireEvent.click(runBtn);
    expect(api.runHarnessTaskNow).toHaveBeenCalledTimes(1);

    await act(async () => {
      resolveRun({ ok: true, run: { id: 'run_q' }, queued: true });
    });
    expect(await screen.findByText('它的主人正在忙，这一次排在后面。')).toBeTruthy();

    // Pause calls PATCH { enabled: false }.
    fireEvent.click(screen.getByRole('button', { name: '暂停' }));
    await waitFor(() => {
      expect(api.setHarnessTaskEnabled).toHaveBeenCalledWith('task_1', false);
    });
  });

  it('hides 继续 on legacy ended one-time waits (wait_group: finished) and hides 现在跑一次 on paused tasks', async () => {
    const api = createFakeApi(
      makeWaitsResult([
        makeWaitRow({ kind: 'watch', id: 'watch_1', name: '等待 CI 结束', lifecycle_state: 'paused' }),
      ]),
    );
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?watch=watch_1' });
    expect(await screen.findByRole('heading', { name: '等待 CI 结束' })).toBeTruthy();
    await waitFor(() => {
      expect(api.getHarnessWatch).toHaveBeenCalledWith('watch_1', { handleError: false });
    });
    expect(screen.queryByRole('button', { name: '继续' })).toBeNull();
    expect(screen.queryByRole('button', { name: '暂停' })).toBeNull();
    expect(screen.queryByRole('button', { name: '现在跑一次' })).toBeNull();

    cleanup();
    const pausedApi = createFakeApi(
      makeWaitsResult([makeWaitRow({ id: 'task_paused', name: '已暂停任务', lifecycle_state: 'paused' })]),
    );
    pausedApi.getHarnessTask.mockResolvedValue({
      ok: true,
      task: makeTaskDetail({
        id: 'task_paused',
        name: '已暂停任务',
        enabled: false,
        wait_group: 'paused',
        lifecycle_state: 'paused',
      }),
    });
    apiRef.current = pausedApi;
    renderWaitsPage({ route: '/harness?task=task_paused' });
    expect(await screen.findByRole('heading', { name: '已暂停任务' })).toBeTruthy();
    expect(screen.getByRole('button', { name: '继续' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: '现在跑一次' })).toBeNull();
  });

  it('opens CreateViaChatDialog with 定时 selected first and lets the user switch to 等一件事', async () => {
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '创建' }));
    const taskRadio = await screen.findByRole('radio', { name: '定时' });
    const watchRadio = screen.getByRole('radio', { name: '等一件事' });
    expect(taskRadio.getAttribute('aria-checked')).toBe('true');
    expect(watchRadio.getAttribute('aria-checked')).toBe('false');

    fireEvent.click(watchRadio);
    expect(watchRadio.getAttribute('aria-checked')).toBe('true');
  });

  it('renders banner toggle as read-only for roles without can_manage_instance', async () => {
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage({ capabilities: USE_WITHOUT_MANAGE_CAPABILITIES });
    expect(await screen.findByText('每日同步检查')).toBeTruthy();

    const toggle = screen.getByRole('switch', { name: '后台任务横幅' });
    expect((toggle as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('该横幅是实例共享设置，当前角色无法修改。')).toBeTruthy();
  });
});
