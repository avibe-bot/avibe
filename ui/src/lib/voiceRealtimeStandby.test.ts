// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AvibeWebSocket } from './avibeFetch';

const avibeFetchMock = vi.hoisted(() => ({
  openAvibeWebSocket: vi.fn(),
}));

vi.mock('./avibeFetch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./avibeFetch')>()),
  openAvibeWebSocket: (...args: unknown[]) => avibeFetchMock.openAvibeWebSocket(...args),
}));

class FakeStandbySocket extends EventTarget implements AvibeWebSocket {
  readyState: number = WebSocket.CONNECTING;
  bufferedAmount = 0;
  readonly sent: string[] = [];
  readonly closeCalls: Array<{ code?: number; reason?: string }> = [];

  send(data: string): void {
    this.sent.push(data);
  }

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

  serverClose(code: number, reason: string): void {
    this.readyState = WebSocket.CLOSED;
    const event = new Event('close') as CloseEvent;
    Object.defineProperty(event, 'code', { value: code });
    Object.defineProperty(event, 'reason', { value: reason });
    this.dispatchEvent(event);
  }
}

const setVisibility = (state: DocumentVisibilityState): void => {
  Object.defineProperty(document, 'visibilityState', {
    configurable: true,
    value: state,
  });
};

const loadModules = async () => {
  vi.resetModules();
  const snapshots = await import('./localSnapshots');
  const consent = await import('./voiceConsent');
  const protocol = await import('./voiceRealtimeProtocol');
  const standby = await import('./voiceRealtimeStandby');
  snapshots.setLocalSnapshotPrincipal('local');
  consent.noteVoiceStatus({ consent: 'granted' });
  return { snapshots, consent, protocol, standby };
};

describe('voiceRealtimeStandby', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
    window.localStorage.clear();
    setVisibility('visible');
    Object.defineProperty(navigator, 'onLine', { configurable: true, value: true });
    avibeFetchMock.openAvibeWebSocket.mockReset();
  });

  afterEach(() => {
    Reflect.deleteProperty(window, '__AVIBE_VOICE_LOCK__');
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it('opens a standby socket only for recent granted foreground chat users and never sends audio or touches getUserMedia', async () => {
    const { protocol, standby } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: ['realtime_reply_context'] };
    });

    // No recent voice use yet -> zero standby sockets opened on entering chat.
    const first = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).not.toHaveBeenCalled();

    // Once user has used voice recently, entering / nudging opens one ?standby=1 socket.
    standby.noteVoiceUsed();
    first.nudge();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[0]?.[0]).toBe(standby.VOICE_REALTIME_STANDBY_PATH);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[0]?.[1]).toBe(protocol.VOICE_REALTIME_PROTOCOL);
    sockets[0]!.open();
    expect(sockets[0]!.sent).toEqual([]);

    // Leaving chat immediately closes the standby socket and clears the standby slot.
    first.release();
    expect(sockets[0]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_leave' }]);
    expect(standby.takeVoiceRealtimeStandbySocket()).toBeNull();
  });

  it('closes at 85 s idle without auto-renewing, and closes immediately on background, consent withdrawal, or principal switch', async () => {
    const { snapshots, consent, standby } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: [] };
    });
    standby.noteVoiceUsed();

    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open();
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Still open at 84,999 ms; closes cleanly at 85,000 ms and NEVER auto-renews over 5 minutes.
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_IDLE_MS - 1);
    expect(sockets[0]!.readyState).toBe(WebSocket.OPEN);
    await vi.advanceTimersByTimeAsync(1);
    expect(sockets[0]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_idle' }]);
    await vi.advanceTimersByTimeAsync(300_000);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Explicit foreground return warms a new socket; backgrounding closes it immediately.
    setVisibility('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    setVisibility('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    sockets[1]!.open();

    setVisibility('hidden');
    document.dispatchEvent(new Event('visibilitychange'));
    expect(sockets[1]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_hidden' }]);

    // Return visible -> consent declined -> closes immediately.
    setVisibility('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(3);
    sockets[2]!.open();
    consent.noteVoiceStatus({ consent: 'declined' });
    expect(sockets[2]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_consent' }]);

    // Re-grant -> principal switch -> closes immediately and never reopens for the new principal.
    consent.noteVoiceStatus({ consent: 'granted' });
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(4);
    sockets[3]!.open();
    snapshots.setLocalSnapshotPrincipal('remote:user-2');
    expect(sockets[3]!.readyState).toBe(WebSocket.CLOSED);
    expect(sockets[3]!.closeCalls[0]?.code).toBe(1000);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(4);

    surface.release();
  });

  it('never auto-reopens when the server closes with standby_superseded or standby_timeout, waiting for the next explicit action', async () => {
    const { standby } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: [] };
    });
    standby.noteVoiceUsed();

    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open();
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Server evicts this tab as 4th window opened (1000 standby_superseded).
    sockets[0]!.serverClose(1000, 'standby_superseded');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Next explicit user gesture (`nudge`) opens a fresh standby socket.
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_NUDGE_COOLDOWN_MS);
    surface.nudge();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    sockets[1]!.open();

    // Server closes at 90 s (1000 standby_timeout) -> also never auto-reopens.
    sockets[1]!.serverClose(1000, 'standby_timeout');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);

    surface.release();
  });

  it('hands over an open standby socket without firing its idle timer and re-warms one fresh socket after the take finishes', async () => {
    const { standby } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: ['realtime_reply_context'] };
    });
    standby.noteVoiceUsed();

    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open();

    standby.noteVoiceSessionActive();
    const lease = standby.takeVoiceRealtimeStandbySocket();
    expect(lease).not.toBeNull();
    expect(lease?.alreadyOpen).toBe(true);
    expect(lease?.connection.socket).toBe(sockets[0]);

    // Advancing past 85 s while the live take owns the socket must NOT close it!
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_IDLE_MS + 10_000);
    expect(sockets[0]!.readyState).toBe(WebSocket.OPEN);
    expect(sockets[0]!.closeCalls).toEqual([]);

    // Ending the live take warms one fresh standby socket for the next consecutive utterance.
    standby.noteVoiceSessionEnded();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    expect(standby.warmVoiceRealtimeStandby()).toBe(false);

    surface.release();
  });
});
