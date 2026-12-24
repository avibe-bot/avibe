/* @vitest-environment jsdom */

import type { ReactNode } from 'react';
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { VersionInfo } from '../../context/ApiContext';
import {
  MIGRATING_SERVICE_READINESS,
  READY_SERVICE_READINESS,
  ServiceReadinessContext,
} from '../../lib/useServiceReadiness';
import { RECONNECT_LIMIT_MS, SILENCE_LIMIT_MS, useFollowInstall } from './useFollowInstall';

const api = vi.hoisted(() => ({ getVersion: vi.fn() }));
vi.mock('../../context/ApiContext', () => ({
  useApi: () => api,
}));

const managedInstallInfo: VersionInfo = {
  current: '3.2.10',
  latest: '3.2.11',
  has_update: true,
  error: null,
  managed_by: 'desktop',
  install: {
    phase: 'restarting',
    target: '3.2.11',
    started_at: '2026-12-14T00:00:00Z',
  },
};

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('useFollowInstall reconnect timeout pausing during database migration', () => {
  it('pauses the 120 s reconnect timeout while migrating and resumes it when migration ends', async () => {
    vi.useFakeTimers();
    api.getVersion.mockRejectedValue(new TypeError('Failed to fetch'));
    const onRead = vi.fn();
    let currentReadiness = READY_SERVICE_READINESS;

    const { result, rerender } = renderHook(
      () => useFollowInstall(managedInstallInfo, onRead, true),
      {
        wrapper: ({ children }) => (
          <ServiceReadinessContext.Provider value={currentReadiness}>
            {children}
          </ServiceReadinessContext.Provider>
        ),
      },
    );

    // First poll at 3 s fails and starts the 120 s reconnect window.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_000);
    });
    expect(result.current.disconnected).toBe(true);
    expect(result.current.timedOut).toBe(false);

    // 30 s of ordinary outage elapses (90 s left on the reconnect budget), then migration starts.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000);
    });
    currentReadiness = MIGRATING_SERVICE_READINESS;
    rerender();

    // Spend 180 s (well past 120 s) in database migration: must NOT time out.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(180_000);
    });
    expect(result.current.timedOut).toBe(false);
    expect(result.current.running).toBe(true);

    // Migration ends while still unreachable: remaining 90 s resumes.
    currentReadiness = READY_SERVICE_READINESS;
    rerender();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(89_000);
    });
    expect(result.current.timedOut).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(result.current.timedOut).toBe(true);
  });

  it('still times out at 120 s when not migrating', async () => {
    vi.useFakeTimers();
    api.getVersion.mockRejectedValue(new TypeError('Failed to fetch'));
    const onRead = vi.fn();

    const { result } = renderHook(
      () => useFollowInstall(managedInstallInfo, onRead, true),
      {
        wrapper: ({ children }) => (
          <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
            {children}
          </ServiceReadinessContext.Provider>
        ),
      },
    );

    // First poll fails at 3 s, arming the 120 s reconnect timeout.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3_000 + RECONNECT_LIMIT_MS - 1_000);
    });
    expect(result.current.timedOut).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(result.current.timedOut).toBe(true);
  });

  it('stops following a standalone Runtime after 30 minutes without an answer, and resets on a good answer', async () => {
    vi.useFakeTimers();
    const standaloneInstallInfo: VersionInfo = {
      current: '3.2.12',
      latest: '3.2.13',
      has_update: true,
      error: null,
      install: {
        phase: 'installing',
        target: '3.2.13',
        started_at: '2026-12-23T04:00:00Z',
      },
    };
    const onRead = vi.fn();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <ServiceReadinessContext.Provider value={READY_SERVICE_READINESS}>
        {children}
      </ServiceReadinessContext.Provider>
    );

    // Silent for 30 minutes -> stops following at 30m00s.
    api.getVersion.mockRejectedValue(new TypeError('Failed to fetch'));
    const first = renderHook(() => useFollowInstall(standaloneInstallInfo, onRead, true), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(SILENCE_LIMIT_MS - 1_000); });
    expect(first.result.current.running).toBe(true);
    expect(first.result.current.timedOut).toBe(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(first.result.current.running).toBe(false);
    expect(first.result.current.timedOut).toBe(true);
    first.unmount();

    // One good answer at 20 minutes -> 30 minutes begin anew (50 minutes total).
    const t0 = Date.now();
    let answered = false;
    api.getVersion.mockImplementation(() => {
      if (!answered && Date.now() >= t0 + 20 * 60_000) {
        answered = true;
        return Promise.resolve(standaloneInstallInfo);
      }
      return Promise.reject(new TypeError('Failed to fetch'));
    });
    const second = renderHook(() => useFollowInstall(standaloneInstallInfo, onRead, true), { wrapper });
    await act(async () => { await vi.advanceTimersByTimeAsync(20 * 60_000 + SILENCE_LIMIT_MS - 1_000); });
    expect(answered).toBe(true);
    expect(second.result.current.running).toBe(true);
    expect(second.result.current.timedOut).toBe(false);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(second.result.current.running).toBe(false);
    expect(second.result.current.timedOut).toBe(true);
  });
});
