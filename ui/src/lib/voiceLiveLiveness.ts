import { CloudUnavailableError } from './avibeFetch';
import { VOICE_LEVEL_INTERVAL_MS, VOICE_SPEECH_RMS } from './voiceActivity';
import { VoiceTranscriptionError } from './voiceTranscription';

/** How long sent speech may go without any live preview echo before telling the reader
 *  the connection is weak and switching release to immediate ordinary HTTP dictation. */
export const VOICE_WEAK_CONNECTION_MS = 3_000;

/** Minimum accumulated speech (~3 readings, ~96 ms) before arming the 3 s no-echo timer,
 *  so a single mic-open click in a quiet room never triggers a false weak-connection notice. */
const MIN_SPEECH_ARM_MS = VOICE_LEVEL_INTERVAL_MS * 3;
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
 * - Once real speech (~96 ms at or above `VOICE_SPEECH_RMS`) has been sent and 3 s pass
 *   (by wall clock or accumulated speech) with no preview echo, fires `onWeakConnection(true)`
 *   while letting recording continue uninterrupted.
 * - A cold-start slow connection that recovers and sends its first preview before release
 *   smoothly clears `weakConnection` back to `false`.
 * - Once a take that already had live words stalls for 3 s, or hits a realtime network
 *   failure, weak-connection mode latches: lagging trickle previews are suppressed so words
 *   do not trickle in one character at a time, and release immediately launches full HTTP
 *   dictation (`isBehind() === true`) at 0 ms.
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
  private firstSpeechAt: number | null = null;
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
    if (this.firstSpeechAt === null) this.firstSpeechAt = Date.now();
    if (this.speechMsSincePreview < MIN_SPEECH_ARM_MS) return;
    if (this.speechMsSincePreview >= VOICE_WEAK_CONNECTION_MS) {
      this.trip(this.everPreviewed);
      return;
    }
    if (this.timer === null && !this.weak) {
      const elapsed = Math.max(0, Date.now() - this.firstSpeechAt);
      const delay = Math.max(1, VOICE_WEAK_CONNECTION_MS - elapsed);
      this.timer = setTimeout(() => {
        this.timer = null;
        if (!this.stopped && !this.latched) {
          this.trip(this.everPreviewed);
        }
      }, delay);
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
   *  previews count as echo and reset the 3 s weak-connection window. */
  notePreview(combinedText: string): boolean {
    if (this.stopped || this.latched) return false;
    if (combinedText.trim().length === 0) return true;
    this.clearTimer();
    this.speechMsSincePreview = 0;
    this.firstSpeechAt = null;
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

  /** True when live preview fell behind (3 s without echo or network failure), so release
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
