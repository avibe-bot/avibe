/* @vitest-environment jsdom */

import type { ReactNode } from 'react';
import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { StatusProvider } from '../context/StatusProvider';
import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import {
  deriveReadinessFromStatus,
  isServiceMigratingNow,
  MIGRATING_CEILING_MS,
  MIGRATING_SERVICE_READINESS,
  NON_MIGRATING_FAST_POLL_WINDOW_MS,
  probeServiceReadiness,
  resolveServiceDisplayState,
  RESTARTING_SERVICE_READINESS,
  SERVICE_READINESS_FAST_POLL_MS,
  SERVICE_READINESS_IDLE_POLL_MS,
  STOPPED_SERVICE_READINESS,
  UNREACHABLE_SERVICE_READINESS,
  useServiceReadiness,
} from './useServiceReadiness';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

const withStatusProvider = ({ children }: { children: ReactNode }) => (
  <StatusProvider>{children}</StatusProvider>
);

async function flushMicrotasks() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
    await Promise.resolve();
  });
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe('shared database_migrating copy contract', () => {
  it('defines the Web migrating copy in common.databaseMigrating without altering Desktop copy', () => {
    expect(en.common.databaseMigrating).toBe(
      'This instance is updating its database. It may take a few minutes and will open by itself when done.',
    );
    expect(zh.common.databaseMigrating).toBe('实例正在更新数据库，可能需要几分钟，好了会自动打开。');
    expect(en.desktopBootstrap.notices.database_migrating).toBe(
      'Updating the database. This can take a few minutes. Please keep Avibe open.',
    );
    expect(zh.desktopBootstrap.notices.database_migrating).toBe(
      '正在更新数据库，可能需要几分钟。请先不要关闭 Avibe。',
    );
  });
});

describe('resolveServiceDisplayState and deriveReadinessFromStatus', () => {
  it('lets migrating readiness override a stale cached running status', () => {
    expect(resolveServiceDisplayState({ state: 'running' }, MIGRATING_SERVICE_READINESS)).toEqual({
      isRunning: false,
      isMigrating: true,
      isStarting: true,
      isOffline: false,
    });
  });

  it('never maps plain /status state=starting to migrating', () => {
    expect(deriveReadinessFromStatus({ state: 'starting' })).toEqual(RESTARTING_SERVICE_READINESS);
    expect(deriveReadinessFromStatus({ state: 'starting' }).migrating).toBe(false);
  });

  it('ignores stale cached starting/restarting/running status when readiness is unreachable or stopped', () => {
    for (const staleState of ['starting', 'restarting', 'running'] as const) {
      expect(resolveServiceDisplayState({ state: staleState }, UNREACHABLE_SERVICE_READINESS)).toEqual({
        isRunning: false,
        isMigrating: false,
        isStarting: false,
        isOffline: true,
      });
      // Its page server answers, and has no word of a running service.
      expect(resolveServiceDisplayState({ state: staleState }, { ...UNREACHABLE_SERVICE_READINESS, healthOk: true }).isOffline).toBe(false);
      expect(resolveServiceDisplayState({ state: staleState }, STOPPED_SERVICE_READINESS)).toEqual({
        isRunning: false,
        isMigrating: false,
        isStarting: false,
        isOffline: false,
      });
    }
  });
});

describe('probeServiceReadiness', () => {
  it('returns migrating from auth-exempt GET /health phase=database_migrating without requiring /ready', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok', phase: 'database_migrating' }, 200);
      if (url === '/ready') return jsonResponse({ error: 'unauthorized' }, 401);
      return jsonResponse({ error: 'unauthorized' }, 401);
    });

    const result = await probeServiceReadiness();
    expect(result.state).toBe('migrating');
    expect(result.migrating).toBe(true);
    expect(result.step).toBeNull();
    expect(result.elapsedSeconds).toBeNull();
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy).toHaveBeenCalledWith('/health', expect.objectContaining({ cache: 'no-store' }));
  });

  it('reads migrating and optional step/elapsed_seconds from GET /ready when /health has no phase', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') {
        return jsonResponse(
          {
            schema_version: 1,
            product: 'avibe',
            ready: false,
            code: 'database_migrating',
            step: '0115_messages_unread_scope',
            elapsed_seconds: 42,
          },
          503,
        );
      }
      return jsonResponse({ state: 'starting' }, 200);
    });

    const result = await probeServiceReadiness();
    expect(result).toEqual({
      state: 'migrating',
      migrating: true,
      step: '0115_messages_unread_scope',
      elapsedSeconds: 42,
      readyCode: 'database_migrating',
      healthOk: true,
    });
  });

  it('tolerates absent step and elapsed_seconds on GET /ready database_migrating', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') {
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: false, code: 'database_migrating' }, 503);
      }
      return jsonResponse({ state: 'starting' }, 200);
    });

    const result = await probeServiceReadiness();
    expect(result.state).toBe('migrating');
    expect(result.migrating).toBe(true);
    expect(result.step).toBeNull();
    expect(result.elapsedSeconds).toBeNull();
  });

  it('falls back to restarting (never migrating) on GET /status state=starting when /ready is unavailable', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') return new Response('Not Found', { status: 404 });
      if (url === '/status') return jsonResponse({ state: 'starting', running: false }, 200);
      return new Response('', { status: 404 });
    });

    const result = await probeServiceReadiness();
    expect(result.state).toBe('restarting');
    expect(result.migrating).toBe(false);
  });

  it('classifies service_starting as restarting (not migrating)', async () => {
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') {
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: false, code: 'service_starting' }, 503);
      }
      return jsonResponse({ state: 'starting' }, 200);
    });

    const result = await probeServiceReadiness();
    expect(result.state).toBe('restarting');
    expect(result.migrating).toBe(false);
  });

  it('classifies network failures across all probes as unreachable', async () => {
    vi.spyOn(globalThis, 'fetch').mockRejectedValue(new TypeError('Failed to fetch'));

    const result = await probeServiceReadiness();
    expect(result.state).toBe('unreachable');
    expect(result.migrating).toBe(false);
  });
});

describe('useServiceReadiness through StatusProvider polling', () => {
  it('reports ready, migrating, restarting, and unreachable states and keeps fast 2 s polling past 45 s until ready', async () => {
    vi.useFakeTimers();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    let mode: 'migrating' | 'restarting' | 'unreachable' | 'ready' = 'migrating';
    let statusPolls = 0;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/status') {
        statusPolls += 1;
        if (mode === 'unreachable') throw new TypeError('Failed to fetch');
        if (mode === 'ready') return jsonResponse({ state: 'running' }, 200);
        if (mode === 'migrating') return jsonResponse({ state: 'starting' }, 200);
        return jsonResponse({ state: 'restarting' }, 200);
      }
      if (url === '/health') {
        if (mode === 'unreachable') throw new TypeError('Failed to fetch');
        if (mode === 'migrating') return jsonResponse({ status: 'ok', phase: 'database_migrating' }, 200);
        return jsonResponse({ status: 'ok' }, 200);
      }
      if (url === '/ready') {
        if (mode === 'unreachable') throw new TypeError('Failed to fetch');
        if (mode === 'restarting') return jsonResponse({ ready: false, code: 'service_starting' }, 503);
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: true }, 200);
      }
      return new Response('', { status: 404 });
    });

    const { result } = renderHook(() => useServiceReadiness(), { wrapper: withStatusProvider });
    await flushMicrotasks();
    expect(result.current.state).toBe('migrating');
    expect(result.current.migrating).toBe(true);
    expect(statusPolls).toBe(1);

    // Keeps polling every 2 s well past the old 45 s window (60 s = 30 polls).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(statusPolls).toBeGreaterThanOrEqual(30);
    expect(result.current.state).toBe('migrating');

    // Transitions to restarting -> still fast-polls every 2 s and migrating becomes false.
    mode = 'restarting';
    const pollsBeforeRestart = statusPolls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('restarting');
    expect(result.current.migrating).toBe(false);
    expect(statusPolls).toBe(pollsBeforeRestart + 1);

    // Transitions to unreachable -> still fast-polls every 2 s and migrating is false.
    mode = 'unreachable';
    const pollsBeforeUnreachable = statusPolls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('unreachable');
    expect(result.current.migrating).toBe(false);
    expect(statusPolls).toBe(pollsBeforeUnreachable + 1);

    // Transitions to ready -> drops back to idle 30 s cadence.
    mode = 'ready';
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('ready');
    expect(result.current.migrating).toBe(false);
    const pollsAtReady = statusPolls;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_IDLE_POLL_MS - 1_000);
    });
    expect(statusPolls).toBe(pollsAtReady);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(statusPolls).toBe(pollsAtReady + 1);
  });

  it('stops reporting migrating and drops to 30 s idle polling after the 30-minute ceiling', async () => {
    vi.useFakeTimers();
    let statusPolls = 0;
    let hung = true;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/status') {
        statusPolls += 1;
        return jsonResponse({ state: hung ? 'starting' : 'running' }, 200);
      }
      if (url === '/health') {
        return jsonResponse(hung ? { status: 'ok', phase: 'database_migrating' } : { status: 'ok' }, 200);
      }
      if (url === '/ready') {
        return hung
          ? jsonResponse({ schema_version: 1, product: 'avibe', ready: false, code: 'database_migrating' }, 503)
          : jsonResponse({ schema_version: 1, product: 'avibe', ready: true }, 200);
      }
      return new Response('', { status: 404 });
    });

    const { result, unmount } = renderHook(() => useServiceReadiness(), { wrapper: withStatusProvider });
    await flushMicrotasks();
    expect(result.current.migrating).toBe(true);
    expect(isServiceMigratingNow()).toBe(true);

    // Just before 30 min: still migrating and polling fast.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(MIGRATING_CEILING_MS - SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.migrating).toBe(true);
    expect(isServiceMigratingNow()).toBe(true);

    // At 30 min: stops reporting migrating and drops back to 30 s idle polling.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.migrating).toBe(false);
    expect(result.current.state).toBe('unreachable');
    expect(isServiceMigratingNow()).toBe(false);

    const pollsAtCeiling = statusPolls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_IDLE_POLL_MS - 1_000);
    });
    expect(statusPolls).toBe(pollsAtCeiling);

    // When the backend finally recovers on the 30 s poll, readiness returns to ready.
    hung = false;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(statusPolls).toBe(pollsAtCeiling + 1);
    expect(result.current.state).toBe('ready');
    expect(result.current.migrating).toBe(false);
    unmount();
    expect(isServiceMigratingNow()).toBe(false);
  });

  it('bounds fast 2 s polling for unreachable instances to 3 minutes, then falls back to 30 s idle polling', async () => {
    vi.useFakeTimers();
    vi.spyOn(console, 'error').mockImplementation(() => {});
    let statusPolls = 0;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      if (String(input) === '/status') statusPolls += 1;
      throw new TypeError('Failed to fetch');
    });

    const { result } = renderHook(() => useServiceReadiness(), { wrapper: withStatusProvider });
    await flushMicrotasks();
    expect(result.current.state).toBe('unreachable');

    // Fast-polls through the 3-minute window.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(NON_MIGRATING_FAST_POLL_WINDOW_MS);
    });
    const pollsAtWindowEnd = statusPolls;
    expect(pollsAtWindowEnd).toBeGreaterThanOrEqual(NON_MIGRATING_FAST_POLL_WINDOW_MS / SERVICE_READINESS_FAST_POLL_MS);

    // Past the window: drops to 30 s idle polling instead of 2 s forever.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_IDLE_POLL_MS - 1_000);
    });
    expect(statusPolls).toBe(pollsAtWindowEnd);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(statusPolls).toBe(pollsAtWindowEnd + 1);
  });

  it('demotes a stuck non-migrating restarting state to unreachable after 3 minutes so Start recovers', async () => {
    vi.useFakeTimers();
    let statusPolls = 0;

    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = String(input);
      if (url === '/status') {
        statusPolls += 1;
        return jsonResponse({ state: 'restarting' }, 200);
      }
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') return jsonResponse({ ready: false, code: 'service_unavailable' }, 503);
      return new Response('', { status: 404 });
    });

    const { result } = renderHook(() => useServiceReadiness(), { wrapper: withStatusProvider });
    await flushMicrotasks();
    expect(result.current.state).toBe('restarting');
    expect(result.current.migrating).toBe(false);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(NON_MIGRATING_FAST_POLL_WINDOW_MS);
    });
    expect(result.current.state).toBe('unreachable');
    expect(result.current.migrating).toBe(false);
    // Its page server still answers: not offline.
    expect(resolveServiceDisplayState({ state: 'restarting' }, result.current).isOffline).toBe(false);

    const pollsAtCap = statusPolls;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_IDLE_POLL_MS - 1_000);
    });
    expect(statusPolls).toBe(pollsAtCap);
  });
});
