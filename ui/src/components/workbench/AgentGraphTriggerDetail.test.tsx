/** @vitest-environment jsdom */

import { act, cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { ApiError } from '../../context/ApiContext';
import type { HarnessTask, HarnessWatch } from '../../context/ApiContext';
import type { AgentGraphTriggerNode } from '../../lib/agentGraph';
import { AgentGraphTriggerDetail } from './AgentGraphTriggerDetail';

const api = vi.hoisted(() => ({
  getHarnessWatch: vi.fn(),
  getHarnessTask: vi.fn(),
  listHarnessWatches: vi.fn(),
  listHarnessTasks: vi.fn(),
  listHarnessRuns: vi.fn(),
  setHarnessWatchEnabled: vi.fn(),
  setHarnessTaskEnabled: vi.fn(),
}));

const showToast = vi.hoisted(() => vi.fn());

vi.mock('../../context/ApiContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../context/ApiContext')>();
  return {
    ApiError: actual.ApiError,
    useApi: () => api,
  };
});
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const watchTrigger: AgentGraphTriggerNode = {
  definition_id: 'watch-1',
  definition_type: 'watch',
  name: 'PR CI watch',
  enabled: true,
  schedule_label: null,
};

const taskTrigger: AgentGraphTriggerNode = {
  definition_id: 'task-1',
  definition_type: 'scheduled',
  name: 'Nightly check',
  enabled: true,
  schedule_label: '0 9 * * *',
};

const makeWatch = (over: Partial<HarnessWatch> = {}): HarnessWatch => ({
  id: 'watch-1',
  name: 'PR CI watch',
  enabled: true,
  mode: 'forever',
  shell_command: 'echo wait-pr',
  command: [],
  runtime: { running: true, pid: 4321 },
  lifecycle_state: 'waiting',
  ...over,
} as HarnessWatch);

const makeTask = (over: Partial<HarnessTask> = {}): HarnessTask => ({
  id: 'task-1',
  name: 'Nightly check',
  enabled: true,
  schedule_type: 'cron',
  cron: '*/15 * * * *',
  next_run_at: '2026-12-12T12:00:00Z',
  lifecycle_state: 'waiting',
  ...over,
} as HarnessTask);

function renderDetail(trigger: AgentGraphTriggerNode) {
  return render(
    <MemoryRouter>
      <AgentGraphTriggerDetail
        trigger={trigger}
        edges={[]}
        nodesById={new Map()}
        onClose={vi.fn()}
        onSelectNode={vi.fn()}
        onRefresh={vi.fn()}
      />
    </MemoryRouter>,
  );
}

describe('AgentGraphTriggerDetail single-definition polling', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    api.listHarnessRuns.mockResolvedValue({ runs: [], total: 0, page: 1, limit: 6, has_more: false });
    api.listHarnessWatches.mockRejectedValue(new Error('must not call unpaginated listHarnessWatches'));
    api.listHarnessTasks.mockRejectedValue(new Error('must not call unpaginated listHarnessTasks'));
  });

  afterEach(() => {
    vi.useRealTimers();
    cleanup();
    vi.clearAllMocks();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
  });

  it('polls single-definition watch endpoint every 4s and never calls unpaginated listHarnessWatches', async () => {
    api.getHarnessWatch
      .mockResolvedValueOnce({ ok: true, watch: makeWatch({ runtime: { running: false } }) })
      .mockResolvedValueOnce({ ok: true, watch: makeWatch({ runtime: { running: true, pid: 9999 } }) });

    renderDetail(watchTrigger);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(api.getHarnessWatch).toHaveBeenCalledTimes(1);
    expect(api.getHarnessWatch).toHaveBeenNthCalledWith(1, 'watch-1', undefined);
    expect(api.listHarnessWatches).not.toHaveBeenCalled();
    expect(screen.getByText('echo wait-pr')).toBeTruthy();
    const toggle = screen.getByRole('switch') as HTMLButtonElement;
    expect(toggle.disabled).toBe(false);

    // 4s background tick uses silent handleError: false and updates runtime in place.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(api.getHarnessWatch).toHaveBeenCalledTimes(2);
    expect(api.getHarnessWatch).toHaveBeenNthCalledWith(2, 'watch-1', { handleError: false });
    expect(api.listHarnessWatches).not.toHaveBeenCalled();
    expect(screen.getByText('agents.graph.triggerDetail.runningPid')).toBeTruthy();
  });

  it('polls single-definition task endpoint and never calls unpaginated listHarnessTasks', async () => {
    api.getHarnessTask.mockResolvedValue({ ok: true, task: makeTask() });

    renderDetail(taskTrigger);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(api.getHarnessTask).toHaveBeenCalledTimes(1);
    expect(api.getHarnessTask).toHaveBeenCalledWith('task-1', undefined);
    expect(api.listHarnessTasks).not.toHaveBeenCalled();
    expect(screen.getByText('*/15 * * * *')).toBeTruthy();
    expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(false);
  });

  it('transitions cleanly to absent on HTTP 404 (both initial load and mid-session deletion)', async () => {
    // 1. Initial load 404 -> absent immediately (switch disabled, no placeholder dots).
    api.getHarnessWatch.mockRejectedValueOnce(new ApiError('Watch not found', 404, 'not_found'));
    const first = renderDetail(watchTrigger);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getAllByText('—').length).toBeGreaterThan(0);
    first.unmount();

    // 2. Ready -> deleted on next 4s tick -> absent (switch becomes disabled).
    api.getHarnessWatch
      .mockResolvedValueOnce({ ok: true, watch: makeWatch() })
      .mockRejectedValueOnce(new ApiError('Watch not found', 404, 'not_found'));
    renderDetail(watchTrigger);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true);
  });

  it('keeps last-known ready state on transient 503 and network errors and recovers from initial error', async () => {
    // 1. Initial transient 503 -> error (keeps '…' loading placeholder, recovers on next 4s tick).
    api.getHarnessWatch
      .mockRejectedValueOnce(new ApiError('Service Unavailable', 503, null))
      .mockResolvedValueOnce({ ok: true, watch: makeWatch() })
      // 2. Subsequent 503 and network errors while ready -> NEVER falsely flip to absent.
      .mockRejectedValueOnce(new ApiError('Service Unavailable', 503, null))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'));

    renderDetail(watchTrigger);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const toggle = screen.getByRole('switch') as HTMLButtonElement;
    expect(toggle.disabled).toBe(true);
    expect(screen.getAllByText('…').length).toBeGreaterThan(0);

    // Next tick succeeds -> ready.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(toggle.disabled).toBe(false);
    expect(screen.getByText('echo wait-pr')).toBeTruthy();

    // Transient 503 blip -> stays ready with last-known watch and enabled switch.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(toggle.disabled).toBe(false);
    expect(screen.getByText('echo wait-pr')).toBeTruthy();

    // Transient network error -> still stays ready with enabled switch.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4000);
    });
    expect(toggle.disabled).toBe(false);
    expect(screen.getByText('echo wait-pr')).toBeTruthy();
  });

  it('skips 4s polls while hidden and refreshes when the page becomes visible again', async () => {
    const focusSpy = vi.spyOn(document, 'hasFocus').mockReturnValue(true);
    try {
      api.getHarnessWatch.mockResolvedValue({ ok: true, watch: makeWatch() });

      renderDetail(watchTrigger);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(api.getHarnessWatch).toHaveBeenCalledTimes(1);

      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(12000);
      });
      expect(api.getHarnessWatch).toHaveBeenCalledTimes(1);

      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(api.getHarnessWatch).toHaveBeenCalledTimes(2);
    } finally {
      focusSpy.mockRestore();
    }
  });
});
