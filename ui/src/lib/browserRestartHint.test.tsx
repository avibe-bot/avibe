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

import { ApiProvider } from '../context/ApiContext';
import { VersionBadge } from '../components/VersionBadge';
import i18n from '../i18n';
import { appLanguageFor } from '../i18n/options';
import { createWorkbenchEventsController } from './apiClient/workbenchEvents';
import type { ApiTransport } from './apiClient/transport';
import {
  forgetDeviceLinkAttempts,
  getDeviceChannelRestartHint,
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
    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    });
    // Simulate desktop viewport so VersionBadge runs its desktop mount path.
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

      // Return to window after restart (first answered read without hint): exactly one more read, notice clears.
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
    let idx = 0;
    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') {
        return jsonResponse({
          current: '3.2.12',
          latest: '3.2.12',
          has_update: false,
          device_channel: 0,
          hint: responses[idx++],
        });
      }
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

    await flushTimersAndMicrotasks(50);
    expect(screen.queryByRole('alert')).toBeNull();

    // Steps through each invalid hint on return-to-window: none lights the banner.
    for (let step = 1; step < responses.length - 1; step += 1) {
      await flushTimersAndMicrotasks(6_000);
      await act(async () => {
        window.dispatchEvent(new Event('focus'));
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.queryByRole('alert')).toBeNull();
    }

    // Final padded valid hint is trimmed and shown verbatim.
    await flushTimersAndMicrotasks(6_000);
    await act(async () => {
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);
    expect(screen.getByRole('alert').textContent).toBe(RESTART_HINT.zh);
  });

  it('re-reads /api/version once on SSE reconnect only while a browser-tab notice is lit (0 reads when unlit or on initial connect)', async () => {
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

    apiFetch.mockImplementation(async (path: string) => {
      if (path === '/api/version') {
        return jsonResponse({ current: '3.2.12', device_channel: 1 });
      }
      return jsonResponse({ ok: true });
    });

    const controller = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: vi.fn(),
      syncSessionDrafts: vi.fn(),
    });
    const disconnect = controller.connectWorkbenchEvents({});

    // Initial connect: even if a hint is already lit, initial connect makes 0 /api/version reads.
    setDeviceChannelRestartHint(RESTART_HINT);
    sources[0].emit('connected', { sub_id: 1, interval_ms: 15_000 });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(0);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    // Controller leg drops and reconnects while hint is lit -> 1 cache-bypassing /api/version read clears it.
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(deleteReadCacheKey).toHaveBeenCalledWith('/api/version');
    expect(versionCalls()).toHaveLength(1);
    expect(versionCalls()[0][1]).toEqual({ cache: 'no-store' });
    expect(getDeviceChannelRestartHint()).toBeNull();

    // Another controller reconnect while hint is NOT lit -> 0 extra /api/version reads.
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    sources[0].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(1);

    // Full SSE stream disconnect + reconnect while hint is lit -> 1 more /api/version read clears it.
    setDeviceChannelRestartHint(LOW_SPACE_HINT);
    sources[0].triggerError();
    await flushTimersAndMicrotasks(2_000);
    expect(sources.length).toBeGreaterThanOrEqual(2);
    sources[sources.length - 1].emit('connected', { sub_id: 2, interval_ms: 15_000 });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toBeNull();

    // With the native iOS device-link bridge present, browser-tab reconnect refresh stays inert.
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
    sources[sources.length - 1].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: false } });
    sources[sources.length - 1].emit('workbench.events.bridge.status', { type: 'workbench.events.bridge.status', data: { connected: true } });
    await act(async () => { await Promise.resolve(); await Promise.resolve(); });
    expect(versionCalls()).toHaveLength(2);
    expect(getDeviceChannelRestartHint()).toEqual(RESTART_HINT);

    disconnect();
  });
});
