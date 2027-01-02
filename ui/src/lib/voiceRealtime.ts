import {
  CloudUnavailableError,
  openAvibeWebSocket,
  type AvibeWebSocket,
  type AvibeWebSocketConnection,
} from './avibeFetch';
import {
  isRemoteHostContext,
  resolveWorkSendOriginSync,
  type HomeIdentity,
} from './homeIdentity';
import { getLocalSnapshotPrincipal } from './localSnapshots';
import { resolveVoiceContext, type VoiceContextSource } from './voiceContext';
import { voiceSendAllowed } from './voiceConsent';
import { VOICE_REALTIME_PATH, VOICE_REALTIME_PROTOCOL } from './voiceRealtimeProtocol';
import {
  noteVoiceSessionActive,
  noteVoiceSessionEnded,
  takeVoiceRealtimeStandbySocket,
  type VoiceRealtimeStandbyLease,
} from './voiceRealtimeStandby';

export { VOICE_REALTIME_PATH, VOICE_REALTIME_PROTOCOL };
export const VOICE_REALTIME_HANDSHAKE_TIMEOUT_MS = 8_000;
/** How long a consumed standby socket may stay silent after `start` before we treat it as
 *  half-open / dead (sleep, deploy rotation, network switch) and transparently open a fresh one. */
export const VOICE_STANDBY_ACK_TIMEOUT_MS = 1_200;
export const VOICE_REALTIME_FINISH_TIMEOUT_MS = 20_000;
const MAX_PENDING_AUDIO_FRAMES = 128;
const NON_RETRYABLE_STANDBY_SERVER_CODES = new Set([
  'model_quota_exhausted',
  'model_service_not_configured',
  'realtime_disabled',
  'instance_access_revoked',
]);
// avibe.bot declares these on the user token when its strict `start` schema
// accepts `reply` and `user_previous`; any older backend would close the socket
// on an undeclared field.
const REPLY_CONTEXT_CAPABILITY = 'realtime_reply_context';
// `start.vocabulary` (the names to hear exactly) predates `realtime_reply_context` on avibe.bot, so
// a backend declaring that accepts it.
const USER_PREVIOUS_CONTEXT_CAPABILITY = 'realtime_user_previous_context';

export type VoiceRealtimePreview = { text: string; stash: string };
export type VoiceRealtimeCleanupProgress = { text: string; rest: string; spokenEnd: number };
export type VoiceRealtimeFinal = {
  text: string;
  cleanup: 'success' | 'fallback';
  asrFinishMs?: number;
  cleanupMs?: number;
};

const DEFAULT_STREAM_CLEANUP_MIN_CHARS = 90;

export type VoiceRealtimeOptions = {
  before: string;
  after: string;
  language?: string;
  /** The conversation this dictation is spoken into; recognition context only. Never log it.
   *  One still loading is waited for briefly while the socket opens (`resolveVoiceContext`). */
  context?: VoiceContextSource;
  /** Originating home+person captured when this recording started; enforced before sending
   *  the handshake context or any audio frame. */
  origin?: HomeIdentity | null;
  /** Provisional owner key captured when this recording started before live `/api/session` answered. */
  fallbackOwnerKey?: string | null;
  signal?: AbortSignal;
  openSocket?: (
    path: string,
    protocol: string,
    signal?: AbortSignal,
  ) => Promise<AvibeWebSocketConnection>;
  onReady?: () => void;
  onPreview?: (preview: VoiceRealtimePreview) => void;
  /** Called as closed tidied stretches arrive from a streaming-cleanup-capable server on long takes. */
  onCleanupProgress?: (progress: VoiceRealtimeCleanupProgress) => void;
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

const parseOptionalTimingMs = (value: unknown): number | undefined => (
  typeof value === 'number' && Number.isFinite(value) && value >= 0
    ? Math.round(value)
    : undefined
);

export const parseVoiceRealtimeMessage = (value: unknown):
  | { type: 'ack' }
  | { type: 'ready'; protocol: string; streamCleanup?: boolean; streamCleanupMinChars?: number }
  | { type: 'preview'; text: string; stash: string }
  | { type: 'cleanup'; text: string; rest: string; spokenEnd: number }
  | { type: 'final'; text: string; cleanup: 'success' | 'fallback'; asrFinishMs?: number; cleanupMs?: number }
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
    const streamCleanup = message.streamCleanup === true;
    const minChars = typeof message.streamCleanupMinChars === 'number'
      && Number.isFinite(message.streamCleanupMinChars)
      && message.streamCleanupMinChars >= 1
      ? Math.round(message.streamCleanupMinChars)
      : undefined;
    return {
      type: 'ready',
      protocol: VOICE_REALTIME_PROTOCOL,
      ...(streamCleanup ? { streamCleanup: true, streamCleanupMinChars: minChars ?? DEFAULT_STREAM_CLEANUP_MIN_CHARS } : {}),
    };
  }
  if (
    message.type === 'preview'
    && typeof message.text === 'string'
    && typeof message.stash === 'string'
  ) {
    return { type: 'preview', text: message.text, stash: message.stash };
  }
  if (
    message.type === 'cleanup'
    && typeof message.text === 'string'
    && typeof message.rest === 'string'
    && typeof message.spokenEnd === 'number'
    && Number.isFinite(message.spokenEnd)
    && message.spokenEnd >= 0
  ) {
    return {
      type: 'cleanup',
      text: message.text,
      rest: message.rest,
      spokenEnd: Math.round(message.spokenEnd),
    };
  }
  if (
    message.type === 'final'
    && typeof message.text === 'string'
    && (message.cleanup === 'success' || message.cleanup === 'fallback')
  ) {
    const asrFinishMs = parseOptionalTimingMs(message.asrFinishMs);
    const cleanupMs = parseOptionalTimingMs(message.cleanupMs);
    return {
      type: 'final',
      text: message.text,
      cleanup: message.cleanup,
      ...(asrFinishMs !== undefined ? { asrFinishMs } : {}),
      ...(cleanupMs !== undefined ? { cleanupMs } : {}),
    };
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
  asrFinishMs?: number;
  cleanupMs?: number;
};

export class VoiceRealtimeSession {
  private readonly options: VoiceRealtimeOptions;
  private readonly openSocket: NonNullable<VoiceRealtimeOptions['openSocket']>;
  private readonly useStandbyPool: boolean;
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
  private standbySentAudio: string[] = [];
  private standbyReplayOverflow = false;
  private capturingStandbyReplay = false;
  private standbyFailHook: ((error: Error) => void) | null = null;
  private standbySessionActive = false;
  private invalidateHandshakeToken: (() => void) | null = null;
  private readonly origin: HomeIdentity | null | undefined;
  private readonly fallbackOwnerKey: string | null;
  private tokenMs?: number;
  private wsOpenMs?: number;
  private readyMs?: number;
  private asrFinishMs?: number;
  private cleanupMs?: number;
  private cleanupStreamMinChars: number | null = null;
  private finalCleanupOutcome: 'success' | 'fallback' | null = null;

  constructor(options: VoiceRealtimeOptions) {
    this.options = options;
    this.openSocket = options.openSocket ?? openAvibeWebSocket;
    this.useStandbyPool = options.openSocket === undefined;
    this.fallbackOwnerKey = options.fallbackOwnerKey !== undefined
      ? options.fallbackOwnerKey
      : getLocalSnapshotPrincipal();
    if (options.origin !== undefined) {
      this.origin = options.origin;
    } else {
      const resolved = resolveWorkSendOriginSync({ fallbackOwnerKey: this.fallbackOwnerKey }).origin;
      this.origin = resolved === null && isRemoteHostContext() ? undefined : resolved;
    }
  }

  private originAllowed(): boolean {
    return resolveWorkSendOriginSync({
      capturedOrigin: this.origin,
      fallbackOwnerKey: this.fallbackOwnerKey,
    }).allowed;
  }

  private markStandbySessionActive(): void {
    if (!this.useStandbyPool || this.standbySessionActive) return;
    this.standbySessionActive = true;
    noteVoiceSessionActive();
  }

  private releaseStandbySession(rewarm = true): void {
    if (!this.standbySessionActive) return;
    this.standbySessionActive = false;
    noteVoiceSessionEnded(rewarm);
  }

  timings(): VoiceRealtimeTimings {
    return {
      ...(this.tokenMs !== undefined ? { tokenMs: this.tokenMs } : {}),
      ...(this.wsOpenMs !== undefined ? { wsOpenMs: this.wsOpenMs } : {}),
      ...(this.readyMs !== undefined ? { readyMs: this.readyMs } : {}),
      ...(this.asrFinishMs !== undefined ? { asrFinishMs: this.asrFinishMs } : {}),
      ...(this.cleanupMs !== undefined ? { cleanupMs: this.cleanupMs } : {}),
    };
  }

  /** Minimum spoken character count advertised by the server for in-place streaming cleanup,
   *  or `null` when the connected server does not advertise `streamCleanup` (older server). */
  streamCleanupMinChars(): number | null {
    return this.cleanupStreamMinChars;
  }

  /** Cleanup outcome reported by the terminal `final` frame, or `null` before completion. */
  cleanupOutcome(): 'success' | 'fallback' | null {
    return this.finalCleanupOutcome;
  }

  async start(): Promise<void> {
    if (this.startPromise) return this.startPromise;
    this.startPromise = this.connect();
    return this.startPromise;
  }

  private async connect(): Promise<void> {
    // Read alongside the socket opening, so a context still loading costs no extra wait.
    const contextPromise = resolveVoiceContext(this.options.context);
    this.markStandbySessionActive();
    const standbyLease = this.useStandbyPool ? takeVoiceRealtimeStandbySocket() : null;
    if (standbyLease) {
      const outcome = await this.connectAttempt(contextPromise, standbyLease);
      if (outcome === 'ready') return;
      if (outcome === 'failed' || this.aborted || this.finished || this.terminalError) {
        throw this.terminalError instanceof Error ? this.terminalError : asError('realtime_failed');
      }
      // Standby socket died before `ready` (zombie TCP, 90 s timeout race, eviction, or rotated
      // token): transparently fall through to one fresh non-standby connection with zero lost PCM.
    }
    const outcome = await this.connectAttempt(contextPromise, null);
    if (outcome !== 'ready') {
      throw this.terminalError instanceof Error ? this.terminalError : asError('realtime_failed');
    }
  }

  private async connectAttempt(
    contextPromise: Promise<Awaited<ReturnType<typeof resolveVoiceContext>>>,
    standbyLease: VoiceRealtimeStandbyLease | null,
  ): Promise<'ready' | 'retry' | 'failed'> {
    if (!this.originAllowed()) {
      standbyLease?.connection.socket.close(1000, 'origin_blocked');
      this.fail(asError('realtime_origin_blocked'));
      return 'failed';
    }
    const fromStandby = standbyLease !== null;
    const connectStartedAt = Date.now();
    let opened: AvibeWebSocketConnection;
    if (standbyLease) {
      opened = standbyLease.connection;
      this.tokenMs = 0;
    } else {
      try {
        opened = await this.openSocket(
          VOICE_REALTIME_PATH,
          VOICE_REALTIME_PROTOCOL,
          this.options.signal,
        );
      } catch (error) {
        this.fail(error);
        return 'failed';
      } finally {
        this.tokenMs = Math.max(0, Date.now() - connectStartedAt);
      }
    }
    const socketCreatedAt = Date.now();
    const { socket, capabilities, invalidate } = opened;
    if (this.aborted || this.finished || this.terminalError || this.options.signal?.aborted) {
      socket.close(1000, 'aborted');
      this.fail(this.terminalError ?? asError('realtime_aborted'));
      return 'failed';
    }
    if (!this.originAllowed()) {
      socket.close(1000, 'origin_blocked');
      this.fail(asError('realtime_origin_blocked'));
      return 'failed';
    }
    this.socket = socket;
    this.capturingStandbyReplay = fromStandby;
    this.standbySentAudio = [];
    this.standbyReplayOverflow = false;
    this.invalidateHandshakeToken = () => {
      this.invalidateHandshakeToken = null;
      if (!this.aborted && !this.options.signal?.aborted) invalidate?.();
    };

    // Bind dictation abort signal to a consumed standby socket (fresh sockets already bind it in
    // openAvibeWebSocket).
    let unbindSignal: (() => void) | null = null;
    if (fromStandby && this.options.signal) {
      const signal = this.options.signal;
      const onSignalAbort = () => socket.close(1000, 'aborted');
      signal.addEventListener('abort', onSignalAbort, { once: true });
      const onCloseCleanup = () => signal.removeEventListener('abort', onSignalAbort);
      socket.addEventListener('close', onCloseCleanup, { once: true });
      unbindSignal = () => {
        signal.removeEventListener('abort', onSignalAbort);
        socket.removeEventListener('close', onCloseCleanup);
      };
    }

    let openReject: ((error: unknown) => void) | null = null;
    let readyReject: ((error: unknown) => void) | null = null;
    let openListener: ((event: unknown) => void) | null = null;
    let readyListener: ((event: unknown) => void) | null = null;
    let standbyAckTimer: ReturnType<typeof setTimeout> | null = null;
    let sawServerFrame = false;
    let wsOpened = standbyLease?.alreadyOpen ?? socket.readyState === WebSocket.OPEN;
    let handshakeCompleted = false;
    let detachedForRetry = false;
    const clearStandbyAckTimer = (): void => {
      if (standbyAckTimer != null) {
        globalThis.clearTimeout(standbyAckTimer);
        standbyAckTimer = null;
      }
    };
    const cleanupHandshakeListeners = (): void => {
      clearStandbyAckTimer();
      this.standbyFailHook = null;
      if (openListener) socket.removeEventListener('open', openListener);
      if (readyListener) socket.removeEventListener('message', readyListener);
      openListener = null;
      readyListener = null;
      openReject = null;
      readyReject = null;
    };
    const failHandshake = (error: unknown): void => {
      if (detachedForRetry) return;
      if (!handshakeCompleted && fromStandby) {
        const normalized = error instanceof Error ? error : asError('realtime_failed');
        openReject?.(normalized);
        readyReject?.(normalized);
        return;
      }
      const normalized = this.fail(error);
      openReject?.(normalized);
      readyReject?.(normalized);
    };
    if (fromStandby) {
      this.standbyFailHook = (error) => failHandshake(error);
    }
    const onSocketError = (): void => failHandshake(this.terminalError ?? asError('realtime_socket_error'));
    const onSocketClose = (): void => {
      if (!this.finished && !this.aborted) {
        failHandshake(this.terminalError ?? asError('realtime_closed'));
      }
    };
    const onSocketMessage = (event: MessageEvent): void => {
      if (detachedForRetry) return;
      const message = parseVoiceRealtimeMessage(event.data);
      if (!message) return;
      sawServerFrame = true;
      clearStandbyAckTimer();
      if (!handshakeCompleted && fromStandby && message.type === 'error') {
        failHandshake(asError(message.code));
        return;
      }
      this.handleMessage(message);
    };
    socket.addEventListener('error', onSocketError);
    socket.addEventListener('close', onSocketClose);
    socket.addEventListener('message', onSocketMessage);

    const openPromise = new Promise<void>((resolve, reject) => {
      openReject = reject;
      openListener = () => {
        wsOpened = true;
        if (openListener) socket.removeEventListener('open', openListener);
        openListener = null;
        resolve();
      };
      if (socket.readyState === WebSocket.OPEN) {
        wsOpened = true;
        resolve();
      } else if (socket.readyState === WebSocket.CLOSED) failHandshake(asError('realtime_closed'));
      else socket.addEventListener('open', openListener);
    });
    const readyPromise = new Promise<void>((resolve, reject) => {
      readyReject = reject;
      readyListener = (event: unknown) => {
        const message = parseVoiceRealtimeMessage((event as MessageEvent).data);
        if (!message || message.type !== 'ready') return;
        handshakeCompleted = true;
        this.cleanupStreamMinChars = message.streamCleanup
          ? (message.streamCleanupMinChars ?? DEFAULT_STREAM_CLEANUP_MIN_CHARS)
          : null;
        this.capturingStandbyReplay = false;
        this.standbySentAudio = [];
        this.standbyReplayOverflow = false;
        this.standbyFailHook = null;
        this.invalidateHandshakeToken = null;
        clearStandbyAckTimer();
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
      wsOpened = true;
      this.wsOpenMs = standbyLease?.alreadyOpen ? 0 : Math.max(0, Date.now() - socketCreatedAt);
      const { reply, userPrevious, vocabulary } = await contextPromise;
      if (this.aborted) throw asError('realtime_aborted');
      if (!voiceSendAllowed()) throw asError('realtime_consent_withdrawn');
      if (!this.originAllowed()) throw asError('realtime_origin_blocked');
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
      if (fromStandby) {
        // Half-open / zombie standby detection: if no server frame (`ack`/`ready`/`error`) arrives
        // within ~1.2 s of `start`, immediately fail over to a fresh non-standby socket while
        // replaying every PCM frame captured since press.
        standbyAckTimer = globalThis.setTimeout(() => {
          standbyAckTimer = null;
          if (!sawServerFrame && !handshakeCompleted && !detachedForRetry) {
            failHandshake(asError('standby_ack_timeout'));
          }
        }, VOICE_STANDBY_ACK_TIMEOUT_MS);
      }
      // Pipeline buffered audio right after `start` rather than waiting an extra client <-> cloud
      // round-trip for `ready`: avibe.bot buffers post-start frames until upstream ASR opens.
      this.startSent = true;
      this.flushPendingAudio();
      await waitWithTimeout(readyPromise, Math.max(1, handshakeDeadline - Date.now()));
      this.readyMs = Math.max(0, Date.now() - startSentAt);
      this.flushPendingAudio();
      return 'ready';
    } catch (error) {
      cleanupHandshakeListeners();
      const code = error instanceof Error ? error.message : '';
      const shouldRetryFresh = (
        fromStandby
        && !handshakeCompleted
        && !this.aborted
        && !this.finished
        && this.terminalError === null
        && !this.options.signal?.aborted
        && !this.standbyReplayOverflow
        && this.standbySentAudio.length + this.pendingAudio.length <= MAX_PENDING_AUDIO_FRAMES
        && code !== 'realtime_aborted'
        && code !== 'realtime_consent_withdrawn'
        && code !== 'realtime_origin_blocked'
        && code !== 'realtime_timeout'
        && !NON_RETRYABLE_STANDBY_SERVER_CODES.has(code)
      );
      if (shouldRetryFresh) {
        detachedForRetry = true;
        socket.removeEventListener('error', onSocketError);
        socket.removeEventListener('close', onSocketClose);
        socket.removeEventListener('message', onSocketMessage);
        unbindSignal?.();
        // Drop the cached token only when the server explicitly rejected it (`invalid_token`) or
        // the upgrade closed before opening (`!wsOpened`, e.g. HTTP 401). A 1.2 s silent-wire
        // timeout on an already-open socket indicates a stale TCP path rather than a bad token;
        // keeping the cached token avoids an extra token-mint round-trip on a slow link.
        if (code === 'invalid_token' || !wsOpened) {
          this.invalidateHandshakeToken?.();
        }
        this.invalidateHandshakeToken = null;
        this.socket = null;
        this.startSent = false;
        this.capturingStandbyReplay = false;
        if (this.standbySentAudio.length > 0) {
          this.pendingAudio = [...this.standbySentAudio, ...this.pendingAudio];
          this.standbySentAudio = [];
        }
        if (socket.readyState !== WebSocket.CLOSED && socket.readyState !== WebSocket.CLOSING) {
          try {
            socket.close(1000, 'standby_retry');
          } catch {
            // Ignore already-closing socket.
          }
        }
        return 'retry';
      }
      const terminalFailure = (
        fromStandby
        && !handshakeCompleted
        && (
          this.standbyReplayOverflow
          || this.standbySentAudio.length + this.pendingAudio.length > MAX_PENDING_AUDIO_FRAMES
        )
      )
        ? asError('standby_replay_overflow')
        : error;
      this.capturingStandbyReplay = false;
      this.standbySentAudio = [];
      this.standbyReplayOverflow = false;
      this.fail(terminalFailure);
      return 'failed';
    } finally {
      cleanupHandshakeListeners();
    }
  }

  private handleMessage(message: NonNullable<ReturnType<typeof parseVoiceRealtimeMessage>>): void {
    if (message.type === 'ack') {
      this.options.onWireEcho?.('ack');
    } else if (message.type === 'preview') {
      this.options.onWireEcho?.('preview');
      this.options.onPreview?.(message);
    } else if (message.type === 'cleanup') {
      if (this.aborted || this.finished) return;
      this.options.onCleanupProgress?.({
        text: message.text,
        rest: message.rest,
        spokenEnd: message.spokenEnd,
      });
    } else if (message.type === 'final') {
      if (this.aborted || this.finished) return;
      this.finished = true;
      this.finalCleanupOutcome = message.cleanup;
      if (message.asrFinishMs !== undefined) this.asrFinishMs = message.asrFinishMs;
      if (message.cleanupMs !== undefined) this.cleanupMs = message.cleanupMs;
      this.releaseStandbySession();
      this.finalResolve?.({
        text: message.text,
        cleanup: message.cleanup,
        ...(message.asrFinishMs !== undefined ? { asrFinishMs: message.asrFinishMs } : {}),
        ...(message.cleanupMs !== undefined ? { cleanupMs: message.cleanupMs } : {}),
      });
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
      if (!this.originAllowed()) {
        this.fail(asError('realtime_origin_blocked'));
        return;
      }
      const frame = this.pendingAudio.shift()!;
      try {
        this.socket.send(JSON.stringify({ type: 'audio', audio: frame }));
        if (this.capturingStandbyReplay) {
          if (this.standbySentAudio.length < MAX_PENDING_AUDIO_FRAMES) {
            this.standbySentAudio.push(frame);
          } else {
            this.standbyReplayOverflow = true;
          }
        }
      } catch {
        if (this.standbyFailHook) {
          this.pendingAudio.unshift(frame);
          this.standbyFailHook(asError('realtime_socket_error'));
          return;
        }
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
    if (!this.originAllowed()) {
      this.fail(asError('realtime_origin_blocked'));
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
      if (this.capturingStandbyReplay) {
        if (this.standbySentAudio.length < MAX_PENDING_AUDIO_FRAMES) {
          this.standbySentAudio.push(audio);
        } else {
          this.standbyReplayOverflow = true;
        }
      }
      this.options.onWireSend?.(backedUpBeforeSend);
      return true;
    } catch {
      if (this.standbyFailHook) {
        if (this.pendingAudio.length < MAX_PENDING_AUDIO_FRAMES) this.pendingAudio.push(audio);
        this.standbyFailHook(asError('realtime_socket_error'));
        return true;
      }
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
    this.capturingStandbyReplay = false;
    this.standbySentAudio = [];
    this.standbyReplayOverflow = false;
    this.standbyFailHook = null;
    this.invalidateHandshakeToken = null;
    this.pendingAudio = [];
    this.socket?.close(1000, 'aborted');
    this.releaseStandbySession();
    this.rejectFinal(asError('realtime_aborted'));
  }

  private rejectFinal(error: unknown): void {
    this.fail(error);
  }

  private fail(error: unknown): Error {
    const normalized = error instanceof Error ? error : asError('realtime_failed');
    const cancelledByCaller = this.aborted || Boolean(this.options.signal?.aborted);
    if (this.finished || this.aborted) {
      this.releaseStandbySession(cancelledByCaller);
      return normalized;
    }
    const firstFailure = this.terminalError === null;
    this.terminalError ??= normalized;
    if (!firstFailure) {
      return this.terminalError instanceof Error ? this.terminalError : normalized;
    }
    const pendingStandbyFail = this.standbyFailHook;
    this.standbyFailHook = null;
    // User cancellation via AbortSignal still re-warms one standby socket for the next press;
    // real network/quota failures do not immediately re-warm.
    this.releaseStandbySession(cancelledByCaller);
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
    pendingStandbyFail?.(normalized);
    const socketToClose = this.socket;
    this.socket = null;
    if (socketToClose && socketToClose.readyState !== WebSocket.CLOSED) {
      socketToClose.close(4000, normalized.message.slice(0, 120));
    }
    return normalized;
  }
}

export const voiceRealtimeError = (error: unknown): Error => {
  if (error instanceof CloudUnavailableError) return error;
  return error instanceof Error ? error : asError('realtime_failed');
};
