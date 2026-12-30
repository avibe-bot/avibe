// A take recorded by the iOS/Android/macOS Desktop App itself rather than through
// getUserMedia and Web Audio, which opened about 0.5 s (p90 1 s) after a hold on an iPhone
// and froze CoreAudio clocks on cold macOS Desktop takes. Only the capture step changes: the
// pipeline (lib/voiceRecording) segments, previews and sends the App's PCM as it does the
// page's own.
import { hasDesktopNativeVoiceCapture } from './desktopShell';
import { desktopVoiceAdopt, sanitizeDesktopDeviceUid } from './desktopVoiceCapture';
import { appRecordsEveryTake, VoiceTranscriptionError } from './voiceRuntimeCore';
import {
  hasNativeVoicePermissionRequest,
  isAndroidNativeShell,
  nativeVoiceCaptureStart,
  nativeVoiceCaptureStop,
  nativeVoiceHoldAdopt,
  nativeVoicePermission,
  nativeVoiceRequestPermission,
  onNativeVoiceCapture,
  onNativeVoiceHold,
  type NativeVoiceCaptureEvent,
  type NativeVoiceHoldTimings,
} from './native';
import {
  readVoiceInputSelection,
  SYSTEM_DEFAULT_VOICE_INPUT,
  VOICE_INPUT_FALLBACK_EVENT,
} from './voiceInput';
import { VOICE_LEVEL_INTERVAL_MS } from './voiceActivity';
import type {
  VoiceCaptureAttempt,
  VoiceCaptureTrace,
  VoiceHoldCueSource,
  VoiceHoldHaptics,
  VoiceHoldInputPort,
  VoiceHoldInterruptReason,
  VoiceHoldInterruptRestart,
  VoiceHoldRoute,
  VoiceHoldWhy,
  VoiceInputPort,
  VoiceNativeEnd,
} from './voiceCaptureTrace';
import {
  VOICE_CAPTURE_STOP_TIMEOUT_MS,
  type VoicePcmCapture,
  type VoicePcmCaptureFactory,
  type VoicePcmCaptureHandlers,
} from './voiceRecording';

export const NATIVE_CAPTURE_SAMPLE_RATE = 16_000;

/** Samples of continuous zeros that count as live audio on a Bluetooth headset (300 ms at 16 kHz,
 *  Ruling 8): silent Bluetooth headsets may emit exact zeros while the user waits for the cue. */
export const BLUETOOTH_ZERO_LIVE_SAMPLES = Math.round(NATIVE_CAPTURE_SAMPLE_RATE * 300 / 1000);

/** Samples per loudness reading, as the page's own capture reports them. */
const LEVEL_SAMPLES = Math.round(NATIVE_CAPTURE_SAMPLE_RATE * VOICE_LEVEL_INTERVAL_MS / 1000);

export { appRecordsEveryTake };

/** Whether the App records this take: it records every take here, and its microphone is
 *  allowed. Until the user has answered the microphone question the take is WebKit's, which
 *  asks it. */
export const nativeCaptureAllowed = async (): Promise<boolean> => {
  if (!appRecordsEveryTake()) return false;
  // Android and macOS Desktop prompt during captureStart, where the shell can verify the caller.
  return isAndroidNativeShell() || hasDesktopNativeVoiceCapture() || (await nativeVoicePermission()) === 'granted';
};

/** Ensures microphone permission for native capture when the shell advertises
 *  `voicePermissionRequest` (one road on iOS regardless of Lockdown Mode).
 *  Returns `true` when native capture may start, `false` when an older shell
 *  without `voicePermissionRequest` should fall back to WebKit, or throws
 *  `NotAllowedError` / `TypeError` when denied or unavailable. */
export const ensureNativeCapturePermission = async (): Promise<boolean> => {
  if (!appRecordsEveryTake()) return false;
  if (isAndroidNativeShell() || hasDesktopNativeVoiceCapture()) return true;
  const current = await nativeVoicePermission();
  if (current === 'granted') return true;
  if (!hasNativeVoicePermissionRequest()) return false;
  if (current === 'denied') {
    throw new DOMException('Microphone permission denied', 'NotAllowedError');
  }
  const requested = await nativeVoiceRequestPermission();
  if (requested === 'granted') return true;
  if (requested === 'denied') {
    throw new DOMException('Microphone permission denied', 'NotAllowedError');
  }
  throw new TypeError('Microphone permission unavailable');
};

/** The stream a take the App records stands on: no track of the page's own. */
export const emptyVoiceStream = (): MediaStream => (
  typeof MediaStream === 'function'
    ? new MediaStream()
    : { getTracks: () => [], getAudioTracks: () => [] } as unknown as MediaStream
);

const NATIVE_ENDS = new Set<VoiceNativeEnd>(['interrupted', 'route', 'background', 'gone', 'replaced', 'action_button']);
const nativeEnd = (reason: string | undefined): VoiceNativeEnd => (
  NATIVE_ENDS.has(reason as VoiceNativeEnd) ? reason as VoiceNativeEnd : 'other'
);

const NATIVE_CAPTURE_ENDED_MESSAGE = /^native voice capture ended: ([a-z_]+)$/;

/** Builds the capture error for a take the App ended on its own (`interrupted`, `route`, …),
 *  carrying `nativeEnd` non-enumerably so error equality keeps its shape. */
export const nativeCaptureEndedError = (reason: VoiceNativeEnd): Error => {
  const error = new Error(`native voice capture ended: ${reason}`);
  Object.defineProperty(error, 'nativeEnd', { value: reason, enumerable: false });
  return error;
};

/** Why the App ended a capture on its own, or null for any other error. */
export const nativeCaptureEndReason = (error: unknown): VoiceNativeEnd | null => {
  if (!error || typeof error !== 'object') return null;
  const tagged = (error as { nativeEnd?: unknown }).nativeEnd;
  if (typeof tagged === 'string') return nativeEnd(tagged);
  if (error instanceof Error) {
    const match = NATIVE_CAPTURE_ENDED_MESSAGE.exec(error.message);
    if (match) return nativeEnd(match[1]);
  }
  return null;
};

/** The most samples handed on at once: 100 ms, what the App sends at a time. A take the App
 *  began at touch-down arrives first as everything since then, in one event (over a second of
 *  audio); live recognition takes frames, not one of any size. */
const MAX_SAMPLES_AT_ONCE = NATIVE_CAPTURE_SAMPLE_RATE / 10;

/** Readings held back to be paced out: a chunk's worth, about 100 ms. */
const MAX_QUEUED_LEVELS = 8;

const newTakeId = (): string =>
  `h${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;

const decodePcm = (base64: string): Int16Array<ArrayBuffer> | null => {
  try {
    const binary = atob(base64);
    const samples = new Int16Array(new ArrayBuffer(binary.length - (binary.length % 2)));
    for (let index = 0; index < samples.length; index += 1) {
      const value = binary.charCodeAt(index * 2) | (binary.charCodeAt(index * 2 + 1) << 8);
      samples[index] = value >= 0x8000 ? value - 0x10000 : value;
    }
    return samples;
  } catch {
    return null;
  }
};

const bridgeErrorReason = (error: unknown): string | null => {
  if (typeof error === 'string') return error;
  if (error && typeof error === 'object') {
    const message = (error as { message?: unknown }).message;
    if (typeof message === 'string') return message;
  }
  return null;
};

const bridgeErrorName = (error: unknown): string => {
  const code = (error as { code?: unknown } | null)?.code;
  const reason = bridgeErrorReason(error);
  if ((code === undefined || code === 'failed') && reason === 'permission') return 'NotAllowedError';
  if ((code === undefined || code === 'failed') && reason === 'no_device') return 'NotFoundError';
  if ((code === undefined || code === 'failed') && reason === 'busy') return 'NotReadableError';
  if ((code === undefined || code === 'failed') && reason === 'gone') return NATIVE_HOLD_GONE;
  return 'other';
};

/** The name of the error a capture rejects with when the App no longer has the hold's take it
 *  was to take (dropped after its wait, or ended by the system): the page starts its own. */
export const NATIVE_HOLD_GONE = 'NativeHoldGoneError';

export const isNativeHoldGone = (error: unknown): boolean => (
  Boolean(error) && typeof error === 'object' && (error as { name?: unknown }).name === NATIVE_HOLD_GONE
);

const count = (value: unknown): number | undefined => (
  typeof value === 'number' && Number.isInteger(value) && value >= 0 ? value : undefined
);

const dbfs = (value: unknown): number | undefined => (
  typeof value === 'number' && Number.isInteger(value) && value >= -200 && value <= 0 ? value : undefined
);

/** The App's counts of the touches that were not holds (`taps`: `50:3 75:12 moved=2 open=1
 *  w50=9 …`, ios/Avibe/NativeHoldCapture.swift `NativeHoldTaps`), as the trace keeps them: the
 *  25 ms buckets summed into the lifted touches. Anything else is left out. */
const tapCounts = (taps: unknown): Partial<VoiceCaptureAttempt> => {
  if (typeof taps !== 'string' || taps.length > 400) return {};
  let lifted = 0;
  const named: Record<string, number> = {};
  for (const part of taps.split(' ')) {
    const match = /^(\d{1,3}):(\d{1,7})$|^(moved|open|w50|w80|w100|w120)=(\d{1,7})$/.exec(part);
    if (!match) return {};
    if (match[1] !== undefined) lifted += Number(match[2]);
    else named[match[3]] = Number(match[4]);
  }
  return {
    holdTaps: lifted,
    holdTapsMoved: named.moved ?? 0,
    holdTapsOpen: named.open ?? 0,
    holdTapsW50: named.w50 ?? 0,
    holdTapsW80: named.w80 ?? 0,
    holdTapsW100: named.w100 ?? 0,
    holdTapsW120: named.w120 ?? 0,
  };
};

/** Of those, the taps whose length the App does not know (`tapsLost`: `lost=3 c50=1 c80=2 c100=2
 *  c120=3`: its touch was gone when it was judged, so it is counted in the bucket of the most it
 *  can have lasted, and in no `w…`), and how many of them surely ended before each judged time.
 *  Anything else is left out. */
const lostTapCounts = (lost: unknown): Partial<VoiceCaptureAttempt> => {
  if (typeof lost !== 'string') return {};
  const match = /^lost=(\d{1,7}) c50=(\d{1,7}) c80=(\d{1,7}) c100=(\d{1,7}) c120=(\d{1,7})$/.exec(lost);
  if (!match) return {};
  return {
    holdTapsLost: Number(match[1]),
    holdTapsC50: Number(match[2]),
    holdTapsC80: Number(match[3]),
    holdTapsC100: Number(match[4]),
    holdTapsC120: Number(match[5]),
  };
};

/** Why the App deferred a hold's microphone until recognition (`ios/Avibe/NativeHoldCapture.swift`);
 *  any other non-empty string is `unknown`. */
const HOLD_WHY = new Set<VoiceHoldWhy>(['other', 'bluetooth']);
const holdWhy = (value: unknown): VoiceHoldWhy | undefined => (
  typeof value === 'string' && value.length > 0
    ? (HOLD_WHY.has(value as VoiceHoldWhy) ? value as VoiceHoldWhy : 'unknown')
    : undefined
);

/** The output ports the trace names (`AVAudioSession.Port` raw values, plus `none` when no output
 *  is active); any other non-empty string is `unknown`. */
const HOLD_ROUTES = new Set<VoiceHoldRoute>([
  'Speaker',
  'Receiver',
  'Headphones',
  'BluetoothA2DPOutput',
  'BluetoothHFP',
  'BluetoothLE',
  'AirPlay',
  'CarAudio',
  'USBAudio',
  'LineOut',
  'HDMIOutput',
  'none',
]);
const holdRoute = (value: unknown): VoiceHoldRoute | undefined => (
  typeof value === 'string' && value.length > 0
    ? (HOLD_ROUTES.has(value as VoiceHoldRoute) ? value as VoiceHoldRoute : 'unknown')
    : undefined
);

/** The input ports the trace names (`AVAudioSession.Port`); any other is `other`. */
const INPUT_PORTS = new Set<VoiceInputPort>([
  'MicrophoneBuiltIn', 'MicrophoneWired', 'BluetoothHFP', 'USBAudio', 'CarAudio', 'LineIn', 'none',
]);
const inputPort = (value: unknown): VoiceInputPort | undefined => (
  typeof value === 'string' ? (INPUT_PORTS.has(value as VoiceInputPort) ? value as VoiceInputPort : 'other') : undefined
);

const HOLD_INTERRUPT_REASONS = new Set<VoiceHoldInterruptReason>([
  'default', 'app_suspended', 'mic_muted', 'route_disconnected', 'none', 'other',
]);
const holdInterruptReason = (value: unknown): VoiceHoldInterruptReason | undefined => (
  typeof value === 'string' && HOLD_INTERRUPT_REASONS.has(value as VoiceHoldInterruptReason)
    ? value as VoiceHoldInterruptReason
    : undefined
);

const HOLD_INTERRUPT_RESTARTS = new Set<VoiceHoldInterruptRestart>(['helped', 'no_audio', 'failed']);
const holdInterruptRestart = (value: unknown): VoiceHoldInterruptRestart | undefined => (
  typeof value === 'string' && HOLD_INTERRUPT_RESTARTS.has(value as VoiceHoldInterruptRestart)
    ? value as VoiceHoldInterruptRestart
    : undefined
);

const HOLD_HAPTICS = new Set<VoiceHoldHaptics>(['allowed', 'failed', 'refused']);
const holdHaptics = (value: unknown): VoiceHoldHaptics | undefined => (
  typeof value === 'string' && HOLD_HAPTICS.has(value as VoiceHoldHaptics)
    ? value as VoiceHoldHaptics
    : undefined
);

const HOLD_INPUT_PORTS = new Set<VoiceHoldInputPort>(['built_in', 'bluetooth', 'wired', 'other']);
const holdInputPort = (value: unknown): VoiceHoldInputPort | undefined => (
  typeof value === 'string' && HOLD_INPUT_PORTS.has(value as VoiceHoldInputPort)
    ? value as VoiceHoldInputPort
    : undefined
);

const HOLD_CUE_SOURCES = new Set<VoiceHoldCueSource>(['audio', 'bluetooth_zeros']);
const holdCueSource = (value: unknown): VoiceHoldCueSource | undefined => (
  typeof value === 'string' && HOLD_CUE_SOURCES.has(value as VoiceHoldCueSource)
    ? value as VoiceHoldCueSource
    : undefined
);

/** The App's own timings of a hold, as the capture trace keeps them (ms from touch-down, except
 *  the two durations). Unknown values are left out. */
const holdTimings = (timings: NativeVoiceHoldTimings | undefined): Partial<VoiceCaptureAttempt> => {
  if (!timings) return {};
  const variant = timings.variant;
  const fields: Partial<VoiceCaptureAttempt> = {
    ...(variant === 'early' || variant === 'quiet' || variant === 'late' ? { hold: variant } : {}),
    holdWhy: holdWhy(timings.why),
    holdRoute: holdRoute(timings.route),
    holdRecMs: count(timings.recognisedAt),
    holdLiveMs: count(timings.liveAt),
    holdBufMs: count(timings.firstBufferAt),
    holdAdoptMs: count(timings.adoptedAt),
    holdUpMs: count(timings.releasedAt),
    holdActMs: count(timings.activateMs),
    holdStartMs: count(timings.startMs),
    holdT: count(timings.startAfterMs),
    holdDlyMs: count(timings.deliveryMs),
    holdArmMs: count(timings.armedAt),
    holdBeginMs: count(timings.beginAt),
    holdCatMs: count(timings.categoryMs),
    holdPrepMs: count(timings.prepareMs),
    ...tapCounts(timings.taps),
    ...lostTapCounts(timings.tapsLost),
    // The engine's configuration changed under the take: how often it started again, when it
    // changed, and the last change's input before and after.
    holdRestarts: count(timings.restarts),
    holdCfgMs: count(timings.cfgAt),
    holdCfgFrom: inputPort(timings.cfgFrom),
    holdCfgFromHz: count(timings.cfgFromHz),
    holdCfgFromCh: count(timings.cfgFromCh),
    holdCfgTo: inputPort(timings.cfgTo),
    holdCfgToHz: count(timings.cfgToHz),
    holdCfgToCh: count(timings.cfgToCh),
    cueMs: count(timings.cueMs),
    holdInput: holdInputPort(timings.inputPort),
    holdCueSource: holdCueSource(timings.cueSource),
    holdInterruptReason: holdInterruptReason(timings.interruptReason),
    holdInterruptRestart: holdInterruptRestart(timings.interruptRestart),
    holdHaptics: holdHaptics(timings.haptics),
    holdCuePeakDbfs: dbfs(timings.cuePeakDbfs),
  };
  for (const key of Object.keys(fields) as (keyof VoiceCaptureAttempt)[]) {
    if (fields[key] === undefined) delete fields[key];
  }
  return fields;
};

export class NativePcmCapture implements VoicePcmCapture {
  private readonly handlers: VoicePcmCaptureHandlers;
  private readonly stopTimeoutMs: number;
  private readonly trace: VoiceCaptureTrace | null;
  private readonly take: string;
  /** The take is one the iOS App began itself, at the hold's touch-down: taken, not started. */
  private readonly adopted: boolean;
  /** The take is an early hold take the macOS Desktop shell began before hold recognition. */
  private readonly desktopAdopted: boolean;
  private attempt: VoiceCaptureAttempt | null = null;
  private unsubscribe: (() => void) | null = null;
  private unsubscribeHold: (() => void) | null = null;
  private stopTimer: ReturnType<typeof setTimeout> | null = null;
  private levelSum = 0;
  private levelCount = 0;
  private levels: number[] = [];
  private levelTimer: ReturnType<typeof setTimeout> | null = null;
  /** When the next paced reading is due (`Date.now()`). */
  private levelDue = 0;
  private started = false;
  private stopping = false;
  private stopped = false;
  private bluetoothInput = false;
  private zeroSamples = 0;
  private audioLive = false;

  constructor(
    handlers: VoicePcmCaptureHandlers,
    stopTimeoutMs: number,
    trace?: VoiceCaptureTrace,
    adopt?: string | { desktopAdopt: string },
  ) {
    this.handlers = handlers;
    this.stopTimeoutMs = stopTimeoutMs;
    this.trace = trace ?? null;
    if (typeof adopt === 'string') {
      this.take = adopt;
      this.adopted = true;
      this.desktopAdopted = false;
    } else if (adopt && typeof adopt === 'object') {
      this.take = adopt.desktopAdopt;
      this.adopted = false;
      this.desktopAdopted = true;
    } else {
      this.take = newTakeId();
      this.adopted = false;
      this.desktopAdopted = false;
    }
  }

  async start(): Promise<void> {
    if (this.started) throw new Error('native voice capture already started');
    this.started = true;
    // Stopped before it began (the page hid while the hold was checked): the App is never asked.
    if (this.stopping || this.stopped) return;
    // Listening before the App starts: its first audio can come before the start's answer.
    this.unsubscribe = onNativeVoiceCapture((event) => this.handleEvent(event));
    if (!this.unsubscribe) throw new Error('native voice capture unavailable');
    const attempt = this.trace?.attempt('native', emptyVoiceStream()) ?? null;
    this.attempt = attempt;
    if (attempt) attempt.sampleRate = NATIVE_CAPTURE_SAMPLE_RATE;
    const requestedAt = performance.now();
    // The take's microphone is the App's: its start is what the trace's `micMs` and `mic` say.
    const traceRequestedAt = this.trace?.mark() ?? 0;
    try {
      if (this.adopted) {
        // The App's timings of this hold, when the take ends, for the trace.
        this.unsubscribeHold = onNativeVoiceHold((event) => {
          if (event.take === this.take && event.phase === 'timings' && attempt) Object.assign(attempt, holdTimings(event.timings));
        });
        const taken = await nativeVoiceHoldAdopt(this.take);
        if (attempt) Object.assign(attempt, holdTimings(taken.timings));
      } else if (this.desktopAdopted) {
        const taken = await desktopVoiceAdopt(this.take);
        if (taken.deviceFallback === true && typeof window !== 'undefined') {
          window.dispatchEvent(new Event(VOICE_INPUT_FALLBACK_EVENT));
        }
        if (attempt) {
          Object.assign(attempt, holdTimings({
            variant: 'early',
            startMs: taken.engineMs,
            firstBufferAt: taken.firstBufferMs,
          }));
        }
      } else {
        const selection = hasDesktopNativeVoiceCapture() ? readVoiceInputSelection() : SYSTEM_DEFAULT_VOICE_INPUT;
        const deviceUid = sanitizeDesktopDeviceUid(selection !== SYSTEM_DEFAULT_VOICE_INPUT ? selection : undefined);
        const started = await nativeVoiceCaptureStart(this.take, deviceUid ? { deviceUid } : undefined);
        if (started.deviceFallback === true && typeof window !== 'undefined') {
          window.dispatchEvent(new Event(VOICE_INPUT_FALLBACK_EVENT));
        }
        if (started.inputPort === 'bluetooth') {
          this.bluetoothInput = true;
          if (!this.audioLive && !this.stopping && !this.stopped && this.zeroSamples >= BLUETOOTH_ZERO_LIVE_SAMPLES) {
            this.audioLive = true;
            this.handlers.onAudio?.();
          }
        }
        // The App's own steps: activating its session, and starting the microphone.
        if (attempt) {
          Object.assign(attempt, holdTimings({
            activateMs: started.activateMs,
            startMs: started.engineMs,
            firstBufferAt: started.firstBufferMs,
            haptics: started.haptics,
            inputPort: started.inputPort,
          }));
        }
      }
    } catch (error) {
      const reason = bridgeErrorReason(error);
      const failure = reason === 'locked'
        ? new VoiceTranscriptionError('cancelled')
        : Object.assign(new Error('native voice capture did not start'), {
            name: this.adopted
              ? NATIVE_HOLD_GONE
              : this.desktopAdopted
                ? (reason === 'gone' ? NATIVE_HOLD_GONE : bridgeErrorName(error))
                : bridgeErrorName(error),
          });
      this.trace?.micSettled(traceRequestedAt, failure);
      if (attempt) {
        attempt.micMs = Math.round(performance.now() - requestedAt);
        attempt.mic = failure instanceof VoiceTranscriptionError ? failure.code : failure.name;
        this.trace?.ended(attempt, 'error', null);
      }
      this.release();
      this.stopped = true;
      throw failure;
    }
    this.trace?.micSettled(traceRequestedAt);
    if (attempt) {
      attempt.micMs = Math.round(performance.now() - requestedAt);
      attempt.mic = 'ok';
    }
    if (this.stopping || this.stopped) {
      // Stopped while the App was starting: it ends the take now.
      void nativeVoiceCaptureStop(this.take);
      if (this.stopped) this.release();
      return;
    }
    this.handlers.onCaptureState?.('live');
  }

  stop(): void {
    if (this.stopping || this.stopped) return;
    this.stopping = true;
    if (!this.unsubscribe) {
      this.finish();
      return;
    }
    // What the App still holds comes before its end.
    this.stopTimer = setTimeout(() => this.finish(), this.stopTimeoutMs);
    void nativeVoiceCaptureStop(this.take);
  }

  private handleEvent(event: NativeVoiceCaptureEvent): void {
    if (event.take !== this.take || this.stopped) return;
    if (event.pcm) {
      const samples = decodePcm(event.pcm);
      for (let from = 0; samples && from < samples.length; from += MAX_SAMPLES_AT_ONCE) {
        this.deliver(samples.slice(from, from + MAX_SAMPLES_AT_ONCE));
      }
    }
    if (event.ended) {
      if (!this.stopping) {
        this.stopping = true;
        const reason = nativeEnd(event.reason);
        if (this.attempt) {
          this.attempt.nativeEnd = reason;
          this.trace?.ended(this.attempt, 'error', null);
        }
        this.handlers.onError(nativeCaptureEndedError(reason));
      }
      this.finish();
    }
  }

  private deliver(samples: Int16Array<ArrayBuffer>): void {
    if (this.attempt) this.trace?.frames(this.attempt);
    if (!this.audioLive && !this.stopping && !this.stopped) {
      if (samples.some((sample) => sample !== 0)) {
        this.audioLive = true;
        this.handlers.onAudio?.();
      } else {
        this.zeroSamples += samples.length;
        if (this.bluetoothInput && this.zeroSamples >= BLUETOOTH_ZERO_LIVE_SAMPLES) {
          this.audioLive = true;
          this.handlers.onAudio?.();
        }
      }
    }
    this.handlers.onSamples(samples);
    if (!this.handlers.onLevel) return;
    for (const sample of samples) {
      const value = sample / 0x8000;
      this.levelSum += value * value;
      this.levelCount += 1;
      if (this.levelCount >= LEVEL_SAMPLES) {
        this.queueLevel(Math.sqrt(this.levelSum / this.levelCount));
        this.levelSum = 0;
        this.levelCount = 0;
      }
    }
  }

  /** The App sends about 100 ms at a time: its readings are paced out one per
   *  `VOICE_LEVEL_INTERVAL_MS`, as the page's own capture gives them, not in a burst. */
  private queueLevel(rms: number): void {
    this.levels.push(rms);
    if (this.levels.length > MAX_QUEUED_LEVELS) this.levels.shift();
    if (!this.levelTimer) {
      this.levelDue = Date.now();
      this.nextLevel();
    }
  }

  private nextLevel(): void {
    const rms = this.levels.shift();
    if (rms === undefined || this.stopped) {
      this.levelTimer = null;
      return;
    }
    if (this.attempt) this.trace?.level(this.attempt);
    this.handlers.onLevel?.(rms);
    // Against a deadline: a timer that fires late does not let the readings fall behind the audio.
    const now = Date.now();
    this.levelDue = Math.max(this.levelDue + VOICE_LEVEL_INTERVAL_MS, now);
    this.levelTimer = setTimeout(() => this.nextLevel(), Math.max(0, this.levelDue - now));
  }

  private finish(): void {
    if (this.stopped) return;
    this.stopped = true;
    // An attempt the App ended itself is already `error`; `ended` keeps the first.
    if (this.attempt) {
      this.trace?.ended(this.attempt, this.attempt.chunks > 0 ? 'rendered' : 'stopped', null);
    }
    this.release();
    this.handlers.onStopped();
  }

  private release(): void {
    if (this.stopTimer) clearTimeout(this.stopTimer);
    this.stopTimer = null;
    if (this.levelTimer) clearTimeout(this.levelTimer);
    this.levelTimer = null;
    this.levels = [];
    this.unsubscribe?.();
    this.unsubscribe = null;
    this.unsubscribeHold?.();
    this.unsubscribeHold = null;
  }
}

/** The pipeline's `createCapture` for a take the App records; the stream it is given is empty. */
export const nativeCaptureFactory: VoicePcmCaptureFactory = (
  _stream,
  sampleRate,
  _segmentSamples,
  handlers,
  stopTimeoutMs,
  trace,
) => {
  if (sampleRate !== NATIVE_CAPTURE_SAMPLE_RATE) throw new Error('native voice capture records 16 kHz only');
  return new NativePcmCapture(handlers, stopTimeoutMs ?? VOICE_CAPTURE_STOP_TIMEOUT_MS, trace);
};

/** The same for a hold the App recognised itself: its capture takes that take (`voice.holdAdopt`),
 *  whose audio since touch-down comes first. */
export const adoptedCaptureFactory = (take: string): VoicePcmCaptureFactory => (
  _stream,
  sampleRate,
  _segmentSamples,
  handlers,
  stopTimeoutMs,
  trace,
) => {
  if (sampleRate !== NATIVE_CAPTURE_SAMPLE_RATE) throw new Error('native voice capture records 16 kHz only');
  return new NativePcmCapture(handlers, stopTimeoutMs ?? VOICE_CAPTURE_STOP_TIMEOUT_MS, trace, take);
};

/** The same for an early hold take the macOS Desktop shell began before hold recognition
 *  (`desktop_voice_adopt`): awaits the first real CoreAudio buffer and flushes buffered PCM. */
export const desktopAdoptedCaptureFactory = (take: string): VoicePcmCaptureFactory => (
  _stream,
  sampleRate,
  _segmentSamples,
  handlers,
  stopTimeoutMs,
  trace,
) => {
  if (sampleRate !== NATIVE_CAPTURE_SAMPLE_RATE) throw new Error('native voice capture records 16 kHz only');
  return new NativePcmCapture(handlers, stopTimeoutMs ?? VOICE_CAPTURE_STOP_TIMEOUT_MS, trace, { desktopAdopt: take });
};
