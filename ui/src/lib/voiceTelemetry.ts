import { apiFetch } from './apiFetch';
import type { VoiceCaptureClass, VoiceCaptureEntry, VoiceCaptureTraceEvent } from './voiceCaptureTrace';

export type VoiceTelemetryOutcome =
  | 'success'
  | 'fallback'
  | 'cancelled'
  | 'empty'
  | 'failed'
  | 'timeout'
  | 'too_large'
  | 'unavailable'
  // How a press-and-hold ended (`dictation_finalized`, entry `hold`): sent; a plain release within
  // `HOLD_MIN_TAKE_MS` of the press after crossing the hold threshold that converted to a tap
  // (`hold_tap`); nothing to send because the take was silent (`too_short`), its graph rendered no
  // frames (`no_frames`), or the system held the microphone (`muted`); the microphone refused
  // (`denied`) or its permission asked (`asking`); cancelled, kept for later (`kept`), or
  // interrupted with its words kept.
  | 'sent'
  | 'hold_tap'
  | 'too_short'
  | 'no_frames'
  | 'muted'
  | 'denied'
  | 'asking'
  | 'kept'
  | 'interrupted';

export type VoiceRealtimeErrorCode =
  | 'realtime_timeout'
  | 'realtime_closed'
  | 'realtime_socket_error'
  | 'upstream_timeout'
  | 'upstream_finish_timeout'
  | 'upstream_buffer_overflow'
  | 'upstream_unavailable'
  | 'upstream_closed'
  | 'client_idle_timeout'
  | 'client_start_timeout'
  | 'finish_hedged'
  | 'liveness_timeout'
  | 'queue_overflow'
  | 'empty'
  | 'cloud_unavailable'
  | 'other';

export type VoiceTelemetryEvent = {
  event: 'segment_transcription' | 'dictation_finalized' | 'dictation_inserted' | 'dictation_gated';
  outcome: VoiceTelemetryOutcome;
  dictationId?: string;
  path?: 'cloud' | 'local';
  providerStage?: 'token' | 'upload' | 'refresh' | 'response' | 'finalization';
  sizeBytes?: number;
  mimeType?: string;
  durationMs?: number;
  elapsedMs?: number;
  httpStatus?: number;
  attemptCount?: number;
  segmentCount?: number;
  failedSegmentCount?: number;
  backlogAtStop?: number;
  totalDurationMs?: number;
  stopToInsertionMs?: number;
  realtime?: boolean;
  /** Unified press-down to first non-empty preview word latency (same definition for tap and hold). */
  firstPreviewMs?: number;
  /** Temporary 2-week bridge (remove after 2027-01-16) keeping the prior per-entry formula
   *  (`startedAt`-anchored, and any-preview for tap) for before/after comparisons. */
  legacyFirstPreviewMs?: number;
  /** Press-down to first sustained human speech (`VOICE_SPEECH_RMS`, >= 2 readings). */
  firstSpeechMs?: number;
  stopToFinalMs?: number;
  asrFinishMs?: number;
  cleanupMs?: number;
  tokenMs?: number;
  wsOpenMs?: number;
  readyMs?: number;
  realtimeHedged?: boolean;
  realtimeError?: VoiceRealtimeErrorCode;
  retry?: boolean;
  /** The silence gate's evidence (`dictation_gated`): readings that reached it, and the loudest. */
  voicedReadings?: number;
  peakDbfs?: number;
  /** Where the take started, and what its microphone delivered (lib/voiceCaptureTrace). */
  entry?: VoiceCaptureEntry;
  captureClass?: VoiceCaptureClass;
  /** Why an interrupted hold stopped. */
  interruptReason?: 'dropped' | 'failed' | 'system' | 'send-failed' | 'mic-interrupted';
};

type TelemetryFetch = (path: string, init?: RequestInit) => Promise<Response>;

export const browserFamilyFromUserAgent = (userAgent: string): string => {
  if (/Edg(?:iOS|A)?\//.test(userAgent)) return 'edge';
  if (/Firefox\/|FxiOS\//.test(userAgent)) return 'firefox';
  if (/Chrome\/|CriOS\//.test(userAgent)) return 'chrome';
  if (/Safari\//.test(userAgent)) return 'safari';
  return 'other';
};

const browserFamily = (): string => (
  typeof navigator === 'undefined'
    ? 'unknown'
    : browserFamilyFromUserAgent(navigator.userAgent)
);

export const emitVoiceTelemetry = (
  event: VoiceTelemetryEvent | VoiceCaptureTraceEvent,
  telemetryFetch: TelemetryFetch = apiFetch,
): void => {
  if (typeof window === 'undefined') return;
  void telemetryFetch('/api/asr/telemetry', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ...event, browserFamily: browserFamily() }),
    keepalive: true,
  }).catch(() => {
    // Metrics must never delay or fail voice input.
  });
};
