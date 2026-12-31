import { CloudUnavailableError } from './avibeFetch';
import { VOICE_LEVEL_INTERVAL_MS, VOICE_SPEECH_RMS } from './voiceActivity';
import { VoiceTranscriptionError } from './voiceTranscription';

/** How long sent speech may go without any live preview echo before telling the reader
 *  the connection is weak and switching release to immediate ordinary HTTP dictation. */
export const VOICE_WEAK_CONNECTION_MS = 3_000;

/** Minimum accumulated real speech (1 s at or above `VOICE_SPEECH_RMS`) since the start
 *  or the last preview before arming the 3 s no-echo wall-clock timer, so a brief cough,
 *  keyboard click, or filler sound while pausing on a healthy line never trips a warning. */
export const VOICE_WEAK_SPEECH_ARM_MS = 1_000;

/** Accumulated continuous speech without any preview echo (3 s): triggers weak connection
 *  at once and, once earlier words were already shown, latches preview suppression so
 *  lagging word-by-word trickles from a stalled socket do not keep dripping in. */
const VOICE_WEAK_LATCH_SPEECH_MS = VOICE_WEAK_CONNECTION_MS;

const PCM_SAMPLE_RATE = 16_000;
const READING_SAMPLES = Math.round((PCM_SAMPLE_RATE * VOICE_LEVEL_INTERVAL_MS) / 1000);

const NON_NETWORK_REALTIME_CODES = new Set([
  'realtime_aborted',
  'realtime_consent_withdrawn',
  'cancelled',
  'unsupported',
  'not_paired',
]);

/** Whether a realtime failure reflects a degraded or dropped network path rather than an
 *  unpaired/unsupported instance, withdrawn consent, or user cancellation. */
export const isRealtimeNetworkError = (error: unknown): boolean => {
  if (error instanceof CloudUnavailableError) return false;
  if (error instanceof VoiceTranscriptionError) {
    return error.code !== 'cancelled' && error.code !== 'empty' && error.code !== 'too_large';
  }
  const message = error instanceof Error ? error.message : typeof error === 'string' ? error : '';
  return !NON_NETWORK_REALTIME_CODES.has(message);
};

/**
 * Tracks whether live recognition is keeping up with speech during a single take.
 *
 * - Requires at least `VOICE_WEAK_SPEECH_ARM_MS` (1 s) of accumulated real speech since the
 *   start or the last preview before arming the `VOICE_WEAK_CONNECTION_MS` (3 s) wall-clock
 *   no-echo timer; brief noises (cough, door, keystroke) during a pause never trigger a warning.
 * - If only the wall-clock timer elapses (< 3 s of accumulated speech), weak-connection mode
 *   shows without latching: if preview words arrive before release, the notice clears and live
 *   words resume normally; if the user releases before words arrive, `isBehind()` is true so
 *   ordinary HTTP dictation launches at 0 ms.
 * - If continuous speech reaches 3 s without echo after words were already shown, or realtime
 *   hits a network failure (`noteNetworkFailure`), weak-connection mode latches: lagging
 *   trickle previews are suppressed and release launches full HTTP dictation at 0 ms.
 * - Calling `stop()` on release/cancel stops timers and suppresses all post-release previews
 *   while preserving `isBehind()` for finalization.
 */
export class VoiceLiveLiveness {
  private readonly onWeakConnection?: (weak: boolean) => void;
  private weak = false;
  private latched = false;
  private stopped = false;
  private everPreviewed = false;
  private speechMsSincePreview = 0;
  private timer: ReturnType<typeof setTimeout> | null = null;
  private pcmSquares = 0;
  private pcmCounted = 0;

  constructor(options: { onWeakConnection?: (weak: boolean) => void } = {}) {
    this.onWeakConnection = options.onWeakConnection;
  }

  observeLevel(rms: number): void {
    if (this.stopped || this.latched) return;
    if (!(rms >= VOICE_SPEECH_RMS)) return;
    this.speechMsSincePreview += VOICE_LEVEL_INTERVAL_MS;
    if (this.speechMsSincePreview < VOICE_WEAK_SPEECH_ARM_MS) return;
    if (this.speechMsSincePreview >= VOICE_WEAK_LATCH_SPEECH_MS) {
      // Mid-stream 3 s continuous speech without any preview latches suppression of lagging
      // trickles; on an initial slow cold start (!everPreviewed), keep recovery open if the
      // first preview arrives before release.
      this.trip(this.everPreviewed);
      return;
    }
    if (this.timer === null && !this.weak) {
      this.timer = setTimeout(() => {
        this.timer = null;
        if (!this.stopped && !this.latched) {
          this.trip(false);
        }
      }, VOICE_WEAK_CONNECTION_MS);
    }
  }

  observePcm(samples: Int16Array): void {
    if (this.stopped || this.latched) return;
    for (let index = 0; index < samples.length; index += 1) {
      const sample = samples[index]! / 32_768;
      this.pcmSquares += sample * sample;
      this.pcmCounted += 1;
      if (this.pcmCounted === READING_SAMPLES) {
        const rms = Math.sqrt(this.pcmSquares / this.pcmCounted);
        this.pcmSquares = 0;
        this.pcmCounted = 0;
        this.observeLevel(rms);
        if (this.stopped || this.latched) return;
      }
    }
  }

  /** Records a live preview message from the realtime socket. Returns `false` when the preview
   *  should be ignored (take already stopped, or mid-stream stall latched). Only non-empty
   *  previews count as echo and reset the weak-connection window. */
  notePreview(combinedText: string): boolean {
    if (this.stopped || this.latched) return false;
    if (combinedText.trim().length === 0) return true;
    this.clearTimer();
    this.speechMsSincePreview = 0;
    this.everPreviewed = true;
    if (this.weak) {
      this.weak = false;
      this.onWeakConnection?.(false);
    }
    return true;
  }

  /** Marks a network-level realtime failure (socket drop past reconnect or liveness cutoff). */
  noteNetworkFailure(): void {
    if (this.stopped) return;
    this.trip(true);
  }

  /** Freezes live preview updates at release/cancel while preserving `isBehind()` for finish. */
  stop(): void {
    this.stopped = true;
    this.clearTimer();
  }

  isWeak(): boolean {
    return this.weak;
  }

  /** True when live preview fell behind (weak connection tripped or network failed), so release
   *  should launch ordinary HTTP dictation immediately without waiting for the 4 s hedge. */
  isBehind(): boolean {
    return this.weak || this.latched;
  }

  shouldSuppressPreview(): boolean {
    return this.stopped || this.latched;
  }

  private trip(latch: boolean): void {
    this.clearTimer();
    if (latch) this.latched = true;
    if (!this.weak) {
      this.weak = true;
      this.onWeakConnection?.(true);
    }
  }

  private clearTimer(): void {
    if (this.timer !== null) {
      clearTimeout(this.timer);
      this.timer = null;
    }
  }
}
