/* @vitest-environment jsdom */

import React from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());
const createWorkbenchEventSource = vi.hoisted(() => vi.fn());

vi.mock('./apiFetch', async (importOriginal) => ({
  ...await importOriginal<typeof import('./apiFetch')>(),
  apiFetch,
}));
vi.mock('../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('./workbenchEventSource', () => ({
  createWorkbenchEventSource,
}));

import { ApiProvider, useApi } from '../context/ApiContext';
import { VersionBadge } from '../components/VersionBadge';
import i18n from '../i18n';
import { appLanguageFor } from '../i18n/options';
import { createWorkbenchEventsController } from './apiClient/workbenchEvents';
import type { ApiTransport } from './apiClient/transport';
import {
  BACKOFF_DELAYS_MS,
  beginBrowserVersionRead,
  forgetDeviceLinkAttempts,
  getDeviceChannelRestartHint,
  observeBrowserVersionRestartHint,
  setDeviceChannelRestartHint,
} from './deviceLinkState';
import { hasNativeDeviceLinkV1 } from './native';
import { useDeviceChannelRestartHint } from './useDeviceChannelVersion';

const RESTART_HINT = {
  en: 'Restart Avibe once to use phone features.',
  zh: '重启一次 Avibe，手机功能就能用了。',
};

const LOW_SPACE_HINT = {
  en: 'Not enough disk space for phone features. Free up space, then restart Avibe once.',
  zh: '磁盘空间不足，手机功能暂时不可用。腾出空间后重启一次 Avibe。',
};

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  });
}

function versionCalls(): unknown[][] {
  return apiFetch.mock.calls.filter(([path]) => path === '/api/version');
}

function setDocumentVisibility(state: 'visible' | 'hidden'): void {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
}

function NoticeProbe({ language }: { language: 'en' | 'zh' }) {
  const hint = useDeviceChannelRestartHint();
  if (!hint) return null;
  return <div role="alert">{hint[appLanguageFor(language)]}</div>;
}

class FakeEventSource {
  static OPEN = 1;
  readyState = FakeEventSource.OPEN;
  onerror: ((ev: Event) => void) | null = null;
  private listeners = new Map<string, Set<(ev: MessageEvent) => void>>();

  addEventListener(type: string, cb: (ev: MessageEvent) => void): void {
    let set = this.listeners.get(type);
    if (!set) {
      set = new Set();
      this.listeners.set(type, set);
    }
    set.add(cb);
  }

  removeEventListener(type: string, cb: (ev: MessageEvent) => void): void {
    this.listeners.get(type)?.delete(cb);
  }

  emit(type: string, payload: unknown): void {
    const event = { data: JSON.stringify(payload) } as MessageEvent;
    for (const cb of [...(this.listeners.get(type) ?? [])]) {
      cb(event);
    }
  }

  triggerError(): void {
    this.readyState = 2;
    this.onerror?.(new Event('error'));
  }

  close(): void {
    this.readyState = 2;
  }
}

async function flushTimersAndMicrotasks(ms = 0): Promise<void> {
  if (ms > 0) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  } else {
    await act(async () => {
      await vi.runOnlyPendingTimersAsync();
    });
  }
}

describe('browser tab restart notice from existing /api/version reads', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    apiFetch.mockReset();
    showToast.mockReset();
    createWorkbenchEventSource.mockReset();
    delete (window as { avibeNative?: unknown }).avibeNative;
    forgetDeviceLinkAttempts();
    setDocumentVisibility('visible');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      writable: true,
      value: (query: string) => ({
        matches: query.includes('min-width: 768px'),
        media: query,
        onchange: null,
        addListener: () => undefined,
        removeListener: () => undefined,
        addEventListener: () => undefined,
        removeEventListener: () => undefined,
        dispatchEvent: () => false,
      }),
    });
  });

  afterEach(() => {
    cleanup();
    delete (window as { avibeNative?: unknown }).avibeNative;
    forgetDeviceLinkAttempts();
    vi.useRealTimers();
  });

  it.each([
    ['en', RESTART_HINT, RESTART_HINT.en],
    ['zh', RESTART_HINT, RESTART_HINT.zh],
    ['en', LOW_SPACE_HINT, LOW_SPACE_HINT.en],
    ['zh', LOW_SPACE_HINT, LOW_SPACE_HINT.zh],
  ] as const)(
    'lights on mount from the single /api/version read (%s), re-reads once on return, and clears when healthy',
    async (lang, hint, expectedText) => {
      let versionPayload: Record<string, unknown> = {
        current: '3.2.12',
        latest: '3.2.12',
        has_update: false,
        device_channel: 0,
        hint,
      };
      apiFetch.mockImplementation(async (path: string) => {
        if (path === '/api/version') return jsonResponse(versionPayload);
        if (path === '/api/config') return jsonResponse({ update: { auto_update: true, prereleases: false } });
        return jsonResponse({ ok: true });
      });

      await i18n.changeLanguage(lang);
      render(
        <I18nextProvider i18n={i18n}>
          <ApiProvider>
            <NoticeProbe language={lang} />
            <VersionBadge openUpward />
          </ApiProvider>
        </I18nextProvider>,
      );

      await flushTimersAndMicrotasks(50);
      expect(versionCalls()).toHaveLength(1);
      expect(screen.getByRole('alert').textContent).toBe(expectedText);

      // Failed read on return must not flicker the notice off.
      await flushTimersAndMicrotasks(6_000);
      apiFetch.mockImplementationOnce(async () => jsonResponse({ error: 'restarting' }, 503));
      await act(async () => {
        window.dispatchEvent(new Event('focus'));
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(versionCalls()).toHaveLength(2);
      expect(screen.getByRole('alert').textContent).toBe(expectedText);

      // Return to window after restart (device_channel: 1): exactly one more read, notice clears.
      versionPayload = {
        current: '3.2.12',
        latest: '3.2.12',
        has_update: false,
        device_channel: 1,
      };
      await flushTimersAndMicrotasks(6_000);
      await act(async () => {
        window.dispatchEvent(new Event('focus'));
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(versionCalls()).toHaveLength(3);
      expect(screen.queryByRole('alert')).toBeNull();
      expect(getDeviceChannelRestartHint()).toBeNull();
    },
  );

  it('re-reads on BACKOFF_DELAYS_MS when mount lands in start window (0, no hint) and lights when hint arrives', async () => {
    const queue: Record<string, unknown>[] = [
      { current: '3.2.12', latest: '3.2.12', has_update: false, device_channel: 0 },
      { current: '3.2.12', latest: '3.2.12', has_update: false, device_channel: 0 },
      { current: '3.2.12', latest: '3.2.12', has_update: false, device_channel: 0, hint: RESTART_HINT },
    ];
    let idx = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(queue[Math.min(idx++, queue.length - 1)]);
      if (path === '/api/config') return jsonResponse({ update: { auto_update: true, prereleases: false } });
      return jsonResponse({ ok: true });
    });

    await i18n.changeLanguage('zh');
    render(
      <I18nextProvider i18n={i18n}>
        <ApiProvider>
          <NoticeProbe language="zh" />
          <VersionBadge openUpward />
        </ApiProvider>
      </I18nextProvider>,
    );

    // Mount read (#1): (0, no hint) -> stays unlit.
    await flushTimersAndMicrotasks(50);
    expect(versionCalls()).toHaveLength(1);
    expect(screen.queryByRole('alert')).toBeNull();

    // Retry #1 after 2 s: still (0, no hint) -> stays unlit.
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(2);
    expect(screen.queryByRole('alert')).toBeNull();

    // Retry #2 after 5 s: (0, hint) -> lights immediately and stops retrying.
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[1]);
    expect(versionCalls()).toHaveLength(3);
    expect(screen.getByRole('alert').textContent).toBe(RESTART_HINT.zh);

    // No further retries after a known answer.
    await flushTimersAndMicrotasks(60_000);
    expect(versionCalls()).toHaveLength(3);
  });

  it('keeps lit notice across (0, no hint) -> (0, hint), never flickers off, and clears on 1', async () => {
    setDeviceChannelRestartHint(RESTART_HINT);
    const queue: Record<string, unknown>[] = [
      { current: '3.2.12', device_channel: 0 },
      { current: '3.2.12', device_channel: 0, hint: LOW_SPACE_HINT },
    ];
    let idx = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(queue[Math.min(idx++, queue.length - 1)]);
      return jsonResponse({ ok: true });
    });

    const seq = beginBrowserVersionRead();
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 0 }, seq);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Retry #1 at 2 s gets (0, no hint) -> still lit.
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Retry #2 at 5 s gets (0, low-space hint) -> replaces without ever going out.
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[1]);
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toEqual(LOW_SPACE_HINT);

    // Known answer stops retries.
    await flushTimersAndMicrotasks(60_000);
    expect(versionCalls()).toHaveLength(2);

    // Answering device_channel: 1 clears immediately.
    const seq2 = beginBrowserVersionRead();
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 1 }, seq2);
    expect(getDeviceChannelRestartHint()).toBeNull();
  });

  it('lit then (0, no hint) x4 stays lit with no fifth read; unlit then (0, no hint) x4 stays unlit with exactly three re-reads', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse({ current: '3.2.12', device_channel: 0 });
      return jsonResponse({ ok: true });
    });

    // Case A: lit -> initial (0, no hint) + 3 re-reads (2 s, 5 s, 15 s) -> still lit, no 5th read.
    setDeviceChannelRestartHint(RESTART_HINT);
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 0 }, beginBrowserVersionRead());
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[1]);
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[2]);
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
    await flushTimersAndMicrotasks(120_000);
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Case B: unlit -> initial (0, no hint) + 3 re-reads (2 s, 5 s, 15 s) -> still unlit, exactly 3 re-reads.
    apiFetch.mockClear();
    forgetDeviceLinkAttempts();
    expect(getDeviceChannelRestartHint()).toBeNull();
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 0 }, beginBrowserVersionRead());
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0] + BACKOFF_DELAYS_MS[1] + BACKOFF_DELAYS_MS[2]);
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toBeNull();
    await flushTimersAndMicrotasks(120_000);
    expect(versionCalls()).toHaveLength(3);
  });

  it('pauses (0, no hint) re-reads while the tab is hidden and resumes only when visible', async () => {
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') {
        return jsonResponse({ current: '3.2.12', device_channel: 0, hint: RESTART_HINT });
      }
      return jsonResponse({ ok: true });
    });

    setDocumentVisibility('hidden');
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 0 }, beginBrowserVersionRead());

    // Hidden for 60 s: 0 re-reads fired.
    await flushTimersAndMicrotasks(60_000);
    expect(versionCalls()).toHaveLength(0);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Tab becomes visible: schedules retry at 2 s and lights.
    setDocumentVisibility('visible');
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'));
    });
    expect(versionCalls()).toHaveLength(0);
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
  });

  it('never lights from /api/version when the native iOS device-link bridge is present', async () => {
    window.avibeNative = {
      contract: 1,
      platform: 'ios',
      shellVersion: '1.0.0',
      capabilities: { device: 1, deviceLink: 1 },
      call: async () => null,
      on: () => () => undefined,
    };
    expect(hasNativeDeviceLinkV1()).toBe(true);
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') {
        return jsonResponse({
          current: '3.2.12',
          latest: '3.2.12',
          has_update: false,
          device_channel: 0,
          hint: RESTART_HINT,
        });
      }
      if (path === '/api/config') return jsonResponse({ update: { auto_update: true, prereleases: false } });
      return jsonResponse({ ok: true });
    });

    await i18n.changeLanguage('en');
    render(
      <I18nextProvider i18n={i18n}>
        <ApiProvider>
          <NoticeProbe language="en" />
          <VersionBadge openUpward />
        </ApiProvider>
      </I18nextProvider>,
    );

    await flushTimersAndMicrotasks(50);
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('ignores malformed or whitespace-only hints and trims padded valid hints', async () => {
    const responses: unknown[] = [
      null,
      'Restart Avibe once.',
      ['Restart Avibe once.'],
      { en: 'Only English' },
      { en: '   ', zh: RESTART_HINT.zh },
      { en: RESTART_HINT.en, zh: '\t\n ' },
      { en: `  ${RESTART_HINT.en}  `, zh: `\n${RESTART_HINT.zh}\t` },
    ];
    for (const bad of responses.slice(0, -1)) {
      observeBrowserVersionRestartHint(
        { current: '3.2.12', device_channel: 0, hint: bad },
        beginBrowserVersionRead(),
      );
      expect(getDeviceChannelRestartHint()).toBeNull();
    }
    observeBrowserVersionRestartHint(
      { current: '3.2.12', device_channel: 0, hint: responses[responses.length - 1] },
      beginBrowserVersionRead(),
    );
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
  });

  it('ignores out-of-order stale /api/version answers so an older slow read cannot relight a cleared notice', async () => {
    let api!: ReturnType<typeof useApi>;
    function CaptureApi() {
      const value = useApi();
      React.useEffect(() => { api = value; }, [value]);
      return null;
    }

    let resolveSlow!: (res: Response) => void;
    let callNum = 0;
    apiFetch.mockImplementation((path: string) => {
      if (path !== '/api/version') return Promise.resolve(jsonResponse({ ok: true }));
      callNum += 1;
      if (callNum === 1) {
        return new Promise<Response>((resolve) => { resolveSlow = resolve; });
      }
      return Promise.resolve(jsonResponse({ current: '3.2.12', device_channel: 1 }));
    });

    setDeviceChannelRestartHint(RESTART_HINT);
    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // Read #1 starts first (slow, will eventually return the old hint).
    const slowRead = api.getVersion({ cache: false, background: true });
    // Read #2 starts later and resolves first with device_channel: 1 -> clears notice.
    await api.getVersion({ cache: false, background: true });
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Read #1 resolves late with the old hint -> ignored, notice stays cleared.
    resolveSlow(jsonResponse({ current: '3.2.12', device_channel: 0, hint: RESTART_HINT }));
    await slowRead;
    expect(getDeviceChannelRestartHint()).toBeNull();
  });

  it('reads /api/version once on controller-leg reconnect without doubling onConnected, handles start-window down->up, bounds hung fetches to 10 s, and stays inert under native iOS bridge', async () => {
    const sources: FakeEventSource[] = [];
    createWorkbenchEventSource.mockImplementation(() => {
      const es = new FakeEventSource();
      sources.push(es);
      return es as unknown as EventSource;
    });
    const deleteReadCacheKey = vi.fn();
    const onConnected = vi.fn();
    const transport = {
      deleteReadCacheKey,
      clearReadCacheMatching: vi.fn(),
      clearSessionReadCache: vi.fn(),
      getJson: vi.fn(),
    } as unknown as ApiTransport;

    let nextVersion: () => Promise<Response> = async () => jsonResponse({
      current: '3.2.12',
      device_channel: 0,
      hint: RESTART_HINT,
    });
    apiFetch.mockImplementation((path: string, init?: RequestInit) => {
      if (path === '/api/version') return nextVersion();
      return Promise.resolve(jsonResponse({ ok: true, signal: Boolean(init?.signal) }));
    });

    const controller = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: vi.fn(),
      syncSessionDrafts: vi.fn(),
    });
    const disconnect = controller.connectWorkbenchEvents({ onConnected });

    // Initial connect (both browser leg and controller leg): 1 onConnected, 0 /api/version reads.
    sources[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(versionCalls()).toHaveLength(0);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Ordinary browser reconnect (laptop wake / blip): connected emits onConnected ONCE,
    // then immediate bridge.status { connected: true } does NOT emit a second onConnected
    // and triggers at most ONE /api/version refresh!
    sources[0].triggerError();
    await flushTimersAndMicrotasks(2_000);
    expect(sources.length).toBeGreaterThanOrEqual(2);
    const reconnectedSource = sources[sources.length - 1];
    reconnectedSource.emit('connected', { sub_id: 2, interval_ms: 15_000 });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(2);
    expect(versionCalls()).toHaveLength(0);

    // Controller leg connects on that new stream (tab was UNLIT) -> unconditional read lights the notice,
    // while onConnected stays at 2 (no duplicate announceStreamGap).
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(2);
    expect(deleteReadCacheKey).toHaveBeenCalledWith('/api/version');
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Hung reconnect read (never resolves) aborts after 10 s deadline so a later reconnect still works.
    apiFetch.mockImplementationOnce((_path: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(init.signal?.reason ?? new Error('aborted')), { once: true });
    }));
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(3);
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Advance past the 10 s deadline -> hung request aborts and clears in-flight guard.
    await flushTimersAndMicrotasks(10_500);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Next controller reconnect now proceeds and clears the notice when healthy (device_channel: 1).
    nextVersion = async () => jsonResponse({ current: '3.2.12', device_channel: 1 });
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(4);
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // With native iOS device-link bridge present, browser-tab reconnect refresh stays inert.
    window.avibeNative = {
      contract: 1,
      platform: 'ios',
      shellVersion: '1.0.0',
      capabilities: { device: 1, deviceLink: 1 },
      call: async () => null,
      on: () => () => undefined,
    };
    expect(hasNativeDeviceLinkV1()).toBe(true);
    setDeviceChannelRestartHint(RESTART_HINT);
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    disconnect();
  });

  it('refreshes /api/version when a tab loaded in the start window sees its first bridge frame disconnected then connected', async () => {
    const sources: FakeEventSource[] = [];
    createWorkbenchEventSource.mockImplementation(() => {
      const es = new FakeEventSource();
      sources.push(es);
      return es as unknown as EventSource;
    });
    const deleteReadCacheKey = vi.fn();
    const onConnected = vi.fn();
    const transport = {
      deleteReadCacheKey,
      clearReadCacheMatching: vi.fn(),
      clearSessionReadCache: vi.fn(),
      getJson: vi.fn(),
    } as unknown as ApiTransport;

    apiFetch.mockImplementation((path: string) => {
      if (path === '/api/version') {
        return Promise.resolve(jsonResponse({ current: '3.2.12', device_channel: 0, hint: RESTART_HINT }));
      }
      return Promise.resolve(jsonResponse({ ok: true }));
    });

    const controller = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: vi.fn(),
      syncSessionDrafts: vi.fn(),
    });
    const disconnect = controller.connectWorkbenchEvents({ onConnected });

    // Tab loads while service is down: browser leg connects, then first bridge frame says controller is down.
    sources[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(1);
    expect(versionCalls()).toHaveLength(0);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Service finishes starting and first connected bridge frame arrives -> 1 /api/version refresh lights notice.
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(onConnected).toHaveBeenCalledTimes(2);
    expect(deleteReadCacheKey).toHaveBeenCalledWith('/api/version');
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    disconnect();
  });

  it('prevents stale cached getVersion deliveries from relighting a cleared notice and drops cache after applied uncached reads', async () => {
    let api!: ReturnType<typeof useApi>;
    function CaptureApi() {
      const value = useApi();
      React.useEffect(() => { api = value; }, [value]);
      return null;
    }

    let currentPayload: Record<string, unknown> = {
      current: '3.2.12',
      device_channel: 0,
      hint: RESTART_HINT,
    };
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(currentPayload);
      return jsonResponse({ ok: true });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // t0: cached getVersion() returns P1 with hint -> lights notice.
    const cachedHintPayload = await api.getVersion();
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // t0 + 5 s (inside 10 s cache TTL): fresher uncached read sees channel up -> clears notice and drops cache.
    await flushTimersAndMicrotasks(5_000);
    currentPayload = { current: '3.2.12', device_channel: 1 };
    await api.getVersion({ cache: false, background: true });
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // t0 + 6 s: cached caller fetches fresh because cache was dropped -> stays cleared.
    await flushTimersAndMicrotasks(1_000);
    await api.getVersion();
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Even if an earlier cached payload object reference were re-delivered with a newer seq, identity guard ignores it.
    observeBrowserVersionRestartHint(cachedHintPayload, beginBrowserVersionRead());
    expect(getDeviceChannelRestartHint()).toBeNull();
  });

  it('keeps at most three automatic re-reads per not-known episode when cached callers arrive between re-reads, and drops cache once a backoff re-read applies', async () => {
    let api!: ReturnType<typeof useApi>;
    function CaptureApi() {
      const value = useApi();
      React.useEffect(() => { api = value; }, [value]);
      return null;
    }

    let payload: Record<string, unknown> = { current: '3.2.12', device_channel: 0 };
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(payload);
      return jsonResponse({ ok: true });
    });

    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // t=0: initial cached read gets (0, no hint) -> arms retry #1 at 2 s.
    const initial = await api.getVersion();
    expect(versionCalls()).toHaveLength(1);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // t=1 s: cached caller gets the exact same object from readCache -> ignored, does not cancel or reset schedule.
    await flushTimersAndMicrotasks(1_000);
    const cachedHit = await api.getVersion();
    expect(cachedHit).toBe(initial);
    expect(versionCalls()).toHaveLength(1);

    // t=2 s: retry #1 fires (network #2), returns (0, no hint), drops readCache, arms retry #2 at +5 s.
    await flushTimersAndMicrotasks(1_000);
    expect(versionCalls()).toHaveLength(2);

    // t=3 s: a caller calls getVersion() -> cache was dropped by retry #1, so it hits network (#3), gets (0, no hint).
    // Calling getVersion() again at t=4 s hits cache (same object, ignored). Schedule still has only 2 retries left!
    await flushTimersAndMicrotasks(1_000);
    const mid = await api.getVersion();
    expect(versionCalls()).toHaveLength(3);
    await flushTimersAndMicrotasks(1_000);
    const midCached = await api.getVersion();
    expect(midCached).toBe(mid);
    expect(versionCalls()).toHaveLength(3);

    // t=7 s (remaining 3 s to retry #2): retry #2 fires (network #4).
    await flushTimersAndMicrotasks(3_000);
    expect(versionCalls()).toHaveLength(4);

    // t=22 s (+15 s): retry #3 fires (network #5).
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[2]);
    expect(versionCalls()).toHaveLength(5);

    // No 4th automatic re-read over the next 2 minutes.
    await flushTimersAndMicrotasks(120_000);
    expect(versionCalls()).toHaveLength(5);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Verify cache drop when a backoff re-read lands on a known answer (hint):
    apiFetch.mockClear();
    forgetDeviceLinkAttempts();
    payload = { current: '3.2.12', device_channel: 0 };
    const startObj = await api.getVersion();
    expect(versionCalls()).toHaveLength(1);
    // Retry #1 at 2 s sees hint -> lights notice and drops /api/version read cache.
    payload = { current: '3.2.12', device_channel: 0, hint: RESTART_HINT };
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
    // At t=3 s (still within original 10 s TTL), a cached getVersion() fetches fresh instead of returning startObj.
    await flushTimersAndMicrotasks(1_000);
    const afterRetry = await api.getVersion();
    expect(afterRetry).not.toBe(startObj);
    expect(versionCalls()).toHaveLength(3);
  });

  it('leaves an active (0, no hint) backoff schedule intact when a return-to-window read fails', async () => {
    let payload: Record<string, unknown> = { current: '3.2.12', latest: '3.2.12', has_update: false, device_channel: 0 };
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(payload);
      if (path === '/api/config') return jsonResponse({ update: { auto_update: true, prereleases: false } });
      return jsonResponse({ ok: true });
    });

    await i18n.changeLanguage('zh');
    render(
      <I18nextProvider i18n={i18n}>
        <ApiProvider>
          <NoticeProbe language="zh" />
          <VersionBadge openUpward />
        </ApiProvider>
      </I18nextProvider>,
    );

    // t=0: mount read (#1) gets (0, no hint) -> schedules retry #1 at 2 s.
    await flushTimersAndMicrotasks(50);
    expect(versionCalls()).toHaveLength(1);
    expect(screen.queryByRole('alert')).toBeNull();

    // t=2 s: retry #1 (#2) gets (0, no hint) -> schedules retry #2 at +5 s (t=7 s).
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(2);

    // t=5.5 s (past 5 s focus min-gap, before retry #2 at t=7 s): return-to-window read fails (503).
    // Must NOT cancel retry #2 or reset the retry count!
    await flushTimersAndMicrotasks(3_500);
    apiFetch.mockImplementationOnce(async () => jsonResponse({ error: 'restarting' }, 503));
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(versionCalls()).toHaveLength(3);
    expect(screen.queryByRole('alert')).toBeNull();

    // t=7 s (remaining 1.5 s): retry #2 fires (#4) and returns (0, hint) -> lights notice and stops schedule.
    payload = { current: '3.2.12', latest: '3.2.12', has_update: false, device_channel: 0, hint: RESTART_HINT };
    await flushTimersAndMicrotasks(1_500);
    expect(versionCalls()).toHaveLength(4);
    expect(screen.getByRole('alert').textContent).toBe(RESTART_HINT.zh);

    await flushTimersAndMicrotasks(60_000);
    expect(versionCalls()).toHaveLength(4);
  });

  it('resets the not-known retry episode on controller-leg connect after an earlier schedule was spent, then clears on channel up', async () => {
    const sources: FakeEventSource[] = [];
    createWorkbenchEventSource.mockImplementation(() => {
      const es = new FakeEventSource();
      sources.push(es);
      return es as unknown as EventSource;
    });
    const deleteReadCacheKey = vi.fn();
    const transport = {
      deleteReadCacheKey,
      clearReadCacheMatching: vi.fn(),
      clearSessionReadCache: vi.fn(),
      getJson: vi.fn(),
    } as unknown as ApiTransport;

    const queue: Record<string, unknown>[] = [
      // First episode: 3 re-reads all return (0, no hint) -> schedule spent, notice stays lit.
      { current: '3.2.12', device_channel: 0 },
      { current: '3.2.12', device_channel: 0 },
      { current: '3.2.12', device_channel: 0 },
      // Second episode (controller reconnect): initial refresh lands in start window (0, no hint),
      // then first re-read at 2 s gets channel up (device_channel: 1) -> clears notice!
      { current: '3.2.12', device_channel: 0 },
      { current: '3.2.12', device_channel: 1 },
    ];
    let idx = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') return jsonResponse(queue[Math.min(idx++, queue.length - 1)]);
      return jsonResponse({ ok: true });
    });

    const controller = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: vi.fn(),
      syncSessionDrafts: vi.fn(),
    });
    const disconnect = controller.connectWorkbenchEvents({});
    sources[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });

    // Lit notice spends all 3 re-reads during a long migration (stays lit).
    setDeviceChannelRestartHint(RESTART_HINT);
    observeBrowserVersionRestartHint({ current: '3.2.12', device_channel: 0 }, beginBrowserVersionRead());
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0] + BACKOFF_DELAYS_MS[1] + BACKOFF_DELAYS_MS[2]);
    expect(versionCalls()).toHaveLength(3);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Controller disconnects during restart, then reconnects -> starts a NEW not-known episode.
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    // Read #4 (controller-connect refresh): (0, no hint) -> stays lit and arms fresh retry #1 at 2 s.
    expect(versionCalls()).toHaveLength(4);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Read #5 (first re-read of the new episode, at 2 s): device_channel: 1 -> clears notice and stops.
    await flushTimersAndMicrotasks(BACKOFF_DELAYS_MS[0]);
    expect(versionCalls()).toHaveLength(5);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Disconnect stream so the SSE heartbeat watchdog does not reconnect during the 60 s idle check;
    // any still-armed backoff retry timer in deviceLinkState would still fire here.
    disconnect();
    await flushTimersAndMicrotasks(60_000);
    expect(versionCalls()).toHaveLength(5);
  });

  it('rejects a shared stale cached promise joined by a newer caller (A=1 cached, B=2 uncached, C=3 joins A) so state stays B', async () => {
    let api!: ReturnType<typeof useApi>;
    function CaptureApi() {
      const value = useApi();
      React.useEffect(() => { api = value; }, [value]);
      return null;
    }

    let resolveCachedA!: (res: Response) => void;
    let callNum = 0;
    apiFetch.mockImplementation((path: string) => {
      if (path !== '/api/version') return Promise.resolve(jsonResponse({ ok: true }));
      callNum += 1;
      if (callNum === 1) {
        return new Promise<Response>((resolve) => { resolveCachedA = resolve; });
      }
      return Promise.resolve(jsonResponse({ current: '3.2.12', device_channel: 1 }));
    });

    setDeviceChannelRestartHint(RESTART_HINT);
    render(<ApiProvider><CaptureApi /></ApiProvider>);

    // Caller A (seq=1, cached) starts network fetch #1 (will resolve late with stale hint).
    const readA = api.getVersion();
    // Caller B (seq=2, uncached) starts network fetch #2 (resolves immediately with device_channel: 1).
    const readB = api.getVersion({ cache: false, background: true });
    // Caller C (seq=3, cached) joins A's still-in-flight cached promise before B settles and drops the cache.
    const readC = api.getVersion();
    expect(versionCalls()).toHaveLength(2);

    // B settles first: applies device_channel: 1 (clears notice) and drops cache.
    await readB;
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Now A's promise resolves with the stale hint: A (seq=1 < 2) rejects and records the object in the
    // seen set BEFORE the sequence check, so C (seq=3, same object) also ignores it -> state stays B (cleared).
    resolveCachedA(jsonResponse({ current: '3.2.12', device_channel: 0, hint: RESTART_HINT }));
    const [payloadA, payloadC] = await Promise.all([readA, readC]);
    expect(payloadC).toBe(payloadA);
    expect(getDeviceChannelRestartHint()).toBeNull();
  });
});
