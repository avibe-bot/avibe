import {
  CloudUnavailableError,
  openAvibeWebSocket,
  type AvibeWebSocket,
  type AvibeWebSocketConnection,
} from './avibeFetch';
import { resolveVoiceContext, type VoiceContextSource } from './voiceContext';
import { voiceSendAllowed } from './voiceConsent';

export const VOICE_REALTIME_PATH = '/api/cloud/voice/realtime';
export const VOICE_REALTIME_PROTOCOL = 'avibe-asr-v1';
export const VOICE_REALTIME_HANDSHAKE_TIMEOUT_MS = 8_000;
export const VOICE_REALTIME_FINISH_TIMEOUT_MS = 20_000;
const MAX_PENDING_AUDIO_FRAMES = 128;
// avibe.bot declares these on the user token when its strict `start` schema
// accepts `reply` and `user_previous`; any older backend would close the socket
// on an undeclared field.
const REPLY_CONTEXT_CAPABILITY = 'realtime_reply_context';
// `start.vocabulary` (the names to hear exactly) predates `realtime_reply_context` on avibe.bot, so
// a backend declaring that accepts it.
const USER_PREVIOUS_CONTEXT_CAPABILITY = 'realtime_user_previous_context';

export type VoiceRealtimePreview = { text: string; stash: string };
export type VoiceRealtimeFinal = { text: string; cleanup: 'success' | 'fallback' };

export type VoiceRealtimeOptions = {
  before: string;
  after: string;
  language?: string;
  /** The conversation this dictation is spoken into; recognition context only. Never log it.
   *  One still loading is waited for briefly while the socket opens (`resolveVoiceContext`). */
  context?: VoiceContextSource;
  signal?: AbortSignal;
  openSocket?: (
    path: string,
    protocol: string,
    signal?: AbortSignal,
  ) => Promise<AvibeWebSocketConnection>;
  onReady?: () => void;
  onPreview?: (preview: VoiceRealtimePreview) => void;
  /** Called from `sendPcm` with whether outbound audio was already backed up *before* queuing
   *  the new frame (socket not open/started, pending JS frames, or non-zero `bufferedAmount`). */
  onWireSend?: (backedUp: boolean) => void;
  /** Called whenever a server frame proves the realtime wire answered (`ack`, `ready`, `preview`). */
  onWireEcho?: (kind: 'ack' | 'ready' | 'preview') => void;
  onError?: (error: Error) => void;
};

const asError = (code: string): Error => {
  const error = new Error(code);
  error.name = 'VoiceRealtimeError';
  return error;
};

export const encodeVoiceRealtimePcm = (samples: Int16Array<ArrayBuffer>): string => {
  const bytes = new Uint8Array(samples.buffer, samples.byteOffset, samples.byteLength);
  let binary = '';
  const blockSize = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += blockSize) {
    const block = bytes.subarray(offset, offset + blockSize);
    binary += String.fromCharCode(...block);
  }
  return btoa(binary);
};

export const parseVoiceRealtimeMessage = (value: unknown):
  | { type: 'ack' }
  | { type: 'ready'; protocol: string }
  | { type: 'preview'; text: string; stash: string }
  | { type: 'final'; text: string; cleanup: 'success' | 'fallback' }
  | { type: 'error'; code: string }
  | { type: 'finished' }
  | null => {
  if (typeof value !== 'string') return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(value);
  } catch {
    return null;
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return null;
  const message = parsed as Record<string, unknown>;
  if (message.type === 'ack') return { type: 'ack' };
  if (message.type === 'ready' && message.protocol === VOICE_REALTIME_PROTOCOL) {
    return { type: 'ready', protocol: VOICE_REALTIME_PROTOCOL };
  }
  if (
    message.type === 'preview'
    && typeof message.text === 'string'
    && typeof message.stash === 'string'
  ) {
    return { type: 'preview', text: message.text, stash: message.stash };
  }
  if (
    message.type === 'final'
    && typeof message.text === 'string'
    && (message.cleanup === 'success' || message.cleanup === 'fallback')
  ) {
    return { type: 'final', text: message.text, cleanup: message.cleanup };
  }
  if (message.type === 'error' && typeof message.code === 'string') {
    return { type: 'error', code: message.code };
  }
  if (message.type === 'finished') return { type: 'finished' };
  return null;
};

const waitWithTimeout = <T>(promise: Promise<T>, timeoutMs: number): Promise<T> => {
  let timer: ReturnType<typeof setTimeout> | null = null;
  return new Promise<T>((resolve, reject) => {
    timer = setTimeout(() => reject(asError('realtime_timeout')), timeoutMs);
    promise.then(
      (value) => {
        if (timer != null) clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        if (timer != null) clearTimeout(timer);
        reject(error);
      },
    );
  });
};

export type VoiceRealtimeTimings = {
  tokenMs?: number;
  wsOpenMs?: number;
  readyMs?: number;
};

export class VoiceRealtimeSession {
  private readonly options: VoiceRealtimeOptions;
  private readonly openSocket: NonNullable<VoiceRealtimeOptions['openSocket']>;
  private socket: AvibeWebSocket | null = null;
  private startSent = false;
  private finished = false;
  private aborted = false;
  private startPromise: Promise<void> | null = null;
  private finalPromise: Promise<VoiceRealtimeFinal> | null = null;
  private finalResolve: ((value: VoiceRealtimeFinal) => void) | null = null;
  private finalReject: ((error: unknown) => void) | null = null;
  private terminalError: unknown | null = null;
  private errorNotified = false;
  private pendingAudio: string[] = [];
  private invalidateHandshakeToken: (() => void) | null = null;
  private tokenMs?: number;
  private wsOpenMs?: number;
  private readyMs?: number;

  constructor(options: VoiceRealtimeOptions) {
    this.options = options;
    this.openSocket = options.openSocket ?? openAvibeWebSocket;
  }

  timings(): VoiceRealtimeTimings {
    return {
      ...(this.tokenMs !== undefined ? { tokenMs: this.tokenMs } : {}),
      ...(this.wsOpenMs !== undefined ? { wsOpenMs: this.wsOpenMs } : {}),
      ...(this.readyMs !== undefined ? { readyMs: this.readyMs } : {}),
    };
  }

  async start(): Promise<void> {
    if (this.startPromise) return this.startPromise;
    this.startPromise = this.connect();
    return this.startPromise;
  }

  private async connect(): Promise<void> {
    // Read alongside the socket opening, so a context still loading costs no extra wait.
    const contextPromise = resolveVoiceContext(this.options.context);
    const connectStartedAt = Date.now();
    let opened: AvibeWebSocketConnection;
    try {
      opened = await this.openSocket(
        VOICE_REALTIME_PATH,
        VOICE_REALTIME_PROTOCOL,
        this.options.signal,
      );
    } finally {
      this.tokenMs ??= Math.max(0, Date.now() - connectStartedAt);
    }
    const socketCreatedAt = Date.now();
    const { socket, capabilities, invalidate } = opened;
    if (this.aborted) {
      socket.close(1000, 'aborted');
      throw asError('realtime_aborted');
    }
    this.socket = socket;
    this.invalidateHandshakeToken = () => {
      this.invalidateHandshakeToken = null;
      if (!this.aborted && !this.options.signal?.aborted) invalidate?.();
    };
    let openReject: ((error: unknown) => void) | null = null;
    let readyReject: ((error: unknown) => void) | null = null;
    let openListener: ((event: unknown) => void) | null = null;
    let readyListener: ((event: unknown) => void) | null = null;
    const cleanupHandshakeListeners = (): void => {
      if (openListener) socket.removeEventListener('open', openListener);
      if (readyListener) socket.removeEventListener('message', readyListener);
      openListener = null;
      readyListener = null;
      openReject = null;
      readyReject = null;
    };
    const failHandshake = (error: unknown): void => {
      const normalized = this.fail(error);
      openReject?.(normalized);
      readyReject?.(normalized);
    };
    const onSocketError = (): void => failHandshake(asError('realtime_socket_error'));
    const onSocketClose = (): void => {
      if (!this.finished && !this.aborted) failHandshake(asError('realtime_closed'));
    };
    socket.addEventListener('error', onSocketError);
    socket.addEventListener('close', onSocketClose);
    socket.addEventListener('message', (event) => this.handleMessage(event));

    const openPromise = new Promise<void>((resolve, reject) => {
      openReject = reject;
      openListener = () => {
        if (openListener) socket.removeEventListener('open', openListener);
        openListener = null;
        resolve();
      };
      if (socket.readyState === WebSocket.OPEN) resolve();
      else if (socket.readyState === WebSocket.CLOSED) failHandshake(asError('realtime_closed'));
      else socket.addEventListener('open', openListener);
    });
    const readyPromise = new Promise<void>((resolve, reject) => {
      readyReject = reject;
      readyListener = (event: unknown) => {
        const message = parseVoiceRealtimeMessage((event as MessageEvent).data);
        if (!message || message.type !== 'ready') return;
        this.invalidateHandshakeToken = null;
        if (readyListener) socket.removeEventListener('message', readyListener);
        readyListener = null;
        this.options.onWireEcho?.('ready');
        this.options.onReady?.();
        resolve();
      };
      socket.addEventListener('message', readyListener);
    });
    // The ready promise may reject while the open phase is still pending. Keep
    // that rejection observed until the sequential handshake awaits it.
    void readyPromise.catch(() => undefined);
    try {
      const handshakeDeadline = Date.now() + VOICE_REALTIME_HANDSHAKE_TIMEOUT_MS;
      await waitWithTimeout(openPromise, VOICE_REALTIME_HANDSHAKE_TIMEOUT_MS);
      this.wsOpenMs = Math.max(0, Date.now() - socketCreatedAt);
      const { reply, userPrevious, vocabulary } = await contextPromise;
      if (this.aborted) throw asError('realtime_aborted');
      if (!voiceSendAllowed()) throw asError('realtime_consent_withdrawn');
      const startSentAt = Date.now();
      socket.send(JSON.stringify({
        type: 'start',
        before: this.options.before,
        after: this.options.after,
        ...(this.options.language ? { language: this.options.language } : {}),
        ...(vocabulary?.length && capabilities.includes(REPLY_CONTEXT_CAPABILITY) ? { vocabulary } : {}),
        ...(reply && capabilities.includes(REPLY_CONTEXT_CAPABILITY) ? { reply } : {}),
        ...(userPrevious && capabilities.includes(USER_PREVIOUS_CONTEXT_CAPABILITY)
          ? { user_previous: userPrevious }
          : {}),
      }));
      // Pipeline buffered audio right after `start` rather than waiting an extra client <-> cloud
      // round-trip for `ready`: avibe.bot buffers post-start frames until upstream ASR opens.
      this.startSent = true;
      this.flushPendingAudio();
      await waitWithTimeout(readyPromise, Math.max(1, handshakeDeadline - Date.now()));
      this.readyMs = Math.max(0, Date.now() - startSentAt);
      this.flushPendingAudio();
    } catch (error) {
      this.fail(error);
      throw error;
    } finally {
      cleanupHandshakeListeners();
    }
  }

  private handleMessage(event: MessageEvent): void {
    const message = parseVoiceRealtimeMessage(event.data);
    if (!message) return;
    if (message.type === 'ack') {
      this.options.onWireEcho?.('ack');
    } else if (message.type === 'preview') {
      this.options.onWireEcho?.('preview');
      this.options.onPreview?.(message);
    } else if (message.type === 'final') {
      this.finished = true;
      this.finalResolve?.({ text: message.text, cleanup: message.cleanup });
      this.finalResolve = null;
      this.finalReject = null;
    } else if (message.type === 'error') {
      this.rejectFinal(asError(message.code));
    }
  }

  private flushPendingAudio(): void {
    while (this.pendingAudio.length > 0 && this.socket?.readyState === WebSocket.OPEN) {
      if (this.aborted || this.finished || this.terminalError) return;
      if (!voiceSendAllowed()) {
        this.fail(asError('realtime_consent_withdrawn'));
        return;
      }
      const frame = this.pendingAudio.shift()!;
      try {
        this.socket.send(JSON.stringify({ type: 'audio', audio: frame }));
      } catch {
        this.rejectFinal(asError('realtime_socket_error'));
        return;
      }
    }
  }

  /** True while outbound audio is still waiting on the client instead of draining to the wire
   *  (socket not open/started yet, pending JS frames, or non-zero WebSocket send buffer). */
  wireBackedUp(): boolean {
    if (!this.startSent || !this.socket || this.socket.readyState !== WebSocket.OPEN) return true;
    return this.pendingAudio.length > 0 || (this.socket.bufferedAmount ?? 0) > 0;
  }

  sendPcm(samples: Int16Array<ArrayBuffer>): boolean {
    if (this.finished || this.aborted || this.terminalError) {
      return false;
    }
    // A yes taken back mid-take, here or on another device (lib/voiceConsent): the socket closes
    // and nothing more is sent.
    if (!voiceSendAllowed()) {
      this.fail(asError('realtime_consent_withdrawn'));
      return false;
    }
    // Measure backlog BEFORE queuing this frame: `WebSocket.send()` adds the new frame's bytes
    // synchronously and only drains on a subsequent event-loop turn, so measuring after `send()`
    // would falsely report a backlog on every healthy frame.
    const backedUpBeforeSend = this.wireBackedUp();
    const audio = encodeVoiceRealtimePcm(samples);
    if (!this.startSent || this.socket?.readyState !== WebSocket.OPEN) {
      if (this.pendingAudio.length >= MAX_PENDING_AUDIO_FRAMES) return false;
      this.pendingAudio.push(audio);
      this.options.onWireSend?.(backedUpBeforeSend);
      return true;
    }
    try {
      this.socket.send(JSON.stringify({ type: 'audio', audio }));
      this.options.onWireSend?.(backedUpBeforeSend);
      return true;
    } catch {
      this.rejectFinal(asError('realtime_socket_error'));
      return false;
    }
  }

  finish(): Promise<VoiceRealtimeFinal> {
    if (this.finalPromise) return this.finalPromise;
    const pending = new Promise<VoiceRealtimeFinal>((resolve, reject) => {
      this.finalResolve = resolve;
      this.finalReject = reject;
      if (this.terminalError) {
        reject(this.terminalError);
        this.finalResolve = null;
        this.finalReject = null;
        return;
      }
      void this.start().then(() => {
        if (this.aborted || this.finished || !this.socket) return;
        this.socket.send(JSON.stringify({ type: 'finish' }));
      }).catch(reject);
    });
    this.finalPromise = waitWithTimeout(pending, VOICE_REALTIME_FINISH_TIMEOUT_MS).catch((error) => {
      this.fail(error);
      throw error;
    });
    return this.finalPromise;
  }

  abort(): void {
    this.aborted = true;
    this.invalidateHandshakeToken = null;
    this.pendingAudio = [];
    this.socket?.close(1000, 'aborted');
    this.rejectFinal(asError('realtime_aborted'));
  }

  private rejectFinal(error: unknown): void {
    this.fail(error);
  }

  private fail(error: unknown): Error {
    const normalized = error instanceof Error ? error : asError('realtime_failed');
    if (this.finished || this.aborted) return normalized;
    const firstFailure = this.terminalError === null;
    this.terminalError ??= normalized;
    if (!firstFailure) {
      return this.terminalError instanceof Error ? this.terminalError : normalized;
    }
    // A socket that never became ready may have been refused for its token: drop it synchronously
    // BEFORE notifying `onError` so a mid-take reconnect mints a fresh token instead of retrying
    // with the refused one.
    this.invalidateHandshakeToken?.();
    if (!this.errorNotified) {
      this.errorNotified = true;
      this.options.onError?.(normalized);
    }
    this.finalReject?.(normalized);
    this.finalResolve = null;
    this.finalReject = null;
    if (this.socket && this.socket.readyState !== WebSocket.CLOSED) {
      this.socket.close(4000, normalized.message.slice(0, 120));
    }
    return normalized;
  }
}

export const voiceRealtimeError = (error: unknown): Error => {
  if (error instanceof CloudUnavailableError) return error;
  return error instanceof Error ? error : asError('realtime_failed');
};
