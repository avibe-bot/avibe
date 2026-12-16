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

  it('reads /api/version unconditionally when the controller leg reconnects (not bare browser-leg connected), bounds hung fetches to 10 s, and stays inert under native iOS bridge', async () => {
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
    const disconnect = controller.connectWorkbenchEvents({});

    // Initial connect (both browser leg and controller leg): 0 /api/version reads.
    sources[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(0);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Full stream drop + new browser-leg `connected` BEFORE controller exists -> still 0 /api/version reads!
    sources[0].triggerError();
    await flushTimersAndMicrotasks(2_000);
    expect(sources.length).toBeGreaterThanOrEqual(2);
    const reconnectedSource = sources[sources.length - 1];
    reconnectedSource.emit('connected', { sub_id: 2, interval_ms: 15_000 });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(0);

    // Controller leg connects on that new stream (tab was UNLIT) -> unconditional read lights the notice!
    reconnectedSource.emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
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
});
