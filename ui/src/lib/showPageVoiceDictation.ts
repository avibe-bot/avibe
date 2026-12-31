import { CloudUnavailableError } from './avibeFetch';
import { desktopVoiceLock } from './desktopVoiceLock';
import {
  adoptedCaptureFactory,
  desktopAdoptedCaptureFactory,
  emptyVoiceStream,
  nativeCaptureFactory,
} from './nativeVoiceCapture';
import type { HoldMiss } from './nativeVoiceHold';
import { voiceSendAllowed } from './voiceConsent';
import {
  finalizeVoiceDictation,
  VOICE_SEGMENT_MS,
  VOICE_SETTLE_RETRY_WINDOW_MS,
  VOICE_TRANSCRIPTION_CONCURRENCY,
  VoiceTranscriptionError,
  VoiceTranscriptionQueue,
  type VoiceTranscriptionSegment,
} from './voiceTranscription';
import {
  claimVoiceCapture,
  VOICE_LEVEL_INTERVAL_MS,
  VoiceRecordingPipeline,
  type VoiceCaptureClaim,
  type VoiceCaptureState,
  type VoiceRecordingPipelineOptions,
} from './voiceRecording';
import { createVoiceActivity, reportVoiceSilenceGate, VOICE_SPEECH_RMS } from './voiceActivity';
import {
  VoiceCaptureTrace,
  type HoldStartApplied,
  type VoiceCaptureClass,
  type VoiceCaptureEntry,
  type VoiceHoldSurface,
} from './voiceCaptureTrace';
import { VoiceTakeKeeper, type VoiceTakeKeep } from './voiceTakeKeeper';
import { requestVoiceInputStream } from './voiceInput';
import { resolveVoiceContext, type VoiceContext, type VoiceContextSource } from './voiceContext';
import {
  VoiceRealtimeSession,
  type VoiceRealtimeOptions,
  type VoiceRealtimePreview,
  type VoiceRealtimeTimings,
} from './voiceRealtime';
import { isRealtimeNetworkError, VoiceLiveLiveness } from './voiceLiveLiveness';
import type { VoiceRealtimeErrorCode } from './voiceTelemetry';

type PendingVoiceSegment = VoiceTranscriptionSegment & {
  task: Promise<void>;
  transcriptionStarted?: boolean;
};

type VoicePipeline = Pick<VoiceRecordingPipeline, 'abort' | 'finish' | 'start'> & {
  enableProgressiveFallback?: (segmentMs?: number) => void;
};
type VoiceRealtime = Pick<VoiceRealtimeSession, 'abort' | 'finish' | 'sendPcm' | 'start'>
  & Partial<Pick<VoiceRealtimeSession, 'timings'>>;
type VoiceQueue = Pick<VoiceTranscriptionQueue, 'enqueue'>;

export type VoiceDictationMetrics = {
  realtime: boolean;
  firstPreviewMs?: number;
  stopToFinalMs?: number;
  tokenMs?: number;
  wsOpenMs?: number;
  readyMs?: number;
  realtimeHedged?: boolean;
  realtimeError?: VoiceRealtimeErrorCode;
};

export type ShowPageVoiceDictationInput = {
  before: string;
  after: string;
  captureClaim?: VoiceCaptureClaim;
  maxFileBytes?: number | null;
  onPreview?: (text: string) => void;
  /** The same preview, with the settled text and the tail the recognizer may still revise apart. */
  onPreviewParts?: (preview: VoiceRealtimePreview) => void;
  /** The conversation this dictation is spoken into, for realtime recognition and its HTTP
   *  fallback alike; one still loading is waited for briefly (`resolveVoiceContext`). */
  context?: VoiceContextSource;
  /** The microphone's loudness (RMS, 0–1) as it records, for a meter. */
  onLevel?: (rms: number) => void;
  /** Called once when the first non-zero PCM sample arrives from the microphone. */
  onAudio?: () => void;
  /** Keep the take on this device until its words land (lib/voiceTakeStore): where they go. */
  keep?: VoiceTakeKeep;
  /** Whether live recognition is working: false once the realtime path failed, or produced no
   *  preview while the microphone heard speech for `VOICE_LIVE_SILENT_SPEECH_MS`. What is said
   *  is still recorded and transcribed when the take ends. */
  onLiveChange?: (live: boolean) => void;
  /** True once sent speech goes 3 s without any live preview echo (or live fails on the network),
   *  while recording keeps going; cleared if a slow first preview arrives before release. */
  onWeakConnection?: (weak: boolean) => void;
  /** Where the take started, for the capture trace: a press-and-hold, or a Show Page (default). */
  entry?: VoiceCaptureEntry;
  /** How the take is recorded (lib/voiceRecording): through Web Audio, or without it (no live
   *  words, no level: its words come on release), or without it and getting no sound at all. */
  onCaptureState?: (state: VoiceCaptureState) => void;
  /** The App or macOS Desktop shell records the take (lib/nativeVoiceCapture) instead of
   *  getUserMedia and Web Audio. `adopt`: an iOS hold take; `desktopAdopt`: a macOS Desktop early
   *  hold take started before hold recognition. */
  nativeCapture?: boolean | { adopt: string } | { desktopAdopt: string };
  /** When the press that started this take began (`Date.now()`), for the capture trace. */
  pressedAt?: number;
  /** A microphone the press opened while it was held (components/voice/useHoldToTalk), so the
   *  take records from the moment it starts: used instead of opening one. Nothing was recorded
   *  from it before; the take owns it from here, and closes it if it does not use it. */
  stream?: Promise<MediaStream>;
  /** In the iOS App, why the App did not follow the press this take came from (the trace's
   *  `holdMiss`; lib/nativeVoiceHold). */
  holdMiss?: HoldMiss;
  /** On a page press-and-hold, the hold-start threshold actually applied to this press, and where
   *  it came from (lib/voiceCaptureTrace). */
  holdStart?: HoldStartApplied;
  /** Which page press-and-hold surface produced this press (lib/voiceCaptureTrace). */
  holdSurface?: VoiceHoldSurface;
};

/** Speech heard after realtime is ready without one live preview for this long: the realtime
 *  path is taken as stalled, and the take goes on over HTTP. Raised from 4 s to 6 s and gated on
 *  `realtimeState === 'active'` so slow initial handshakes / p90 first-preview latency (3.3–5.6 s)
 *  do not prematurely kill healthy realtime streams. */
export const VOICE_LIVE_SILENT_SPEECH_MS = 6_000;

/** Total speech time tolerated while realtime is still connecting (across initial connect and
 *  reconnect) before falling back to progressive HTTP so a hanging socket cannot stall a take. */
export const VOICE_LIVE_CONNECT_SPEECH_MS = 8_000;

/** Wait after release before launching a hedged HTTP transcription in parallel with an open
 *  realtime `finish()`. Normal realtime finishes settle in ~1–2 s (0 extra requests/tokens); a
 *  hung or dropped socket falls back in ~10 s instead of waiting the full 20 s finish timeout. */
export const VOICE_REALTIME_FINISH_HEDGE_MS = 4_000;

const KNOWN_REALTIME_ERROR_CODES = new Set<VoiceRealtimeErrorCode>([
  'realtime_timeout',
  'realtime_closed',
  'realtime_socket_error',
  'upstream_timeout',
  'upstream_finish_timeout',
  'upstream_buffer_overflow',
  'upstream_unavailable',
  'upstream_closed',
  'client_idle_timeout',
  'client_start_timeout',
  'finish_hedged',
  'liveness_timeout',
  'queue_overflow',
  'empty',
  'cloud_unavailable',
]);

const normalizeRealtimeErrorCode = (error: unknown): VoiceRealtimeErrorCode => {
  if (error instanceof CloudUnavailableError) return 'cloud_unavailable';
  if (typeof error === 'string' && KNOWN_REALTIME_ERROR_CODES.has(error as VoiceRealtimeErrorCode)) {
    return error as VoiceRealtimeErrorCode;
  }
  if (error instanceof Error && KNOWN_REALTIME_ERROR_CODES.has(error.message as VoiceRealtimeErrorCode)) {
    return error.message as VoiceRealtimeErrorCode;
  }
  return 'other';
};

/** Maximum PCM retained in memory (12 s at 16 kHz = 120 x 100 ms frames, within the 128-frame
 *  realtime buffer cap) so one transient early socket drop can reconnect and replay from frame 0
 *  without losing iOS touch-down audio or duplicating frames. */
const MAX_REALTIME_REPLAY_SAMPLES = 16_000 * 12;
const MAX_REALTIME_RECONNECTS = 1;

const RETRYABLE_REALTIME_ERRORS = new Set([
  'realtime_closed',
  'realtime_socket_error',
  'upstream_unavailable',
  'upstream_closed',
  'upstream_timeout',
  'upstream_buffer_overflow',
  'client_idle_timeout',
  'client_start_timeout',
]);

const isRetryableRealtimeError = (error: unknown): boolean => {
  if (!error || error instanceof CloudUnavailableError) return false;
  return error instanceof Error && RETRYABLE_REALTIME_ERRORS.has(error.message);
};

/** A take set aside (`setAside`) is kept when it held speech for at least this long; a shorter
 *  one is taken for a slip, and discarded. */
export const VOICE_SET_ASIDE_MIN_MS = 3_000;

export type ShowPageVoiceDictationDependencies = {
  getUserMedia?: () => Promise<MediaStream>;
  createPipeline?: (options: VoiceRecordingPipelineOptions) => VoicePipeline;
  createRealtime?: (options: VoiceRealtimeOptions) => VoiceRealtime;
  createQueue?: (options: {
    concurrency: number;
    signal: AbortSignal;
    retrySignal: AbortSignal;
    dictationId: string;
    context: Promise<VoiceContext>;
  }) => VoiceQueue;
  finalize?: typeof finalizeVoiceDictation;
  newDictationId?: () => string;
};

const newDictationId = (): string => (
  globalThis.crypto?.randomUUID?.()
  ?? `show-voice-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 14)}`
);

const cancelledError = (): VoiceTranscriptionError => new VoiceTranscriptionError('cancelled');

/** A capture that ended because its graph never rendered a frame (`VoiceTranscriptionError`
 *  'empty' from the recorder): it holds silence, not speech. */
const capturedNothing = (error: unknown): boolean => (
  error instanceof VoiceTranscriptionError && error.code === 'empty'
);

/**
 * One Show Page dictation backed by the exact recording, realtime, segmentation,
 * and HTTP fallback primitives used by Chat. Segment duration is internal; the
 * user-facing recording has no duration or aggregate-size limit.
 */
export class ShowPageVoiceDictation {
  private readonly input: ShowPageVoiceDictationInput;
  private readonly dependencies: Required<ShowPageVoiceDictationDependencies>;
  private readonly abortController = new AbortController();
  /** Aborted when capture stops: segments sent while recording stop retrying on their own, and
   *  finalization takes them over within its bounded window. */
  private readonly captureRetries = new AbortController();
  /** Aborted with the take, and when it is shelved: the live socket and the segments sent while
   *  recording stop at once. */
  private readonly uploads = new AbortController();
  /** When the take's automatic attempts end (epoch ms), set when capture stops. */
  private settleBy: number | undefined;
  private readonly dictationId: string;
  private readonly segments: PendingVoiceSegment[] = [];
  private readonly queue: VoiceQueue;
  /** Settles once per dictation; every request reads the same context. */
  private readonly context: Promise<VoiceContext>;
  private cleanupContext: { before: string; after: string };
  private captureClaim: VoiceCaptureClaim | null = null;
  private pipeline: VoicePipeline | null = null;
  private realtime: VoiceRealtime | null = null;
  private realtimeState: 'connecting' | 'active' | 'failed' = 'connecting';
  private realtimeGeneration = 0;
  private realtimeRetries = 0;
  private connectingSpeechMs = 0;
  private replayPcm: Int16Array<ArrayBuffer>[] = [];
  private replaySamples = 0;
  private replayOverflow = false;
  private captureState: VoiceCaptureState = 'live';
  private stream: MediaStream | null = null;
  private captureError: unknown;
  /** How much of what the microphone heard was loud enough to be speech. */
  private readonly activity = createVoiceActivity();
  /** Non-zero PCM has arrived from capture (notified once via `onAudio`). */
  private sawAudio = false;
  /** A live preview carried words: the take held speech, whatever the levels say. */
  private heardWords = false;
  /** Part of the take was recorded in a form this browser could not decode: its sound is unknown. */
  private unjudgedAudio = false;
  private startedAt: number | undefined;
  /** When the first non-empty live preview arrived (`Date.now()`). */
  private firstPreviewAt: number | undefined;
  /** When capture was asked to end (or ended), for the take's length. */
  private endedAt: number | undefined;
  /** Finalization timing and path for reliability telemetry (`metrics()`). */
  private finalizedViaRealtime = false;
  private stopToFinalMs: number | undefined;
  private realtimeTimings: VoiceRealtimeTimings = {};
  private realtimeHedged = false;
  private realtimeError: VoiceRealtimeErrorCode | undefined;
  /** The reader stopped waiting for this take's words (`setAside`): nothing more is transcribed,
   *  and once capture ends the take is kept for the pending voice items or discarded. */
  private setAsideRequested = false;
  /** Settles `setAside` for a capture that was still writing its last segment. */
  private setAsideDecided: ((kept: boolean) => void) | null = null;
  /** Cancelled by the reader, who may still take it back (`shelve`): its audio waits in memory. */
  private shelved = false;
  /** Settles once a shelved take's capture has written its last segment. */
  private readonly captureOver: Promise<void>;
  private endCapture!: () => void;
  /** Speech heard since the last live preview (or the start), in ms. */
  private speechWithoutPreviewMs = 0;
  private live = true;
  private readonly liveness: VoiceLiveLiveness;
  private readonly keeper: VoiceTakeKeeper | null;
  /** What the take's capture did, from the microphone request on (lib/voiceCaptureTrace). */
  private readonly trace: VoiceCaptureTrace;
  private stopped = false;
  private settled = false;
  private resolveDone!: (text: string) => void;
  private rejectDone!: (error: unknown) => void;
  readonly done: Promise<string>;
  private readonly lockToken = desktopVoiceLock.token();

  constructor(
    input: ShowPageVoiceDictationInput,
    dependencies: ShowPageVoiceDictationDependencies = {},
  ) {
    this.input = input;
    this.cleanupContext = { before: input.before, after: input.after };
    this.dependencies = {
      getUserMedia: dependencies.getUserMedia
        ?? (() => requestVoiceInputStream()),
      createPipeline: dependencies.createPipeline
        ?? ((options) => new VoiceRecordingPipeline(options)),
      createRealtime: dependencies.createRealtime
        ?? ((options) => new VoiceRealtimeSession(options)),
      createQueue: dependencies.createQueue
        ?? ((options) => new VoiceTranscriptionQueue(options)),
      finalize: dependencies.finalize ?? finalizeVoiceDictation,
      newDictationId: dependencies.newDictationId ?? newDictationId,
    };
    this.captureOver = new Promise((resolve) => { this.endCapture = resolve; });
    this.dictationId = this.dependencies.newDictationId();
    this.trace = new VoiceCaptureTrace(input.entry ?? 'show_page', this.dictationId);
    if (input.holdMiss) this.trace.holdMiss = input.holdMiss;
    if (input.holdStart) this.trace.holdStart(input.holdStart.ms, input.holdStart.source);
    if (input.holdSurface) this.trace.holdSurface(input.holdSurface);
    if (input.pressedAt !== undefined) this.trace.pressed(input.pressedAt);
    this.keeper = input.keep ? new VoiceTakeKeeper(this.dictationId, input.keep) : null;
    this.liveness = new VoiceLiveLiveness({
      onWeakConnection: (weak) => {
        if (this.abortController.signal.aborted || this.stopped || this.shelved || this.setAsideRequested) return;
        this.input.onWeakConnection?.(weak);
      },
    });
    this.context = resolveVoiceContext(input.context);
    this.abortController.signal.addEventListener('abort', () => this.uploads.abort(), { once: true });
    this.queue = this.dependencies.createQueue({
      concurrency: VOICE_TRANSCRIPTION_CONCURRENCY,
      signal: this.uploads.signal,
      retrySignal: this.captureRetries.signal,
      dictationId: this.dictationId,
      context: this.context,
    });
    this.done = new Promise<string>((resolve, reject) => {
      this.resolveDone = resolve;
      this.rejectDone = reject;
    });
    const stopWatchingLock = desktopVoiceLock.onInvalidate(() => this.abort());
    void this.done.finally(stopWatchingLock).catch(() => undefined);
  }

  async start(): Promise<void> {
    const opened = this.input.stream;
    let used = false;
    const closeUnused = () => {
      if (opened && !used) void opened.then((stream) => stream.getTracks().forEach((track) => track.stop()), () => undefined);
    };
    if (!desktopVoiceLock.current(this.lockToken)) { closeUnused(); this.abort(); throw cancelledError(); }
    if (this.pipeline || this.stream) throw new Error('show page voice dictation already started');
    const captureClaim = this.input.captureClaim ?? claimVoiceCapture(() => {
      try {
        if (this.pipeline) this.pipeline.finish();
        else this.abortController.abort();
      } catch {
        this.abortController.abort();
        this.pipeline?.abort();
        this.stream?.getTracks().forEach((track) => track.stop());
      }
    });
    this.captureClaim = captureClaim;
    try {
      await captureClaim.ready;
      if (!desktopVoiceLock.current(this.lockToken) || this.abortController.signal.aborted) throw cancelledError();
      const requestedAt = this.trace.mark();
      let stream: MediaStream;
      try {
        // A take the App records opens no microphone in the page.
        if (this.input.nativeCapture) {
          closeUnused();
          stream = emptyVoiceStream();
        }
        else if (opened) {
          used = true;
          stream = await opened;
        } else stream = await this.dependencies.getUserMedia();
      } catch (error) {
        // The microphone never opened: refused, missing, or held by something else.
        this.trace.micSettled(requestedAt, error);
        throw error;
      }
      // The App's capture settles its own microphone (lib/nativeVoiceCapture).
      if (!this.input.nativeCapture) this.trace.micSettled(requestedAt);
      if (this.abortController.signal.aborted || !captureClaim.isCurrent()) {
        stream.getTracks().forEach((track) => track.stop());
        throw cancelledError();
      }
      this.stream = stream;
      this.realtimeGeneration += 1;
      const initialGeneration = this.realtimeGeneration;
      const realtime = this.createRealtimeSession(initialGeneration);
      this.realtime = realtime;
      this.keeper?.begin();
      this.startRealtimeSession(realtime, initialGeneration);

      const notifyAudio = () => {
        if (this.sawAudio || this.abortController.signal.aborted) return;
        this.sawAudio = true;
        this.input.onAudio?.();
      };
      const pipeline = this.dependencies.createPipeline({
        stream,
        trace: this.trace,
        ...(this.input.nativeCapture
          ? {
              createCapture: typeof this.input.nativeCapture === 'object'
                ? ('desktopAdopt' in this.input.nativeCapture
                  ? desktopAdoptedCaptureFactory(this.input.nativeCapture.desktopAdopt)
                  : adoptedCaptureFactory(this.input.nativeCapture.adopt))
                : nativeCaptureFactory,
            }
          : {}),
        segmentMs: VOICE_SEGMENT_MS,
        maxFileBytes: this.input.maxFileBytes,
        onSegment: (blob, metadata) => {
          if (metadata.unjudged) this.unjudgedAudio = true;
          this.queueSegment(blob, metadata.durationMs, metadata.overlapMs, metadata.final);
        },
        ...(this.input.onAudio ? { onAudio: notifyAudio } : {}),
        onPcm: (samples) => {
          if (this.abortController.signal.aborted && !this.setAsideRequested) return;
          if (!this.sawAudio && this.input.onAudio && samples.some((sample) => sample !== 0)) {
            notifyAudio();
          }
          // What would be transcribed, its flushed tail included, is what the gate judges.
          this.activity.observePcm(samples);
          if (!this.abortController.signal.aborted && this.realtimeState !== 'failed') {
            if (!this.replayOverflow && this.realtimeRetries < MAX_REALTIME_RECONNECTS && !this.shelved && !this.stopped) {
              if (this.replaySamples + samples.length <= MAX_REALTIME_REPLAY_SAMPLES) {
                this.replayPcm.push(samples);
                this.replaySamples += samples.length;
              } else {
                this.clearReplayBuffer(true);
              }
            }
            const realtime = this.realtime;
            if (realtime) {
              const generation = this.realtimeGeneration;
              const accepted = realtime.sendPcm(samples);
              // A full pre-start queue (`sendPcm` returning false without raising an error)
              // would silently drop mid-take audio if the socket later opened and finished.
              // Fail over immediately so the full recording transcribes over HTTP with zero loss.
              if (
                accepted === false
                && this.realtimeGeneration === generation
                && !this.abortController.signal.aborted
                && !this.stopped
              ) {
                this.captureRealtimeTimings();
                this.recordRealtimeError('queue_overflow');
                this.realtimeGeneration += 1;
                realtime.abort();
                this.liveness.noteNetworkFailure();
                this.realtimeFailed();
              }
            }
          }
        },
        onLevel: (rms) => {
          if (this.abortController.signal.aborted) return;
          if (this.captureState === 'live' && this.realtimeState !== 'failed') {
            this.liveness.observeLevel(rms);
          }
          this.watchLiveness(rms);
          this.input.onLevel?.(rms);
        },
        onCaptureState: (state) => {
          if (this.abortController.signal.aborted) return;
          this.captureState = state;
          // Without Web Audio there is no live PCM: the take's words come over HTTP on release.
          if (state !== 'live' && this.realtimeState !== 'failed') {
            this.liveness.stop();
            this.realtimeGeneration += 1;
            this.realtime?.abort();
            this.realtimeFailed();
          }
          this.input.onCaptureState?.(state);
        },
        onError: (error) => {
          if (this.abortController.signal.aborted) return;
          this.captureError = error;
          this.liveness.stop();
          this.realtimeGeneration += 1;
          this.realtime?.abort();
          this.realtimeFailed();
        },
        onStopped: (reason) => {
          this.stopped = true;
          this.liveness.stop();
          this.endedAt ??= Date.now();
          this.clearReplayBuffer(true);
          this.settleBy = Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS;
          this.captureRetries.abort();
          this.releaseCaptureClaim();
          this.endCapture();
          // Nothing is asked of it until the reader takes it back.
          if (this.shelved && !this.abortController.signal.aborted) return;
          if (this.setAsideRequested) {
            // Everything it recorded is in, its last audio too: kept, or discarded.
            this.decideSetAside();
            return;
          }
          if (reason === 'abort' || this.abortController.signal.aborted) {
            this.reject(cancelledError());
            return;
          }
          this.keeper?.pending();
          void this.finalize().then(
            (text) => this.resolve(text),
            (error) => this.reject(error),
          );
        },
      });
      this.pipeline = pipeline;
      const active = await pipeline.start();
      if (!active) return;
      this.startedAt = Date.now();
      if (this.realtimeState === 'failed' && !this.stopped && !this.shelved && !this.abortController.signal.aborted) {
        pipeline.enableProgressiveFallback?.();
      }
      if (!captureClaim.isCurrent()) {
        if (this.abortController.signal.aborted) { pipeline.abort(); return; }
        pipeline.finish();
      }
    } catch (error) {
      // Every take is logged once, however its start ended: refused, cancelled (released while
      // its microphone was granted), or failed. A pipeline that started has logged it already.
      void this.trace.finishWithInputDevices(error instanceof VoiceTranscriptionError && error.code === 'cancelled' ? 'cancelled' : 'failed');
      closeUnused();
      this.abortController.abort();
      this.realtime?.abort();
      this.stream?.getTracks().forEach((track) => track.stop());
      this.stream = null;
      this.releaseCaptureClaim();
      throw error;
    }
  }

  finish(): void {
    this.liveness.stop();
    if (this.pipeline) this.endedAt ??= Date.now();
    this.pipeline?.finish();
  }

  /** This take's id, as its telemetry carries it. */
  get id(): string {
    return this.dictationId;
  }

  /** What the microphone delivered so far (lib/voiceCaptureTrace): no frames, muted by the
   *  system, silence, or sound; `no_microphone` before it opened. */
  captureClass(): VoiceCaptureClass {
    return this.trace.captureClass();
  }

  /** Realtime path and timing summary for hold-to-talk reliability telemetry. */
  metrics(): VoiceDictationMetrics {
    this.captureRealtimeTimings();
    const firstPreviewMs = this.firstPreviewAt !== undefined && this.startedAt !== undefined
      ? Math.max(0, this.firstPreviewAt - this.startedAt)
      : undefined;
    return {
      realtime: this.finalizedViaRealtime,
      ...(firstPreviewMs !== undefined ? { firstPreviewMs } : {}),
      ...(this.stopToFinalMs !== undefined ? { stopToFinalMs: this.stopToFinalMs } : {}),
      ...(this.realtimeTimings.tokenMs !== undefined ? { tokenMs: this.realtimeTimings.tokenMs } : {}),
      ...(this.realtimeTimings.wsOpenMs !== undefined ? { wsOpenMs: this.realtimeTimings.wsOpenMs } : {}),
      ...(this.realtimeTimings.readyMs !== undefined ? { readyMs: this.realtimeTimings.readyMs } : {}),
      ...(this.realtimeHedged ? { realtimeHedged: true } : {}),
      ...(this.realtimeError !== undefined ? { realtimeError: this.realtimeError } : {}),
    };
  }

  private captureRealtimeTimings(): void {
    const current = this.realtime?.timings?.();
    if (!current) return;
    if (current.tokenMs !== undefined) this.realtimeTimings.tokenMs = current.tokenMs;
    if (current.wsOpenMs !== undefined) this.realtimeTimings.wsOpenMs = current.wsOpenMs;
    if (current.readyMs !== undefined) this.realtimeTimings.readyMs = current.readyMs;
  }

  private recordRealtimeError(error: unknown): void {
    if (this.realtimeError !== undefined) return;
    this.realtimeError = normalizeRealtimeErrorCode(error);
  }

  /** The take's words were inserted or sent: its kept copy is deleted. */
  landed(): void {
    this.keeper?.forget();
  }

  /** Move this take's durable recovery target onto a real session once pending creation adopts. */
  retarget(sessionId: string): void {
    this.keeper?.retarget(sessionId);
  }

  /**
   * The surface holding this take is gone (unmounted, navigated away). Nothing is sent from it,
   * but nothing is lost either: a take still recording finishes (what was heard is kept), one
   * still transcribing goes on, and the result stays on the device as a pending voice item.
   */
  detach(): void {
    if (this.abortController.signal.aborted) return;
    this.liveness.stop();
    if (!this.stopped) this.pipeline?.finish();
    if (!this.keeper || this.shelved) {
      this.abort();
      return;
    }
    void this.done.then(() => undefined, () => undefined).finally(() => this.keeper?.release());
  }

  /**
   * The reader cancelled this take and may take it back for a moment: capture stops and nothing
   * more is sent, but what was recorded waits in this page's memory, and nowhere else, until
   * `unshelve()` or `abort()`. `done` settles only then.
   */
  shelve(): void {
    if (this.abortController.signal.aborted || this.shelved) return;
    this.shelved = true;
    this.liveness.stop();
    this.clearReplayBuffer(true);
    this.realtimeGeneration += 1;
    this.keeper?.forget();
    this.uploads.abort();
    this.realtime?.abort();
    // Not `realtimeFailed()`: that would send what was recorded over HTTP.
    this.realtimeState = 'failed';
    this.finish();
    // Its microphone is closing: the next press, on any surface, is not refused for it.
    this.releaseCaptureClaim();
  }

  /** The reader took a shelved take back: once its last audio is in, all of it is transcribed and
   *  `done` settles, as for any take. False when it was discarded meanwhile. */
  unshelve(): boolean {
    if (!this.shelved || this.abortController.signal.aborted) return false;
    void this.captureOver.then(() => {
      if (this.abortController.signal.aborted) return;
      this.settleBy = Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS;
      void this.finalize().then((text) => this.resolve(text), (error) => this.reject(error));
    });
    return true;
  }

  /** Discards the take: capture stops, nothing more is sent, and its kept copy is deleted. A take
   *  set aside is the pending voice items' already, and stays. */
  abort(): void {
    if (this.setAsideRequested) return;
    this.liveness.stop();
    this.keeper?.forget();
    this.clearReplayBuffer(true);
    if (this.abortController.signal.aborted) return;
    this.realtimeGeneration += 1;
    this.abortController.abort();
    this.realtime?.abort();
    this.pipeline?.abort();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.releaseCaptureClaim();
    this.endCapture();
    this.reject(cancelledError());
  }

  /**
   * The reader stopped waiting for this take's words (the card's × while it is finalized): every
   * request and retry stops at once, and nothing lands from here. A take worth keeping (it passed
   * the silence gate and lasted `VOICE_SET_ASIDE_MIN_MS`) stays on the device for the pending
   * voice items, which leave it to the reader to retry or discard; anything else is discarded.
   * Resolves whether it was kept: at once, or, for a capture still writing its last segment, once
   * that last audio is in (it counts toward the silence gate like the rest).
   */
  setAside(): Promise<boolean> {
    if (this.abortController.signal.aborted) return Promise.resolve(false);
    if (!this.keeper || this.shelved || !this.pipeline || this.stopped) {
      if (!this.worthKeeping()) {
        this.abort();
        return Promise.resolve(false);
      }
      this.stopWaiting();
      this.keeper?.setAside();
      return Promise.resolve(true);
    }
    this.stopWaiting();
    const decided = new Promise<boolean>((resolve) => {
      this.setAsideDecided = resolve;
    });
    this.pipeline.finish();
    return decided;
  }

  /** Nothing more is asked of the network for this take, and nothing lands from it. */
  private stopWaiting(): void {
    this.setAsideRequested = true;
    this.liveness.stop();
    this.clearReplayBuffer(true);
    this.realtimeGeneration += 1;
    this.abortController.abort();
    this.realtime?.abort();
    this.reject(cancelledError());
  }

  /** A take set aside while its capture was ending, judged once all of it is in. */
  private decideSetAside(): void {
    const kept = this.worthKeeping();
    if (kept) this.keeper?.setAside();
    else this.keeper?.forget();
    this.setAsideDecided?.(kept);
    this.setAsideDecided = null;
  }

  /** A take set aside is kept only when there is a place to keep it, it held speech, it recorded
   *  audio, and it is long enough not to be a slip. */
  private worthKeeping(): boolean {
    if (!this.keeper || this.shelved || this.startedAt === undefined) return false;
    if (capturedNothing(this.captureError) || this.isSilent()) return false;
    if (!this.segments.some((segment) => segment.blob !== null)) return false;
    return (this.endedAt ?? Date.now()) - this.startedAt >= VOICE_SET_ASIDE_MIN_MS;
  }

  /** Whether the take holds audio that can be transcribed again: it ended, was not discarded,
   *  and recorded something. A capture that broke midway keeps what it recorded until then. */
  canRetry(): boolean {
    return this.stopped
      && !this.abortController.signal.aborted
      && !capturedNothing(this.captureError)
      && !this.isSilent()
      && this.segments.some((segment) => segment.blob !== null);
  }

  /** Whether the microphone heard enough sound for speech: an empty transcript of such a take is
   *  a recognition that failed, not a silence, and the take is kept. */
  /** The take may hold speech: live words, a moment loud enough for it, or audio whose sound was
   *  never judged (a recording this browser could not decode). */
  voiced(): boolean {
    return this.heardWords || this.unjudgedAudio || this.activity.voiced();
  }

  /** The silence gate: no live words, no moment loud enough for speech, and nothing unjudged. */
  isSilent(): boolean {
    return !this.heardWords && !this.unjudgedAudio && this.activity.silent();
  }

  /** Sends the kept audio again through whichever path works now (cloud, then the local relay):
   *  the segments that have no receipt yet, then the last one. */
  async retry(context: { before: string; after: string }): Promise<string> {
    if (!desktopVoiceLock.allowed() || !this.canRetry()) {
      throw this.captureError ?? cancelledError();
    }
    this.cleanupContext = context;
    this.settleBy = Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS;
    try {
      const text = await this.finalizeHttp();
      this.keeper?.transcribed(text);
      return text;
    } catch (error) {
      if (!(error instanceof VoiceTranscriptionError && error.code === 'cancelled')) this.keeper?.pending();
      throw error;
    }
  }

  private queueSegment(
    blob: Blob,
    durationMs: number,
    overlapMs?: number,
    final = false,
  ): void {
    if (this.abortController.signal.aborted && !this.setAsideRequested) return;
    const segment: PendingVoiceSegment = {
      blob,
      sequence: this.segments.length,
      final,
      durationMs,
      overlapMs,
      task: Promise.resolve(),
    };
    this.segments.push(segment);
    this.keeper?.segment(segment, blob);
    if (this.realtimeState !== 'failed' || final || this.shelved) return;
    segment.transcriptionStarted = true;
    segment.task = this.queue.enqueue(segment);
  }

  private activateHttpFallback(): void {
    for (const segment of this.segments) {
      if (segment.final || segment.transcriptionStarted || segment.receipt || !segment.blob) continue;
      segment.transcriptionStarted = true;
      segment.task = this.queue.enqueue(segment);
    }
  }

  private ensureFinalSegment(): void {
    if (this.segments.at(-1)?.final) return;
    const marker: PendingVoiceSegment = {
      blob: null,
      sequence: this.segments.length,
      final: true,
      durationMs: 0,
      task: Promise.resolve(),
    };
    this.segments.push(marker);
    this.keeper?.segment(marker, null);
  }

  private clearReplayBuffer(overflow = false): void {
    this.replayPcm = [];
    this.replaySamples = 0;
    if (overflow) this.replayOverflow = true;
  }

  private createRealtimeSession(generation: number): VoiceRealtime {
    return this.dependencies.createRealtime({
      before: this.input.before,
      after: this.input.after,
      context: this.context,
      signal: this.uploads.signal,
      onPreview: (preview) => {
        if (
          this.realtimeGeneration !== generation
          || !desktopVoiceLock.current(this.lockToken)
          || this.abortController.signal.aborted
          || this.liveness.shouldSuppressPreview()
        ) return;
        const combined = `${preview.text}${preview.stash}`.trim();
        if (!this.liveness.notePreview(combined)) return;
        this.connectingSpeechMs = 0;
        this.speechWithoutPreviewMs = 0;
        if (combined) {
          this.heardWords = true;
          this.firstPreviewAt ??= Date.now();
        }
        this.input.onPreview?.(combined);
        this.input.onPreviewParts?.(preview);
      },
      onError: (error) => {
        this.handleRealtimeFailure(generation, error);
      },
    });
  }

  private startRealtimeSession(realtime: VoiceRealtime, generation: number): void {
    void realtime.start().then(() => {
      if (
        this.realtimeGeneration === generation
        && !this.abortController.signal.aborted
        && this.realtimeState !== 'failed'
      ) {
        this.captureRealtimeTimings();
        this.realtimeState = 'active';
      }
    }).catch((error: unknown) => {
      this.handleRealtimeFailure(generation, error);
    });
  }

  private handleRealtimeFailure(generation: number, error: unknown): void {
    if (
      this.realtimeGeneration !== generation
      || this.abortController.signal.aborted
      || this.uploads.signal.aborted
      || this.shelved
      || this.setAsideRequested
    ) return;
    this.captureRealtimeTimings();
    this.realtimeGeneration += 1;
    const canReconnect = (
      !this.stopped
      && this.captureError === undefined
      && this.captureState === 'live'
      && this.realtimeRetries < MAX_REALTIME_RECONNECTS
      && !this.replayOverflow
      && isRetryableRealtimeError(error)
      && voiceSendAllowed()
    );
    if (!canReconnect) {
      this.recordRealtimeError(error);
      if (isRealtimeNetworkError(error)) this.liveness.noteNetworkFailure();
      else this.liveness.stop();
      if (this.realtimeHedged) {
        // The finish hedge already owns HTTP transcription over cloned segments with its own
        // AbortController; do not enqueue duplicate uploads onto the legacy `uploads.signal` queue.
        this.realtimeState = 'failed';
        this.setLive(false);
        return;
      }
      this.realtimeFailed();
      return;
    }
    this.realtimeRetries += 1;
    this.realtimeState = 'connecting';
    this.speechWithoutPreviewMs = 0;
    const previousRealtime = this.realtime;
    const nextGeneration = this.realtimeGeneration;
    previousRealtime?.abort();
    const nextRealtime = this.createRealtimeSession(nextGeneration);
    const replay = this.replayPcm;
    this.clearReplayBuffer(true);
    for (const frame of replay) {
      if (nextRealtime.sendPcm(frame) === false) {
        this.recordRealtimeError('queue_overflow');
        this.realtimeGeneration += 1;
        nextRealtime.abort();
        this.liveness.noteNetworkFailure();
        this.realtimeFailed();
        return;
      }
    }
    this.realtime = nextRealtime;
    this.startRealtimeSession(nextRealtime, nextGeneration);
  }

  /** The realtime path cannot carry this take: switch capture to shorter progressive WAV
   *  segments and enqueue what was already recorded over HTTP. */
  private realtimeFailed(): void {
    if (this.realtimeState === 'failed') return;
    this.clearReplayBuffer(true);
    this.realtimeState = 'failed';
    if (!this.stopped && !this.shelved && !this.abortController.signal.aborted) {
      this.pipeline?.enableProgressiveFallback?.();
    }
    this.activateHttpFallback();
    this.setLive(false);
  }

  /** Speech that produces no live preview for a while once realtime is ready — or speech while
   *  still connecting past the single connect budget — means the socket is stalled: stop waiting
   *  on it and switch to progressive HTTP fallback. */
  private watchLiveness(rms: number): void {
    if (this.stopped || this.realtimeState === 'failed') return;
    if (!(rms >= VOICE_SPEECH_RMS)) return;
    if (this.realtimeState === 'connecting') {
      this.connectingSpeechMs += VOICE_LEVEL_INTERVAL_MS;
      if (this.connectingSpeechMs < VOICE_LIVE_CONNECT_SPEECH_MS) return;
      this.captureRealtimeTimings();
      this.recordRealtimeError('liveness_timeout');
      this.realtimeGeneration += 1;
      this.realtime?.abort();
      this.liveness.noteNetworkFailure();
      this.realtimeFailed();
      return;
    }
    this.speechWithoutPreviewMs += VOICE_LEVEL_INTERVAL_MS;
    if (this.speechWithoutPreviewMs < VOICE_LIVE_SILENT_SPEECH_MS) return;
    this.captureRealtimeTimings();
    this.recordRealtimeError('liveness_timeout');
    this.realtimeGeneration += 1;
    this.realtime?.abort();
    this.liveness.noteNetworkFailure();
    this.realtimeFailed();
  }

  private setLive(live: boolean): void {
    if (this.live === live) return;
    this.live = live;
    this.input.onLiveChange?.(live);
  }

  private async finalize(): Promise<string> {
    if (!this.segments.length) {
      throw this.captureError ?? new VoiceTranscriptionError('empty');
    }
    // A graph that never rendered a frame recorded silence: there is nothing to keep.
    if (capturedNothing(this.captureError)) throw this.captureError;
    // Neither loud enough nor heard as words: no speech. Recognition is not asked, since on
    // near-silence it can return its hotwords as text (voiceActivity, the silence gate).
    if (this.isSilent()) {
      reportVoiceSilenceGate(this.activity, this.startedAt === undefined ? undefined : Date.now() - this.startedAt);
      this.realtime?.abort();
      throw new VoiceTranscriptionError('empty');
    }
    this.ensureFinalSegment();
    const finalizeStartedAt = this.endedAt ?? Date.now();
    if (this.realtime && this.realtimeState !== 'failed' && this.captureError === undefined) {
      const outcome = await this.finalizeRealtimeWithHedge(this.realtime, this.liveness.isBehind());
      if (this.abortController.signal.aborted) throw cancelledError();
      if (outcome.kind === 'ok') {
        this.finalizedViaRealtime = outcome.viaRealtime;
        this.stopToFinalMs = Math.max(0, Date.now() - finalizeStartedAt);
        return outcome.text;
      }
      if (outcome.kind === 'both-failed') {
        throw outcome.error;
      }
      this.realtimeState = 'failed';
      // The wait for the realtime result is not the HTTP path's: it gets its own window.
      this.settleBy = Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS;
      this.activateHttpFallback();
    }
    const text = await this.finalizeHttp();
    this.finalizedViaRealtime = false;
    this.stopToFinalMs = Math.max(0, Date.now() - finalizeStartedAt);
    return text;
  }

  /** Races `realtime.finish()` against an HTTP fallback launched at 0 ms when live preview
   *  already fell behind (`immediateHedge`), or after `VOICE_REALTIME_FINISH_HEDGE_MS` otherwise.
   *  Normal takes settle before the hedge fires (zero extra requests); a stalled or dropped socket
   *  lets the full-take HTTP upload finish and aborts the loser so nothing double-sends or returns
   *  a partial segment set. */
  private finalizeRealtimeWithHedge(
    realtime: VoiceRealtime,
    immediateHedge = false,
  ): Promise<
    | { kind: 'ok'; text: string; viaRealtime: boolean }
    | { kind: 'fallback' }
    | { kind: 'both-failed'; error: unknown }
  > {
    return new Promise((resolve) => {
      // A take that already suffered a mid-take reconnect and now also stalls past the hedge
      // delay yields to the complete full-WAV HTTP upload rather than racing a twice-troubled line.
      const allowRealtimeAfterHedge = this.realtimeRetries === 0;
      let settled = false;
      let hedgeTimer: ReturnType<typeof setTimeout> | null = null;
      let hedgeStarted = false;
      let hedgeDone = false;
      let realtimeDone = false;
      let realtimeFailure: unknown;
      let hedgeFailure: unknown;
      let hedgeAbort: AbortController | null = null;
      let hedgeSegments: PendingVoiceSegment[] | null = null;

      const syncHedgeReceipts = () => {
        if (!hedgeSegments) return;
        for (let i = 0; i < hedgeSegments.length && i < this.segments.length; i += 1) {
          const cloned = hedgeSegments[i];
          const target = this.segments[i];
          if (!cloned.final && cloned.receipt && !cloned.error && !target.receipt) {
            target.receipt = cloned.receipt;
            target.transcriptionStarted = true;
          }
        }
      };

      const finish = (
        outcome:
          | { kind: 'ok'; text: string; viaRealtime: boolean }
          | { kind: 'fallback' }
          | { kind: 'both-failed'; error: unknown },
      ) => {
        if (settled) return;
        settled = true;
        this.realtimeGeneration += 1;
        if (hedgeTimer !== null) {
          clearTimeout(hedgeTimer);
          hedgeTimer = null;
        }
        this.abortController.signal.removeEventListener('abort', onParentAbort);
        resolve(outcome);
      };

      const onParentAbort = () => {
        hedgeAbort?.abort();
        realtime.abort();
        finish({ kind: 'both-failed', error: cancelledError() });
      };

      if (this.abortController.signal.aborted) {
        finish({ kind: 'both-failed', error: cancelledError() });
        return;
      }
      this.abortController.signal.addEventListener('abort', onParentAbort, { once: true });

      const startHedge = () => {
        if (settled || hedgeStarted || this.abortController.signal.aborted) return;
        hedgeStarted = true;
        this.realtimeHedged = true;
        hedgeAbort = new AbortController();
        if (!allowRealtimeAfterHedge) {
          realtimeDone = true;
          this.captureRealtimeTimings();
          this.realtimeState = 'failed';
          this.recordRealtimeError('finish_hedged');
          realtime.abort();
        }
        hedgeSegments = this.segments.map((segment) => ({
          ...segment,
          task: Promise.resolve(),
          transcriptionStarted: false,
          error: undefined,
        }));
        const retryUntil = Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS;
        void this.dependencies.finalize(hedgeSegments, {
          dictationId: this.dictationId,
          before: this.cleanupContext.before,
          after: this.cleanupContext.after,
        }, {
          signal: hedgeAbort.signal,
          context: this.context,
          retryUntil,
        }).then((result) => {
          hedgeDone = true;
          if (settled) return;
          if (this.abortController.signal.aborted) {
            finish({ kind: 'both-failed', error: cancelledError() });
            return;
          }
          if (!result.text.trim()) {
            hedgeFailure = new VoiceTranscriptionError('empty');
            if (realtimeDone) {
              this.realtimeState = 'failed';
              finish({ kind: 'both-failed', error: hedgeFailure });
            }
            return;
          }
          this.captureRealtimeTimings();
          this.realtimeState = 'failed';
          this.recordRealtimeError('finish_hedged');
          realtime.abort();
          finish({ kind: 'ok', text: result.text, viaRealtime: false });
        }, (error) => {
          hedgeDone = true;
          syncHedgeReceipts();
          if (settled) return;
          if (this.abortController.signal.aborted) {
            finish({ kind: 'both-failed', error: cancelledError() });
            return;
          }
          hedgeFailure = error;
          if (realtimeDone) {
            this.realtimeState = 'failed';
            finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
          }
        });
      };

      if (immediateHedge && !allowRealtimeAfterHedge) {
        startHedge();
        return;
      }

      const realtimePromise = realtime.finish();
      if (immediateHedge) {
        startHedge();
      } else {
        hedgeTimer = setTimeout(() => {
          hedgeTimer = null;
          startHedge();
        }, VOICE_REALTIME_FINISH_HEDGE_MS);
      }

      void realtimePromise.then((result) => {
        realtimeDone = true;
        this.captureRealtimeTimings();
        if (settled) return;
        if (this.abortController.signal.aborted) {
          hedgeAbort?.abort();
          finish({ kind: 'both-failed', error: cancelledError() });
          return;
        }
        if (hedgeStarted && !allowRealtimeAfterHedge) return;
        if (!result.text.trim()) {
          realtimeFailure = new VoiceTranscriptionError('empty');
          this.recordRealtimeError('empty');
          if (!hedgeStarted) {
            finish({ kind: 'fallback' });
            return;
          }
          if (hedgeDone) {
            this.realtimeState = 'failed';
            finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
          }
          return;
        }
        hedgeAbort?.abort();
        finish({ kind: 'ok', text: result.text, viaRealtime: true });
      }, (error) => {
        realtimeDone = true;
        this.captureRealtimeTimings();
        if (settled) return;
        if (this.abortController.signal.aborted) {
          hedgeAbort?.abort();
          finish({ kind: 'both-failed', error: cancelledError() });
          return;
        }
        realtimeFailure = error;
        this.recordRealtimeError(error);
        if (!hedgeStarted) {
          finish({ kind: 'fallback' });
          return;
        }
        if (hedgeDone) {
          this.realtimeState = 'failed';
          finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
        }
      });
    });
  }

  /** Transcribes the kept audio over HTTP. A capture error does not void what was recorded
   *  before it: those segments are transcribed like any others. */
  private async finalizeHttp(): Promise<string> {
    this.activateHttpFallback();
    await Promise.all(this.segments.map((segment) => segment.task));
    if (this.abortController.signal.aborted) throw cancelledError();
    const result = await this.dependencies.finalize(this.segments, {
      dictationId: this.dictationId,
      before: this.cleanupContext.before,
      after: this.cleanupContext.after,
    }, {
      signal: this.abortController.signal,
      context: this.context,
      retryUntil: this.settleBy ?? Date.now() + VOICE_SETTLE_RETRY_WINDOW_MS,
    });
    return result.text;
  }

  private resolve(text: string): void {
    if (this.settled) return;
    this.settled = true;
    this.keeper?.transcribed(text);
    this.resolveDone(text);
  }

  private reject(error: unknown): void {
    if (this.settled) return;
    this.settled = true;
    // A discarded take is forgotten by abort(), and a silent one has nothing to keep; one that
    // failed stays on the device.
    if (error instanceof VoiceTranscriptionError && error.code === 'empty' && !this.voiced()) this.keeper?.forget();
    else if (!(error instanceof VoiceTranscriptionError && error.code === 'cancelled')) this.keeper?.pending();
    this.rejectDone(error);
  }

  private releaseCaptureClaim(): void {
    this.captureClaim?.release();
    this.captureClaim = null;
  }
}
