import { isIosDevice } from './platform';
import { VOICE_LEVEL_INTERVAL_MS } from './voiceActivity';
import {
  contextStateName,
  VoiceCaptureTrace,
  type VoiceCaptureAttempt,
  type VoiceCaptureAttemptKind,
  type VoicePrewarmDrop,
} from './voiceCaptureTrace';
import {
  checkVoiceEngine,
  preferredVoiceSampleRate,
  recordVoiceEngine,
  VOICE_ENGINE_FALLBACK_RATES,
  voiceEngineCanChangeRate,
  voiceEngineStalled,
  type VoiceEngineVerdict,
} from './voiceEngine';
import { canRecordWithoutWebAudio, VoiceRecorderSegments } from './voiceRecorderFallback';
import { VoiceTranscriptionError } from './voiceTranscription';
import {
  claimVoiceCapture,
  deleteMapValueIfCurrent,
  isVoiceCaptureActive,
  isVoiceControlDisabled,
  VOICE_FALLBACK_SEGMENT_MS,
  type VoiceCaptureClaim,
} from './voiceRuntimeCore';

export {
  claimVoiceCapture,
  deleteMapValueIfCurrent,
  isVoiceCaptureActive,
  isVoiceControlDisabled,
  type VoiceCaptureClaim,
  VOICE_LEVEL_INTERVAL_MS,
};

const PCM_SAMPLE_RATE = 16_000;
const PCM_WORKLET_NAME = 'avibe-voice-pcm-capture';
const PCM_DELIVERY_MS = 100;
const PCM_BYTES_PER_SAMPLE = 2;
const WAV_HEADER_BYTES = 44;
const DEFAULT_SEGMENT_OVERLAP_MS = 500;
export const VOICE_MIN_SEGMENT_MS = 5_000;
export const VOICE_CAPTURE_STOP_TIMEOUT_MS = 5_000;
/** How long a take waits for a suspended audio context to start rendering before it rebuilds. */
export const VOICE_AUDIO_START_TIMEOUT_MS = 2_000;
/**
 * A rendering capture delivers its first chunk of frames a quarter second after it starts
 * (on an iPhone, sound in its first 50-110 ms). A take with a live, unmuted microphone that has delivered
 * none after this window, though its context's clock moves, is a graph that gets nothing from the
 * microphone: it is rebuilt once on a fresh context, and then recorded without Web Audio.
 */
export const VOICE_RENDER_WINDOW_MS = 1_000;
/** A take recorded without Web Audio decodes its last segment when it stops: it has this long. */
const VOICE_RECORDER_STOP_TIMEOUT_MS = 15_000;
/** How often the capture worklet reports that the rendering thread is calling it (the trace). */
const VOICE_TICK_MS = 250;

export const voiceWavMaxSamples = (maxFileBytes?: number | null): number | null => {
  if (maxFileBytes == null || !Number.isFinite(maxFileBytes)) return null;
  return Math.max(
    0,
    Math.floor((Math.floor(maxFileBytes) - WAV_HEADER_BYTES) / PCM_BYTES_PER_SAMPLE),
  );
};

export const voicePcmDeliverySamples = (
  sampleRate: number,
  segmentSamples: number,
): number => Math.max(
  1,
  Math.min(segmentSamples, Math.round(sampleRate * PCM_DELIVERY_MS / 1000)),
);

const PCM_WORKLET_SOURCE = `
class AvibeVoicePcmCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const processorOptions = options.processorOptions || {};
    this.targetSampleRate = processorOptions.targetSampleRate || 16000;
    this.chunkSamples = processorOptions.chunkSamples || this.targetSampleRate;
    // Loudness (RMS of the input) every levelMs; off unless asked for.
    this.levelSamples = processorOptions.levelMs
      ? Math.max(1, Math.round(sampleRate * processorOptions.levelMs / 1000))
      : 0;
    this.levelSum = 0;
    this.levelCount = 0;
    // A heartbeat every tickMs (and on the first call), off unless asked for: how often the
    // rendering thread called this processor, and how many of those calls had no input at all.
    // A graph that delivers no frames either never renders, or renders with nothing coming in.
    this.tickCalls = processorOptions.tickMs
      ? Math.max(1, Math.round(sampleRate * processorOptions.tickMs / 1000 / 128))
      : 0;
    this.calls = 0;
    this.emptyInputs = 0;
    this.output = new Int16Array(this.chunkSamples);
    this.outputOffset = 0;
    this.phase = 0;
    this.sum = 0;
    this.sumCount = 0;
    this.previousSample = 0;
    this.hasPreviousSample = false;
    this.nextOutputPosition = 0;
    this.totalInputSamples = 0;
    this.totalOutputSamples = 0;
    this.stopped = false;
    this.port.onmessage = (event) => {
      if (event.data && event.data.type === 'stop') this.finish();
    };
  }

  emitSample(sample) {
    const normalized = Math.max(-1, Math.min(1, sample));
    this.output[this.outputOffset++] = normalized < 0
      ? Math.round(normalized * 32768)
      : Math.round(normalized * 32767);
    this.totalOutputSamples += 1;
    if (this.outputOffset === this.output.length) this.flush();
  }

  flush() {
    if (!this.outputOffset) return;
    const samples = this.outputOffset === this.output.length
      ? this.output
      : this.output.slice(0, this.outputOffset);
    this.port.postMessage({ type: 'samples', samples: samples.buffer }, [samples.buffer]);
    this.output = new Int16Array(this.chunkSamples);
    this.outputOffset = 0;
  }

  finish() {
    if (this.stopped) return;
    if (this.targetSampleRate <= sampleRate && this.sumCount) {
      this.emitSample(this.sum / this.sumCount);
      this.sum = 0;
      this.sumCount = 0;
    } else if (this.targetSampleRate > sampleRate && this.hasPreviousSample) {
      const expectedOutputSamples = Math.round(
        this.totalInputSamples * this.targetSampleRate / sampleRate,
      );
      while (this.totalOutputSamples < expectedOutputSamples) {
        this.emitSample(this.previousSample);
      }
    }
    this.flush();
    this.stopped = true;
    this.port.postMessage({ type: 'stopped' });
  }

  processDownsample(sample) {
    this.sum += sample;
    this.sumCount += 1;
    this.phase += this.targetSampleRate;
    if (this.phase >= sampleRate) {
      this.phase -= sampleRate;
      this.emitSample(this.sum / this.sumCount);
      this.sum = 0;
      this.sumCount = 0;
    }
  }

  processUpsample(sample) {
    const currentPosition = this.totalInputSamples;
    if (!this.hasPreviousSample) {
      this.previousSample = sample;
      this.hasPreviousSample = true;
      this.emitSample(sample);
      this.nextOutputPosition = sampleRate / this.targetSampleRate;
    } else {
      const previousPosition = currentPosition - 1;
      while (this.nextOutputPosition <= currentPosition) {
        const fraction = Math.max(
          0,
          Math.min(1, this.nextOutputPosition - previousPosition),
        );
        this.emitSample(
          this.previousSample + (sample - this.previousSample) * fraction,
        );
        this.nextOutputPosition += sampleRate / this.targetSampleRate;
      }
      this.previousSample = sample;
    }
    this.totalInputSamples += 1;
  }

  process(inputs) {
    if (this.stopped) return false;
    const channels = inputs[0];
    if (this.tickCalls) {
      this.calls += 1;
      if (!channels || !channels.length) this.emptyInputs += 1;
      if (this.calls === 1 || this.calls % this.tickCalls === 0) {
        this.port.postMessage({ type: 'tick', calls: this.calls, empty: this.emptyInputs });
      }
    }
    if (!channels || !channels.length) return true;
    const frameCount = channels[0].length;
    for (let frame = 0; frame < frameCount; frame += 1) {
      let sample = 0;
      for (let channel = 0; channel < channels.length; channel += 1) {
        sample += channels[channel][frame] || 0;
      }
      const monoSample = sample / channels.length;
      if (this.targetSampleRate <= sampleRate) this.processDownsample(monoSample);
      else this.processUpsample(monoSample);
      if (this.levelSamples) {
        this.levelSum += monoSample * monoSample;
        this.levelCount += 1;
        if (this.levelCount >= this.levelSamples) {
          this.port.postMessage({ type: 'level', rms: Math.sqrt(this.levelSum / this.levelCount) });
          this.levelSum = 0;
          this.levelCount = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor('${PCM_WORKLET_NAME}', AvibeVoicePcmCapture);
`;

export const voicePcmWorkletSource = PCM_WORKLET_SOURCE;

type AudioContextConstructor = new (options?: AudioContextOptions) => AudioContext;

let prewarmedAudioContext: AudioContext | null = null;
let prewarmedAudioContextConstructor: AudioContextConstructor | null = null;
let prewarmPromise: Promise<void> | null = null;
// The page has been hidden since the prewarmed context was made. On iOS the app's audio stops
// in the background, and a context that lived through it can come back reporting `running`
// while it renders nothing: every take on it would be silent until the app is relaunched.
let prewarmedAcrossHidden = false;
let watchingVisibility = false;
// For the capture trace: when the prewarmed context was made, and why the last one was dropped
// (reported by the next take that acquires a context).
let prewarmedAt = 0;
/** The rate the prewarmed context was made at (undefined: the device's default). */
let prewarmedRate: number | undefined;
let droppedPrewarm: VoicePrewarmDrop | null = null;
const traceNow = (): number => (typeof performance !== 'undefined' ? performance.now() : Date.now());

/** Why a prewarmed context cannot carry the next take, or null if it can. */
const prewarmDropReason = (
  context: AudioContext,
  constructor: AudioContextConstructor,
): VoicePrewarmDrop | null => {
  if (prewarmedAudioContextConstructor !== constructor) return 'constructor';
  if (!canReuseAudioContext(context)) return 'state';
  if (prewarmedAcrossHidden && isIosDevice()) return 'hidden';
  // The page has since found that another rate renders (lib/voiceEngine).
  if (prewarmedRate !== preferredVoiceSampleRate()) return 'rate';
  return null;
};

/** A new context at `rate` (undefined: the device's default). */
const newAudioContext = (constructor: AudioContextConstructor, rate: number | undefined): AudioContext => (
  rate === undefined ? new constructor() : new constructor({ sampleRate: rate })
);

/**
 * Fresh contexts at the device's default rate and, on WebKit, at 16 kHz and 44.1 kHz, made and
 * judged at once (`VOICE_ENGINE_STALL_MS` at most). The first that renders, in that order, comes
 * back running and the others are closed; null if none does. A fresh default context that renders
 * means the stalled one was only stale. What it finds is the page's from then on (lib/voiceEngine);
 * contexts that never ran (the autoplay policy) decide nothing. `onStalled`: each rate found
 * standing still.
 */
const findRenderingContext = async (
  onStalled?: (sampleRate: number) => void,
): Promise<{ context: AudioContext; rate: number | undefined } | null> => {
  const constructor = audioContextConstructor();
  if (!constructor) return null;
  const rates = voiceEngineCanChangeRate() ? [undefined, ...VOICE_ENGINE_FALLBACK_RATES] : [undefined];
  const candidates: { context: AudioContext; rate: number | undefined }[] = [];
  for (const rate of rates) {
    try {
      const context = newAudioContext(constructor, rate);
      requestAudioContextResume(context);
      candidates.push({ context, rate });
    } catch {
      // A rate this browser does not make: the others are still tried.
    }
  }
  const verdicts: VoiceEngineVerdict[] = await Promise.all(candidates.map(({ context }) => checkVoiceEngine(context)));
  const found = candidates.find((_, index) => verdicts[index] === 'healthy') ?? null;
  candidates.forEach((candidate, index) => {
    if (verdicts[index] === 'stalled') onStalled?.(Math.round(candidate.context.sampleRate));
    if (candidate !== found && candidate.context.state !== 'closed') void candidate.context.close().catch(() => undefined);
  });
  if (found) recordVoiceEngine({ rate: found.rate });
  else if (verdicts.includes('stalled')) recordVoiceEngine(null);
  return found;
};

const watchVisibility = (): void => {
  if (watchingVisibility || typeof document === 'undefined') return;
  watchingVisibility = true;
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden' && isIosDevice()) prewarmedAcrossHidden = true;
  });
  // A page restored from the back/forward cache was hidden too.
  window.addEventListener('pageshow', (event) => {
    if (event.persisted && isIosDevice()) prewarmedAcrossHidden = true;
  });
};

const audioContextConstructor = (): AudioContextConstructor | null => {
  const constructor = globalThis.AudioContext;
  return typeof constructor === 'function' ? constructor : null;
};

/**
 * Whether a prewarmed context can still carry a take. WebKit moves a context to its own
 * `interrupted` state when the system takes the audio session (the microphone permission
 * alert, a call, Siri, the app leaving); such a context renders nothing, and its `resume()`
 * waits for an interruption that may never end. Reusing it would leave every later take
 * silent for the life of the page, so it is replaced instead.
 */
const canReuseAudioContext = (context: AudioContext): boolean => (
  context.state === 'running' || context.state === 'suspended'
);

/** Asks the context to render and reports whether it does within `timeoutMs`. */
const startAudioContext = async (context: AudioContext, timeoutMs: number): Promise<boolean> => {
  if (context.state === 'running') return true;
  if (!canReuseAudioContext(context)) return false;
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    await Promise.race([
      context.resume().catch(() => undefined),
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, timeoutMs);
      }),
    ]);
  } finally {
    if (timer !== undefined) clearTimeout(timer);
  }
  return (context.state as AudioContextState) === 'running';
};

const clearPrewarmedAudioContext = (context: AudioContext): void => {
  if (prewarmedAudioContext !== context) return;
  prewarmedAudioContext = null;
  prewarmedAudioContextConstructor = null;
  prewarmPromise = null;
};

const closePrewarmedAudioContext = (context: AudioContext, drop?: VoicePrewarmDrop): void => {
  if (drop && prewarmedAudioContext === context) droppedPrewarm = drop;
  clearPrewarmedAudioContext(context);
  if (context.state !== 'closed') void context.close().catch(() => undefined);
};

const loadVoicePcmWorklet = async (context: AudioContext): Promise<void> => {
  const moduleUrl = URL.createObjectURL(
    new Blob([PCM_WORKLET_SOURCE], { type: 'text/javascript' }),
  );
  try {
    await context.audioWorklet.addModule(moduleUrl);
  } finally {
    URL.revokeObjectURL(moduleUrl);
  }
};

const requestAudioContextResume = (context: AudioContext): void => {
  if (context.state === 'running') return;
  try {
    // Invoke resume synchronously from the microphone pointer/shortcut handler.
    // The promise may settle later, but the browser's transient activation is
    // attached to this call itself.
    void context.resume().catch(() => undefined);
  } catch {
    // start() retries resume after the worklet and stream are connected.
  }
};

/**
 * Compile the capture worklet before the user presses the microphone button.
 * This does not request microphone permission or connect a MediaStream; it only
 * keeps the audio graph ready so the first spoken words do not race worklet
 * compilation and AudioContext startup.
 */
export const prewarmVoiceCapture = (): Promise<void> => {
  const constructor = audioContextConstructor();
  if (!constructor) return Promise.resolve();

  const stale = prewarmedAudioContext && prewarmDropReason(prewarmedAudioContext, constructor);
  if (prewarmedAudioContext && stale) {
    // Rebuilt here, inside the press, where a new context may start.
    closePrewarmedAudioContext(prewarmedAudioContext, stale);
  }
  if (prewarmPromise) {
    if (prewarmedAudioContext) requestAudioContextResume(prewarmedAudioContext);
    return prewarmPromise;
  }

  let context: AudioContext;
  const rate = preferredVoiceSampleRate();
  try {
    context = newAudioContext(constructor, rate);
  } catch (error) {
    return Promise.reject(error);
  }
  prewarmedAudioContext = context;
  prewarmedAudioContextConstructor = constructor;
  prewarmedRate = rate;
  prewarmedAcrossHidden = false;
  prewarmedAt = traceNow();
  watchVisibility();
  requestAudioContextResume(context);
  // Judged from the press on: a take that starts on it knows within the hold whether it renders.
  // One that renders tells a page that had stalled that it renders again.
  void checkVoiceEngine(context).then((verdict) => {
    if (verdict === 'healthy' && voiceEngineStalled()) recordVoiceEngine({ rate });
  });
  prewarmPromise = (async () => {
    try {
      await loadVoicePcmWorklet(context);
    } catch (error) {
      closePrewarmedAudioContext(context, 'module_failed');
      throw error;
    }
  })();
  return prewarmPromise;
};

const acquireAudioContext = async (): Promise<{
  context: AudioContext;
  prewarmed: boolean;
  /** For the capture trace: the prewarmed context's age, and why a stale one was dropped. */
  ageMs?: number;
  drop?: VoicePrewarmDrop;
}> => {
  const constructor = audioContextConstructor();
  if (!constructor) throw new Error('AudioContext unavailable');

  if (
    prewarmedAudioContext
    && prewarmedAudioContextConstructor !== constructor
  ) {
    closePrewarmedAudioContext(prewarmedAudioContext, 'constructor');
  }
  if (prewarmPromise) await prewarmPromise.catch(() => undefined);
  const stale = prewarmedAudioContext && prewarmDropReason(prewarmedAudioContext, constructor);
  if (prewarmedAudioContext && stale) {
    closePrewarmedAudioContext(prewarmedAudioContext, stale);
  }
  const drop = droppedPrewarm ?? undefined;
  droppedPrewarm = null;
  if (
    prewarmedAudioContext
    && prewarmedAudioContextConstructor === constructor
  ) {
    return { context: prewarmedAudioContext, prewarmed: true, ageMs: traceNow() - prewarmedAt, ...(drop ? { drop } : {}) };
  }
  return { context: newAudioContext(constructor, preferredVoiceSampleRate()), prewarmed: false, ...(drop ? { drop } : {}) };
};

/** How a take is being recorded: through Web Audio (live words and levels), without it (a
 *  MediaRecorder: no live words, no levels, transcribed on release), or without it and getting
 *  no sound at all from the microphone. */
export type VoiceCaptureState = 'live' | 'recorder' | 'no_sound';

export type VoicePcmCaptureHandlers = {
  onSamples: (samples: Int16Array<ArrayBuffer>, endAtMs?: number | null) => void;
  /** The input's loudness (RMS, 0–1) every `VOICE_LEVEL_INTERVAL_MS`. */
  onLevel?: (rms: number) => void;
  /** Called once when real audio is flowing (first non-zero sample, or on Bluetooth headsets
   *  after 300 ms of zero samples from `voice.captureStart`). */
  onAudio?: () => void;
  /** A recording that could not be decoded to PCM, to be transcribed as it is; `last` once the
   *  take is over and nothing follows it. */
  onFile?: (blob: Blob, durationMs: number, last: boolean) => void;
  /** The take left Web Audio, or the microphone stopped (or started again) giving it sound. */
  onCaptureState?: (state: VoiceCaptureState) => void;
  onStopped: () => void;
  onError: (error: unknown) => void;
};

export type VoicePcmCapture = {
  start: () => Promise<void>;
  stop: () => void;
};

export type VoicePcmCaptureFactory = (
  stream: MediaStream,
  sampleRate: number,
  segmentSamples: number,
  handlers: VoicePcmCaptureHandlers,
  stopTimeoutMs?: number,
  /** Where the capture records what each audio graph did (lib/voiceCaptureTrace). */
  trace?: VoiceCaptureTrace,
) => VoicePcmCapture;

class AudioWorkletPcmCapture implements VoicePcmCapture {
  private readonly stream: MediaStream;
  private readonly sampleRate: number;
  private readonly segmentSamples: number;
  private readonly handlers: VoicePcmCaptureHandlers;
  private readonly stopTimeoutMs: number;
  private context: AudioContext | null = null;
  private sharedContext = false;
  private source: MediaStreamAudioSourceNode | null = null;
  private node: AudioWorkletNode | null = null;
  private stopTimer: ReturnType<typeof setTimeout> | null = null;
  private stopping = false;
  private stopped = false;
  private failureReported = false;
  private rendered = false;
  private renderTimer: ReturnType<typeof setTimeout> | null = null;
  private recoveries = 0;
  private recovering = false;
  private readonly trace: VoiceCaptureTrace | null;
  /** The audio graph being tried now, as the trace records it. */
  private attempt: VoiceCaptureAttempt | null = null;
  /** The context clock when the current attempt's context started rendering: how far it moved
   *  by the attempt's end says whether the context renders at all, whatever its `state`. */
  private renderClock: { attempt: VoiceCaptureAttempt; context: AudioContext; at: number } | null = null;
  /** The take's recording without Web Audio, once it needed one (lib/voiceRecorderFallback), and
   *  whether the surface has been told of it. */
  private recorder: VoiceRecorderSegments | null = null;
  private recorderAnnounced = false;
  private recorderDelivering: boolean | null = null;

  constructor(
    stream: MediaStream,
    sampleRate: number,
    segmentSamples: number,
    handlers: VoicePcmCaptureHandlers,
    stopTimeoutMs = VOICE_CAPTURE_STOP_TIMEOUT_MS,
    trace?: VoiceCaptureTrace,
  ) {
    this.stream = stream;
    this.sampleRate = sampleRate;
    this.segmentSamples = segmentSamples;
    this.handlers = handlers;
    this.stopTimeoutMs = Math.max(0, stopTimeoutMs);
    this.trace = trace ?? null;
  }

  /** The current graph's attempt ends as `end` (once). */
  private endAttempt(end: NonNullable<VoiceCaptureAttempt['end']>): void {
    const attempt = this.attempt;
    if (!attempt || attempt.end) return;
    const clock = this.renderClock;
    if (clock?.attempt === attempt && typeof clock.context.currentTime === 'number') {
      attempt.clockAdvanceMs = Math.max(0, Math.round((clock.context.currentTime - clock.at) * 1000));
    }
    this.trace?.ended(attempt, end, this.stream);
  }

  async start(): Promise<void> {
    try {
      this.stream.getTracks().forEach((track) => {
        track.addEventListener('ended', this.handleTrackEnded, { once: true });
      });
      if (this.stream.getTracks().some((track) => track.readyState === 'ended')) {
        this.stop();
        this.finish();
        return;
      }
      // This page's real-time audio was last found standing still: the take is recorded without
      // it from its first moment, and loses nothing. (The press that started it checked the
      // engine again on a new context; if it moves, the next take uses it.)
      if (voiceEngineStalled() && canRecordWithoutWebAudio()) {
        this.trace?.pageStalled();
        this.useRecorder();
        // Whether one renders again, for the next take.
        void findRenderingContext().then((found) => found?.context.close().catch(() => undefined));
        return;
      }
      const acquired = await acquireAudioContext();
      this.trace?.prewarmed(acquired.prewarmed, acquired.ageMs, acquired.drop);
      this.context = acquired.context;
      this.sharedContext = acquired.prewarmed;
      if (await this.connect(acquired.context, acquired.prewarmed, 'initial')) {
        this.watchLive(acquired.context);
        return;
      }
      // The context does not render. A prewarmed one may have been taken by the system since
      // it was made (on iOS, a trip to the background can do this), and it would
      // keep this take and every later one silent. Rebuild once on a context made now: the
      // microphone is open, so the browser lets it start without a fresh gesture.
      const constructor = audioContextConstructor();
      if (!constructor) throw new Error('AudioContext unavailable');
      await this.closeContext();
      const context = newAudioContext(constructor, preferredVoiceSampleRate());
      this.context = context;
      this.sharedContext = false;
      if (await this.connect(context, false, 'start_rebuild')) {
        this.watchLive(context);
        return;
      }
      // Neither context starts rendering: the take is recorded without Web Audio where it can be.
      if (canRecordWithoutWebAudio()) {
        await this.closeContext();
        this.useRecorder();
        return;
      }
      throw new Error('voice audio context did not start');
    } catch (error) {
      this.endAttempt('error');
      this.detachNodes();
      await this.closeContext();
      throw error;
    }
  }

  /** Builds the graph on `context`; true once it renders, or once the capture stopped meanwhile. */
  private async connect(
    context: AudioContext,
    prewarmed: boolean,
    kind: VoiceCaptureAttemptKind,
  ): Promise<boolean> {
    let moduleUrl: string | null = null;
    const attempt = this.trace?.attempt(kind, this.stream) ?? null;
    this.attempt = attempt;
    if (attempt) {
      attempt.contextState = contextStateName(context);
      if (typeof context.sampleRate === 'number') attempt.sampleRate = Math.round(context.sampleRate);
    }
    try {
      if (prewarmed) {
        if (attempt) attempt.module = 'prewarmed';
      } else {
        moduleUrl = URL.createObjectURL(
          new Blob([PCM_WORKLET_SOURCE], { type: 'text/javascript' }),
        );
        const loadingAt = traceNow();
        try {
          await context.audioWorklet.addModule(moduleUrl);
          if (attempt) attempt.module = 'ok';
        } catch (error) {
          if (attempt) attempt.module = 'failed';
          throw error;
        } finally {
          if (attempt) attempt.moduleMs = Math.round(traceNow() - loadingAt);
        }
      }
      if (this.stopping) {
        this.endAttempt('stopped');
        this.finish();
        return true;
      }

      const node = new AudioWorkletNode(context, PCM_WORKLET_NAME, {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        outputChannelCount: [1],
        processorOptions: {
          targetSampleRate: this.sampleRate,
          // File-sized segments are assembled on the main thread. Deliver
          // smaller chunks so a processor failure cannot erase a whole segment.
          chunkSamples: voicePcmDeliverySamples(this.sampleRate, this.segmentSamples),
          ...(this.handlers.onLevel ? { levelMs: VOICE_LEVEL_INTERVAL_MS } : {}),
          ...(attempt ? { tickMs: VOICE_TICK_MS } : {}),
        },
      });
      node.port.onmessage = (event: MessageEvent<{
        type?: string;
        samples?: ArrayBuffer;
        rms?: number;
        calls?: number;
        empty?: number;
      }>) => {
        if (event.data.type === 'tick') {
          if (attempt && typeof event.data.calls === 'number' && typeof event.data.empty === 'number') {
            attempt.renderCalls = event.data.calls;
            attempt.emptyInputs = event.data.empty;
          }
        } else if (event.data.type === 'samples' && event.data.samples) {
          this.rendered = true;
          if (attempt) this.trace?.frames(attempt);
          this.handlers.onSamples(new Int16Array(event.data.samples), Date.now());
        } else if (event.data.type === 'level' && typeof event.data.rms === 'number') {
          if (attempt) this.trace?.level(attempt);
          this.handlers.onLevel?.(event.data.rms);
        } else if (event.data.type === 'stopped') {
          this.finish();
        }
      };
      node.onprocessorerror = () => {
        this.endAttempt('error');
        this.reportFailure(new Error('voice PCM processor stopped unexpectedly'));
        this.finish();
      };
      this.node = node;
      this.source = context.createMediaStreamSource(this.stream);
      this.source.connect(node);
      node.connect(context.destination);
      const resumingAt = traceNow();
      const running = await startAudioContext(context, VOICE_AUDIO_START_TIMEOUT_MS);
      if (attempt) {
        attempt.resumeMs = Math.round(traceNow() - resumingAt);
        attempt.resumedState = contextStateName(context);
      }
      if (running) {
        if (attempt && typeof context.currentTime === 'number') this.renderClock = { attempt, context, at: context.currentTime };
        return true;
      }
      this.disconnectNodes();
      if (this.stopping) {
        // Stopped while waiting: a context that never rendered has no PCM to flush.
        this.endAttempt('stopped');
        await this.closeContext();
        this.finish();
        return true;
      }
      this.endAttempt('not_running');
      return false;
    } finally {
      if (moduleUrl) URL.revokeObjectURL(moduleUrl);
    }
  }

  private async closeContext(drop?: VoicePrewarmDrop): Promise<void> {
    const context = this.context;
    const sharedContext = this.sharedContext;
    this.context = null;
    this.sharedContext = false;
    if (!context) return;
    if (sharedContext) closePrewarmedAudioContext(context, drop);
    else if (context.state !== 'closed') await context.close().catch(() => undefined);
  }

  stop(): void {
    if (this.stopping || this.stopped) return;
    this.stopping = true;
    this.clearRenderWatch();
    if (this.recorder) {
      // The last segment is decoded (or kept as it is) before the capture ends.
      this.stopTimer = setTimeout(() => {
        this.reportFailure(new Error('voice recorder did not stop in time'));
        this.finish();
      }, Math.max(this.stopTimeoutMs, VOICE_RECORDER_STOP_TIMEOUT_MS));
      void this.recorder.stop().then(() => this.finish());
      return;
    }
    this.stopTimer = setTimeout(() => {
      this.reportFailure(new Error('voice PCM processor did not stop in time'));
      this.finish();
    }, this.stopTimeoutMs);
    if (!this.node) return;
    this.node.port.postMessage({ type: 'stop' });
  }

  /** A graph that started: the render window for its frames, and its engine's clock. */
  private watchLive(context: AudioContext): void {
    this.watchRendering();
    const attempt = this.attempt;
    void checkVoiceEngine(context).then((verdict) => {
      if (attempt) attempt.engine = verdict;
      if (verdict !== 'stalled' || this.stopping || this.stopped || this.recorder || this.context !== context) return;
      void this.engineStalled();
    });
  }

  /**
   * The take's context runs and its clock stands still. The take is recorded without Web Audio
   * from this moment, quietly, while fresh contexts at the default rate and at 44.1 kHz are tried
   * at once (lib/voiceEngine): if one renders, the take goes on there, live words and all, and the
   * recording is dropped; if none does, the recording is the take's.
   */
  private async engineStalled(): Promise<void> {
    this.clearRenderWatch();
    if (this.context) this.trace?.stalledRate(Math.round(this.context.sampleRate));
    this.endAttempt('stalled');
    this.disconnectNodes();
    await this.closeContext('stalled');
    if (this.stopping || this.stopped) return;
    const recording = canRecordWithoutWebAudio();
    if (recording) this.useRecorder(false);
    const recorderAttempt = this.attempt;
    const found = await findRenderingContext((rate) => this.trace?.stalledRate(rate));
    if (this.stopping || this.stopped) {
      void found?.context.close().catch(() => undefined);
      return;
    }
    if (found) {
      this.context = found.context;
      this.sharedContext = false;
      if (await this.connect(found.context, false, 'context')) {
        // Released meanwhile: the recording holds the take.
        if (this.stopping || this.stopped) return;
        if (this.attempt) this.attempt.engine = 'healthy';
        if (recorderAttempt) this.trace?.ended(recorderAttempt, 'stopped', this.stream);
        this.recorder?.discard();
        this.recorder = null;
        this.trace?.rescued(found.rate === undefined ? 'L1' : 'L0');
        this.watchRendering();
        return;
      }
      if (this.stopping || this.stopped) return;
      this.attempt = recorderAttempt;
    }
    if (recording) {
      this.trace?.rescued('L4');
      this.announceRecorder();
    }
    // Nowhere else to record: the take goes on, and says what it heard when it ends.
  }

  /** From now on the take is recorded without Web Audio, on its own microphone track; the surface
   *  is told unless `announce` is false (its caller tells it once it is sure). */
  private useRecorder(announce = true): void {
    if (this.recorder || this.stopping || this.stopped) return;
    this.clearRenderWatch();
    const attempt = this.trace?.attempt('recorder', this.stream) ?? null;
    let recorder: VoiceRecorderSegments;
    try {
      recorder = new VoiceRecorderSegments(
        this.stream,
        Math.max(1, Math.round(this.segmentSamples * 1000 / this.sampleRate)),
        this.sampleRate,
        {
          onSamples: (samples) => {
            if (this.recorder !== recorder) return;
            if (attempt) this.trace?.frames(attempt);
            // MediaRecorder fallback decodes audio only after a segment stops, so wall-clock
            // onset timing cannot be recovered from its delivery timestamp.
            this.handlers.onSamples(samples, null);
          },
          onFile: (blob, durationMs, last) => {
            if (this.recorder === recorder) this.handlers.onFile?.(blob, durationMs, last);
          },
          onDelivering: (delivering) => {
            this.recorderDelivering = delivering;
            if (this.recorder === recorder && this.recorderAnnounced && !this.stopping) {
              this.handlers.onCaptureState?.(delivering ? 'recorder' : 'no_sound');
            }
          },
          onData: (bytes) => this.trace?.recorderData(bytes),
          onSegment: (decoded) => this.trace?.recorderSegment(decoded),
          onError: (error) => {
            if (this.recorder !== recorder) return;
            if (attempt) this.trace?.ended(attempt, 'error', this.stream);
            this.reportFailure(error instanceof Error ? error : new Error(String(error)));
            this.stop();
          },
        },
      );
      this.recorder = recorder;
      this.trace?.recorderStarted(recorder.type);
      recorder.start();
    } catch (error) {
      this.recorder = null;
      if (attempt) this.trace?.ended(attempt, 'error', this.stream);
      this.reportFailure(error instanceof Error ? error : new Error(String(error)));
      this.stop();
      return;
    }
    this.attempt = attempt;
    if (announce) this.announceRecorder();
  }

  /** The surface is told the take is recorded without Web Audio (and, if so, that it hears nothing). */
  private announceRecorder(): void {
    if (!this.recorder || this.recorderAnnounced) return;
    this.recorderAnnounced = true;
    this.handlers.onCaptureState?.(this.recorderDelivering === false ? 'no_sound' : 'recorder');
  }

  /** From the moment its context reports `running`: no frame within the window, and the graph does not render. */
  private watchRendering(): void {
    if (this.stopping || this.stopped) return;
    this.clearRenderWatch();
    this.rendered = false;
    this.renderTimer = setTimeout(this.handleNoFrames, VOICE_RENDER_WINDOW_MS);
  }

  private clearRenderWatch(): void {
    if (this.renderTimer !== null) clearTimeout(this.renderTimer);
    this.renderTimer = null;
  }

  private readonly handleNoFrames = (): void => {
    this.renderTimer = null;
    if (this.rendered || this.stopping || this.stopped || this.recovering) return;
    // A muted or disabled track is the system (or the page) holding the sound back, which a
    // new graph does not change: only a live microphone with a graph delivering nothing is.
    const live = this.stream.getAudioTracks().some((track) => (
      track.readyState === 'live' && !track.muted && track.enabled
    ));
    if (!live) return;
    this.endAttempt('no_frames');
    // Rebuilt once already: record without Web Audio. Where nothing else can record, the take
    // goes on as it is; it is never ended for want of frames.
    if (this.recoveries >= 1) {
      if (canRecordWithoutWebAudio()) {
        this.disconnectNodes();
        void this.closeContext();
        this.useRecorder();
      }
      return;
    }
    void this.recover();
  };

  /** Within the same take, once: a fresh context on the same microphone. */
  private async recover(): Promise<void> {
    this.recoveries += 1;
    this.recovering = true;
    try {
      this.disconnectNodes();
      await this.closeContext();
      // Released, cancelled, or hidden meanwhile: the take is over.
      if (this.stopping) {
        this.finish();
        return;
      }
      const constructor = audioContextConstructor();
      if (!constructor) throw new Error('AudioContext unavailable');
      const context = newAudioContext(constructor, preferredVoiceSampleRate());
      this.context = context;
      this.sharedContext = false;
      if (!(await this.connect(context, false, 'context'))) {
        // It does not start: record without Web Audio where it can be.
        if (canRecordWithoutWebAudio() && !this.stopping) {
          await this.closeContext();
          this.useRecorder();
          return;
        }
        throw new Error('voice audio context did not start');
      }
      if (this.stopped) return;
      // A release during the rebuild found no graph to tell; this one flushes and finishes.
      if (this.stopping) this.node?.port.postMessage({ type: 'stop' });
      else this.watchLive(context);
    } catch (error) {
      this.endAttempt('error');
      this.reportFailure(error instanceof Error ? error : new Error(String(error)));
      this.finish();
    } finally {
      this.recovering = false;
    }
  }

  private readonly handleTrackEnded = (): void => {
    if (!this.stopping && !this.stopped) {
      this.reportFailure(new Error('voice microphone track ended unexpectedly'));
    }
    this.stop();
  };

  private reportFailure(error: Error): void {
    if (this.failureReported) return;
    this.failureReported = true;
    this.handlers.onError(error);
  }

  private finish(): void {
    if (this.stopped) return;
    this.stopped = true;
    this.endAttempt(this.attempt && this.attempt.chunks > 0 ? 'rendered' : 'stopped');
    this.clearRenderWatch();
    // Stopped before its recording was handed over (a capture that failed): nothing more comes.
    this.recorder?.discard();
    if (this.stopTimer !== null) clearTimeout(this.stopTimer);
    this.stopTimer = null;
    this.detachNodes();
    const context = this.context;
    const sharedContext = this.sharedContext;
    this.context = null;
    this.sharedContext = false;
    if (context && !sharedContext && context.state !== 'closed') {
      void context.close().catch(() => undefined);
    }
    this.handlers.onStopped();
  }

  private detachNodes(): void {
    this.stream.getTracks().forEach((track) => {
      track.removeEventListener('ended', this.handleTrackEnded);
    });
    this.disconnectNodes();
  }

  private disconnectNodes(): void {
    this.source?.disconnect();
    this.node?.disconnect();
    this.node?.port.close();
    this.source = null;
    this.node = null;
  }
}

const defaultCaptureFactory: VoicePcmCaptureFactory = (
  stream,
  sampleRate,
  segmentSamples,
  handlers,
  stopTimeoutMs,
  trace,
) => new AudioWorkletPcmCapture(
  stream,
  sampleRate,
  segmentSamples,
  handlers,
  stopTimeoutMs,
  trace,
);

export type VoiceRecordingStopReason = 'finish' | 'abort' | 'error';

export type VoiceRecordingSegmentMetadata = {
  durationMs: number;
  overlapMs?: number;
  final: boolean;
  /** A recording that could not be decoded: its sound was never judged, so the take's silence
   *  gate cannot speak for it. */
  unjudged?: boolean;
};

export type VoiceRecordingStopMetadata = {
  requestedAt: number;
};

export type VoiceRecordingStoppedMetadata = {
  pendingSegmentCount: number;
};

export type VoiceRecordingPipelineOptions = {
  stream: MediaStream;
  segmentMs: number;
  onSegment: (blob: Blob, metadata: VoiceRecordingSegmentMetadata) => void;
  onPcm?: (samples: Int16Array<ArrayBuffer>, endAtMs?: number | null) => void;
  /** The microphone's loudness (RMS, 0–1) every `VOICE_LEVEL_INTERVAL_MS` while it records;
   *  a meter's, never stored. */
  onLevel?: (rms: number) => void;
  /** Called once when real audio is flowing from the capture. */
  onAudio?: () => void;
  /** How the take is recorded: through Web Audio, without it (no live words or levels; its
   *  segments come as they complete), or without it and getting no sound from the microphone. */
  onCaptureState?: (state: VoiceCaptureState) => void;
  onStopRequested?: (
    reason: VoiceRecordingStopReason,
    metadata: VoiceRecordingStopMetadata,
  ) => void;
  onStopped: (
    reason: VoiceRecordingStopReason,
    metadata: VoiceRecordingStoppedMetadata,
  ) => void;
  onError?: (error: unknown) => void;
  sampleRate?: number;
  maxFileBytes?: number | null;
  overlapMs?: number;
  stopTimeoutMs?: number;
  createCapture?: VoicePcmCaptureFactory;
  /** The take's capture trace, begun by the caller before it asked for the microphone; logged
   *  when the capture ends (lib/voiceCaptureTrace). A caller that passes none gets its own. */
  trace?: VoiceCaptureTrace;
};

const wavHeader = (
  sampleRate: number,
  sampleCount: number,
): Uint8Array<ArrayBuffer> => {
  const header = new Uint8Array(44);
  const view = new DataView(header.buffer);
  const writeAscii = (offset: number, value: string) => {
    for (let index = 0; index < value.length; index += 1) {
      view.setUint8(offset + index, value.charCodeAt(index));
    }
  };
  const dataBytes = sampleCount * 2;
  writeAscii(0, 'RIFF');
  view.setUint32(4, 36 + dataBytes, true);
  writeAscii(8, 'WAVE');
  writeAscii(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeAscii(36, 'data');
  view.setUint32(40, dataBytes, true);
  return header;
};

const wavBlob = (
  sampleRate: number,
  sampleCount: number,
  chunks: Int16Array<ArrayBuffer>[],
): Blob => new Blob(
  [wavHeader(sampleRate, sampleCount), ...chunks],
  { type: 'audio/wav' },
);

const tailPcmChunks = (
  chunks: Int16Array<ArrayBuffer>[],
  tailSamples: number,
): Int16Array<ArrayBuffer>[] => {
  const tail: Int16Array<ArrayBuffer>[] = [];
  let remaining = tailSamples;
  for (let index = chunks.length - 1; index >= 0 && remaining > 0; index -= 1) {
    const chunk = chunks[index];
    if (!chunk) continue;
    const take = Math.min(remaining, chunk.length);
    tail.unshift(chunk.subarray(chunk.length - take));
    remaining -= take;
  }
  return tail;
};

const splitLeadingPcmChunks = (
  chunks: Int16Array<ArrayBuffer>[],
  leadingSamples: number,
): {
  leading: Int16Array<ArrayBuffer>[];
  rest: Int16Array<ArrayBuffer>[];
} => {
  const leading: Int16Array<ArrayBuffer>[] = [];
  const rest: Int16Array<ArrayBuffer>[] = [];
  let remaining = leadingSamples;
  for (const chunk of chunks) {
    if (remaining <= 0) {
      rest.push(chunk);
      continue;
    }
    if (chunk.length <= remaining) {
      leading.push(chunk);
      remaining -= chunk.length;
    } else {
      leading.push(chunk.subarray(0, remaining));
      rest.push(chunk.subarray(remaining));
      remaining = 0;
    }
  }
  return { leading, rest };
};

/**
 * Captures mono PCM on the audio rendering thread, then frames it by sample
 * count. Even if the main thread is blocked, queued PCM chunks are converted
 * into provider-safe files instead of one oversized MediaRecorder blob.
 */
export class VoiceRecordingPipeline {
  private readonly options: VoiceRecordingPipelineOptions;
  private readonly sampleRate: number;
  private segmentSamples: number;
  private overlapSamples: number;
  private readonly minimumSegmentSamples: number;
  private readonly capture: VoicePcmCapture;
  private segmentChunks: Int16Array<ArrayBuffer>[] = [];
  private segmentSampleCount = 0;
  private segmentFreshSampleCount = 0;
  private segmentLeadingOverlapSamples = 0;
  private visibilityDocument: Document | null = null;
  private started = false;
  private stopping: VoiceRecordingStopReason | null = null;
  private stopped = false;
  private streamStopped = false;
  private emittedSegmentCount = 0;
  private segmentCountAtStop: number | null = null;
  /** What this take's capture did, logged once it ends. */
  readonly trace: VoiceCaptureTrace;
  private captureError: unknown;

  constructor(options: VoiceRecordingPipelineOptions) {
    this.options = options;
    this.trace = options.trace ?? new VoiceCaptureTrace('show_page');
    this.sampleRate = options.sampleRate ?? PCM_SAMPLE_RATE;
    const durationSamples = Math.max(
      1,
      Math.round(this.sampleRate * options.segmentMs / 1000),
    );
    const maxFileSamples = voiceWavMaxSamples(options.maxFileBytes);
    const minimumFileSamples = Math.min(
      durationSamples,
      Math.max(1, Math.round(this.sampleRate * VOICE_MIN_SEGMENT_MS / 1000)),
    );
    if (maxFileSamples != null && maxFileSamples < minimumFileSamples) {
      throw new Error('configured ASR file limit is too small for a practical WAV segment');
    }
    this.minimumSegmentSamples = minimumFileSamples;
    this.segmentSamples = maxFileSamples == null
      ? durationSamples
      : Math.min(durationSamples, maxFileSamples);
    this.overlapSamples = Math.min(
      Math.max(
        0,
        Math.round(this.sampleRate * (options.overlapMs ?? DEFAULT_SEGMENT_OVERLAP_MS) / 1000),
      ),
      Math.floor(this.segmentSamples / 2),
    );
    const createCapture = options.createCapture ?? defaultCaptureFactory;
    this.capture = createCapture(options.stream, this.sampleRate, this.segmentSamples, {
      onSamples: (samples, endAtMs) => this.handleSamples(samples, endAtMs),
      ...(options.onLevel
        ? {
            onLevel: (rms: number) => {
              // A stopping capture is flushing what was heard: the microphone is closed.
              if (!this.stopped && !this.stopping) options.onLevel?.(rms);
            },
          }
        : {}),
      ...(options.onAudio
        ? {
            onAudio: () => {
              if (!this.stopped && !this.stopping) options.onAudio?.();
            },
          }
        : {}),
      onFile: (blob, durationMs, last) => this.handleFile(blob, durationMs, last),
      ...(options.onCaptureState
        ? {
            onCaptureState: (state: VoiceCaptureState) => {
              if (!this.stopped) options.onCaptureState?.(state);
            },
          }
        : {}),
      onStopped: () => this.handleCaptureStopped(),
      onError: (error) => this.handleCaptureError(error),
    }, options.stopTimeoutMs, this.trace);
  }

  async start(): Promise<boolean> {
    if (this.started || this.stopped) {
      throw new Error('voice recording pipeline already started');
    }
    this.started = true;
    // Bind before asynchronous capture setup so a tab switch during addModule
    // or resume cannot be missed. A hidden document immediately enters finish.
    this.bindVisibilityStop();
    try {
      await this.capture.start();
    } catch (error) {
      if (this.stopped) return false;
      if (this.stopping) {
        this.complete(this.pendingSegmentCount());
        return false;
      }
      this.unbindVisibilityStop();
      this.stopStream();
      this.stopped = true;
      this.trace.stoppedBy('error');
      this.trace.finish('failed');
      throw error;
    }
    return !this.stopped && !this.stopping;
  }

  finish(): void {
    this.stop('finish');
  }

  abort(): void {
    this.stop('abort');
  }

  /** Switch to shorter WAV segments once realtime streaming has permanently failed, and flush
   *  buffered speech immediately so HTTP fallback uploads run in parallel during capture. */
  enableProgressiveFallback(segmentMs: number = VOICE_FALLBACK_SEGMENT_MS): void {
    if (this.stopped || this.stopping) return;
    const requestedSamples = Math.max(
      this.minimumSegmentSamples,
      Math.round(this.sampleRate * segmentMs / 1000),
    );
    if (requestedSamples < this.segmentSamples) {
      this.segmentSamples = requestedSamples;
      this.overlapSamples = Math.min(this.overlapSamples, Math.floor(this.segmentSamples / 2));
    }
    while (this.segmentSampleCount >= this.segmentSamples) {
      if (this.segmentSampleCount === this.segmentSamples) {
        this.emitSegment(true, false);
        break;
      }
      const { leading, rest } = splitLeadingPcmChunks(this.segmentChunks, this.segmentSamples);
      const overlapTail = tailPcmChunks(leading, this.overlapSamples);
      const leadingOverlapSamples = this.segmentLeadingOverlapSamples;
      const emittedCount = this.segmentSamples;
      const remainingFresh = Math.max(0, this.segmentSampleCount - emittedCount);
      this.segmentChunks = [...overlapTail, ...rest];
      this.segmentSampleCount = this.overlapSamples + remainingFresh;
      this.segmentFreshSampleCount = remainingFresh;
      this.segmentLeadingOverlapSamples = this.overlapSamples;
      this.emittedSegmentCount += 1;
      const overlapMs = Math.round(leadingOverlapSamples * 1000 / this.sampleRate);
      this.options.onSegment(
        wavBlob(this.sampleRate, emittedCount, leading),
        {
          durationMs: Math.round(emittedCount * 1000 / this.sampleRate),
          ...(overlapMs > 0 ? { overlapMs } : {}),
          final: false,
        },
      );
    }
    if (this.segmentFreshSampleCount >= this.minimumSegmentSamples) {
      this.emitSegment(true, false);
    }
  }

  private stop(reason: VoiceRecordingStopReason): void {
    if (!this.requestStop(reason)) return;
    // Mark the capture as stopping before releasing tracks so an implementation
    // that synchronously emits "ended" does not turn an intentional stop into
    // a device-loss failure. Buffered PCM still flushes before completion.
    this.capture.stop();
    this.stopStream();
  }

  private requestStop(reason: VoiceRecordingStopReason): boolean {
    if (this.stopping || this.stopped) return false;
    this.stopping = reason;
    this.segmentCountAtStop = this.emittedSegmentCount;
    this.options.onStopRequested?.(reason, { requestedAt: Date.now() });
    return true;
  }

  private handleSamples(samples: Int16Array<ArrayBuffer>, endAtMs?: number | null): void {
    if (this.stopped || this.stopping === 'abort') return;
    this.trace.observePcm(samples);
    this.options.onPcm?.(samples, endAtMs);
    let offset = 0;
    while (offset < samples.length) {
      const available = this.segmentSamples - this.segmentSampleCount;
      const take = Math.min(available, samples.length - offset);
      this.segmentChunks.push(samples.subarray(offset, offset + take));
      this.segmentSampleCount += take;
      this.segmentFreshSampleCount += take;
      offset += take;
      if (this.segmentSampleCount === this.segmentSamples) {
        this.emitSegment(true);
      }
    }
  }

  /** A recording that could not be decoded is its own segment, after what came before it. */
  private handleFile(blob: Blob, durationMs: number, last: boolean): void {
    if (this.stopped || this.stopping === 'abort') return;
    this.emitSegment(false, false);
    this.emittedSegmentCount += 1;
    this.options.onSegment(blob, { durationMs, final: last, unjudged: true });
  }

  private emitSegment(retainOverlap = false, final = false): void {
    if (!this.segmentSampleCount) return;
    const sampleCount = this.segmentSampleCount;
    const chunks = this.segmentChunks;
    const leadingOverlapSamples = this.segmentLeadingOverlapSamples;
    const retainedSamples = retainOverlap ? this.overlapSamples : 0;
    this.segmentChunks = tailPcmChunks(chunks, retainedSamples);
    this.segmentSampleCount = retainedSamples;
    this.segmentFreshSampleCount = 0;
    this.segmentLeadingOverlapSamples = retainedSamples;
    this.emittedSegmentCount += 1;
    const overlapMs = Math.round(leadingOverlapSamples * 1000 / this.sampleRate);
    this.options.onSegment(
      wavBlob(this.sampleRate, sampleCount, chunks),
      {
        durationMs: Math.round(sampleCount * 1000 / this.sampleRate),
        ...(overlapMs > 0 ? { overlapMs } : {}),
        final,
      },
    );
  }

  private handleCaptureError(error: unknown): void {
    if (this.stopped || this.stopping === 'abort') return;
    this.captureError ??= error;
    if (!this.stopping) this.requestStop('error');
    else this.stopping = 'error';
    this.options.onError?.(error);
  }

  private handleCaptureStopped(): void {
    if (this.stopped) return;
    this.requestStop('finish');
    if (this.stopping !== 'abort' && this.segmentFreshSampleCount > 0) {
      this.emitSegment(false, true);
    }
    else {
      this.segmentChunks = [];
      this.segmentSampleCount = 0;
      this.segmentFreshSampleCount = 0;
      this.segmentLeadingOverlapSamples = 0;
    }
    this.complete(this.pendingSegmentCount());
  }

  private pendingSegmentCount(): number {
    if (this.stopping === 'abort') return 0;
    return this.emittedSegmentCount - (this.segmentCountAtStop ?? this.emittedSegmentCount);
  }

  private complete(pendingSegmentCount: number): void {
    if (this.stopped) return;
    this.stopped = true;
    this.unbindVisibilityStop();
    this.stopStream();
    const reason = this.stopping ?? 'finish';
    this.trace.stoppedBy(reason);
    this.trace.finish(
      reason === 'abort'
        ? 'cancelled'
        : reason === 'error'
          ? (this.captureError instanceof VoiceTranscriptionError ? this.captureError.code : 'failed')
          : 'success',
    );
    this.options.onStopped(reason, { pendingSegmentCount });
  }

  // The microphone is never held for a page the user cannot see: hidden (another app, a locked
  // screen, a background tab) or leaving (pagehide, which also covers the back/forward cache)
  // finishes the recording, and the tracks stop at once; what was heard still flushes.
  private bindVisibilityStop(): void {
    if (typeof document === 'undefined') return;
    this.visibilityDocument = document;
    document.addEventListener('visibilitychange', this.handleVisibilityChange);
    if (typeof window !== 'undefined') window.addEventListener('pagehide', this.handlePageHide);
    if (document.visibilityState === 'hidden') {
      this.trace.stoppedBy('hidden');
      this.finish();
    }
  }

  private unbindVisibilityStop(): void {
    this.visibilityDocument?.removeEventListener('visibilitychange', this.handleVisibilityChange);
    this.visibilityDocument = null;
    if (typeof window !== 'undefined') window.removeEventListener('pagehide', this.handlePageHide);
  }

  private readonly handleVisibilityChange = (): void => {
    if (this.visibilityDocument?.visibilityState !== 'hidden') return;
    this.trace.stoppedBy('hidden');
    this.finish();
  };

  private readonly handlePageHide = (): void => {
    this.trace.stoppedBy('hidden');
    this.finish();
  };

  private stopStream(): void {
    if (this.streamStopped) return;
    this.streamStopped = true;
    this.options.stream.getTracks().forEach((track) => track.stop());
  }
}
