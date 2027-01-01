import { CloudUnavailableError } from './avibeFetch';
import { VOICE_LEVEL_INTERVAL_MS, VOICE_SPEECH_RMS } from './voiceActivity';
import { VoiceTranscriptionError } from './voiceTranscription';

/** How long the realtime wire may stay silent (no server ack/echo or outbound audio stuck
 *  backed up on the client) before telling the reader the connection is weak, and how long
 *  sent speech without preview words marks preview as behind for 0 ms release HTTP fallback. */
export const VOICE_WEAK_CONNECTION_MS = 3_000;

/** Minimum accumulated real speech (1 s at or above `VOICE_SPEECH_RMS`) since start or the
 *  last preview before marking preview as behind on release, so short healthy takes (< 1 s)
 *  and brief pauses/coughs keep zero extra HTTP overhead. */
export const VOICE_WEAK_SPEECH_ARM_MS = 1_000;

const PCM_SAMPLE_RATE = 16_000;
const READING_SAMPLES = Math.round((PCM_SAMPLE_RATE * VOICE_LEVEL_INTERVAL_MS) / 1000);

const NON_NETWORK_REALTIME_CODES = new Set([
  'realtime_aborted',
  'realtime_consent_withdrawn',
  'cancelled',
  'unsupported',
  'not_paired',
  'model_quota_exhausted',
  'model_service_not_configured',
  'realtime_disabled',
  'instance_access_revoked',
  'invalid_token',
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

export type VoiceWireEchoKind = 'ack' | 'ready' | 'preview';

/**
 * Tracks two distinct signals during a single voice take:
 *
 * 1. **Wire liveness (`onWeakConnection`)** — measures the network link, never model warmup:
 *    - Shows "Weak connection" only when:
 *      (a) audio is being sent and 3 s pass with zero wire echo from the server (before first
 *          echo, or once the server has confirmed `{ type: 'ack' }` support), OR
 *      (b) outbound audio stays backed up on the client (`pendingAudio` or `socket.bufferedAmount > 0`)
 *          for 3 s continuously without draining, OR
 *      (c) realtime fails with a network error (`noteNetworkFailure`).
 *    - A healthy link whose cold-start ASR model takes 3–5 s to emit the first word receives
 *      server `{ type: 'ack' }` every 1 s and therefore NEVER shows a false "Weak connection" notice.
 *    - If the wire recovers before release (fresh echo arrives and outbound buffer drains) and
 *      realtime has not permanently failed over, the notice clears cleanly.
 *
 * 2. **Preview freshness (`isBehind()` on release)** — drives 0 ms ordinary HTTP fallback:
 *    - True whenever the wire is weak/failed OR live preview itself fell behind real speech
 *      (>= 1 s speech + 3 s without preview, or >= 3 s continuous speech without preview), so
 *      on release the full recording is sent immediately via HTTP regardless of why preview lagged.
 */
export class VoiceLiveLiveness {
  private readonly onWeakConnection?: (weak: boolean) => void;
  private weak = false;
  private wireLatched = false;
  private wireEchoStalled = false;
  private wireBackupStalled = false;
  private everEchoed = false;
  private serverSupportsAck = false;
  private wireEchoTimer: ReturnType<typeof setTimeout> | null = null;
  private wireBackupTimer: ReturnType<typeof setTimeout> | null = null;

  private previewBehind = false;
  private speechMsSincePreview = 0;
  private previewBehindTimer: ReturnType<typeof setTimeout> | null = null;

  private stopped = false;
  private pcmSquares = 0;
  private pcmCounted = 0;

  constructor(options: { onWeakConnection?: (weak: boolean) => void } = {}) {
    this.onWeakConnection = options.onWeakConnection;
  }

  /** Called when an audio frame is handed to the realtime socket.
   *  `backedUp` is true while frames queue in JS (`pendingAudio`) or `socket.bufferedAmount > 0`. */
  noteWireSend(backedUp: boolean): void {
    if (this.stopped || this.wireLatched) return;
    if (backedUp) {
      if (!this.wireBackupStalled && this.wireBackupTimer === null) {
        this.wireBackupTimer = setTimeout(() => {
          this.wireBackupTimer = null;
          if (!this.stopped && !this.wireLatched) {
            this.wireBackupStalled = true;
            this.syncWeakState();
          }
        }, VOICE_WEAK_CONNECTION_MS);
      }
    } else {
      this.clearWireBackupTimer();
      if (this.wireBackupStalled) {
        this.wireBackupStalled = false;
        this.syncWeakState();
      }
    }
    if ((!this.everEchoed || this.serverSupportsAck) && !this.wireEchoStalled && this.wireEchoTimer === null) {
      this.wireEchoTimer = setTimeout(() => {
        this.wireEchoTimer = null;
        if (!this.stopped && !this.wireLatched) {
          this.wireEchoStalled = true;
          this.syncWeakState();
        }
      }, VOICE_WEAK_CONNECTION_MS);
    }
  }

  /** Called when any server frame (`ack`, `ready`, or `preview`) proves the wire answered. */
  noteWireEcho(kind: VoiceWireEchoKind): void {
    if (this.stopped) return;
    this.everEchoed = true;
    if (kind === 'ack') this.serverSupportsAck = true;
    this.clearWireEchoTimer();
    if (this.wireEchoStalled) {
      this.wireEchoStalled = false;
      this.syncWeakState();
    }
  }

  /** Marks a network-level realtime failure (socket drop past reconnect or hard liveness cutoff). */
  noteNetworkFailure(): void {
    if (this.stopped) return;
    this.wireLatched = true;
    this.clearWireTimers();
    this.syncWeakState();
  }

  /** Tracks whether speech has outrun live preview text (for 0 ms HTTP fallback on release only;
   *  never triggers the UI weak-connection notice when the wire itself is healthy). */
  observeLevel(rms: number): void {
    if (this.stopped || this.previewBehind) return;
    if (!(rms >= VOICE_SPEECH_RMS)) return;
    this.speechMsSincePreview += VOICE_LEVEL_INTERVAL_MS;
    if (this.speechMsSincePreview < VOICE_WEAK_SPEECH_ARM_MS) return;
    if (this.speechMsSincePreview >= VOICE_WEAK_CONNECTION_MS) {
      this.clearPreviewBehindTimer();
      this.previewBehind = true;
      return;
    }
    if (this.previewBehindTimer === null) {
      this.previewBehindTimer = setTimeout(() => {
        this.previewBehindTimer = null;
        if (!this.stopped) this.previewBehind = true;
      }, VOICE_WEAK_CONNECTION_MS);
    }
  }

  observePcm(samples: Int16Array): void {
    if (this.stopped || this.previewBehind) return;
    for (let index = 0; index < samples.length; index += 1) {
      const sample = samples[index]! / 32_768;
      this.pcmSquares += sample * sample;
      this.pcmCounted += 1;
      if (this.pcmCounted === READING_SAMPLES) {
        const rms = Math.sqrt(this.pcmSquares / this.pcmCounted);
        this.pcmSquares = 0;
        this.pcmCounted = 0;
        this.observeLevel(rms);
        if (this.stopped || this.previewBehind) return;
      }
    }
  }

  /** Records a live preview message from the realtime socket. Returns `false` when the preview
   *  should be ignored (take already stopped, or realtime permanently failed over). */
  notePreview(combinedText: string): boolean {
    if (this.stopped || this.wireLatched) return false;
    this.noteWireEcho('preview');
    if (combinedText.trim().length === 0) return true;
    this.clearPreviewBehindTimer();
    this.speechMsSincePreview = 0;
    this.previewBehind = false;
    return true;
  }

  /** Freezes live preview updates and stops timers at release/cancel while preserving `isBehind()`
   *  for finalization. */
  stop(): void {
    this.stopped = true;
    this.clearWireTimers();
    this.clearPreviewBehindTimer();
  }

  isWeak(): boolean {
    return this.weak;
  }

  /** True when either the wire stalled/failed OR preview words fell behind speech, so release
   *  launches ordinary HTTP dictation at 0 ms instead of waiting 4 s. */
  isBehind(): boolean {
    return this.weak || this.wireLatched || this.previewBehind;
  }

  shouldSuppressPreview(): boolean {
    return this.stopped || this.wireLatched;
  }

  private syncWeakState(): void {
    const nextWeak = this.wireLatched || this.wireEchoStalled || this.wireBackupStalled;
    if (nextWeak === this.weak) return;
    this.weak = nextWeak;
    this.onWeakConnection?.(nextWeak);
  }

  private clearWireEchoTimer(): void {
    if (this.wireEchoTimer !== null) {
      clearTimeout(this.wireEchoTimer);
      this.wireEchoTimer = null;
    }
  }

  private clearWireBackupTimer(): void {
    if (this.wireBackupTimer !== null) {
      clearTimeout(this.wireBackupTimer);
      this.wireBackupTimer = null;
    }
  }

  private clearWireTimers(): void {
    this.clearWireEchoTimer();
    this.clearWireBackupTimer();
  }

  private clearPreviewBehindTimer(): void {
    if (this.previewBehindTimer !== null) {
      clearTimeout(this.previewBehindTimer);
      this.previewBehindTimer = null;
    }
  }
}
