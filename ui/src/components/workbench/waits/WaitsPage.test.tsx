/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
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
import { ApiError } from '../../../context/ApiContext';
import { BotsContext, type BotsState } from '../../../context/BotsContext';
import { InstanceAuthorizationContext } from '../../../context/InstanceAuthorizationContext';
import type { Bot } from '@/lib/bots';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '../../../lib/sessionInfo';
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

const showToast = vi.hoisted(() => vi.fn());
vi.mock('../../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));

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
    lifecycle_detail: null,
    health: 'healthy',
    consecutive_failures: 0,
    problem: false,
    next_run_at: '2026-12-24T15:00:00+08:00',
    waiting_since: null,
    finished_at: null,
    runtime: null,
    is_command: false,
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
    has_more: false,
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

/** The opened one, beside the list: a row has a pause and a delete of its own. */
const opened = () => within(document.querySelector('[data-wait-open]') as HTMLElement);
const row = (id: string) => within(document.querySelector(`[data-wait-row="${id}"]`)!.parentElement!);

describe('WaitsPage', () => {
  it('renders nothing and sends zero requests for a viewer without can_use_agents, and hides Create when can_chat is false', async () => {
    const viewerApi = createFakeApi();
    apiRef.current = viewerApi;
    const { container } = renderWaitsPage({
      capabilities: { ...DENIED_INSTANCE_CAPABILITIES, can_read_instance: true },
    });
    expect(container.textContent).toBe('');
    expect(viewerApi.listHarnessWaits).not.toHaveBeenCalled();
    expect(viewerApi.getWorkbenchPrefs).not.toHaveBeenCalled();
    expect(viewerApi.listVibeAgents).not.toHaveBeenCalled();
    expect(viewerApi.connectWorkbenchEvents).not.toHaveBeenCalled();

    cleanup();
    const noChatApi = createFakeApi();
    apiRef.current = noChatApi;
    renderWaitsPage({
      capabilities: { ...OWNER_INSTANCE_CAPABILITIES, can_chat: false },
    });
    expect(await screen.findByText('每日同步检查')).toBeTruthy();
    expect(screen.queryByRole('button', { name: '创建' })).toBeNull();
  });

  it('shows skeleton on first load, standalone error without empty copy or grey Problems on initial failure, and retains rows on later failure', async () => {
    const failApi = createFakeApi();
    failApi.listHarnessWaits.mockRejectedValueOnce(new Error('500'));
    apiRef.current = failApi;

    renderWaitsPage();
    expect(await screen.findByText('暂时读不到列表。')).toBeTruthy();
    expect(screen.queryByText('还没有约过什么。要约，直接告诉一位伙伴。')).toBeNull();
    expect((screen.getByRole('tab', { name: /^出了问题/ }) as HTMLButtonElement).disabled).toBe(false);

    cleanup();
    let resolveFirst!: (value: HarnessWaitsResult) => void;
    const api = createFakeApi();
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveFirst = resolve;
      }),
    );
    apiRef.current = api;

    renderWaitsPage();
    expect(screen.getByRole('status', { name: '加载中...' })).toBeTruthy();
    expect(screen.queryByText('还没有约过什么。要约，直接告诉一位伙伴。')).toBeNull();

    await act(async () => {
      resolveFirst(makeWaitsResult([makeWaitRow({ id: 'task_keep', name: '保留的行' })]));
    });
    expect(await screen.findByText('保留的行')).toBeTruthy();

    // Unsuccessful JSON error payload must NOT wipe loaded rows.
    api.listHarnessWaits.mockResolvedValueOnce({ ok: false, error: 'boom' } as unknown as HarnessWaitsResult);
    vi.useFakeTimers();
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
    });
    vi.useRealTimers();

    expect(await screen.findByText('暂时读不到列表，先显示上次读到的内容。')).toBeTruthy();
    expect(screen.getByText('保留的行')).toBeTruthy();
  });

  it('loads more with 「加载更多」, deduplicates moved rows with newer words, refreshes all loaded pages, keeps rows on failed next page, and drops stale scope answers', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const rowA = makeWaitRow({ id: 'a', name: '第一页 A' });
    const rowB = makeWaitRow({ id: 'b', name: '旧文案 B' });
    const rowBNew = makeWaitRow({ id: 'b', name: '新文案 B' });
    const rowC = makeWaitRow({ id: 'c', name: '第二页 C' });

    const api = createFakeApi(
      makeWaitsResult([rowA, rowB], {
        total: 3,
        has_more: true,
        counts: { waiting: 3, problem: 0, paused: 0, finished: 0 },
      }),
    );
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?tab=tasks&session=ses_pm' });
    expect(await screen.findByText('第一页 A')).toBeTruthy();
    // The list is one partner's: the way back leads to that partner's card, also in an opened address.
    expect(screen.getByRole('link', { name: '产品经理' }).getAttribute('href')).toBe('/contacts/pm');
    expect(api.listHarnessWaits).toHaveBeenCalledWith(
      { group: 'waiting', owner: 'ses_pm', q: undefined, page: 1, limit: 30 },
      { handleError: false, cache: false },
    );

    // 1. Load more appends page 2, deduplicates moved row B with newer words, and disables button while loading.
    let resolvePage2!: (v: HarnessWaitsResult) => void;
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolvePage2 = resolve;
      }),
    );
    const loadMoreBtn = screen.getByRole('button', { name: '加载更多' }) as HTMLButtonElement;
    fireEvent.click(loadMoreBtn);
    expect(loadMoreBtn.disabled).toBe(true);

    await act(async () => {
      resolvePage2(
        makeWaitsResult([rowBNew, rowC], {
          page: 2,
          total: 4,
          has_more: true,
          counts: { waiting: 4, problem: 0, paused: 0, finished: 0 },
        }),
      );
    });
    expect(await screen.findByText('第二页 C')).toBeTruthy();
    expect(screen.getByText('新文案 B')).toBeTruthy();
    expect(screen.queryByText('旧文案 B')).toBeNull();
    expect(document.querySelectorAll('[data-wait-row]').length).toBe(3);

    // 3. Failed next page leaves list intact with no page error, and button stays usable.
    api.listHarnessWaits.mockRejectedValueOnce(new Error('page 3 failed'));
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    await waitFor(() => {
      expect((screen.getByRole('button', { name: '加载更多' }) as HTMLButtonElement).disabled).toBe(false);
    });
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('第二页 C')).toBeTruthy();

    // Concurrent background refresh (started for 2 pages) vs page 3 append: an older
    // shorter refresh resolving after page 3 finishes must not drop page 3.
    let resolveStaleRefresh1!: (v: HarnessWaitsResult) => void;
    let resolveStaleRefresh2!: (v: HarnessWaitsResult) => void;
    api.listHarnessWaits
      .mockReturnValueOnce(new Promise<HarnessWaitsResult>((r) => { resolveStaleRefresh1 = r; }))
      .mockReturnValueOnce(new Promise<HarnessWaitsResult>((r) => { resolveStaleRefresh2 = r; }));
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
    });

    const rowD = makeWaitRow({ id: 'd', name: '第三页 D' });
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([rowD], { page: 3, total: 4, has_more: false, counts: { waiting: 4, problem: 0, paused: 0, finished: 0 } }),
    );
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    expect(await screen.findByText('第三页 D')).toBeTruthy();

    // Now the older 2-page background refresh finishes; page 3 must NOT disappear.
    await act(async () => {
      resolveStaleRefresh1(makeWaitsResult([rowA], { page: 1, total: 4, has_more: true }));
      resolveStaleRefresh2(makeWaitsResult([rowC], { page: 2, total: 4, has_more: true }));
    });
    expect(screen.getByText('第三页 D')).toBeTruthy();

    // 2. Refresh while 3 pages are loaded re-reads all 3 pages, dropping a gone row.
    api.listHarnessWaits
      .mockResolvedValueOnce(
        makeWaitsResult([rowA], { page: 1, total: 2, has_more: true, counts: { waiting: 2, problem: 0, paused: 0, finished: 0 } }),
      )
      .mockResolvedValueOnce(
        makeWaitsResult([rowC], { page: 2, total: 2, has_more: false, counts: { waiting: 2, problem: 0, paused: 0, finished: 0 } }),
      )
      .mockResolvedValueOnce(
        makeWaitsResult([], { page: 3, total: 2, has_more: false, counts: { waiting: 2, problem: 0, paused: 0, finished: 0 } }),
      );
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    await waitFor(() => {
      expect(screen.queryByText('新文案 B')).toBeNull();
      expect(screen.queryByRole('button', { name: '加载更多' })).toBeNull();
    });
    expect(screen.getByText('第二页 C')).toBeTruthy();

    // 4. Switching tabs discards a late answer for the previous tab and keeps old rows labeled with their own group until the new tab answers.
    let resolvePaused!: (v: HarnessWaitsResult) => void;
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolvePaused = resolve;
      }),
    );
    fireEvent.click(screen.getByRole('tab', { name: /^已暂停/ }));
    // While paused is still loading, waiting rows stay labeled as waiting (not 已暂停).
    expect(screen.queryByText(/已暂停 · 产品经理/)).toBeNull();

    // User immediately switches to 已结束 before 已暂停 answers.
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([makeWaitRow({ id: 'done_1', name: '已结束条目', lifecycle_state: 'finished' })], {
        counts: { waiting: 2, problem: 0, paused: 0, finished: 1 },
      }),
    );
    fireEvent.click(screen.getByRole('tab', { name: /^已结束/ }));
    expect(await screen.findByText('已结束条目')).toBeTruthy();

    // Late answer from 已暂停 must be thrown away.
    await act(async () => {
      resolvePaused(makeWaitsResult([makeWaitRow({ id: 'stale_p', name: '过期暂停项', lifecycle_state: 'paused' })]));
    });
    expect(screen.getByText('已结束条目')).toBeTruthy();
    expect(screen.queryByText('过期暂停项')).toBeNull();
  });

  it('clamps backward clock jumps so a refresh still fires within 5s after the last read timestamp is in the future', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const baseTime = new Date('2026-12-25T06:00:00Z').getTime();
    // Initial load stamps lastEventRefreshAtRef 10 minutes ahead.
    vi.setSystemTime(baseTime + 600_000);
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    // System clock jumps backwards by 10 minutes: lastEventRefreshAtRef is now in the future.
    vi.setSystemTime(baseTime);
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5000);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);
  });

  it('throttles definitions.updated and runs.updated to 1/5s, reconnects via onConnected, skips while hidden, and reads once on return', async () => {
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    vi.useFakeTimers();
    act(() => {
      for (let i = 0; i < 10; i += 1) {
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

    // runs.updated triggers a gathered refresh even with nothing opened.
    await act(async () => {
      eventHandlersRef.current?.onRunsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(3);

    // onConnected triggers an immediate catch-up read.
    await act(async () => {
      eventHandlersRef.current?.onConnected?.();
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(4);

    // While hidden, events must not trigger fetches.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(6000);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(4);

    // Returning to visible triggers one read.
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    act(() => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(5);
  });

  it('debounces search by ~300ms without sending an extra old-query read when 2 pages are loaded, and drops late earlier responses', async () => {
    let resolveSlow!: (value: HarnessWaitsResult) => void;
    let resolveFast!: (value: HarnessWaitsResult) => void;
    const api = createFakeApi(
      makeWaitsResult([makeWaitRow({ id: 'p1', name: '第一页' })], { has_more: true, total: 2 }),
    );
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('第一页')).toBeTruthy();

    // Load page 2 first.
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([makeWaitRow({ id: 'p2', name: '第二页' })], { page: 2, has_more: false, total: 2 }),
    );
    fireEvent.click(screen.getByRole('button', { name: '加载更多' }));
    expect(await screen.findByText('第二页')).toBeTruthy();
    const callsBeforeSearch = api.listHarnessWaits.mock.calls.length;

    vi.useFakeTimers();
    const input = screen.getByPlaceholderText('搜索…');
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveSlow = resolve;
      }),
    );
    fireEvent.change(input, { target: { value: '旧词' } });
    // Before 300ms: zero requests fired (no premature page-1 request with old words!).
    act(() => {
      vi.advanceTimersByTime(200);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(callsBeforeSearch);

    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(callsBeforeSearch + 1);
    expect(api.listHarnessWaits).toHaveBeenLastCalledWith(
      { group: 'waiting', owner: undefined, q: '旧词', page: 1, limit: 30 },
      { handleError: false, cache: false },
    );

    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveFast = resolve;
      }),
    );
    fireEvent.change(input, { target: { value: '新词' } });
    act(() => {
      vi.advanceTimersByTime(350);
    });
    vi.useRealTimers();

    await act(async () => {
      resolveFast(makeWaitsResult([makeWaitRow({ id: 'fast', name: '最新查询结果' })]));
    });
    expect(await screen.findByText('最新查询结果')).toBeTruthy();

    await act(async () => {
      resolveSlow(makeWaitsResult([makeWaitRow({ id: 'slow', name: '过期查询结果' })]));
    });
    expect(screen.getByText('最新查询结果')).toBeTruthy();
    expect(screen.queryByText('过期查询结果')).toBeNull();
  });

  it('holds rows during finger-down and pointer-hover while updating counts immediately, releases after global pointer-up + click delay or 3s idle, and discards stale held scope', async () => {
    const rowA = makeWaitRow({ id: 'a', name: '排第一的任务' });
    const rowB = makeWaitRow({ id: 'b', name: '排第二的任务' });
    const api = createFakeApi(
      makeWaitsResult([rowA, rowB], { counts: { waiting: 2, problem: 0, paused: 0, finished: 0 } }),
    );
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('排第一的任务')).toBeTruthy();
    expect((screen.getByRole('tab', { name: /^出了问题/ }) as HTMLButtonElement).disabled).toBe(true);

    const listButton = screen.getByRole('button', { name: /排第一的任务/ });
    const listContainer = listButton.closest('[data-wait-row]')?.parentElement?.parentElement;
    expect(listContainer).toBeTruthy();

    // Finger/mouse down inside list -> background refresh arrives with problem count 1 and swapped order.
    fireEvent.pointerDown(listContainer!);
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([rowB, rowA], { counts: { waiting: 2, problem: 1, paused: 0, finished: 0 } }),
    );

    vi.useFakeTimers();
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });

    // Counts update immediately (出了问题 is no longer disabled), while rows stay held in original order.
    expect((screen.getByRole('tab', { name: /^出了问题/ }) as HTMLButtonElement).disabled).toBe(false);
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:a', 'task:b']);

    // Release outside the list (window pointerup): rows stay still briefly for click, then flush.
    act(() => {
      window.dispatchEvent(new Event('pointerup'));
    });
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:a', 'task:b']);

    act(() => {
      vi.advanceTimersByTime(150);
    });
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:b', 'task:a']);

    // Mouse resting on list: releases automatically after 3s without movement.
    fireEvent.pointerEnter(listContainer!);
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([rowA, rowB], { counts: { waiting: 2, problem: 1, paused: 0, finished: 0 } }),
    );
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    // Pointer entered >3s ago during the 5.1s wait -> idle release already flushed it.
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:a', 'task:b']);

    // Resuming pointer movement inside the list after idle release re-arms the row hold without another pointerEnter.
    act(() => {
      vi.advanceTimersByTime(5100);
    });
    fireEvent.pointerMove(listContainer!);
    api.listHarnessWaits.mockResolvedValueOnce(
      makeWaitsResult([rowB, rowA], { counts: { waiting: 2, problem: 1, paused: 0, finished: 0 } }),
    );
    await act(async () => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(300);
      await Promise.resolve();
    });
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:a', 'task:b']);

    act(() => {
      vi.advanceTimersByTime(3000);
    });
    expect(
      Array.from(document.querySelectorAll('[data-wait-row]')).map((el) => el.getAttribute('data-wait-row')),
    ).toEqual(['task:b', 'task:a']);
    vi.useRealTimers();
  });

  it('upgrades a pending list-only trailing refresh to also refresh the opened item when runs.updated arrives', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let resolveInFlightList!: (v: HarnessWaitsResult) => void;
    const api = createFakeApi(makeWaitsResult([makeWaitRow({ id: 'task_1', name: '每日同步检查' })]));
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?task=task_1' });
    expect(await screen.findByRole('heading', { name: '每日同步检查' })).toBeTruthy();
    const initialTaskReads = api.getHarnessTask.mock.calls.length;

    // 1. Trigger a background list refresh that stays in flight while a second event queues listPendingBackgroundRef.
    api.listHarnessWaits.mockReturnValueOnce(
      new Promise<HarnessWaitsResult>((resolve) => {
        resolveInFlightList = resolve;
      }),
    );
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
    });
    // Event while list refresh is in flight -> sets listPendingBackgroundRef.
    act(() => {
      eventHandlersRef.current?.onDefinitionsUpdated?.();
      vi.advanceTimersByTime(5100);
    });
    // In-flight list finishes -> schedules a list-only trailing refresh (`includeOpened: false`).
    await act(async () => {
      resolveInFlightList(makeWaitsResult([makeWaitRow({ id: 'task_1', name: '每日同步检查' })]));
      await Promise.resolve();
    });
    const readsBeforeUpgrade = api.getHarnessTask.mock.calls.length;
    expect(readsBeforeUpgrade).toBeGreaterThan(initialTaskReads);

    // 2. While that list-only trailing timer is pending, runs.updated arrives -> must upgrade timer to refresh opened item too!
    await act(async () => {
      eventHandlersRef.current?.onRunsUpdated?.();
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    expect(api.getHarnessTask.mock.calls.length).toBeGreaterThan(readsBeforeUpgrade);
  });

  it('excludes watch_runtime & task_escalation from runs, never turns refused runs read into 还没有跑过, guards per-task run-now across switches, and scopes post-mutation refreshes', async () => {
    let resolveRunA!: (v: { ok: boolean; run: { id: string }; queued: boolean }) => void;
    const api = createFakeApi(
      makeWaitsResult([
        makeWaitRow({ id: 'task_a', name: '任务 A' }),
        makeWaitRow({ id: 'task_b', name: '任务 B' }),
      ]),
    );
    api.getHarnessTask.mockImplementation(async (id: string) => ({
      ok: true,
      task: makeTaskDetail({ id, name: id === 'task_a' ? '任务 A' : '任务 B' }),
    }));
    api.runHarnessTaskNow.mockImplementation((id: string) => {
      if (id === 'task_a') {
        return new Promise((resolve) => {
          resolveRunA = resolve;
        });
      }
      return Promise.resolve({ ok: true, run: { id: 'run_b' }, queued: false });
    });
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('任务 A')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: /任务 A/ }));
    expect(await screen.findByRole('heading', { name: '任务 A' })).toBeTruthy();
    expect(api.listHarnessRuns).toHaveBeenCalledWith(
      { definitionId: 'task_a', limit: 5, excludeRunType: ['watch_runtime', 'task_escalation'] },
      { handleError: false },
    );

    // Start run-now on A, switch to B, back to A: A is still held against double-press!
    fireEvent.click(screen.getByRole('button', { name: '现在跑一次' }));
    fireEvent.click(screen.getByRole('button', { name: /任务 B/ }));
    expect(await screen.findByRole('heading', { name: '任务 B' })).toBeTruthy();

    // While B is selected, A's POST completes: must NOT overwrite B with A!
    await act(async () => {
      resolveRunA({ ok: true, run: { id: 'run_a_1' }, queued: true });
    });
    expect(screen.getByRole('heading', { name: '任务 B' })).toBeTruthy();

    // Refused runs read shows error, NEVER 还没有跑过.
    api.listHarnessRuns.mockRejectedValueOnce(new Error('500'));
    fireEvent.click(screen.getByRole('button', { name: /任务 A/ }));
    expect(await screen.findByText('暂时读不到最近几次运行记录。')).toBeTruthy();
    expect(screen.queryByText('还没有跑过')).toBeNull();
  });

  it('refreshes the current group (not the old group) if user switches tabs while 暂停 is in flight', async () => {
    let resolvePause!: (v: { ok: boolean }) => void;
    const api = createFakeApi(makeWaitsResult([makeWaitRow({ id: 'task_1', name: '待暂停任务' })]));
    api.setHarnessTaskEnabled.mockReturnValueOnce(
      new Promise((resolve) => {
        resolvePause = resolve;
      }),
    );
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?task=task_1' });
    await waitFor(() => expect(opened().getByRole('button', { name: '暂停' })).toBeTruthy());

    fireEvent.click(opened().getByRole('button', { name: '暂停' }));
    // Switch to 已结束 before PATCH finishes.
    api.listHarnessWaits.mockResolvedValue(
      makeWaitsResult([makeWaitRow({ id: 'fin_1', name: '已结束任务', lifecycle_state: 'finished' })], {
        counts: { waiting: 0, problem: 0, paused: 1, finished: 1 },
      }),
    );
    fireEvent.click(screen.getByRole('tab', { name: /^已结束/ }));
    expect(await screen.findByText('已结束任务')).toBeTruthy();

    await act(async () => {
      resolvePause({ ok: true });
    });
    // The post-pause refresh must query `finished` (current tab), NOT `waiting`!
    const lastListCall = api.listHarnessWaits.mock.calls.at(-1)?.[0];
    expect(lastListCall?.group).toBe('finished');
    expect(screen.getByText('已结束任务')).toBeTruthy();
  });

  it('hides 继续 on legacy ended one-time waits, hides 现在跑一次 on paused tasks, and opens CreateViaChatDialog with 定时 selected first', async () => {
    const api = createFakeApi(
      makeWaitsResult([
        makeWaitRow({ kind: 'watch', id: 'watch_1', name: '等待 CI 结束', lifecycle_state: 'paused' }),
      ]),
    );
    apiRef.current = api;

    renderWaitsPage({ route: '/harness?watch=watch_1' });
    expect(await screen.findByRole('heading', { name: '等待 CI 结束' })).toBeTruthy();
    expect(opened().queryByRole('button', { name: '继续' })).toBeNull();
    expect(opened().queryByRole('button', { name: '暂停' })).toBeNull();
    expect(screen.queryByRole('button', { name: '现在跑一次' })).toBeNull();

    // Create dialog defaults to 定时 and switches to 等一件事.
    fireEvent.click(screen.getByRole('button', { name: '创建' }));
    const taskRadio = await screen.findByRole('radio', { name: '定时' });
    const watchRadio = screen.getByRole('radio', { name: '等一件事' });
    expect(taskRadio.getAttribute('aria-checked')).toBe('true');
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

  it('says that nothing waits, and speaks of a filter only where there is one', async () => {
    const none = makeWaitsResult([], { counts: { waiting: 0, problem: 0, paused: 25, finished: 73 } });
    apiRef.current = createFakeApi(none);
    renderWaitsPage();
    expect(await screen.findByText('现在没有在等的事。')).toBeTruthy();
    cleanup();
    renderWaitsPage({ route: '/harness?owner=ses_pm' });
    expect(await screen.findByText('当前视图没有匹配的任务。请清除筛选或搜索。')).toBeTruthy();
  });

  it.each([['已暂停', '没有暂停的。'], ['已结束', '没有已结束的。']])('says of an empty %s that it holds nothing', async (tab, words) => {
    apiRef.current = createFakeApi(makeWaitsResult([], { counts: { waiting: 4, problem: 0, paused: 0, finished: 0 } }));
    renderWaitsPage();
    fireEvent.click(await screen.findByRole('tab', { name: new RegExp(tab) }));
    expect(await screen.findByText(words)).toBeTruthy();
  });

  it('says how many each group holds, once the server has said it', async () => {
    const api = createFakeApi(makeWaitsResult([makeWaitRow()], { counts: { waiting: 12, problem: 2, paused: 3, finished: 1156 } }));
    apiRef.current = api;
    renderWaitsPage();
    expect(screen.getByRole('link', { name: '通讯录' }).getAttribute('href')).toBe('/contacts');
    expect(screen.getByRole('tab', { name: /^已结束/ }).textContent).toBe('已结束');
    await screen.findByText('每日同步检查');
    expect(screen.getAllByRole('tab').map((tab) => tab.textContent)).toEqual(['在等12', '出了问题2', '已暂停3', '已结束1156']);
  });

  it('pauses, resumes and deletes on the row, without opening it', async () => {
    const api = createFakeApi(makeWaitsResult([
      makeWaitRow({ id: 'task_1' }),
      makeWaitRow({ kind: 'watch', id: 'watch_2', name: '等发版', lifecycle_state: 'paused', problem: true, next_run_at: null }),
      makeWaitRow({ kind: 'watch', id: 'watch_3', name: '正在处理', lifecycle_state: 'running', next_run_at: null }),
    ]));
    apiRef.current = api;
    renderWaitsPage();
    await screen.findByText('等发版');

    await act(async () => { fireEvent.click(row('task:task_1').getByRole('button', { name: '暂停' })); });
    expect(api.setHarnessTaskEnabled).toHaveBeenCalledExactlyOnceWith('task_1', false);
    await act(async () => { fireEvent.click(row('watch:watch_2').getByRole('button', { name: '继续' })); });
    expect(api.setHarnessWatchEnabled).toHaveBeenCalledExactlyOnceWith('watch_2', true);
    // At work on it: nothing is left to pause.
    expect(row('watch:watch_3').queryByRole('button', { name: '暂停' })).toBeNull();

    fireEvent.click(row('task:task_1').getByRole('button', { name: '删除' }));
    expect(api.deleteHarnessTask).not.toHaveBeenCalled();
    const question = await screen.findByRole('dialog');
    expect(question.textContent).toContain('每日同步检查');
    await act(async () => { fireEvent.click(within(question).getByRole('button', { name: '删除' })); });
    expect(api.deleteHarnessTask).toHaveBeenCalledExactlyOnceWith('task_1');
    expect(document.querySelector('[data-wait-open]')).toBeNull();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('sends one change for two quick presses, and keeps each row to its own', async () => {
    const api = createFakeApi(makeWaitsResult([makeWaitRow({ id: 'task_1' }), makeWaitRow({ id: 'task_2', name: '周报' })]));
    let paused: (value: unknown) => void = () => {};
    api.setHarnessTaskEnabled.mockReturnValue(new Promise((resolve) => { paused = resolve; }));
    let deleted: (value: unknown) => void = () => {};
    api.deleteHarnessTask.mockReturnValue(new Promise((resolve) => { deleted = resolve; }));
    apiRef.current = api;
    renderWaitsPage();
    await screen.findByText('周报');
    const pause = row('task:task_1').getByRole('button', { name: '暂停' });
    act(() => { pause.click(); pause.click(); });
    expect(api.setHarnessTaskEnabled).toHaveBeenCalledTimes(1);

    fireEvent.click(row('task:task_2').getByRole('button', { name: '删除' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '删除' }));
    await waitFor(() => expect(api.deleteHarnessTask).toHaveBeenCalledExactlyOnceWith('task_2'));
    // The first one is done; the second is still on its way out.
    await act(async () => paused({ ok: true }));
    const held = (id: string) => (row(id).getByRole('button', { name: '删除', hidden: true }) as HTMLButtonElement).disabled;
    expect(held('task:task_1')).toBe(false);
    expect(held('task:task_2')).toBe(true);
    await act(async () => deleted({ ok: true }));
  });

  it('says when a change on a row did not reach the server, and leaves a refusal to the request', async () => {
    const api = createFakeApi();
    api.setHarnessTaskEnabled.mockRejectedValueOnce(new ApiError('refused', 409, null)).mockRejectedValueOnce(new TypeError('Failed to fetch'));
    apiRef.current = api;
    renderWaitsPage();
    await screen.findByText('每日同步检查');
    const press = () => act(async () => { fireEvent.click(row('task:task_1').getByRole('button', { name: '暂停' })); });
    await press();
    expect(showToast).not.toHaveBeenCalled();
    await press();
    expect(showToast).toHaveBeenCalledExactlyOnceWith('Failed to fetch', 'error');
  });

  it('closes the column when the open one is deleted, and does not go back to one deleted before', async () => {
    vi.spyOn(window, 'innerWidth', 'get').mockReturnValue(1440);
    const all = [makeWaitRow({ id: 'task_1' }), makeWaitRow({ id: 'task_2', name: '周报' })];
    const api = createFakeApi(makeWaitsResult(all));
    apiRef.current = api;
    renderWaitsPage();
    await screen.findByText('周报');
    for (const id of ['task_1', 'task_2']) {
      fireEvent.click(document.querySelector(`[data-wait-row="task:${id}"]`)!);
      await waitFor(() => expect(api.getHarnessTask).toHaveBeenLastCalledWith(id, expect.anything()));
    }
    api.getHarnessTask.mockClear();
    fireEvent.click(row('task:task_2').getByRole('button', { name: '删除' }));
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: '删除' }));
    await waitFor(() => expect(document.querySelector('[data-wait-open]')).toBeNull());
    expect(api.getHarnessTask).not.toHaveBeenCalled();
  });

  it('passes #app-shell-scroll as IntersectionObserver root only while the shell scrolls, else null (window)', async () => {
    const observedOptions: IntersectionObserverInit[] = [];
    const OrigIO = window.IntersectionObserver;
    class FakeIO {
      constructor(_cb: IntersectionObserverCallback, options?: IntersectionObserverInit) {
        observedOptions.push(options ?? {});
      }
      observe() {}
      disconnect() {}
    }
    window.IntersectionObserver = FakeIO as unknown as typeof IntersectionObserver;

    const shell = document.createElement('main');
    shell.id = 'app-shell-scroll';
    document.body.appendChild(shell);

    try {
      const pagedResult = makeWaitsResult([makeWaitRow({ id: 'p1', name: '第一页' })], {
        has_more: true,
        total: 60,
      });

      // Desktop: shell is overflow-y: visible -> root must be null (the window), 200px margin kept.
      shell.style.overflowY = 'visible';
      apiRef.current = createFakeApi(pagedResult);
      renderWaitsPage();
      await screen.findByText('第一页');
      await waitFor(() => expect(observedOptions.at(-1)).toEqual({ root: null, rootMargin: '200px 0px' }));

      cleanup();
      observedOptions.length = 0;

      // Phone: shell is overflow-y: auto -> root must be #app-shell-scroll, 200px margin kept.
      shell.style.overflowY = 'auto';
      apiRef.current = createFakeApi(pagedResult);
      renderWaitsPage();
      await screen.findByText('第一页');
      await waitFor(() => expect(observedOptions.at(-1)).toEqual({ root: shell, rootMargin: '200px 0px' }));
    } finally {
      shell.remove();
      window.IntersectionObserver = OrigIO;
    }
  });

  it('ignores runs.updated for runs without a definition_id, while refreshing for definition runs and bare refetch signals', async () => {
    const api = createFakeApi();
    apiRef.current = api;

    renderWaitsPage();
    expect(await screen.findByText('每日同步检查')).toBeTruthy();
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    vi.useFakeTimers();

    // Ordinary Agent turn run (has run_id, no definition_id): must NOT refresh WaitsPage.
    await act(async () => {
      eventHandlersRef.current?.onRunsUpdated?.({
        run_id: 'run_chat_1',
        status: 'running',
        run_type: 'turn',
        session_id: 'ses_chat_1',
      });
      vi.advanceTimersByTime(6000);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(1);

    // Scheduled / watch run (has definition_id): refreshes.
    await act(async () => {
      eventHandlersRef.current?.onRunsUpdated?.({
        run_id: 'run_task_1',
        status: 'running',
        run_type: 'scheduled',
        definition_id: 'task_1',
      });
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(2);

    // Bare refetch signal (no run_id, e.g. Member stripped frame or session archive): still refreshes.
    await act(async () => {
      eventHandlersRef.current?.onRunsUpdated?.({} as Parameters<NonNullable<WorkbenchEventHandlers['onRunsUpdated']>>[0]);
      vi.advanceTimersByTime(5100);
      await Promise.resolve();
    });
    expect(api.listHarnessWaits).toHaveBeenCalledTimes(3);
  });
});
