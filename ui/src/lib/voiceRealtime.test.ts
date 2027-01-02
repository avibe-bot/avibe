import { afterEach, describe, expect, it, vi } from 'vitest';

import {
  encodeVoiceRealtimePcm,
  parseVoiceRealtimeMessage,
  VoiceRealtimeSession,
  VOICE_REALTIME_PROTOCOL,
} from './voiceRealtime';
import { noteVoiceStatus } from './voiceConsent';

class FakeSocket {
  readyState = 0;
  autoReady = true;
  autoFinal = true;
  sent: string[] = [];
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

  close(): void {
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

  it('parses optional asrFinishMs and cleanupMs on final frames, exposes them in timings(), and ignores late final after abort', async () => {
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'final',
      text: '你好',
      cleanup: 'success',
      asrFinishMs: 215.4,
      cleanupMs: 412.6,
    }))).toEqual({
      type: 'final',
      text: '你好',
      cleanup: 'success',
      asrFinishMs: 215,
      cleanupMs: 413,
    });
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'final',
      text: '你好',
      cleanup: 'fallback',
      asrFinishMs: -1,
      cleanupMs: 'bad',
    }))).toEqual({
      type: 'final',
      text: '你好',
      cleanup: 'fallback',
    });

    const socket = new FakeSocket();
    socket.autoFinal = false;
    const session = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(socket),
    });
    const started = session.start();
    socket.open();
    await started;
    const finished = session.finish();
    await vi.waitFor(() => expect(socket.sent.some((s) => JSON.parse(s).type === 'finish')).toBe(true));
    socket.emit('message', {
      data: JSON.stringify({
        type: 'final',
        text: '测试结果',
        cleanup: 'success',
        asrFinishMs: 180,
        cleanupMs: 390,
      }),
    });
    await expect(finished).resolves.toEqual({
      text: '测试结果',
      cleanup: 'success',
      asrFinishMs: 180,
      cleanupMs: 390,
    });
    expect(session.timings()).toMatchObject({ asrFinishMs: 180, cleanupMs: 390 });

    // An aborted session ignores any late `final` frame so HTTP fallback never inherits realtime split timings.
    const lateSocket = new FakeSocket();
    lateSocket.autoFinal = false;
    const abortedSession = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(lateSocket),
    });
    const lateStart = abortedSession.start();
    lateSocket.open();
    await lateStart;
    abortedSession.abort();
    lateSocket.emit('message', {
      data: JSON.stringify({
        type: 'final',
        text: 'late',
        cleanup: 'success',
        asrFinishMs: 99,
        cleanupMs: 222,
      }),
    });
    expect(abortedSession.timings().asrFinishMs).toBeUndefined();
    expect(abortedSession.timings().cleanupMs).toBeUndefined();
  });

  it('parses ready streamCleanup capability and emits cleanup progress frames while staying backwards-compatible with older servers', async () => {
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'ready',
      protocol: VOICE_REALTIME_PROTOCOL,
      streamCleanup: true,
      streamCleanupMinChars: 90,
    }))).toEqual({
      type: 'ready',
      protocol: VOICE_REALTIME_PROTOCOL,
      streamCleanup: true,
      streamCleanupMinChars: 90,
    });
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'ready',
      protocol: VOICE_REALTIME_PROTOCOL,
    }))).toEqual({
      type: 'ready',
      protocol: VOICE_REALTIME_PROTOCOL,
    });
    expect(parseVoiceRealtimeMessage(JSON.stringify({
      type: 'cleanup',
      text: '第一句，',
      rest: '第二句原话。',
      spokenEnd: 5,
    }))).toEqual({
      type: 'cleanup',
      text: '第一句，',
      rest: '第二句原话。',
      spokenEnd: 5,
    });

    // Old server without streamCleanup -> streamCleanupMinChars() stays null
    const oldSocket = new FakeSocket();
    const oldSession = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(oldSocket),
    });
    const oldStart = oldSession.start();
    oldSocket.open();
    await oldStart;
    expect(oldSession.streamCleanupMinChars()).toBeNull();
    oldSession.abort();

    // New server with streamCleanup -> exposes threshold and streams progress frames until final/abort
    const newSocket = new FakeSocket();
    newSocket.autoReady = false;
    newSocket.autoFinal = false;
    const progress: Array<{ text: string; rest: string; spokenEnd: number }> = [];
    const newSession = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(newSocket),
      onCleanupProgress: (update) => progress.push(update),
    });
    const newStart = newSession.start();
    newSocket.open();
    await vi.waitFor(() => expect(newSocket.sent.some((s) => JSON.parse(s).type === 'start')).toBe(true));
    newSocket.emit('message', {
      data: JSON.stringify({
        type: 'ready',
        protocol: VOICE_REALTIME_PROTOCOL,
        streamCleanup: true,
        streamCleanupMinChars: 90,
      }),
    });
    await newStart;
    expect(newSession.streamCleanupMinChars()).toBe(90);

    const finished = newSession.finish();
    await vi.waitFor(() => expect(newSocket.sent.some((s) => JSON.parse(s).type === 'finish')).toBe(true));
    newSocket.emit('message', {
      data: JSON.stringify({ type: 'cleanup', text: '', rest: '原话第一句。原话第二句。', spokenEnd: 0 }),
    });
    newSocket.emit('message', {
      data: JSON.stringify({ type: 'cleanup', text: '整理第一句。', rest: '原话第二句。', spokenEnd: 6 }),
    });
    newSocket.emit('message', {
      data: JSON.stringify({ type: 'final', text: '整理第一句。整理第二句。', cleanup: 'success' }),
    });
    await expect(finished).resolves.toEqual({ text: '整理第一句。整理第二句。', cleanup: 'success' });
    expect(newSession.cleanupOutcome()).toBe('success');
    // Any stray cleanup frame after final is ignored
    newSocket.emit('message', {
      data: JSON.stringify({ type: 'cleanup', text: 'late', rest: '', spokenEnd: 12 }),
    });
    expect(progress).toEqual([
      { text: '', rest: '原话第一句。原话第二句。', spokenEnd: 0 },
      { text: '整理第一句。', rest: '原话第二句。', spokenEnd: 6 },
    ]);

    // Fallback final reports cleanupOutcome() === 'fallback'
    const fallbackSocket = new FakeSocket();
    fallbackSocket.autoReady = false;
    fallbackSocket.autoFinal = false;
    const fallbackSession = new VoiceRealtimeSession({
      before: '',
      after: '',
      openSocket: connect(fallbackSocket),
    });
    const fbStart = fallbackSession.start();
    fallbackSocket.open();
    await vi.waitFor(() => expect(fallbackSocket.sent.some((s) => JSON.parse(s).type === 'start')).toBe(true));
    fallbackSocket.emit('message', {
      data: JSON.stringify({ type: 'ready', protocol: VOICE_REALTIME_PROTOCOL, streamCleanup: true }),
    });
    await fbStart;
    expect(fallbackSession.cleanupOutcome()).toBeNull();
    const fbFinished = fallbackSession.finish();
    await vi.waitFor(() => expect(fallbackSocket.sent.some((s) => JSON.parse(s).type === 'finish')).toBe(true));
    fallbackSocket.emit('message', {
      data: JSON.stringify({ type: 'final', text: '原话兜底。', cleanup: 'fallback' }),
    });
    await expect(fbFinished).resolves.toEqual({ text: '原话兜底。', cleanup: 'fallback' });
    expect(fallbackSession.cleanupOutcome()).toBe('fallback');
  });
});

