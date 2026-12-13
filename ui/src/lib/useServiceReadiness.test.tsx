/* @vitest-environment jsdom */

import { act, cleanup, renderHook } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import en from '../i18n/en.json';
import zh from '../i18n/zh.json';
import {
  probeServiceReadiness,
  SERVICE_READINESS_FAST_POLL_MS,
  SERVICE_READINESS_IDLE_POLL_MS,
  useServiceReadiness,
} from './useServiceReadiness';

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json' },
  });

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

describe('probeServiceReadiness', () => {
  it('returns migrating from auth-exempt GET /health phase=database_migrating without requiring /ready', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok', phase: 'database_migrating' }, 200);
      if (url === '/ready') return jsonResponse({ error: 'unauthorized' }, 401);
      return jsonResponse({ error: 'unauthorized' }, 401);
    });

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
    expect(result.state).toBe('migrating');
    expect(result.migrating).toBe(true);
    expect(result.step).toBeNull();
    expect(result.elapsedSeconds).toBeNull();
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock).toHaveBeenCalledWith('/health', expect.objectContaining({ cache: 'no-store' }));
  });

  it('reads migrating and optional step/elapsed_seconds from GET /ready when /health has no phase', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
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

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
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
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') {
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: false, code: 'database_migrating' }, 503);
      }
      return jsonResponse({ state: 'starting' }, 200);
    });

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
    expect(result.state).toBe('migrating');
    expect(result.migrating).toBe(true);
    expect(result.step).toBeNull();
    expect(result.elapsedSeconds).toBeNull();
  });

  it('falls back to GET /status state=starting when /ready is unavailable', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') return new Response('Not Found', { status: 404 });
      if (url === '/status') return jsonResponse({ state: 'starting', running: false }, 200);
      return new Response('', { status: 404 });
    });

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
    expect(result.state).toBe('migrating');
    expect(result.migrating).toBe(true);
  });

  it('classifies service_starting as restarting (not migrating)', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/health') return jsonResponse({ status: 'ok' }, 200);
      if (url === '/ready') {
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: false, code: 'service_starting' }, 503);
      }
      return jsonResponse({ state: 'starting' }, 200);
    });

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
    expect(result.state).toBe('restarting');
    expect(result.migrating).toBe(false);
  });

  it('classifies network failures across all probes as unreachable', async () => {
    const fetchMock = vi.fn(async () => {
      throw new TypeError('Failed to fetch');
    });

    const result = await probeServiceReadiness({ fetchImpl: fetchMock as unknown as typeof fetch });
    expect(result.state).toBe('unreachable');
    expect(result.migrating).toBe(false);
  });
});

describe('useServiceReadiness hook states and fast polling', () => {
  it('reports ready, migrating, restarting, and unreachable states and keeps fast 2 s polling past 45 s until ready', async () => {
    vi.useFakeTimers();
    let mode: 'migrating' | 'restarting' | 'unreachable' | 'ready' = 'migrating';
    let ticks = 0;

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === '/health') {
        ticks += 1;
        if (mode === 'unreachable') throw new TypeError('Failed to fetch');
        if (mode === 'migrating') return jsonResponse({ status: 'ok', phase: 'database_migrating' }, 200);
        return jsonResponse({ status: 'ok' }, 200);
      }
      if (url === '/ready') {
        if (mode === 'unreachable') throw new TypeError('Failed to fetch');
        if (mode === 'restarting') return jsonResponse({ ready: false, code: 'service_starting' }, 503);
        return jsonResponse({ schema_version: 1, product: 'avibe', ready: true }, 200);
      }
      if (mode === 'unreachable') throw new TypeError('Failed to fetch');
      return jsonResponse({ state: mode === 'ready' ? 'running' : 'restarting' }, 200);
    });

    const { result } = renderHook(() =>
      useServiceReadiness({ standalone: true, fetchImpl: fetchMock as unknown as typeof fetch }),
    );
    await flushMicrotasks();
    expect(result.current.state).toBe('migrating');
    expect(result.current.migrating).toBe(true);
    expect(ticks).toBe(1);

    // Keeps polling every 2 s well past the old 45 s window (60 s = 30 polls).
    await act(async () => {
      await vi.advanceTimersByTimeAsync(60_000);
    });
    expect(ticks).toBeGreaterThanOrEqual(30);
    expect(result.current.state).toBe('migrating');

    // Transitions to restarting -> still fast-polls every 2 s and migrating becomes false.
    mode = 'restarting';
    const ticksBeforeRestart = ticks;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('restarting');
    expect(result.current.migrating).toBe(false);
    expect(ticks).toBe(ticksBeforeRestart + 1);

    // Transitions to unreachable -> still fast-polls every 2 s and migrating is false.
    mode = 'unreachable';
    const ticksBeforeUnreachable = ticks;
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('unreachable');
    expect(result.current.migrating).toBe(false);
    expect(ticks).toBe(ticksBeforeUnreachable + 1);

    // Transitions to ready -> drops back to idle 30 s cadence.
    mode = 'ready';
    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_FAST_POLL_MS);
    });
    expect(result.current.state).toBe('ready');
    expect(result.current.migrating).toBe(false);
    const ticksAtReady = ticks;

    await act(async () => {
      await vi.advanceTimersByTimeAsync(SERVICE_READINESS_IDLE_POLL_MS - 1_000);
    });
    expect(ticks).toBe(ticksAtReady);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_000);
    });
    expect(ticks).toBe(ticksAtReady + 1);
  });
});
