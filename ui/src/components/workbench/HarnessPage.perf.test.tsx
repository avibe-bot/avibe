/* @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';

import type { HarnessRun } from '../../context/ApiContext';
import { HarnessPage } from './HarnessPage';

const counters = vi.hoisted(() => ({
  runRowTitleCalls: 0,
}));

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

vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));

const i18n = vi.hoisted(() => ({ t: (key: string) => key }));
vi.mock('react-i18next', () => ({ useTranslation: () => i18n }));

const authorization = vi.hoisted(() => ({ capabilities: { can_manage_instance: true } }));
vi.mock('../../context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authorization,
}));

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
const allRuns = Array.from({ length: 210 }, (_, i) => makeRun(i));

const api = vi.hoisted(() => ({
  getWorkbenchPrefs: vi.fn(),
  setBackgroundWorkBannerEnabled: vi.fn(),
  getHarnessBootstrap: vi.fn(),
  getHarnessRun: vi.fn(),
  listAgents: vi.fn(),
  listVibeAgents: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
}));

vi.mock('../../context/ApiContext', () => ({
  useApi: () => api,
}));

beforeEach(() => {
  counters.runRowTitleCalls = 0;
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
  api.getHarnessBootstrap.mockImplementation(() => {
    const counts = {
      tasks: { total: 2, running: 0, waiting: 2, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    return Promise.resolve({
      counts,
      page: { runs: allRuns, counts: counts.runs, has_more: false, run_types: ['task'] },
    });
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('HarnessPage scale & render isolation', () => {
  it('progressively slices 210 runs and re-renders O(1) RunRows on selection, typing, banner toggle, and load more', async () => {
    render(
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Run message 0')).toBeTruthy();
    });

    // Progressive slicing renders initial 60 rows rather than all 210.
    expect(screen.queryByText('Run message 59')).toBeTruthy();
    expect(screen.queryByText('Run message 60')).toBeNull();

    // 1. Selecting run 0 re-renders only run 0 (+1 for RunDetail when fetched).
    counters.runRowTitleCalls = 0;
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Run message 0' }));
    });
    expect(counters.runRowTitleCalls).toBeLessThanOrEqual(2);

    // 2. Switching selection from run 0 to run 1 re-renders only run 0 + run 1 (+1 for RunDetail).
    counters.runRowTitleCalls = 0;
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Run message 1' }));
    });
    expect(counters.runRowTitleCalls).toBeLessThanOrEqual(3);

    // 3. Typing in SearchBox clears selection (run 1 -> null), then subsequent typing triggers 0 row re-renders.
    counters.runRowTitleCalls = 0;
    const searchInput = screen.getByPlaceholderText('harness.searchRunsPlaceholder');
    fireEvent.change(searchInput, { target: { value: 'nightly' } });
    expect(counters.runRowTitleCalls).toBeLessThanOrEqual(1);

    counters.runRowTitleCalls = 0;
    fireEvent.change(searchInput, { target: { value: 'nightly-build' } });
    expect(counters.runRowTitleCalls).toBe(0);

    // 4. Toggling the banner switch triggers 0 row re-renders.
    counters.runRowTitleCalls = 0;
    const bannerSwitch = screen.getByRole('switch', { name: 'harness.bannerToggle.title' });
    await act(async () => {
      fireEvent.click(bannerSwitch);
    });
    expect(counters.runRowTitleCalls).toBe(0);

    // 5. Clicking Load More expands the visible slice from 60 to 120 without re-rendering existing 60 rows.
    counters.runRowTitleCalls = 0;
    fireEvent.click(screen.getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(screen.queryByText('Run message 119')).toBeTruthy();
    expect(screen.queryByText('Run message 120')).toBeNull();
    expect(counters.runRowTitleCalls).toBe(60);
  });

  it('keeps expanded run slice across SSE length changes and resets on equal-length filter switches', async () => {
    let liveRuns = [...allRuns];
    api.getHarnessBootstrap.mockImplementation(({ status }: { status?: string }) => {
      const subset = status === 'failed' ? Array.from({ length: liveRuns.length }, (_, i) => makeRun(i + 1000)) : liveRuns;
      const counts = {
        tasks: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
        watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
        runs: { all: subset.length, queued: 0, running: 0, succeeded: subset.length, failed: subset.length, canceled: 0 },
      };
      return Promise.resolve({
        counts,
        page: { runs: subset, counts: counts.runs, has_more: false, run_types: ['task'] },
      });
    });

    render(
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Run message 59')).toBeTruthy();
    });

    // Expand slice to 120 rows.
    fireEvent.click(screen.getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(screen.getByText('Run message 119')).toBeTruthy();

    // SSE update changes list length (210 -> 211): expanded slice must NOT collapse back to 60.
    const bootstrapBeforeSse = api.getHarnessBootstrap.mock.calls.length;
    liveRuns = [...allRuns, makeRun(210)];
    await act(async () => {
      eventHandlers.onRunsUpdated?.();
    });
    await waitFor(() => {
      expect(api.getHarnessBootstrap.mock.calls.length).toBeGreaterThan(bootstrapBeforeSse);
      expect(screen.getByText('Run message 119')).toBeTruthy();
    });

    // Switching status filter to an equal-length result (211 failed runs) MUST reset slice back to 60.
    const failedChip = screen.getByRole('button', { name: /harness\.runStatus\.failed/ });
    await act(async () => {
      fireEvent.click(failedChip);
    });
    await waitFor(() => {
      expect(screen.getByText('Run message 1059')).toBeTruthy();
    });
    expect(screen.queryByText('Run message 1060')).toBeNull();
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
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
        <HarnessPage />
      </MemoryRouter>,
    );
    await settle();
    expect(screen.getByText('Run message 0')).toBeTruthy();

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
      tasks: { total: 2, running: 0, waiting: 2, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    await act(async () => {
      resolveSilentRefresh({ counts, page: { runs: allRuns, counts: counts.runs, has_more: false, run_types: ['task'] } });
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
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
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
      tasks: { total: 2, running: 0, waiting: 2, paused: 0, finished: 0 },
      watches: { total: 0, running: 0, waiting: 0, paused: 0, finished: 0 },
      runs: { all: 210, queued: 0, running: 0, succeeded: 210, failed: 0, canceled: 0 },
    };
    await act(async () => {
      resolveRecovery({ counts, page: { runs: allRuns, counts: counts.runs, has_more: false, run_types: ['task'] } });
      await recoveryResult;
    });

    expect(screen.queryByText('Bootstrap temporarily unavailable')).toBeNull();
    expect(screen.getByText('Run message 0')).toBeTruthy();
  });

  it('keeps connectWorkbenchEvents subscribed without teardown across search and filter changes', async () => {
    const view = render(
      <MemoryRouter initialEntries={['/harness?tab=runs']}>
        <HarnessPage />
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByText('Run message 0')).toBeTruthy();
    });
    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
    expect(eventHandlers.disconnectCalls).toBe(0);

    fireEvent.change(screen.getByPlaceholderText('harness.searchRunsPlaceholder'), {
      target: { value: 'nightly' },
    });
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ query: 'nightly' }));
    });

    fireEvent.click(screen.getByRole('button', { name: /harness\.runStatus\.failed/ }));
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ status: 'failed' }));
    });

    fireEvent.change(screen.getByLabelText('harness.runTypeFilter.label'), {
      target: { value: 'all' },
    });
    await waitFor(() => {
      expect(api.getHarnessBootstrap).toHaveBeenCalledWith(expect.objectContaining({ tab: 'runs', exclude_run_type: undefined }));
    });

    expect(api.connectWorkbenchEvents).toHaveBeenCalledTimes(1);
    expect(eventHandlers.disconnectCalls).toBe(0);

    view.unmount();
    expect(eventHandlers.disconnectCalls).toBe(1);
  });
});
