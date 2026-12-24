/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { HarnessRun, HarnessTask } from '../../context/ApiContext';
import { HarnessPage } from './HarnessPage';

const counters = vi.hoisted(() => ({
  definitionRowLineCalls: 0,
  runRowTitleCalls: 0,
  createDialogMounts: 0,
}));

vi.mock('./harnessLifecycle', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./harnessLifecycle')>();
  return {
    ...actual,
    definitionRowLine: (...args: Parameters<typeof actual.definitionRowLine>) => {
      counters.definitionRowLineCalls += 1;
      return actual.definitionRowLine(...args);
    },
  };
});

vi.mock('./harnessRuns', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./harnessRuns')>();
  return {
    ...actual,
    runRowTitle: (...args: Parameters<typeof actual.runRowTitle>) => {
      counters.runRowTitleCalls += 1;
      return actual.runRowTitle(...args);
    },
  };
});

vi.mock('./CreateViaChatDialog', () => ({
  CreateViaChatDialog: ({ onClose }: { onClose: () => void }) => {
    counters.createDialogMounts += 1;
    return (
      <div data-testid="create-via-chat-dialog">
        <button type="button" onClick={onClose}>
          Close dialog
        </button>
      </div>
    );
  },
}));

vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));

const i18n = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock('react-i18next', () => ({ useTranslation: () => i18n }));

const authorization = vi.hoisted(() => ({ capabilities: { can_manage_instance: true } }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));

const makeTask = (index: number): HarnessTask => ({
  id: `task-${index}`,
  name: `Scheduled task ${index}`,
  enabled: true,
  lifecycle_state: 'waiting',
  lifecycle_detail: null,
  schedule_type: 'cron',
  cron: '0 * * * *',
  run_at: null,
  timezone: 'UTC',
  next_run_at: '2026-12-12T00:00:00Z',
  last_run_at: '2026-12-11T00:00:00Z',
  last_error: null,
  last_exit_code: 0,
  consecutive_failures: 0,
  recent_failures: 0,
  agent_name: null,
  session_id: null,
  session_key: null,
  session_policy: 'existing',
  post_to: 'session',
  deliver_key: null,
  message: 'Check status',
  prompt: null,
  shell_command: null,
  command: null,
  cwd: null,
  timeout_seconds: null,
  on_failure: null,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-11T00:00:00Z',
} as unknown as HarnessTask);

const makeRun = (index: number): HarnessRun => ({
  id: `run-${index}`,
  run_type: 'task',
  request_type: 'task',
  status: 'succeeded',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  definition_id: `task-${index}`,
  definition_name: `Task ${index}`,
  definition_kind: 'task',
  definition_deleted: false,
  session_id: null,
  message: `Run message ${index}`,
  prompt: null,
  created_at: '2026-12-11T10:00:00Z',
  started_at: '2026-12-11T10:00:00Z',
  completed_at: '2026-12-11T10:00:05Z',
} as unknown as HarnessRun);

const eventHandlers = vi.hoisted(() => ({
  onConnected: undefined as (() => void) | undefined,
  onBotsChanged: undefined as (() => void) | undefined,
  onDefinitionsUpdated: undefined as (() => void) | undefined,
  onRunsUpdated: undefined as (() => void) | undefined,
  disconnectCalls: 0,
}));
const allTasks = Array.from({ length: 210 }, (_, i) => makeTask(i));
const allRuns = Array.from({ length: 210 }, (_, i) => makeRun(i));

const api = vi.hoisted(() => ({
  getWorkbenchPrefs: vi.fn(),
  setBackgroundWorkBannerEnabled: vi.fn(),
  getHarnessBootstrap: vi.fn(),
  getHarnessRun: vi.fn(),
  listAgents: vi.fn(),
  listVibeAgents: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  setHarnessTaskEnabled: vi.fn(),
  deleteHarnessTask: vi.fn(),
  setHarnessWatchEnabled: vi.fn(),
  deleteHarnessWatch: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => api,
}));

beforeEach(() => {
  counters.definitionRowLineCalls = 0;
  counters.runRowTitleCalls = 0;
  counters.createDialogMounts = 0;
  eventHandlers.onConnected = undefined;
  eventHandlers.onBotsChanged = undefined;
  eventHandlers.onDefinitionsUpdated = undefined;
  eventHandlers.onRunsUpdated = undefined;
  eventHandlers.disconnectCalls = 0;
  api.getWorkbenchPrefs.mockResolvedValue({ background_work_banner_enabled: true });
  api.setBackgroundWorkBannerEnabled.mockResolvedValue({ background_work_banner_enabled: false });
  api.listAgents.mockResolvedValue({ agents: [] });
  api.listVibeAgents.mockResolvedValue({ ok: true, agents: [], default_agent_name: null });
  api.connectWorkbenchEvents.mockImplementation(
    (handlers: {
      onConnected?: () => void;
      onBotsChanged?: () => void;
      onDefinitionsUpdated?: () => void;
      onRunsUpdated?: () => void;
    }) => {
      eventHandlers.onConnected = handlers.onConnected;
      eventHandlers.onBotsChanged = handlers.onBotsChanged;
      eventHandlers.onDefinitionsUpdated = handlers.onDefinitionsUpdated;
      eventHandlers.onRunsUpdated = handlers.onRunsUpdated;
      return () => {
        eventHandlers.disconnectCalls += 1;
      };
    },
  );
  api.getHarnessRun.mockImplementation((id: string) =>
    Promise.resolve({ ok: true, run: allRuns.find((r) => r.id === id) ?? allRuns[0] }),
  );
  api.getHarnessBootstrap.mockImplementation(({ tab }: { tab: string }) => {
    const counts = {
      tasks: { total: 210, running: 0, waiting: 210, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    if (tab === 'runs') {
      return Promise.resolve({
        counts,
        page: { runs: allRuns, counts: counts.runs, has_more: false, run_types: ['task'] },
      });
    }
    return Promise.resolve({
      counts,
      page: { tasks: allTasks, counts: counts.tasks, has_more: false },
    });
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('HarnessPage scale & render isolation', () => {
  it('progressively slices 210 tasks and re-renders O(1) rows on selection, typing, dialog, and banner toggles', async () => {
    render(
      <MemoryRouter initialEntries={['/harness?tab=tasks']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Scheduled task 0')).toBeTruthy();
    });

    // Progressive slicing renders initial 60 rows rather than all 210.
    expect(screen.queryByText('Scheduled task 59')).toBeTruthy();
    expect(screen.queryByText('Scheduled task 60')).toBeNull();
    expect(counters.createDialogMounts).toBe(0);

    // 1. Selecting task 0 re-renders only task 0 (1 row, not 60).
    counters.definitionRowLineCalls = 0;
    fireEvent.click(screen.getByText('Scheduled task 0'));
    expect(counters.definitionRowLineCalls).toBe(1);

    // 2. Switching selection from task 0 to task 1 re-renders only those 2 rows.
    counters.definitionRowLineCalls = 0;
    fireEvent.click(screen.getByText('Scheduled task 1'));
    expect(counters.definitionRowLineCalls).toBe(2);

    // 3. Typing in SearchBox (before debounce) triggers 0 row re-renders.
    counters.definitionRowLineCalls = 0;
    const searchInput = screen.getByPlaceholderText('harness.searchPlaceholder');
    fireEvent.change(searchInput, { target: { value: 'nightly' } });
    // Note: onSearchChange clears selection (task 1 -> null), so at most the 1 previously selected row updates.
    expect(counters.definitionRowLineCalls).toBeLessThanOrEqual(1);

    // Subsequent typing with no selection triggers 0 row re-renders.
    counters.definitionRowLineCalls = 0;
    fireEvent.change(searchInput, { target: { value: 'nightly-build' } });
    expect(counters.definitionRowLineCalls).toBe(0);

    // 4. Opening and closing CreateViaChatDialog mounts on demand and triggers 0 row re-renders.
    counters.definitionRowLineCalls = 0;
    fireEvent.click(screen.getByRole('button', { name: 'harness.create' }));
    expect(counters.createDialogMounts).toBe(1);
    fireEvent.click(screen.getByRole('button', { name: 'Close dialog' }));
    expect(counters.definitionRowLineCalls).toBe(0);

    // 5. Toggling the banner switch triggers 0 row re-renders.
    counters.definitionRowLineCalls = 0;
    const bannerSwitch = screen.getByRole('switch', { name: 'harness.bannerToggle.title' });
    await act(async () => {
      fireEvent.click(bannerSwitch);
    });
    expect(counters.definitionRowLineCalls).toBe(0);

    // 6. Clicking Load More expands the visible slice from 60 to 120 without re-rendering existing 60 rows.
    counters.definitionRowLineCalls = 0;
    fireEvent.click(screen.getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(screen.queryByText('Scheduled task 119')).toBeTruthy();
    expect(screen.queryByText('Scheduled task 120')).toBeNull();
    expect(counters.definitionRowLineCalls).toBe(60);
  });

  it('progressively slices 210 runs and re-renders O(1) RunRows on selection changes', async () => {
    render(
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Run message 0')).toBeTruthy();
    });

    expect(screen.queryByText('Run message 59')).toBeTruthy();
    expect(screen.queryByText('Run message 60')).toBeNull();

    // Selecting run 0 re-renders only run 0 (+1 for RunDetail when fetched).
    counters.runRowTitleCalls = 0;
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Run message 0' }));
    });
    expect(counters.runRowTitleCalls).toBeLessThanOrEqual(2);

    // Switching selection from run 0 to run 1 re-renders only run 0 + run 1 (+1 for RunDetail).
    counters.runRowTitleCalls = 0;
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Run message 1' }));
    });
    expect(counters.runRowTitleCalls).toBeLessThanOrEqual(3);
  });

  it('keeps expanded task slice across SSE length changes and resets on equal-length filter switches', async () => {
    let liveTasks = [...allTasks];
    api.getHarnessBootstrap.mockImplementation(({ status }: { status?: string }) => {
      const subset = status === 'paused' ? Array.from({ length: liveTasks.length }, (_, i) => makeTask(i + 1000)) : liveTasks;
      const counts = {
        tasks: { total: subset.length, running: 0, waiting: subset.length, paused: subset.length, finished: 0 },
        watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
        runs: { all: 0, queued: 0, running: 0, succeeded: 0, failed: 0, canceled: 0 },
      };
      return Promise.resolve({
        counts,
        page: { tasks: subset, counts: counts.tasks, has_more: false },
      });
    });

    render(
      <MemoryRouter initialEntries={['/harness?tab=tasks']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Scheduled task 59')).toBeTruthy();
    });

    // Expand slice to 120 rows.
    fireEvent.click(screen.getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(screen.getByText('Scheduled task 119')).toBeTruthy();

    // SSE update changes list length (210 -> 211): expanded slice must NOT collapse back to 60.
    const bootstrapBeforeSse = api.getHarnessBootstrap.mock.calls.length;
    liveTasks = [...allTasks, makeTask(210)];
    await act(async () => {
      eventHandlers.onDefinitionsUpdated?.();
    });
    await waitFor(() => {
      expect(api.getHarnessBootstrap.mock.calls.length).toBeGreaterThan(bootstrapBeforeSse);
      expect(screen.getByText('Scheduled task 119')).toBeTruthy();
    });

    // Switching status filter to an equal-length result (211 paused tasks) MUST reset slice back to 60.
    const pausedChip = screen.getByRole('button', { name: /harness\.statusFilter\.paused/ });
    await act(async () => {
      fireEvent.click(pausedChip);
    });
    await waitFor(() => {
      expect(screen.getByText('Scheduled task 1059')).toBeTruthy();
    });
    expect(screen.queryByText('Scheduled task 1060')).toBeNull();
  });

  it('coalesces a burst of runs.updated events into one silent bootstrap and one agent-catalog refresh without flickering loading', async () => {
    vi.useFakeTimers();
    const settle = async () => {
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
    };

    render(
      <MemoryRouter initialEntries={['/harness?tab=tasks']}>
        <HarnessPage />
      </MemoryRouter>,
    );
    await settle();
    expect(screen.getByText('Scheduled task 0')).toBeTruthy();

    const bootstrapBefore = api.getHarnessBootstrap.mock.calls.length;
    const agentsBefore = api.listVibeAgents.mock.calls.length;
    const refreshButton = screen.getByRole('button', { name: 'common.refresh' }) as HTMLButtonElement;

    let resolveSilentRefresh!: (value: unknown) => void;
    const silentRefreshResult = new Promise((resolve) => {
      resolveSilentRefresh = resolve;
    });
    api.getHarnessBootstrap.mockReturnValueOnce(silentRefreshResult);

    // Emit 6 rapid runs.updated frames (50 ms apart): must not refetch mid-burst.
    for (let i = 0; i < 6; i += 1) {
      act(() => {
        eventHandlers.onRunsUpdated?.();
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(50);
      });
    }
    expect(api.getHarnessBootstrap).toHaveBeenCalledTimes(bootstrapBefore);
    expect(api.listVibeAgents).toHaveBeenCalledTimes(agentsBefore);

    // 250 ms after the final event: exactly one coalesced silent bootstrap + one agent-catalog refresh fires.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(200);
    });
    expect(api.getHarnessBootstrap).toHaveBeenCalledTimes(bootstrapBefore + 1);
    expect(api.listVibeAgents).toHaveBeenCalledTimes(agentsBefore + 1);
    expect(refreshButton.disabled).toBe(false);
    expect(refreshButton.querySelector('.animate-spin')).toBeNull();

    const counts = {
      tasks: { total: 210, running: 0, waiting: 210, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    await act(async () => {
      resolveSilentRefresh({ counts, page: { tasks: allTasks, counts: counts.tasks, has_more: false } });
      await silentRefreshResult;
    });

    // Advancing past maxWait must not fire a stray second refresh.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_500);
    });
    expect(api.getHarnessBootstrap).toHaveBeenCalledTimes(bootstrapBefore + 1);
    expect(api.listVibeAgents).toHaveBeenCalledTimes(agentsBefore + 1);
  });

  it('keeps an existing error banner visible during an in-flight silent SSE refresh and clears it on success', async () => {
    vi.useFakeTimers();
    const settle = async () => {
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
    };

    api.getHarnessBootstrap.mockRejectedValueOnce(new Error('Bootstrap temporarily unavailable'));

    render(
      <MemoryRouter initialEntries={['/harness?tab=tasks']}>
        <HarnessPage />
      </MemoryRouter>,
    );
    await settle();
    expect(screen.getByText('Bootstrap temporarily unavailable')).toBeTruthy();

    let resolveRecovery!: (value: unknown) => void;
    const recoveryResult = new Promise((resolve) => {
      resolveRecovery = resolve;
    });
    api.getHarnessBootstrap.mockReturnValueOnce(recoveryResult);

    act(() => {
      eventHandlers.onRunsUpdated?.();
    });
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });

    // While the silent refresh is still in flight, the error banner remains visible.
    expect(screen.getByText('Bootstrap temporarily unavailable')).toBeTruthy();

    const counts = {
      tasks: { total: 210, running: 0, waiting: 210, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    await act(async () => {
      resolveRecovery({ counts, page: { tasks: allTasks, counts: counts.tasks, has_more: false } });
      await recoveryResult;
    });

    expect(screen.queryByText('Bootstrap temporarily unavailable')).toBeNull();
    expect(screen.getByText('Scheduled task 0')).toBeTruthy();
  });

  it('keeps connectWorkbenchEvents subscribed without teardown across search, filter, and tab changes', async () => {
    const view = render(
      <MemoryRouter initialEntries={['/harness?tab=tasks']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Scheduled task 0')).toBeTruthy();
    });
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
    expect(eventHandlers.disconnectCalls).toBe(0);

    fireEvent.change(screen.getByPlaceholderText('harness.searchPlaceholder'), {
      target: { value: 'nightly' },
    });
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ query: 'nightly' }));
    });

    fireEvent.click(screen.getByRole('button', { name: /harness\.statusFilter\.paused/ }));
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ status: 'paused' }));
    });

    fireEvent.click(screen.getByRole('button', { name: /harness\.tabs\.runs/ }));
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ tab: 'runs' }));
    });

    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
    expect(eventHandlers.disconnectCalls).toBe(0);

    view.unmount();
    expect(eventHandlers.disconnectCalls).toBe(1);
  });
});
