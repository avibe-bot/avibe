// @vitest-environment jsdom
import 'fake-indexeddb/auto';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { AvibeWebSocket } from './avibeFetch';
import type { VoiceRecordingPipelineOptions } from './voiceRecording';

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
  autoReady = false;
  readonly sent: string[] = [];
  readonly closeCalls: Array<{ code?: number; reason?: string }> = [];

  send(data: string): void {
    this.sent.push(data);
    if (this.autoReady && JSON.parse(data).type === 'start') {
      this.emitServer({ type: 'ready', protocol: 'avibe-asr-v1' });
    }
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

  emitServer(payload: Record<string, unknown>): void {
    this.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(payload) }));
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
  const realtime = await import('./voiceRealtime');
  const liveness = await import('./voiceLiveLiveness');
  const dictation = await import('./showPageVoiceDictation');
  const transcription = await import('./voiceTranscription');
  snapshots.setLocalSnapshotPrincipal('local');
  consent.noteVoiceStatus({ consent: 'granted' });
  return { snapshots, consent, protocol, standby, realtime, liveness, dictation, transcription };
};

describe('voiceRealtimeStandby and VoiceRealtimeSession standby handoff', () => {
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

    // Leaving chat closes the standby socket on the next tick and clears the standby slot.
    first.release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets[0]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_leave' }]);
    expect(standby.takeVoiceRealtimeStandbySocket()).toBeNull();
  });

  it('keeps the warm standby socket open across chat-to-chat navigation, and never opens one for non-recent users on press', async () => {
    const { standby } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return { socket, capabilities: [] };
    });

    // Someone who consented to voice but has not used voice in the last 7 days: even pressing a
    // hold surface outside a chat composer opens ZERO standby sockets.
    expect(standby.warmVoiceRealtimeStandby({ allowWithoutChatSurface: true })).toBe(false);
    await vi.advanceTimersByTimeAsync(80_000);
    expect(avibeFetchMock.openAvibeWebSocket).not.toHaveBeenCalled();

    // Recent voice user navigating across 5 chats (old Composer unmount + next Composer mount in
    // the same commit) keeps the single warm standby socket alive with zero closes or reconnects.
    standby.noteVoiceUsed();
    let chat = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open();
    for (let i = 0; i < 5; i += 1) {
      await vi.advanceTimersByTimeAsync(2_000);
      chat.release();
      chat = standby.retainVoiceRealtimeStandbySurface();
    }
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(1);
    expect(sockets[0]!.readyState).toBe(WebSocket.OPEN);
    expect(sockets[0]!.closeCalls).toEqual([]);

    // Actually leaving chat closes the standby socket after the deferred tick.
    chat.release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets[0]!.closeCalls).toEqual([{ code: 1000, reason: 'standby_leave' }]);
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

  it('hands over an open standby socket to VoiceRealtimeSession with wsOpenMs = 0, keeps it alive past 85 s, and re-warms one fresh socket after final', async () => {
    const { standby, realtime } = await loadModules();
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
    sockets[0]!.autoReady = true;
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Real VoiceRealtimeSession consumes the pool's open standby socket with zero extra openSocket calls.
    const session = new realtime.VoiceRealtimeSession({ before: '', after: '' });
    await session.start();
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);
    expect(session.timings().wsOpenMs).toBe(0);
    expect(session.timings().tokenMs).toBe(0);
    expect(JSON.parse(sockets[0]!.sent[0]!)).toMatchObject({ type: 'start' });

    // Advancing past 85 s while the live take owns the socket must NOT fire the cancelled idle timer!
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_IDLE_MS + 10_000);
    expect(sockets[0]!.readyState).toBe(WebSocket.OPEN);
    expect(sockets[0]!.closeCalls).toEqual([]);

    const finalPromise = session.finish();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.emitServer({ type: 'final', text: 'instant', cleanup: 'success' });
    await expect(finalPromise).resolves.toEqual({ text: 'instant', cleanup: 'success' });

    // Final automatically ended the active session and pre-opened ONE fresh standby socket for next take.
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[1]?.[0]).toBe(standby.VOICE_REALTIME_STANDBY_PATH);

    surface.release();
  });

  it('recovers a silent half-open zombie standby socket after 1.2 s without ack, opens a fresh non-standby socket, and replays all captured PCM with zero loss', async () => {
    const { standby, realtime } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    const invalidateStandby = vi.fn();
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return {
        socket,
        capabilities: ['realtime_reply_context'],
        ...(sockets.length === 1 ? { invalidate: invalidateStandby } : {}),
      };
    });
    standby.noteVoiceUsed();

    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open(); // Zombie standby stays OPEN locally but never sends ack/ready.

    const onError = vi.fn();
    const session = new realtime.VoiceRealtimeSession({ before: '', after: '', onError });
    const started = session.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(JSON.parse(sockets[0]!.sent[0]!)).toMatchObject({ type: 'start' });

    const f1 = new Int16Array([11, 22]);
    const f2 = new Int16Array([33, 44]);
    const f3 = new Int16Array([55, 66]);
    expect(session.sendPcm(f1)).toBe(true);
    expect(session.sendPcm(f2)).toBe(true);
    expect(session.sendPcm(f3)).toBe(true);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(1);

    // Crossing 1.2 s with zero server frame triggers immediate transparent failover WITHOUT
    // invalidating the cached voice token (the wire stalled, not the token).
    await vi.advanceTimersByTimeAsync(realtime.VOICE_STANDBY_ACK_TIMEOUT_MS);
    expect(invalidateStandby).not.toHaveBeenCalled();
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[1]?.[0]).toBe(realtime.VOICE_REALTIME_PATH);
    expect(onError).not.toHaveBeenCalled();
    expect(sockets[0]!.closeCalls).toContainEqual({ code: 1000, reason: 'standby_retry' });

    sockets[1]!.autoReady = true;
    sockets[1]!.open();
    await started;

    // Fresh non-standby socket received start + ALL 3 captured PCM frames in exact order!
    const freshFrames = sockets[1]!.sent.map((raw) => JSON.parse(raw) as { type: string; audio?: string });
    expect(freshFrames[0]).toMatchObject({ type: 'start' });
    expect(freshFrames.slice(1)).toEqual([
      { type: 'audio', audio: realtime.encodeVoiceRealtimePcm(f1) },
      { type: 'audio', audio: realtime.encodeVoiceRealtimePcm(f2) },
      { type: 'audio', audio: realtime.encodeVoiceRealtimePcm(f3) },
    ]);

    const finalPromise = session.finish();
    await vi.advanceTimersByTimeAsync(0);
    sockets[1]!.emitServer({ type: 'final', text: 'zero words lost', cleanup: 'success' });
    await expect(finalPromise).resolves.toEqual({ text: 'zero words lost', cleanup: 'success' });
    expect(onError).not.toHaveBeenCalled();
    surface.release();
  });

  it('retries once on standby invalid_token, surfaces standby_replay_overflow when > 128 frames arrive before ready, and passes model_quota_exhausted through without weak-connection warning', async () => {
    const { standby, realtime, liveness, dictation, transcription } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    const invalidateFirst = vi.fn();
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      sockets.push(socket);
      return {
        socket,
        capabilities: [],
        ...(sockets.length === 1 ? { invalidate: invalidateFirst } : {}),
      };
    });
    standby.noteVoiceUsed();
    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);

    // 1. Standby receives invalid_token -> invalidates token and transparently retries once.
    sockets[0]!.open();
    const onError1 = vi.fn();
    const s1 = new realtime.VoiceRealtimeSession({ before: '', after: '', onError: onError1 });
    const start1 = s1.start();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.emitServer({ type: 'error', code: 'invalid_token' });
    await vi.advanceTimersByTimeAsync(0);
    expect(invalidateFirst).toHaveBeenCalledTimes(1);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(2);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[1]?.[0]).toBe(realtime.VOICE_REALTIME_PATH);
    sockets[1]!.autoReady = true;
    sockets[1]!.open();
    await start1;
    expect(onError1).not.toHaveBeenCalled();
    s1.abort();
    await vi.advanceTimersByTimeAsync(0);

    // 2. Abort re-warmed sockets[2] as standby; > 128 frames before ready + drop -> surfaces
    //    standby_replay_overflow instead of retrying a truncated prefix.
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(3);
    sockets[2]!.open();
    const onError2 = vi.fn();
    const s2 = new realtime.VoiceRealtimeSession({ before: '', after: '', onError: onError2 });
    const start2 = s2.start();
    await vi.advanceTimersByTimeAsync(0);
    sockets[2]!.emitServer({ type: 'ack' });
    for (let i = 0; i < 129; i += 1) {
      expect(s2.sendPcm(new Int16Array([i, i + 1]))).toBe(true);
    }
    sockets[2]!.serverClose(1006, 'dropped');
    await expect(start2).rejects.toThrow('standby_replay_overflow');
    expect(onError2).toHaveBeenCalledTimes(1);
    expect(onError2.mock.calls[0]?.[0]?.message).toBe('standby_replay_overflow');

    // 3. s2 failed cleanly without re-warming; next explicit gesture warms sockets[3], then
    //    ShowPageVoiceDictation consumes it, gets model_quota_exhausted -> NO extra WS retry,
    //    NO post-failure re-warm, NO weak-connection notice, and HTTP fallback surfaces exact 429.
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_NUDGE_COOLDOWN_MS);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(3);
    surface.nudge();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(4);
    sockets[3]!.open();
    const onWeakConnection = vi.fn();
    const onLiveChange = vi.fn();
    const quotaError = new transcription.VoiceTranscriptionError('failed', { status: 429 });
    const finalize = vi.fn(async () => { throw quotaError; });
    let pipeline!: VoiceRecordingPipelineOptions;
    const d = new dictation.ShowPageVoiceDictation({
      before: '',
      after: '',
      onWeakConnection,
      onLiveChange,
    }, {
      getUserMedia: async () => ({ getTracks: () => [{ stop: vi.fn() }] }) as unknown as MediaStream,
      createQueue: () => ({ enqueue: async () => undefined }),
      createPipeline: (options) => {
        pipeline = options;
        return {
          start: async () => true,
          abort: vi.fn(),
          enableProgressiveFallback: vi.fn(),
          finish: () => {
            pipeline.onSegment(new Blob(['speech']), { durationMs: 2_000, final: true });
            pipeline.onStopped('finish', { pendingSegmentCount: 1 });
          },
        };
      },
      finalize,
    });
    await d.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(4);
    sockets[3]!.emitServer({ type: 'error', code: 'model_quota_exhausted' });
    await vi.advanceTimersByTimeAsync(0);
    expect(avibeFetchMock.openAvibeWebSocket).toHaveBeenCalledTimes(4);
    expect(onLiveChange).toHaveBeenCalledWith(false);
    expect(onWeakConnection).not.toHaveBeenCalled();
    expect(liveness.isRealtimeNetworkError(new Error('model_quota_exhausted'))).toBe(false);

    d.finish();
    await expect(d.done).rejects.toBe(quotaError);
    expect(onWeakConnection).not.toHaveBeenCalled();
    surface.release();
  });

  it('never opens a retry socket when consent is withdrawn before ready, and invalidates cached token when a CONNECTING standby socket fails before open', async () => {
    const { consent, standby, realtime } = await loadModules();
    const sockets: FakeStandbySocket[] = [];
    const invalidates: Array<ReturnType<typeof vi.fn>> = [];
    avibeFetchMock.openAvibeWebSocket.mockImplementation(async () => {
      const socket = new FakeStandbySocket();
      const invalidate = vi.fn();
      sockets.push(socket);
      invalidates.push(invalidate);
      return { socket, capabilities: [], invalidate };
    });
    standby.noteVoiceUsed();
    const surface = standby.retainVoiceRealtimeStandbySurface();
    await vi.advanceTimersByTimeAsync(0);
    sockets[0]!.open();

    // 1. Consent withdrawn mid-handshake before `ready`: fails immediately, closes socket 0,
    //    and opens ZERO second sockets (even after 60 s).
    const s1 = new realtime.VoiceRealtimeSession({ before: '', after: '' });
    const start1 = s1.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(s1.sendPcm(new Int16Array([1]))).toBe(true);
    consent.noteVoiceStatus({ consent: 'declined' });
    expect(s1.sendPcm(new Int16Array([2]))).toBe(false);
    await expect(start1).rejects.toThrow('realtime_consent_withdrawn');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sockets).toHaveLength(1);
    expect(sockets[0]!.readyState).toBe(WebSocket.CLOSED);

    // 2. Handshake / `finish()` timeout after `ack` while `ready` never arrives:
    //    fails with `realtime_timeout`, closes the standby socket, and opens ZERO retry socket.
    consent.noteVoiceStatus({ consent: 'granted' });
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(2);
    sockets[1]!.open();
    const sTimeout = new realtime.VoiceRealtimeSession({ before: '', after: '' });
    const finishTimeout = sTimeout.finish().catch((err: Error) => err.message);
    await vi.advanceTimersByTimeAsync(0);
    sockets[1]!.emitServer({ type: 'ack' });
    await vi.advanceTimersByTimeAsync(realtime.VOICE_REALTIME_FINISH_TIMEOUT_MS);
    expect(await finishTimeout).toBe('realtime_timeout');
    await vi.advanceTimersByTimeAsync(60_000);
    expect(sockets).toHaveLength(2);
    expect(sockets[1]!.readyState).toBe(WebSocket.CLOSED);

    // 3. Explicit nudge -> warm a CONNECTING standby socket -> closes before `open` (e.g. HTTP 401):
    //    DOES invalidate the cached token and retries once cleanly.
    surface.nudge();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(3);
    expect(sockets[2]!.readyState).toBe(WebSocket.CONNECTING);
    const s2 = new realtime.VoiceRealtimeSession({ before: '', after: '' });
    const start2 = s2.start();
    await vi.advanceTimersByTimeAsync(0);
    sockets[2]!.serverClose(1006, 'upgrade_rejected');
    await vi.advanceTimersByTimeAsync(0);
    expect(invalidates[2]).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(4);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[3]?.[0]).toBe(realtime.VOICE_REALTIME_PATH);
    sockets[3]!.autoReady = true;
    sockets[3]!.open();
    await start2;
    s2.abort();

    // 4. An unclaimed CONNECTING standby socket refused before `open` (close 1006, e.g. HTTP 401):
    //    must invalidate the cached cloud token immediately so the next press mints a fresh one,
    //    whereas an already-open standby socket dropping later (1006) keeps its valid token.
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(5);
    expect(sockets[4]!.readyState).toBe(WebSocket.CONNECTING);
    sockets[4]!.serverClose(1006, 'upgrade_rejected');
    expect(invalidates[4]).toHaveBeenCalledTimes(1);

    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_NUDGE_COOLDOWN_MS);
    surface.nudge();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(6);
    sockets[5]!.open();
    sockets[5]!.serverClose(1006, 'network_drop');
    expect(invalidates[5]).not.toHaveBeenCalled();

    surface.release();
    await vi.advanceTimersByTimeAsync(0);
  });

  it('re-warms standby on human chat-page activity (wheel/touchmove/pointerdown/keydown) after 85 s idle, ignores programmatic scroll, enforces cross-tab cooldown, and re-warms on signal-cancelled takes', async () => {
    const { standby, realtime } = await loadModules();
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
    expect(sockets).toHaveLength(1);

    // Let the standby socket expire naturally after 85 s idle.
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_IDLE_MS);
    expect(sockets[0]!.readyState).toBe(WebSocket.CLOSED);

    // Programmatic DOM `scroll` (e.g., Agent streaming in an unattended room) opens ZERO sockets.
    window.dispatchEvent(new Event('scroll'));
    document.dispatchEvent(new Event('scroll'));
    await vi.advanceTimersByTimeAsync(5_000);
    expect(sockets).toHaveLength(1);

    // Human wheel scroll on the chat page opens 1 fresh standby socket.
    window.dispatchEvent(new Event('wheel'));
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(2);
    sockets[1]!.open();

    // Cross-tab cooldown: if another tab just nudged (< 15 s ago) and this socket drops,
    // an immediate human gesture here waits for the shared localStorage cooldown.
    sockets[1]!.serverClose(1000, 'standby_timeout');
    window.localStorage.setItem('avibe:voice-standby-nudge:local', String(Date.now()));
    window.dispatchEvent(new Event('touchmove'));
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(2);

    // Once the 15 s cross-tab cooldown passes, touchmove opens a fresh standby socket.
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_NUDGE_COOLDOWN_MS);
    window.dispatchEvent(new Event('touchmove'));
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(3);
    sockets[2]!.open();

    // Signal-first cancellation (abortController.abort() BEFORE session.abort(), matching
    // Composer's abort path) MUST re-warm one fresh standby socket for the next press.
    const abortController = new AbortController();
    const sCancel = new realtime.VoiceRealtimeSession({
      before: '',
      after: '',
      signal: abortController.signal,
    });
    sockets[2]!.autoReady = true;
    await sCancel.start();
    abortController.abort();
    sCancel.abort();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(4);
    expect(avibeFetchMock.openAvibeWebSocket.mock.calls[3]?.[0]).toBe(standby.VOICE_REALTIME_STANDBY_PATH);
    sockets[3]!.open();

    // Leaving chat closes the socket and detaches listeners: human activity on non-chat pages opens 0 sockets.
    surface.release();
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets[3]!.readyState).toBe(WebSocket.CLOSED);
    await vi.advanceTimersByTimeAsync(standby.VOICE_STANDBY_NUDGE_COOLDOWN_MS);
    window.dispatchEvent(new Event('pointerdown'));
    window.dispatchEvent(new Event('keydown'));
    window.dispatchEvent(new Event('wheel'));
    await vi.advanceTimersByTimeAsync(0);
    expect(sockets).toHaveLength(4);
  });
});
