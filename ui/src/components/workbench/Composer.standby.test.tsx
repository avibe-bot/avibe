/* @vitest-environment jsdom */
import { createInstance } from 'i18next';
import { cleanup, render, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AvibeWebSocket } from '../../lib/avibeFetch';

const apiFetch = vi.hoisted(() => vi.fn());
const openAvibeWebSocket = vi.hoisted(() => vi.fn());

vi.hoisted(() => {
  Range.prototype.getBoundingClientRect = () => new DOMRect();
  Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: vi.fn().mockReturnValue({ matches: false }),
  });
});

vi.mock('../../lib/apiFetch', () => ({ apiFetch }));
vi.mock('../../lib/avibeFetch', async (importOriginal) => ({
  ...await importOriginal<typeof import('../../lib/avibeFetch')>(),
  primeCloudToken: vi.fn(),
  openAvibeWebSocket: (...args: unknown[]) => openAvibeWebSocket(...args),
}));

import { ToastProvider } from '../../context/ToastProvider';
import en from '../../i18n/en.json';
import { setLocalSnapshotPrincipal } from '../../lib/localSnapshots';
import { noteVoiceStatus } from '../../lib/voiceConsent';
import { noteVoiceUsed } from '../../lib/voiceRealtimeStandby';
import { getLoadedVoiceRealtimeStandby } from '../../lib/voiceRealtimeStandbyLoader';
import { Composer } from './Composer';

class FakeStandbySocket extends EventTarget implements AvibeWebSocket {
  readyState: number = WebSocket.CONNECTING;
  bufferedAmount = 0;
  readonly closeCalls: Array<{ code?: number; reason?: string }> = [];

  send(): void {}

  close(code?: number, reason?: string): void {
    this.closeCalls.push({ code, reason });
    if (this.readyState === WebSocket.CLOSED) return;
    this.readyState = WebSocket.CLOSED;
    const event = new Event('close') as CloseEvent;
    Object.defineProperty(event, 'code', { value: code ?? 1000 });
    Object.defineProperty(event, 'reason', { value: reason ?? '' });
    this.dispatchEvent(event);
  }

  open(): void {
    this.readyState = WebSocket.OPEN;
    this.dispatchEvent(new Event('open'));
  }
}

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const nextMacrotask = () => new Promise<void>((resolve) => {
  globalThis.setTimeout(resolve, 10);
});

const renderComposer = (key: string, sessionId: string) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>
      <Composer key={key} sessionId={sessionId} onSend={() => undefined} />
    </ToastProvider>
  </I18nextProvider>
);

describe('Composer standby WebSocket lifecycle across chat remounts', () => {
  beforeEach(() => {
    vi.stubGlobal('WebSocket', { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
    window.localStorage.clear();
    Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
    Object.defineProperty(navigator, 'onLine', { configurable: true, value: true });
    setLocalSnapshotPrincipal('local');
    noteVoiceStatus({ consent: 'granted' });
    noteVoiceUsed();
    openAvibeWebSocket.mockReset();
    apiFetch.mockReset().mockResolvedValue(new Response(JSON.stringify({
      available: true,
      consent: 'granted',
    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
  });

  afterEach(async () => {
    cleanup();
    await nextMacrotask();
    vi.unstubAllGlobals();
  });

  it('keeps the single standby socket alive across real Composer key remounts and closes it only on real chat leave', async () => {
    const sockets: FakeStandbySocket[] = [];
    openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: [] };
    });

    const view = render(renderComposer('chat-1', 'session-1'));
    await waitFor(() => expect(sockets).toHaveLength(1));
    expect(getLoadedVoiceRealtimeStandby()).not.toBeNull();
    sockets[0]!.open();

    // Force full Composer unmount + remount via changing `key` across 4 chat switches,
    // yielding real macrotasks between each switch (the exact ordering where Chromium
    // fires `setTimeout(0)` ahead of a dynamic `import()`).
    for (const n of [2, 3, 4, 5]) {
      view.rerender(renderComposer(`chat-${n}`, `session-${n}`));
      await nextMacrotask();
    }

    expect(openAvibeWebSocket).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(1);
    expect(sockets[0]!.readyState).toBe(WebSocket.OPEN);
    expect(sockets[0]!.closeCalls).toEqual([]);

    // Actually leaving chat (unmount without remount) closes the standby socket cleanly.
    view.unmount();
    await nextMacrotask();
    expect(sockets[0]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_leave' }]);
  });
});
