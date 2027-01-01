import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  encodeVoiceRealtimePcm,
  parseVoiceRealtimeMessage,
  VoiceRealtimeSession,
  VOICE_REALTIME_PATH,
  VOICE_REALTIME_PROTOCOL,
  VOICE_STANDBY_ACK_TIMEOUT_MS,
} from './voiceRealtime';
import { isRealtimeNetworkError } from './voiceLiveLiveness';
import { noteVoiceStatus } from './voiceConsent';

class FakeSocket {
  readyState = 0;
  autoReady = true;
  autoFinal = true;
  sent: string[] = [];
  closeReason?: string;
  private readonly listeners = new Map<string, Set<(event: unknown) => void>>();

  addEventListener(type: string, listener: (event: unknown) => void): void {
    const listeners = this.listeners.get(type) ?? new Set();
    listeners.add(listener);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type: string, listener: (event: unknown) => void): void {
    this.listeners.get(type)?.delete(listener);
  }

  send(value: string): void {
    this.sent.push(value);
    const message = JSON.parse(value) as { type?: string };
    if (message.type === 'start' && this.autoReady) {
      this.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    }
    if (message.type === 'finish' && this.autoFinal) {
      this.emit('message', {
        data: JSON.stringify({ type: 'final', text: '最终文本', cleanup: 'success' }),
      });
    }
  }

  close(_code?: number, reason?: string): void {
    this.closeReason = reason;
    this.readyState = 3;
    this.emit('close', {});
  }

  open(): void {
    this.readyState = 1;
    this.emit('open', {});
  }

  emit(type: string, event: unknown): void {
    for (const listener of this.listeners.get(type) ?? []) listener(event);
  }
}

const connect = (socket: FakeSocket, capabilities: string[] = []) =>
  async () => ({ socket: socket as unknown as WebSocket, capabilities });

const startFrame = (socket: FakeSocket): Record<string, unknown> =>
  JSON.parse(socket.sent.find((frame) => JSON.parse(frame).type === 'start') ?? 'null');

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

describe('voice realtime client protocol', () => {
  it('validates server events and keeps the final text distinct from preview', () => {
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'preview',
      text: '临时',
      stash: '尾部',
    }))).toEqual({ type: 'preview', text: '临时', stash: '尾部' });
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'final',
      text: '最终',
      cleanup: 'success',
    }))).toEqual({ type: 'final', text: '最终', cleanup: 'success' });
    expect(parseVoiceRealtimeMessage(JSON.stringify({ type: 'ready', protocol: 'other' }))).toBeNull();
  });

  it('encodes little-endian PCM as base64', () => {
    expect(encodeVoiceRealtimePcm(new Int16Array([0x0102, -2]))).toBe('AgH+/w==');
  });

  it('buffers the first PCM chunks until the upstream handshake is ready', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const start = session.start();
    // Buffers up to 128 x 100 ms PCM chunks (12.8 s) safely while WS handshakes.
    const chunk100ms = new Int16Array(1_600);
    chunk100ms[0] = 1;
    for (let i = 0; i < 128; i += 1) {
      expect(session.sendPcm(chunk100ms)).toBe(true);
    }
    socket.open();
    await start;
    expect(socket.sent.filter((frame) => JSON.parse(frame).type === 'audio')).toHaveLength(128);
    await expect(session.finish()).resolves.toEqual({
      text: '最终文本',
      cleanup: 'success',
    });
  });

  it('sends nothing, neither context nor buffered audio, once aborted while the socket was opening', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const sockets = [new FakeSocket(), new FakeSocket()];
    // Aborted before the socket is handed over, and before it opens.
    for (const [index, socket] of sockets.entries()) {
      let hand!: () => void;
      const session = new VoiceRealtimeSession({
        before: 'draft',
        after: '',
        openSocket: () => new Promise((resolve) => {
          hand = () => resolve({ socket: socket as unknown as WebSocket, capabilities: [] });
        }),
      });
      const started = session.start().catch((error: unknown) => error);
      session.sendPcm(new Int16Array([1, 2]));
      if (index === 1) {
        hand();
        await Promise.resolve();
        await Promise.resolve();
      }
      session.abort();
      hand();
      await Promise.resolve();
      socket.open();
      await expect(started).resolves.toBeInstanceOf(Error);
      expect(socket.sent).toEqual([]);
      expect(socket.readyState).not.toBe(0);
    }
  });

  it('preserves a socket failure that happens before finish', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const start = session.start();
    socket.open();
    await start;

    socket.close();

    await expect(session.finish()).rejects.toThrow('realtime_closed');
  });

  it('closes a socket when the handshake deadline expires', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    socket.autoReady = false;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const start = session.start();
    await Promise.resolve();
    socket.open();
    const expectation = expect(start).rejects.toThrow('realtime_timeout');
    await vi.advanceTimersByTimeAsync(8_000);

    await expectation;
    expect(socket.readyState).toBe(3);
  });

  // ui/design: composer/voice-consent/*
  it('closes an open take and sends no more audio once this account takes back its yes', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    const onError = vi.fn();
    const session = new VoiceRealtimeSession({ before: '', after: '', onError, openSocket: connect(socket) });
    try {
      noteVoiceStatus({ available: true, consent: 'granted' });
      const start = session.start();
      socket.open();
      await start;
      expect(session.sendPcm(new Int16Array([1]))).toBe(true);
      const sent = socket.sent.length;

      noteVoiceStatus({ available: true, consent: 'declined' });
      expect(session.sendPcm(new Int16Array([2]))).toBe(false);
      expect(socket.sent).toHaveLength(sent);
      expect(socket.readyState).toBe(3);
      expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: 'realtime_consent_withdrawn' }));
    } finally {
      noteVoiceStatus({ available: true });
    }
  });

  it('reports an active socket failure and stops accepting PCM', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    const onError = vi.fn();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      onError,
      openSocket: connect(socket),
    });
    const start = session.start();
    socket.open();
    await start;

    socket.close();

    expect(onError).toHaveBeenCalledWith(expect.objectContaining({ message: 'realtime_closed' }));
    expect(session.sendPcm(new Int16Array([1]))).toBe(false);
  });

  it('rejects the open phase when the socket fails before opening', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const start = session.start();
    await Promise.resolve();
    socket.emit('error', {});

    await expect(start).rejects.toThrow('realtime_socket_error');
    expect(socket.readyState).toBe(3);
  });

  it('closes the socket when finalization times out', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    socket.autoFinal = false;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const start = session.start();
    await Promise.resolve();
    socket.open();
    await start;
    const finish = session.finish();
    const expectation = expect(finish).rejects.toThrow('realtime_timeout');

    await vi.advanceTimersByTimeAsync(20_000);

    await expectation;
    expect(socket.readyState).toBe(3);
  });

  it.each([
    ['a backend that declares both', ['realtime_reply_context', 'realtime_user_previous_context'], { reply: '先跑 make release', user_previous: '部署前要做什么' }],
    ['a backend that declares reply context only', ['realtime_reply_context'], { reply: '先跑 make release' }],
    ['a backend that declares the user\'s previous message only', ['realtime_user_previous_context'], { user_previous: '部署前要做什么' }],
    ['a backend without either capability', [], {}],
  ])('sends each context text in start only for %s', async (_case, capabilities, expected) => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '前文',
      after: '后文',
      context: { reply: '先跑 make release', userPrevious: '部署前要做什么' },
      openSocket: connect(socket, capabilities),
    });
    const start = session.start();
    socket.open();
    await start;

    expect(startFrame(socket)).toEqual({ type: 'start', before: '前文', after: '后文', ...expected });
  });

  it.each([
    ['a backend that declares reply context (it has accepted `vocabulary` since before)', ['realtime_reply_context'], true],
    ['a backend that declares nothing', [], false],
  ])('sends the names to hear exactly in start only for %s', async (_case, capabilities, included) => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      context: { vocabulary: ['歪比', 'Product'] },
      openSocket: connect(socket, capabilities),
    });
    const start = session.start();
    socket.open();
    await start;

    expect(startFrame(socket)).toEqual({ type: 'start', before: '', after: '', ...(included ? { vocabulary: ['歪比', 'Product'] } : {}) });
  });

  it('sends empty context texts as nothing', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      context: { reply: '  ', userPrevious: '' },
      openSocket: connect(socket, ['realtime_reply_context', 'realtime_user_previous_context']),
    });
    const start = session.start();
    socket.open();
    await start;

    expect(startFrame(socket)).toEqual({ type: 'start', before: '', after: '' });
  });

  it('cuts each context text to its newest 8,000 characters', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const socket = new FakeSocket();
    const reply = `${'旧'.repeat(10)}${'x'.repeat(8_000)}`;
    const userPrevious = `${'早'.repeat(5)}${'y'.repeat(7_999)}末`;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      context: { reply, userPrevious },
      openSocket: connect(socket, ['realtime_reply_context', 'realtime_user_previous_context']),
    });
    const start = session.start();
    socket.open();
    await start;

    expect(startFrame(socket).reply).toBe('x'.repeat(8_000));
    expect(startFrame(socket).user_previous).toBe(`${'y'.repeat(7_999)}末`);
  });

  it('waits for a context still loading, and starts without one that does not come', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { OPEN: 1 });
    const loaded = new FakeSocket();
    let resolveContext: (context: { reply: string }) => void = () => undefined;
    const loading = new VoiceRealtimeSession({
      before: '',
      after: '',
      context: new Promise((resolve) => { resolveContext = resolve; }),
      openSocket: connect(loaded, ['realtime_reply_context']),
    });
    const first = loading.start();
    loaded.open();
    await vi.advanceTimersByTimeAsync(200);
    expect(loaded.sent).toHaveLength(0);
    resolveContext({ reply: '刚到的回复' });
    await first;
    expect(startFrame(loaded).reply).toBe('刚到的回复');

    const stalled = new FakeSocket();
    const late = new VoiceRealtimeSession({
      before: '',
      after: '',
      context: new Promise(() => undefined),
      openSocket: connect(stalled, ['realtime_reply_context']),
    });
    const second = late.start();
    stalled.open();
    await vi.advanceTimersByTimeAsync(1_500);
    await second;
    expect(startFrame(stalled)).toEqual({ type: 'start', before: '', after: '' });
  });

  it('drops the token of a socket that never became ready, and keeps it after a ready one', async () => {
    const refused = new FakeSocket();
    const invalidateRefused = vi.fn();
    const failing = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: async () => ({ socket: refused as unknown as WebSocket, capabilities: [], invalidate: invalidateRefused }),
    });
    const started = failing.start();
    refused.close();
    await expect(started).rejects.toThrow('realtime_closed');
    expect(invalidateRefused).toHaveBeenCalledOnce();

    const accepted = new FakeSocket();
    const invalidateAccepted = vi.fn();
    const working = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: async () => ({ socket: accepted as unknown as WebSocket, capabilities: [], invalidate: invalidateAccepted }),
    });
    const ready = working.start();
    accepted.open();
    await ready;
    accepted.close();
    expect(invalidateAccepted).not.toHaveBeenCalled();
  });

  it('pipelines buffered and live PCM frames immediately after start while ready is still pending', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    socket.autoReady = false;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const started = session.start();
    expect(session.sendPcm(new Int16Array([1, 2]))).toBe(true);
    socket.open();
    await vi.waitFor(() => {
      expect(socket.sent.map((frame) => JSON.parse(frame).type)).toEqual(['start', 'audio']);
    });
    expect(session.sendPcm(new Int16Array([3, 4]))).toBe(true);
    expect(socket.sent.map((frame) => JSON.parse(frame).type)).toEqual(['start', 'audio', 'audio']);
    socket.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    await started;
    await expect(session.finish()).resolves.toEqual({ text: '最终文本', cleanup: 'success' });
  });

  it('records tokenMs, wsOpenMs, and readyMs handshake timings across success and partial failure', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    const socket = new FakeSocket();
    socket.autoReady = false;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: async () => {
        await new Promise((resolve) => setTimeout(resolve, 120));
        return { socket: socket as unknown as WebSocket, capabilities: [] };
      },
    });
    const started = session.start();
    await vi.advanceTimersByTimeAsync(120);
    await vi.advanceTimersByTimeAsync(340);
    socket.open();
    await vi.advanceTimersByTimeAsync(210);
    socket.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    await started;
    expect(session.timings()).toEqual({ tokenMs: 120, wsOpenMs: 340, readyMs: 210 });

    const failedSocket = new FakeSocket();
    failedSocket.autoReady = false;
    const failing = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
        return { socket: failedSocket as unknown as WebSocket, capabilities: [] };
      },
    });
    const failedStart = failing.start();
    const caught = failedStart.catch((error) => error);
    await vi.advanceTimersByTimeAsync(50);
    await vi.advanceTimersByTimeAsync(180);
    failedSocket.open();
    await vi.advanceTimersByTimeAsync(90);
    failedSocket.close();
    expect(await caught).toBeInstanceOf(Error);
    expect(failing.timings()).toEqual({ tokenMs: 50, wsOpenMs: 180 });
  });

  it('invalidates the refused token synchronously before onError even when onError immediately aborts for a reconnect', async () => {
    const order: string[] = [];
    const refused = new FakeSocket();
    const invalidate = vi.fn(() => {
      order.push('invalidate');
    });
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: async () => ({ socket: refused as unknown as WebSocket, capabilities: [], invalidate }),
      onError: () => {
        order.push('onError');
        session.abort();
      },
    });
    const started = session.start();
    const caught = started.catch((error) => error);
    await Promise.resolve();
    refused.emit('error');
    refused.close();
    expect(await caught).toBeInstanceOf(Error);
    expect(invalidate).toHaveBeenCalledOnce();
    expect(order).toEqual(['invalidate', 'onError']);
  });

  it('parses wire acks, emits onWireEcho on ack/ready/preview, and reports wireBackedUp while connecting or buffered', async () => {
    vi.stubGlobal('WebSocket', { OPEN: 1, CLOSED: 3 });
    expect(parseVoiceRealtimeMessage(JSON.stringify({ type: 'ack' }))).toEqual({ type: 'ack' });

    const socket = new FakeSocket() as FakeSocket & { bufferedAmount: number };
    socket.autoReady = false;
    socket.bufferedAmount = 0;
    const echoes: string[] = [];
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
      onWireEcho: (kind) => echoes.push(kind),
    });

    // Before WS open: outbound audio queues in pendingAudio -> wireBackedUp() is true.
    expect(session.wireBackedUp()).toBe(true);
    const started = session.start();
    session.sendPcm(new Int16Array([1, 2]));
    expect(session.wireBackedUp()).toBe(true);

    socket.open();
    await vi.waitFor(() => expect(socket.sent.length).toBeGreaterThanOrEqual(2));
    // Drained with bufferedAmount === 0 -> wireBackedUp() is false.
    expect(session.wireBackedUp()).toBe(false);

    // Server ack before upstream ready counts as wire echo!
    socket.emit('message', { data: JSON.stringify({ type: 'ack' }) });
    socket.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    await started;
    socket.emit('message', { data: JSON.stringify({ type: 'preview', text: 'hi', stash: '' }) });
    expect(echoes).toEqual(['ack', 'ready', 'preview']);

    // Non-zero socket.bufferedAmount reports wireBackedUp() === true until drained.
    socket.bufferedAmount = 16_384;
    expect(session.wireBackedUp()).toBe(true);
    socket.bufferedAmount = 0;
    expect(session.wireBackedUp()).toBe(false);
    session.abort();

    // Realistic draining socket: send() adds bytes synchronously, drains next turn;
    // onWireSend must observe bufferedAmount BEFORE the newly sent frame is added.
    const draining = new FakeSocket() as FakeSocket & { bufferedAmount: number };
    draining.autoReady = false;
    draining.bufferedAmount = 0;
    const origSend = draining.send.bind(draining);
    draining.send = (data: string) => {
      draining.bufferedAmount += data.length;
      origSend(data);
    };
    const sendBackedUp: boolean[] = [];
    const s2 = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(draining),
      onWireSend: (backedUp) => sendBackedUp.push(backedUp),
    });
    const started2 = s2.start();
    draining.open();
    await vi.waitFor(() => expect(draining.sent).toHaveLength(1));
    draining.bufferedAmount = 0;
    // Frame 1: drained before send -> onWireSend(false), even though bufferedAmount > 0 right after send!
    expect(s2.sendPcm(new Int16Array([1, 2]))).toBe(true);
    expect(draining.bufferedAmount).toBeGreaterThan(0);
    expect(sendBackedUp).toEqual([false]);
    // Frame 2 without draining: previous frame still buffered -> onWireSend(true)!
    expect(s2.sendPcm(new Int16Array([3, 4]))).toBe(true);
    expect(sendBackedUp).toEqual([false, true]);
    // Drain before frame 3 -> onWireSend(false) again!
    draining.bufferedAmount = 0;
    expect(s2.sendPcm(new Int16Array([5, 6]))).toBe(true);
    expect(sendBackedUp).toEqual([false, true, false]);
    draining.emit('message', { data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL }) });
    await started2;
    s2.abort();
  });

  it('uses an already-open standby socket with wsOpenMs = 0 and skips opening a fresh socket', async () => {
    const standbySocket = new FakeSocket();
    standbySocket.readyState = WebSocket.OPEN;
    standbySocket.autoFinal = false;
    const openSocket = vi.fn();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket,
      takeStandby: () => ({
        connection: { socket: standbySocket as unknown as WebSocket, capabilities: ['realtime_reply_context'] },
        alreadyOpen: true,
        openedAt: Date.now() - 10_000,
      }),
    });

    await session.start();
    expect(openSocket).not.toHaveBeenCalled();
    expect(session.timings().wsOpenMs).toBe(0);
    expect(session.timings().tokenMs).toBe(0);
    expect(JSON.parse(standbySocket.sent[0]!)).toMatchObject({ type: 'start' });

    const finalPromise = session.finish();
    await vi.waitFor(() => expect(standbySocket.sent.some((raw) => JSON.parse(raw).type === 'finish')).toBe(true));
    standbySocket.emit('message', { data: JSON.stringify({ type: 'final', text: 'instant', cleanup: 'success' }) });
    await expect(finalPromise).resolves.toEqual({ text: 'instant', cleanup: 'success' });
  });

  it('recovers a silent half-open zombie standby socket after 1.2 s without ack, opens a fresh socket, and replays all captured PCM with zero loss', async () => {
    vi.useFakeTimers();
    const zombieStandby = new FakeSocket();
    zombieStandby.autoReady = false;
    zombieStandby.autoFinal = false;
    zombieStandby.readyState = WebSocket.OPEN;
    const freshSocket = new FakeSocket();
    freshSocket.autoFinal = false;
    const invalidate = vi.fn();
    const openSocket = vi.fn(async () => ({
      socket: freshSocket as unknown as WebSocket,
      capabilities: ['realtime_reply_context'],
    }));
    const onError = vi.fn();

    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket,
      takeStandby: () => ({
        connection: { socket: zombieStandby as unknown as WebSocket, capabilities: ['realtime_reply_context'], invalidate },
        alreadyOpen: true,
        openedAt: Date.now() - 30_000,
      }),
      onError,
    });

    const started = session.start();
    await vi.advanceTimersByTimeAsync(0);
    expect(JSON.parse(zombieStandby.sent[0]!)).toMatchObject({ type: 'start' });

    // Record 3 distinct PCM frames while zombie standby stays completely silent (no ack/ready).
    const f1 = new Int16Array([11, 22]);
    const f2 = new Int16Array([33, 44]);
    const f3 = new Int16Array([55, 66]);
    expect(session.sendPcm(f1)).toBe(true);
    expect(session.sendPcm(f2)).toBe(true);
    expect(session.sendPcm(f3)).toBe(true);
    expect(openSocket).not.toHaveBeenCalled();

    // Crossing 1.2 s with zero server frame triggers immediate transparent failover!
    await vi.advanceTimersByTimeAsync(VOICE_STANDBY_ACK_TIMEOUT_MS);
    expect(invalidate).toHaveBeenCalledTimes(1);
    expect(openSocket).toHaveBeenCalledTimes(1);
    expect(openSocket.mock.calls[0]?.[0]).toBe(VOICE_REALTIME_PATH);
    expect(onError).not.toHaveBeenCalled();
    expect(zombieStandby.closeReason).toBe('standby_retry');

    freshSocket.open();
    await started;

    // Fresh socket received start + ALL 3 captured PCM frames in exact order!
    const freshFrames = freshSocket.sent.map((raw) => JSON.parse(raw) as { type: string; audio?: string });
    expect(freshFrames[0]).toMatchObject({ type: 'start' });
    expect(freshFrames.slice(1)).toEqual([
      { type: 'audio', audio: encodeVoiceRealtimePcm(f1) },
      { type: 'audio', audio: encodeVoiceRealtimePcm(f2) },
      { type: 'audio', audio: encodeVoiceRealtimePcm(f3) },
    ]);

    const finalPromise = session.finish();
    await vi.advanceTimersByTimeAsync(0);
    freshSocket.emit('message', { data: JSON.stringify({ type: 'final', text: 'zero words lost', cleanup: 'success' }) });
    await expect(finalPromise).resolves.toEqual({ text: 'zero words lost', cleanup: 'success' });
    expect(onError).not.toHaveBeenCalled();
  });

  it('retries once with a fresh token when standby receives invalid_token, but surfaces model_quota_exhausted directly without retrying or flagging weak network', async () => {
    // 1. Rotated/expired token on standby -> invalidates token and retries once cleanly.
    const expiredStandby = new FakeSocket();
    expiredStandby.autoReady = false;
    expiredStandby.readyState = WebSocket.OPEN;
    const freshSocket = new FakeSocket();
    const invalidate = vi.fn();
    const openSocket = vi.fn(async () => ({ socket: freshSocket as unknown as WebSocket, capabilities: [] }));
    const onError = vi.fn();
    const s1 = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket,
      takeStandby: () => ({
        connection: { socket: expiredStandby as unknown as WebSocket, capabilities: [], invalidate },
        alreadyOpen: true,
        openedAt: Date.now(),
      }),
      onError,
    });
    const start1 = s1.start();
    await vi.waitFor(() => expect(expiredStandby.sent).toHaveLength(1));
    expiredStandby.emit('message', { data: JSON.stringify({ type: 'error', code: 'invalid_token' }) });
    await vi.waitFor(() => expect(openSocket).toHaveBeenCalledTimes(1));
    expect(invalidate).toHaveBeenCalledTimes(1);
    freshSocket.open();
    await start1;
    expect(onError).not.toHaveBeenCalled();
    s1.abort();

    // 2. Quota/concurrency refusal on standby -> does NOT open a second WS, emits exact code,
    //    and is classified as non-network so UI never falsely warns "Weak connection".
    const quotaStandby = new FakeSocket();
    quotaStandby.autoReady = false;
    quotaStandby.readyState = WebSocket.OPEN;
    const openSocket2 = vi.fn();
    const onError2 = vi.fn();
    const s2 = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: openSocket2,
      takeStandby: () => ({
        connection: { socket: quotaStandby as unknown as WebSocket, capabilities: [] },
        alreadyOpen: true,
        openedAt: Date.now(),
      }),
      onError: onError2,
    });
    const start2 = s2.start();
    await vi.waitFor(() => expect(quotaStandby.sent).toHaveLength(1));
    quotaStandby.emit('message', { data: JSON.stringify({ type: 'error', code: 'model_quota_exhausted' }) });
    await expect(start2).rejects.toThrow('model_quota_exhausted');
    expect(openSocket2).not.toHaveBeenCalled();
    expect(onError2).toHaveBeenCalledTimes(1);
    expect(isRealtimeNetworkError(onError2.mock.calls[0]?.[0])).toBe(false);
  });

  it('surfaces standby_replay_overflow instead of silently retrying a truncated prefix when > 128 frames arrive before ready', async () => {
    const slowStandby = new FakeSocket();
    slowStandby.autoReady = false;
    slowStandby.readyState = WebSocket.OPEN;
    const openSocket = vi.fn();
    const onError = vi.fn();
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket,
      takeStandby: () => ({
        connection: { socket: slowStandby as unknown as WebSocket, capabilities: [] },
        alreadyOpen: true,
        openedAt: Date.now(),
      }),
      onError,
    });

    const started = session.start();
    await vi.waitFor(() => expect(slowStandby.sent).toHaveLength(1));
    // Server acks so zombie timer stops, then 129 frames arrive before `ready`, overflowing replay.
    slowStandby.emit('message', { data: JSON.stringify({ type: 'ack' }) });
    for (let i = 0; i < 129; i += 1) {
      expect(session.sendPcm(new Int16Array([i, i + 1]))).toBe(true);
    }
    slowStandby.close(1006, 'dropped');
    await expect(started).rejects.toThrow('standby_replay_overflow');
    // Must NOT open a fresh realtime socket with truncated audio; surfaces error so HTTP takes over.
    expect(openSocket).not.toHaveBeenCalled();
    expect(onError).toHaveBeenCalledTimes(1);
    expect(onError.mock.calls[0]?.[0]?.message).toBe('standby_replay_overflow');
  });
});

