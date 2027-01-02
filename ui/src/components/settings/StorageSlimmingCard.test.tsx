/* @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  ApiError,
  type StorageSlimCompactActionResult,
  type StorageSlimOnlineActionResult,
  type StorageSlimStatusResponse,
} from '@/context/ApiContext';

const apiMocks = vi.hoisted(() => ({
  getStorageSlimStatus: vi.fn<(options?: { refresh?: boolean; signal?: AbortSignal }) => Promise<StorageSlimStatusResponse>>(),
  startStorageSlimOnline: vi.fn<() => Promise<StorageSlimOnlineActionResult>>(),
  cancelStorageSlimOnline: vi.fn<() => Promise<StorageSlimOnlineActionResult>>(),
  startStorageSlimCompact: vi.fn<() => Promise<StorageSlimCompactActionResult>>(),
}));

vi.mock('@/context/ApiContext', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/context/ApiContext')>();
  return {
    ...actual,
    useApi: () => apiMocks,
  };
});

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, params?: Record<string, unknown>) =>
      params
        ? `${key}:${Object.entries(params)
            .map(([k, v]) => `${k}=${String(v)}`)
            .join(',')}`
        : key,
    i18n: { language: 'en' },
  }),
}));

import { StorageSlimmingCard } from './StorageSlimmingCard';
import { formatAutoSlimTime, formatStorageBytes } from './storageSlimmingFormat';

const GIB = 1024 ** 3;
const MIB = 1024 ** 2;
const PENDING_COMPACT_KEY = 'avibe:storage-slim:pending-compact-job';

function makeStatus(overrides: Partial<StorageSlimStatusResponse> = {}): StorageSlimStatusResponse {
  return {
    ok: true,
    state: 'reclaimable',
    db_bytes: Math.round(14.3 * GIB),
    wal_bytes: 8 * MIB,
    freelist_bytes: 0,
    auto_vacuum: 'NONE',
    reclaimable_bytes: Math.round(5.8 * GIB),
    estimated_after_bytes: Math.round(8.5 * GIB),
    active_percent: 59,
    disk_free_bytes: Math.round(39.0 * GIB),
    disk_required_bytes: Math.round(27.0 * GIB),
    disk_sufficient: true,
    disk_shortfall_bytes: 0,
    running_agents_count: 2,
    breakdown: [
      { id: 'thinking_signatures', bytes: Math.round(3.4 * GIB), count: 4820 },
      { id: 'compact_backfill', bytes: Math.round(1.8 * GIB), count: 1940 },
      { id: 'legacy_indexes', bytes: Math.round(0.6 * GIB), count: 3 },
    ],
    online_job: {
      status: 'idle',
      job_id: null,
      stage: null,
      batches_done: 0,
      batches_total: 0,
      percent: 0,
      freed_bytes: 0,
      started_at: null,
      finished_at: null,
      error: null,
    },
    compact_job: {
      status: 'idle',
      job_id: null,
      stage: null,
      before_bytes: null,
      after_bytes: null,
      freed_bytes: null,
      auto_vacuum_after: null,
      duration_seconds: null,
      finished_at: null,
      error: null,
    },
    auto_slim: {
      enabled: false,
      last_run_at: null,
      last_freed_bytes: null,
      last_status: null,
    },
    scanned_at: '2026-12-09T12:00:00Z',
    ...overrides,
  };
}

async function flushMicrotasks(): Promise<void> {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

beforeEach(() => {
  window.sessionStorage.clear();
  vi.clearAllMocks();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  window.sessionStorage.clear();
});

describe('storageSlimmingFormat', () => {
  it('formats byte counts cleanly for zero, MB, and GB scales', () => {
    expect(formatStorageBytes(0)).toBe('0 MB');
    expect(formatStorageBytes(null)).toBe('0 MB');
    expect(formatStorageBytes(42 * MIB)).toBe('42 MB');
    expect(formatStorageBytes(Math.round(14.3 * GIB))).toBe('14.3 GB');
    expect(formatStorageBytes(Math.round(5.8 * GIB))).toBe('5.8 GB');
  });

  it('returns structured today time for same-day timestamps and rejects invalid dates', () => {
    const now = new Date(2026, 11, 9, 15, 30, 0);
    const sameDay = new Date(2026, 11, 9, 3, 15, 0).toISOString();
    expect(formatAutoSlimTime(sameDay, 'zh-CN', now)).toEqual({ kind: 'today', time: '03:15' });
    expect(formatAutoSlimTime(sameDay, 'en-US', now)).toEqual({ kind: 'today', time: '03:15' });
    expect(formatAutoSlimTime('not-a-date', 'en-US', now)).toBeNull();
    expect(formatAutoSlimTime(null, 'en-US', now)).toBeNull();
  });
});

describe('StorageSlimmingCard', () => {
  it.each([403, 404])('degrades gracefully and renders nothing on HTTP %i', async (httpStatus) => {
    apiMocks.getStorageSlimStatus.mockRejectedValueOnce(new ApiError('denied', httpStatus, null));

    const { container } = render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(container.textContent).toBe('');
  });

  it('renders reclaimable breakdown and preserves post-completion refresh after online polling stops', async () => {
    vi.useFakeTimers();

    const initial = makeStatus();
    const runningJob = {
      ...initial.online_job,
      status: 'running' as const,
      job_id: 'online_1',
      stage: 'vault_audit_snapshots' as const,
      batches_done: 12,
      batches_total: 24,
      percent: 50,
      freed_bytes: Math.round(1.9 * GIB),
    };
    const cancellingJob = { ...runningJob, status: 'cancelling' as const };
    const completedStatus = makeStatus({
      online_job: {
        ...runningJob,
        status: 'completed',
        stage: 'completed',
        batches_done: 24,
        percent: 100,
        freed_bytes: Math.round(2.4 * GIB),
      },
    });
    const refreshedStatus = makeStatus({
      reclaimable_bytes: Math.round(3.1 * GIB),
    });
    let resolveRefresh!: (value: StorageSlimStatusResponse) => void;
    const deferredRefresh = new Promise<StorageSlimStatusResponse>((resolve) => {
      resolveRefresh = resolve;
    });

    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(makeStatus({ state: 'running-online', online_job: runningJob }))
      .mockResolvedValueOnce(completedStatus)
      .mockReturnValueOnce(deferredRefresh);
    apiMocks.startStorageSlimOnline.mockResolvedValueOnce({ ok: true, online_job: runningJob });
    apiMocks.cancelStorageSlimOnline.mockResolvedValueOnce({ ok: true, online_job: cancellingJob });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('14.3 GB')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.metrics.approxSize:size=5.8 GB')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.breakdown.items.thinking_signatures.label')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.breakdown.items.legacy_indexes.label:count=3')).toBeTruthy();

    // Same-tick double-click only triggers one start request
    const onlineBtn = screen.getByRole('button', { name: 'settings.storageSlim.actions.slimOnline' });
    fireEvent.click(onlineBtn);
    fireEvent.click(onlineBtn);
    await flushMicrotasks();

    expect(apiMocks.startStorageSlimOnline).toHaveBeenCalledTimes(1);
    expect(screen.getByText('settings.storageSlim.online.stages.vault_audit')).toBeTruthy();
    expect(screen.getByRole('progressbar', { name: 'settings.storageSlim.online.progressLabel' })).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.online.percent:percent=50')).toBeTruthy();

    // Advance 1.5s poll while still running
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    expect(apiMocks.getStorageSlimStatus).toHaveBeenCalledTimes(2);

    // Click cancel
    const cancelBtn = screen.getByRole('button', { name: 'settings.storageSlim.online.cancelButton' });
    fireEvent.click(cancelBtn);
    await flushMicrotasks();
    expect(apiMocks.cancelStorageSlimOnline).toHaveBeenCalledTimes(1);
    expect(
      (screen.getByRole('button', { name: 'settings.storageSlim.online.cancellingButton' }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);

    // Next 1.5s poll returns completed -> polling cleanup runs before refresh settles
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1500);
    });
    await flushMicrotasks();

    expect(apiMocks.getStorageSlimStatus).toHaveBeenLastCalledWith({ refresh: true, unanswered: 'fail' });
    expect(screen.getByText('settings.storageSlim.notices.onlineCompleted:freed=2.4 GB')).toBeTruthy();

    // Resolve the refresh AFTER polling cleanup has already run; UI must apply the refreshed metrics
    await act(async () => {
      resolveRefresh(refreshedStatus);
      await Promise.resolve();
    });
    expect(screen.getByText('settings.storageSlim.badgeReclaimable:size=3.1 GB')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.metrics.approxSize:size=3.1 GB')).toBeTruthy();
  });

  it('reconciles immediately when cancel returns a terminal cancelled status', async () => {
    const running = makeStatus({
      state: 'running-online',
      online_job: {
        status: 'running',
        job_id: 'online_2',
        stage: 'initializing',
        batches_done: 1,
        batches_total: 10,
        percent: 10,
        freed_bytes: 50 * MIB,
        started_at: '2026-12-09T12:00:00Z',
        finished_at: null,
        error: null,
      },
    });
    const refreshed = makeStatus();

    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(running)
      .mockResolvedValueOnce(refreshed);
    apiMocks.cancelStorageSlimOnline.mockResolvedValueOnce({
      ok: true,
      online_job: {
        ...running.online_job,
        status: 'cancelled',
        freed_bytes: 50 * MIB,
      },
    });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.online.stages.initializing')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.online.cancelButton' }));
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.notices.onlineCancelled:freed=50 MB')).toBeTruthy();
    expect(apiMocks.getStorageSlimStatus).toHaveBeenLastCalledWith({ refresh: true, unanswered: 'fail' });
  });

  it('disables offline compaction when disk space is low and handles null disk_free_bytes without showing 0 MB', async () => {
    apiMocks.getStorageSlimStatus.mockResolvedValueOnce(
      makeStatus({
        state: 'low-disk-blocked',
        disk_free_bytes: null,
        disk_sufficient: false,
        disk_shortfall_bytes: 0,
      }),
    );

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    const compactBtn = screen.getByRole('button', {
      name: 'settings.storageSlim.actions.compact',
    }) as HTMLButtonElement;
    const onlineBtn = screen.getByRole('button', {
      name: 'settings.storageSlim.actions.slimOnlineFallback',
    }) as HTMLButtonElement;

    expect(compactBtn.disabled).toBe(true);
    expect(onlineBtn.disabled).toBe(false);
    expect(screen.getByText('settings.storageSlim.metrics.diskUnknown')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.lowDisk.titleUnknown:required=27.0 GB')).toBeTruthy();
    expect(screen.queryByText('0 MB')).toBeNull();
  });

  it('opens compact confirmation, survives transient 503 during restart, and shows post-restart completion banner', async () => {
    vi.useFakeTimers();

    const initial = makeStatus();
    const afterCompact = makeStatus({
      state: 'healthy',
      db_bytes: Math.round(8.1 * GIB),
      auto_vacuum: 'INCREMENTAL',
      reclaimable_bytes: 0,
      estimated_after_bytes: Math.round(8.1 * GIB),
      active_percent: 100,
      breakdown: [],
      compact_job: {
        status: 'succeeded',
        job_id: 'compact_42',
        stage: 'done',
        before_bytes: Math.round(14.3 * GIB),
        after_bytes: Math.round(8.1 * GIB),
        freed_bytes: Math.round(6.2 * GIB),
        auto_vacuum_after: 'INCREMENTAL',
        duration_seconds: 94,
        finished_at: '2026-12-09T12:05:00Z',
        error: null,
      },
      auto_slim: {
        enabled: true,
        last_run_at: '2026-12-09T03:15:00Z',
        last_freed_bytes: 42 * MIB,
        last_status: 'ok',
      },
    });

    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockRejectedValueOnce(new ApiError('Service Unavailable', 503, null))
      .mockResolvedValueOnce(afterCompact);
    apiMocks.startStorageSlimCompact.mockResolvedValueOnce({
      ok: true,
      compact_job: {
        ...initial.compact_job,
        status: 'scheduled',
        job_id: 'compact_42',
        stage: 'scheduled',
      },
    });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    // Open confirmation dialog
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    expect(screen.getByText('settings.storageSlim.confirm.safetyTitle')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.confirm.restartDetailWithAgents:count=2')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.confirm.switchTitle')).toBeTruthy();

    // Confirm compact & restart
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();

    expect(apiMocks.startStorageSlimCompact).toHaveBeenCalledTimes(1);
    const saved = JSON.parse(window.sessionStorage.getItem(PENDING_COMPACT_KEY) ?? 'null');
    expect(saved).toMatchObject({ jobId: 'compact_42' });
    expect(typeof saved.startedAt).toBe('number');
    expect(screen.getByText('settings.storageSlim.badgeCompacting')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.compacting.stages.stopping')).toBeTruthy();

    // First reconnect poll hits 503 -> silently keeps compacting state
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    await flushMicrotasks();
    expect(screen.getByText('settings.storageSlim.badgeCompacting')).toBeTruthy();

    // Second reconnect poll succeeds -> shows healthy card + dismissible completion banner
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(screen.getByText('settings.storageSlim.badgeHealthy')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.notices.compactSucceededTitle:freed=6.2 GB')).toBeTruthy();

    // Dismiss completion banner
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.notices.dismiss' }));
    expect(screen.queryByText('settings.storageSlim.notices.compactSucceededTitle:freed=6.2 GB')).toBeNull();
  });

  it('bounds reconnect polling with a 5-minute timeout escape hatch and stops on 403', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T12:00:00Z'));

    const initial = makeStatus();
    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockRejectedValue(new ApiError('Service Unavailable', 503, null));
    apiMocks.startStorageSlimCompact.mockResolvedValueOnce({
      ok: true,
      compact_job: {
        ...initial.compact_job,
        status: 'scheduled',
        job_id: 'compact_timeout',
        stage: 'running',
      },
    });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();

    // Advance past the 5-minute reconnect timeout
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60 * 1000 + 3000);
    });
    await flushMicrotasks();

    expect(screen.getByRole('button', { name: 'settings.storageSlim.compacting.retryButton' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'settings.storageSlim.compacting.dismissButton' })).toBeTruthy();

    // Clicking Retry resumes polling; a 403 stops polling and hides the card cleanly
    apiMocks.getStorageSlimStatus.mockRejectedValueOnce(new ApiError('Forbidden', 403, null));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.compacting.retryButton' }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(screen.queryByText('settings.storageSlim.title')).toBeNull();
  });

  it('enforces the 5-minute reconnect deadline even while a fetch remains pending', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T12:00:00Z'));

    const initial = makeStatus();
    let capturedSignal: AbortSignal | undefined;
    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockImplementationOnce((opts) => {
        capturedSignal = opts?.signal;
        return new Promise<StorageSlimStatusResponse>(() => {
          // Never settles: simulates a hung socket during restart
        });
      });
    apiMocks.startStorageSlimCompact.mockResolvedValueOnce({
      ok: true,
      compact_job: {
        ...initial.compact_job,
        status: 'scheduled',
        job_id: 'compact_hung_fetch',
        stage: 'running',
      },
    });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();

    // Advance 3s to kick off the hung reconnect fetch
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    expect(capturedSignal?.aborted).toBe(false);

    // Advance to the 5-minute deadline: timer must abort the hung request and show Retry/Dismiss
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60 * 1000);
    });
    await flushMicrotasks();

    expect(capturedSignal?.aborted).toBe(true);
    expect(screen.getByRole('button', { name: 'settings.storageSlim.compacting.retryButton' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'settings.storageSlim.compacting.dismissButton' })).toBeTruthy();
  });

  it('expires stale pending compact entries older than 30 minutes on mount', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T12:40:00Z'));
    window.sessionStorage.setItem(
      PENDING_COMPACT_KEY,
      JSON.stringify({ jobId: 'stale_job', startedAt: Date.now() - 31 * 60 * 1000 }),
    );
    apiMocks.getStorageSlimStatus.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const { container } = render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(container.textContent).toBe('');
  });

  it('hides cleanly on Dismiss after same-session reconnect timeout when server stays unreachable', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T12:00:00Z'));

    const initial = makeStatus();
    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockRejectedValue(new ApiError('Service Unavailable', 503, null));
    apiMocks.startStorageSlimCompact.mockResolvedValueOnce({
      ok: true,
      compact_job: {
        ...initial.compact_job,
        status: 'scheduled',
        job_id: 'compact_dismiss_same',
        stage: 'running',
      },
    });

    const { container } = render(<StorageSlimmingCard />);
    await flushMicrotasks();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(5 * 60 * 1000 + 3000);
    });
    await flushMicrotasks();

    const callsBeforeDismiss = apiMocks.getStorageSlimStatus.mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.compacting.dismissButton' }));
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(container.textContent).toBe('');
    expect(apiMocks.getStorageSlimStatus).toHaveBeenCalledTimes(callsBeforeDismiss + 1);

    // Ensure no further reconnect polling restarts after Dismiss
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(apiMocks.getStorageSlimStatus).toHaveBeenCalledTimes(callsBeforeDismiss + 1);
  });

  it('hides cleanly on Dismiss after post-reload reconnect timeout when server stays unreachable', async () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-09T12:10:00Z'));
    window.sessionStorage.setItem(
      PENDING_COMPACT_KEY,
      JSON.stringify({ jobId: 'compact_dismiss_reload', startedAt: Date.now() - 6 * 60 * 1000 }),
    );
    apiMocks.getStorageSlimStatus.mockRejectedValue(new TypeError('Failed to fetch'));

    const { container } = render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByRole('button', { name: 'settings.storageSlim.compacting.dismissButton' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.compacting.dismissButton' }));
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(container.textContent).toBe('');

    // Ensure it never freezes on a fallback spinner or resumes polling
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10_000);
    });
    expect(apiMocks.getStorageSlimStatus).toHaveBeenCalledTimes(2);
  });

  it('gates legacy-only copy on auto_vacuum=NONE and omits fake bar when reclaimable_bytes is 0', async () => {
    const incremental = makeStatus({
      auto_vacuum: 'INCREMENTAL',
      reclaimable_bytes: 0,
      breakdown: [],
    });
    apiMocks.getStorageSlimStatus.mockResolvedValueOnce(incremental);

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.descriptionIncrementalReclaimable')).toBeTruthy();
    expect(screen.queryByRole('img', { name: 'settings.storageSlim.composition.ariaLabel' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    expect(screen.queryByText('settings.storageSlim.confirm.switchTitle')).toBeNull();
    expect(screen.getByText('settings.storageSlim.confirm.descriptionIncrementalNoReclaimable')).toBeTruthy();
  });

  it('surfaces 409 conflicts (restart_refused and unknown-disk insufficient_disk_space) and refreshes status', async () => {
    const initial = makeStatus();
    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(initial)
      .mockResolvedValueOnce(initial);
    apiMocks.startStorageSlimCompact
      .mockResolvedValueOnce({
        ok: false,
        code: 'restart_refused',
        error: 'cannot restart',
      })
      .mockResolvedValueOnce({
        ok: false,
        code: 'insufficient_disk_space',
        disk_free_bytes: null,
        disk_required_bytes: Math.round(27.0 * GIB),
      });

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();
    expect(screen.getByText('settings.storageSlim.notices.errorRestartRefused')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.actions.compact' }));
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.confirm.submit' }));
    await flushMicrotasks();
    expect(screen.getByText('settings.storageSlim.notices.errorInsufficientDiskUnknown:required=27.0 GB')).toBeTruthy();
    expect(apiMocks.getStorageSlimStatus).toHaveBeenLastCalledWith({ refresh: true, unanswered: 'fail' });
  });

  it('recovers from page reload mid-restart and shows non-fatal warning when compact failed', async () => {
    vi.useFakeTimers();
    window.sessionStorage.setItem(
      PENDING_COMPACT_KEY,
      JSON.stringify({ jobId: 'compact_99', startedAt: Date.now() }),
    );

    const failedAfterRestart = makeStatus({
      compact_job: {
        status: 'failed',
        job_id: 'compact_99',
        stage: 'failed',
        before_bytes: Math.round(14.3 * GIB),
        after_bytes: null,
        freed_bytes: null,
        auto_vacuum_after: null,
        duration_seconds: 12,
        finished_at: '2026-12-09T12:06:00Z',
        error: 'disk full',
      },
    });

    apiMocks.getStorageSlimStatus
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce(failedAfterRestart);

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.badgeCompacting')).toBeTruthy();

    await act(async () => {
      await vi.advanceTimersByTimeAsync(3000);
    });
    await flushMicrotasks();

    expect(window.sessionStorage.getItem(PENDING_COMPACT_KEY)).toBeNull();
    expect(screen.getByText('settings.storageSlim.notices.compactFailedTitle')).toBeTruthy();
    expect(screen.getByText('settings.storageSlim.notices.compactFailedDetail:error=disk full')).toBeTruthy();
  });

  it('uses compactSucceededSimple without redundant before/after when freed_bytes is 0', async () => {
    vi.useFakeTimers();
    window.sessionStorage.setItem(
      PENDING_COMPACT_KEY,
      JSON.stringify({ jobId: 'compact_zero', startedAt: Date.now() }),
    );
    const sameBytes = Math.round(8.1 * GIB);
    apiMocks.getStorageSlimStatus.mockResolvedValueOnce(
      makeStatus({
        state: 'healthy',
        db_bytes: sameBytes,
        auto_vacuum: 'INCREMENTAL',
        reclaimable_bytes: 0,
        breakdown: [],
        compact_job: {
          status: 'succeeded',
          job_id: 'compact_zero',
          stage: 'done',
          before_bytes: sameBytes,
          after_bytes: sameBytes,
          freed_bytes: 0,
          auto_vacuum_after: 'INCREMENTAL',
          duration_seconds: 18,
          finished_at: '2026-12-09T12:06:00Z',
          error: null,
        },
      }),
    );

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.notices.compactSucceededSimple')).toBeTruthy();
    expect(screen.queryByText(/compactSucceededDetail/)).toBeNull();
  });

  it('supports manual rescan from healthy state', async () => {
    const healthy = makeStatus({
      state: 'healthy',
      db_bytes: Math.round(8.1 * GIB),
      auto_vacuum: 'INCREMENTAL',
      reclaimable_bytes: 0,
      estimated_after_bytes: Math.round(8.1 * GIB),
      active_percent: 100,
      breakdown: [],
      auto_slim: {
        enabled: true,
        last_run_at: new Date().toISOString(),
        last_freed_bytes: 42 * MIB,
        last_status: 'ok',
      },
    });

    apiMocks.getStorageSlimStatus
      .mockResolvedValueOnce(healthy)
      .mockResolvedValueOnce(healthy);

    render(<StorageSlimmingCard />);
    await flushMicrotasks();

    expect(screen.getByText('settings.storageSlim.badgeHealthy')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'settings.storageSlim.healthy.rescanButton' }));
    await flushMicrotasks();

    expect(apiMocks.getStorageSlimStatus).toHaveBeenLastCalledWith({ refresh: true, unanswered: 'fail' });
  });
});
