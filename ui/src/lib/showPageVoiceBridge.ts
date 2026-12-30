import { desktopVoiceLock } from './desktopVoiceLock';
import type { ShowPageVoiceDictationInput } from './showPageVoiceDictation';
import {
  claimVoiceCapture,
  VoiceTranscriptionError,
  type VoiceCaptureClaim,
  type VoiceTranscriptionErrorCode,
} from './voiceRuntimeCore';
import { loadVoiceRuntime } from './voiceRuntimeLoader';
import type { VoiceTakeKeep } from './voiceTakeKeeper';

export const ANNOTATION_VOICE_REQUEST_MESSAGE = 'avibe:annotation:voice:request';
export const ANNOTATION_VOICE_EVENT_MESSAGE = 'avibe:annotation:voice:event';
const MAX_REQUEST_ID_CHARS = 128;
const MAX_CONTEXT_BEFORE_CHARS = 500;
const MAX_CONTEXT_AFTER_CHARS = 200;

export type ShowPageVoiceErrorCode = VoiceTranscriptionErrorCode | 'permission' | 'start_failed';

export type ShowPageVoiceRequest =
  | { type: typeof ANNOTATION_VOICE_REQUEST_MESSAGE; action: 'query'; requestId: string }
  | {
      type: typeof ANNOTATION_VOICE_REQUEST_MESSAGE;
      action: 'start';
      requestId: string;
      before: string;
      after: string;
    }
  | {
      type: typeof ANNOTATION_VOICE_REQUEST_MESSAGE;
      action: 'stop' | 'abort';
      requestId: string;
    }
  | {
      type: typeof ANNOTATION_VOICE_REQUEST_MESSAGE;
      action: 'retry';
      requestId: string;
      before: string;
      after: string;
    };

export type ShowPageVoiceEvent =
  | {
      type: typeof ANNOTATION_VOICE_EVENT_MESSAGE;
      kind: 'availability';
      requestId: string;
      available: boolean;
    }
  | {
      type: typeof ANNOTATION_VOICE_EVENT_MESSAGE;
      kind: 'started' | 'preview' | 'result';
      requestId: string;
      text?: string;
    }
  | {
      type: typeof ANNOTATION_VOICE_EVENT_MESSAGE;
      kind: 'error';
      requestId: string;
      code: ShowPageVoiceErrorCode;
      retryable: boolean;
    };

export type ShowPageVoiceAvailability = {
  available: boolean;
  maxFileBytes: number | null;
};

export type ShowPageVoiceSession = {
  readonly done: Promise<string>;
  start(): Promise<void>;
  finish(): void;
  canRetry(): boolean;
  /** Whether the take held sound loud enough for speech (an empty transcript is then kept). */
  voiced?(): boolean;
  retry(context: { before: string; after: string }): Promise<string>;
  abort(): void;
  /** The words reached the page: the take's kept copy goes. */
  landed?(): void;
  /** The page went away: nothing more is posted, but the take stays on the device. */
  detach?(): void;
};

export type ShowPageVoiceHostDependencies = {
  post: (event: ShowPageVoiceEvent) => void;
  availability: () => Promise<ShowPageVoiceAvailability>;
  createSession?: (input: ShowPageVoiceDictationInput) => ShowPageVoiceSession;
  /** Where a take's words go if this page is gone before they land (lib/voiceTakeStore): the
   *  take is kept on the device until then. */
  keep?: () => VoiceTakeKeep | null;
  /** Whether this reader allowed voice input (lib/voiceConsent). Asked at each start; a start
   *  without it records nothing and is refused as `unavailable` (the host asks the reader). */
  allowed?: () => boolean;
};

type StartingVoiceSession = {
  requestId: string;
  cancelled: boolean;
  captureClaim: VoiceCaptureClaim;
  session: ShowPageVoiceSession | null;
};

type ActiveVoiceSession = {
  settled: boolean;
  retrying: boolean;
  detachAfterRetry?: boolean;
  retainedText?: string;
  retryError?: ShowPageVoiceErrorCode;
  requestId: string;
  captureClaim: VoiceCaptureClaim;
  session: ShowPageVoiceSession;
};

const boundedString = (value: unknown, maxChars: number): string | undefined => (
  typeof value === 'string' && value.length <= maxChars ? value : undefined
);

export function showPageVoiceRequestFromPayload(value: unknown): ShowPageVoiceRequest | undefined {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return undefined;
  const payload = value as Record<string, unknown>;
  if (payload.type !== ANNOTATION_VOICE_REQUEST_MESSAGE) return undefined;
  const requestId = boundedString(payload.requestId, MAX_REQUEST_ID_CHARS);
  if (!requestId) return undefined;
  if (payload.action === 'query') {
    return { type: ANNOTATION_VOICE_REQUEST_MESSAGE, action: 'query', requestId };
  }
  if (payload.action === 'start') {
    const before = boundedString(payload.before, MAX_CONTEXT_BEFORE_CHARS);
    const after = boundedString(payload.after, MAX_CONTEXT_AFTER_CHARS);
    if (before === undefined || after === undefined) return undefined;
    return {
      type: ANNOTATION_VOICE_REQUEST_MESSAGE,
      action: 'start',
      requestId,
      before,
      after,
    };
  }
  if (payload.action === 'retry') {
    const before = boundedString(payload.before, MAX_CONTEXT_BEFORE_CHARS);
    const after = boundedString(payload.after, MAX_CONTEXT_AFTER_CHARS);
    if (before === undefined || after === undefined) return undefined;
    return {
      type: ANNOTATION_VOICE_REQUEST_MESSAGE,
      action: 'retry',
      requestId,
      before,
      after,
    };
  }
  if (payload.action === 'stop' || payload.action === 'abort') {
    return { type: ANNOTATION_VOICE_REQUEST_MESSAGE, action: payload.action, requestId };
  }
  return undefined;
}

const voiceErrorCode = (error: unknown, starting = false): ShowPageVoiceErrorCode => {
  if (error instanceof VoiceTranscriptionError) return error.code;
  const name = error && typeof error === 'object'
    ? (error as { name?: unknown }).name
    : undefined;
  if (name === 'NotAllowedError' || name === 'SecurityError') return 'permission';
  return starting ? 'start_failed' : 'failed';
};

/** One voice owner for one mounted Show Page iframe. */
export class ShowPageVoiceHost {
  private readonly dependencies: Omit<Required<ShowPageVoiceHostDependencies>, 'createSession'>;
  private readonly customCreateSession?: (input: ShowPageVoiceDictationInput) => ShowPageVoiceSession;
  private active: ActiveVoiceSession | null = null;
  private starting: StartingVoiceSession | null = null;
  private disposed = false;
  private readonly stopWatchingLock: () => void;
  private readonly stopWatchingUnlock: () => void;

  constructor(dependencies: ShowPageVoiceHostDependencies) {
    this.stopWatchingLock = desktopVoiceLock.onInvalidate(() => {
      const pending = this.starting;
      const active = this.active;
      this.starting = null;
      this.active = active?.settled ? active : null;
      if (pending) { pending.cancelled = true; pending.session?.abort(); pending.captureClaim.release(); }
      if (active) { if (!active.settled) active.session.abort(); active.captureClaim.release(); }
      const id = (active?.settled ? undefined : active?.requestId) ?? pending?.requestId;
      if (id) this.postError(id, 'cancelled', false);
    });
    this.stopWatchingUnlock = desktopVoiceLock.onUnlock(() => {
      const active = this.active;
      if (active?.settled && !active.retrying) this.postError(active.requestId, active.retryError ?? 'failed', true);
    });
    this.customCreateSession = dependencies.createSession;
    this.dependencies = {
      post: dependencies.post,
      availability: dependencies.availability,
      keep: dependencies.keep ?? (() => null),
      allowed: dependencies.allowed ?? (() => true),
    };
  }

  handle(value: unknown): void {
    const request = showPageVoiceRequestFromPayload(value);
    if (!request || this.disposed) return;
    if (request.action === 'query') {
      void this.replyAvailability(request.requestId);
    } else if (request.action === 'start') {
      void this.start(request);
    } else if (request.action === 'stop') {
      if (this.active?.requestId === request.requestId) this.active.session.finish();
    } else if (request.action === 'retry') {
      if (desktopVoiceLock.allowed() && this.active?.requestId === request.requestId) void this.retry(this.active, request);
    } else {
      if (this.starting?.requestId === request.requestId) {
        this.starting.cancelled = true;
        this.starting.captureClaim.release();
        this.starting = null;
      }
      if (this.active?.requestId === request.requestId) {
        this.active.session.abort();
        this.active.captureClaim.release();
        this.active = null;
      }
    }
  }

  dispose(): void {
    this.disposed = true;
    this.stopWatchingLock();
    this.stopWatchingUnlock();
    if (this.starting) {
      this.starting.cancelled = true;
      this.starting.captureClaim.release();
    }
    this.starting = null;
    // The page is gone, not the speech: a take it was recording or transcribing is kept.
    const active = this.active;
    this.active = null;
    // Keep the persisted take live until its already-admitted retry ends, so
    // a new pending-items owner cannot transcribe the same audio concurrently.
    if (active?.retrying) active.detachAfterRetry = true;
    else if (active) this.detach(active);
  }

  private detach(active: ActiveVoiceSession): void {
    if (active.session.detach) active.session.detach();
    else active.session.abort();
    active.captureClaim.release();
  }

  private async replyAvailability(requestId: string): Promise<void> {
    try {
      const availability = await this.dependencies.availability();
      if (!this.disposed) {
        this.dependencies.post({
          type: ANNOTATION_VOICE_EVENT_MESSAGE,
          kind: 'availability',
          requestId,
          available: availability.available,
        });
      }
    } catch {
      if (!this.disposed) {
        this.dependencies.post({
          type: ANNOTATION_VOICE_EVENT_MESSAGE,
          kind: 'availability',
          requestId,
          available: false,
        });
      }
    }
  }

  private async start(request: Extract<ShowPageVoiceRequest, { action: 'start' }>): Promise<void> {
    if (!desktopVoiceLock.allowed() || this.active || this.starting) {
      this.postError(request.requestId, 'failed', false);
      return;
    }
    const captureClaim = claimVoiceCapture(() => this.finishCapture(request.requestId));
    const pending: StartingVoiceSession = {
      requestId: request.requestId,
      cancelled: false,
      captureClaim,
      session: null,
    };
    this.starting = pending;
    try {
      const [availability, voiceRuntime] = await Promise.all([
        this.dependencies.availability(),
        loadVoiceRuntime(),
      ]);
      if (this.disposed || pending.cancelled || this.starting !== pending) return;
      if (!availability.available || !this.dependencies.allowed()) {
        this.postError(request.requestId, 'unavailable', false);
        return;
      }
      // In the iOS App the App records the take (lib/nativeVoiceCapture), not the page.
      let nativeCapture: boolean;
      const permissionTrace = new voiceRuntime.VoiceCaptureTrace('show_page');
      const micRequestedAt = permissionTrace.mark();
      try {
        nativeCapture = await voiceRuntime.ensureNativeCapturePermission();
      } catch (error) {
        permissionTrace.micSettled(micRequestedAt, error);
        permissionTrace.finish('failed');
        throw error;
      }
      if (this.disposed || pending.cancelled || this.starting !== pending) return;
      const keep = this.dependencies.keep?.() ?? null;
      const createSession = this.customCreateSession
        ?? ((input: ShowPageVoiceDictationInput) => new voiceRuntime.ShowPageVoiceDictation(input));
      const session = createSession({
        before: request.before,
        after: request.after,
        captureClaim,
        ...(nativeCapture ? { nativeCapture: true } : {}),
        maxFileBytes: availability.maxFileBytes,
        ...(keep ? { keep } : {}),
        onPreview: (text) => {
          if (this.active?.requestId !== request.requestId || this.disposed) return;
          this.dependencies.post({
            type: ANNOTATION_VOICE_EVENT_MESSAGE,
            kind: 'preview',
            requestId: request.requestId,
            text,
          });
        },
      });
      pending.session = session;
      const active = { requestId: request.requestId, captureClaim, session, settled: false, retrying: false };
      this.starting = null;
      this.active = active;
      try {
        await session.start();
      } catch (error) {
        const stillActive = this.active === active;
        if (stillActive) this.active = null;
        captureClaim.release();
        if (stillActive) {
          this.postError(request.requestId, voiceErrorCode(error, true), false);
        }
        return;
      }
      if (this.disposed || this.active !== active) {
        session.abort();
        captureClaim.release();
        return;
      }
      this.dependencies.post({
        type: ANNOTATION_VOICE_EVENT_MESSAGE,
        kind: 'started',
        requestId: request.requestId,
      });
      void session.done.then(
        (text) => this.postResult(active, text),
        (error) => this.postSessionError(active, error),
      );
    } catch (error) {
      if (!pending.cancelled) {
        this.postError(request.requestId, voiceErrorCode(error, true), false);
      }
    } finally {
      if (this.starting === pending) this.starting = null;
      if (!pending.session) captureClaim.release();
    }
  }

  private finishCapture(requestId: string): void {
    if (this.active?.requestId === requestId) {
      this.active.session.finish();
      return;
    }
    if (this.starting?.requestId !== requestId) return;
    this.starting.cancelled = true;
    this.starting = null;
    this.postError(requestId, 'cancelled', false);
  }

  private async retry(
    active: ActiveVoiceSession,
    request: Extract<ShowPageVoiceRequest, { action: 'retry' }>,
  ): Promise<void> {
    if (!desktopVoiceLock.allowed() || active.retrying || this.disposed || this.active !== active) return;
    if (active.retainedText !== undefined) {
      this.postResult(active, active.retainedText);
      return;
    }
    const token = desktopVoiceLock.token();
    active.retrying = true;
    try {
      const text = await active.session.retry({ before: request.before, after: request.after });
      if (this.disposed || this.active !== active) return;
      if (desktopVoiceLock.current(token)) this.postResult(active, text);
      else {
        active.retainedText = text;
        if (desktopVoiceLock.allowed()) this.postError(active.requestId, active.retryError ?? 'failed', true);
      }
    } catch (error) {
      this.postSessionError(active, error);
    } finally {
      active.retrying = false;
      if (active.detachAfterRetry) this.detach(active);
    }
  }

  private postResult(
    active: ActiveVoiceSession,
    text: string,
  ): void {
    if (this.disposed || this.active !== active) return;
    active.captureClaim.release();
    this.active = null;
    active.session.landed?.();
    this.dependencies.post({
      type: ANNOTATION_VOICE_EVENT_MESSAGE,
      kind: 'result',
      requestId: active.requestId,
      text,
    });
  }

  private postSessionError(
    active: ActiveVoiceSession,
    error: unknown,
  ): void {
    if (this.disposed || this.active !== active) return;
    active.captureClaim.release();
    active.settled = true;
    const code = voiceErrorCode(error);
    active.retryError = code;
    // An empty transcript of a take that held speech-loud sound is a recognition that failed:
    // its recording stays, to be retried.
    const retryable = code !== 'cancelled'
      && (code !== 'empty' || active.session.voiced?.() === true)
      && active.session.canRetry();
    if (!retryable) {
      this.active = null;
      // Nothing to send again: nothing to keep.
      active.session.abort();
    }
    if (desktopVoiceLock.allowed()) this.postError(active.requestId, code, retryable);
  }

  private postError(requestId: string, code: ShowPageVoiceErrorCode, retryable: boolean): void {
    if (this.disposed) return;
    this.dependencies.post({
      type: ANNOTATION_VOICE_EVENT_MESSAGE,
      kind: 'error',
      requestId,
      code,
      retryable,
    });
  }
}
