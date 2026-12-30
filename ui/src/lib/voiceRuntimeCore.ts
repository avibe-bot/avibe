import { takeSound } from './oneSound';
import { appVoiceEnabled } from './appVoice';
import { hasNativeVoiceCapture } from './native';

export const VOICE_SEGMENT_MS = 60_000;
/** Shorter WAV segment length once realtime streaming has permanently failed, so fallback
 *  uploads run in parallel while the user is still speaking instead of waiting until release. */
export const VOICE_FALLBACK_SEGMENT_MS = 15_000;
export const VOICE_TRANSCRIPTION_CONCURRENCY = 2;
/** After a release, no new automatic attempt starts this long after the first one: the take is
 *  then left for the user to retry, its audio kept, instead of 「正在整理」 waiting on a network
 *  that is not there. */
export const VOICE_SETTLE_RETRY_WINDOW_MS = 10_000;

export type VoiceTranscriptionErrorCode =
  | 'cancelled'
  | 'empty'
  | 'failed'
  | 'timeout'
  | 'too_large'
  | 'unavailable';

export class VoiceTranscriptionError extends Error {
  readonly code: VoiceTranscriptionErrorCode;
  readonly status?: number;

  constructor(code: VoiceTranscriptionErrorCode, options: { cause?: unknown; status?: number } = {}) {
    super(code, { cause: options.cause });
    this.name = 'VoiceTranscriptionError';
    this.code = code;
    this.status = options.status;
  }
}

export const deleteMapValueIfCurrent = <Key, Value>(
  map: Map<Key, Value>,
  key: Key,
  value: Value,
): boolean => {
  if (map.get(key) !== value) return false;
  return map.delete(key);
};

export type VoiceCaptureClaim = {
  isCurrent(): boolean;
  release(): void;
  /**
   * Resolves once the cross-window capture lock is held. Existing callers can
   * start immediately in a browser without Web Locks; desktop callers await
   * this before opening the microphone.
   */
  ready: Promise<void>;
};

type ActiveVoiceCapture = {
  token: symbol;
  finish: () => void;
  closeChannel?: () => void;
};

type VoiceCaptureBroadcastMessage = {
  type: 'claim';
  at: number;
  id: string;
  echo?: boolean;
};

let activeVoiceCapture: ActiveVoiceCapture | null = null;
const VOICE_CAPTURE_LOCK = 'avibe.voice-capture';
let broadcastClaimSeq = 0;
let lastSeenBroadcastAt = 0;

const newBroadcastClaimId = (): string => {
  broadcastClaimSeq += 1;
  const rand = globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2);
  return `${broadcastClaimSeq.toString(36)}-${rand}`;
};

/**
 * Give the newest explicit voice action sole ownership of the browser mic.
 * Replacing an owner asks it to finish first, preserving captured speech while
 * preventing hidden Chat and Show Page recorders from running concurrently.
 * Across windows, uses Web Locks when available and falls back to
 * BroadcastChannel when Web Locks is absent (e.g. WebKit Lockdown Mode).
 */
export const claimVoiceCapture = (finish: () => void): VoiceCaptureClaim => {
  // What sounds must not be heard as his words.
  takeSound();
  const token = Symbol('voice-capture');
  let finished = false;
  const finishOnce = () => {
    if (finished) return;
    finished = true;
    try {
      finish();
    } catch {
      // Ownership has already moved; a stale recorder cannot block the new one.
    }
  };
  const previous = activeVoiceCapture;
  const entry: ActiveVoiceCapture = { token, finish: finishOnce };
  activeVoiceCapture = entry;
  previous?.closeChannel?.();
  previous?.finish();
  let released = false;
  let revoked = false;
  let releaseLock: (() => void) | null = null;
  let channel: BroadcastChannel | null = null;
  const closeChannel = () => {
    if (!channel) return;
    const target = channel;
    channel = null;
    try {
      target.onmessage = null;
      target.close();
    } catch {
      // Best-effort channel cleanup.
    }
  };
  let resolveReady!: () => void;
  let rejectReady!: (error: unknown) => void;
  const ready = new Promise<void>((resolve, reject) => {
    resolveReady = resolve;
    rejectReady = reject;
  });
  // A claim can be replaced before its caller reaches the microphone step.
  // The caller still observes the rejection when it awaits ready.
  void ready.catch(() => undefined);
  const locks = typeof navigator !== 'undefined' && typeof navigator.locks?.request === 'function'
    ? navigator.locks
    : undefined;
  if (!locks) {
    if (typeof BroadcastChannel !== 'undefined') {
      try {
        const claimId = newBroadcastClaimId();
        const claimAt = Math.max(Date.now(), lastSeenBroadcastAt + 1);
        lastSeenBroadcastAt = claimAt;
        channel = new BroadcastChannel(VOICE_CAPTURE_LOCK);
        entry.closeChannel = closeChannel;
        channel.onmessage = (event: MessageEvent<unknown>) => {
          if (released || revoked) return;
          const message = event.data as Partial<VoiceCaptureBroadcastMessage> | null;
          if (!message || message.type !== 'claim' || typeof message.id !== 'string' || typeof message.at !== 'number') {
            return;
          }
          if (message.id === claimId) return;
          if (message.at > lastSeenBroadcastAt) lastSeenBroadcastAt = message.at;
          // Strict total order on (at, id) regardless of delivery delay, so two
          // overlapping claims never both revoke even if messages arrive late.
          const incomingWins =
            message.at > claimAt
            || (message.at === claimAt && message.id > claimId);
          if (incomingWins) {
            revoked = true;
            closeChannel();
            if (activeVoiceCapture?.token === token) activeVoiceCapture = null;
            finishOnce();
          } else if (!message.echo) {
            // Simultaneous tie won by this claim: re-announce once so the loser
            // yields even if it opened its channel after our initial broadcast.
            try {
              channel?.postMessage({ type: 'claim', at: claimAt, id: claimId, echo: true });
            } catch {
              // Channel already closed.
            }
          }
        };
        channel.postMessage({ type: 'claim', at: claimAt, id: claimId });
      } catch {
        closeChannel();
      }
    }
    resolveReady();
  } else {
    const lockHold = new Promise<void>((resolve) => {
      releaseLock = resolve;
    });
    void locks.request(
      VOICE_CAPTURE_LOCK,
      { steal: true },
      async () => {
        if (released || activeVoiceCapture?.token !== token) {
          rejectReady(new DOMException('Voice capture replaced', 'AbortError'));
          return;
        }
        resolveReady();
        await lockHold;
      },
    ).catch((error: unknown) => {
      // A newer claim steals this lock. The old surface finishes through its
      // existing replacement path, preserving the captured speech.
      if (!released && error instanceof DOMException && error.name === 'AbortError') {
        revoked = true;
        finishOnce();
      }
      rejectReady(error);
    });
  }
  return {
    isCurrent: () => !released && !revoked && activeVoiceCapture?.token === token,
    release: () => {
      if (released) return;
      released = true;
      closeChannel();
      if (activeVoiceCapture?.token === token) activeVoiceCapture = null;
      releaseLock?.();
    },
    ready,
  };
};

/** Whether some voice action holds the microphone now (a tap dictation, a hold, a Show Page). A
 *  press-and-hold does not start over one: replacing it would end a take the user is still giving. */
export const isVoiceCaptureActive = (): boolean => activeVoiceCapture !== null;

export const isVoiceControlDisabled = (
  disabled: boolean,
  recording: boolean,
  transcribing: boolean,
  retained = false,
): boolean => transcribing || (!recording && (disabled || retained));

/** Whether, here, the App records every voice take, so that its audio session has one owner
 *  and the page makes no audio of its own: an App that records, with the instance's switch for
 *  it on (lib/appVoice). */
export const appRecordsEveryTake = (): boolean => appVoiceEnabled() && hasNativeVoiceCapture();

export type VoiceCaptureClass = 'no_microphone' | 'no_frames' | 'muted' | 'silence' | 'sound' | 'recorded';

export type HoldStartSource = 'mouse_status' | 'status' | 'default';

export type HoldStartApplied = {
  ms: number;
  source: HoldStartSource;
};

export type VoiceHoldSurface = 'composer' | 'bot_avatar' | 'main_bot_tab';

export type VoiceHoldTapSummary = {
  holdTaps: number;
  holdTapsOpen: number;
  holdTapsW50: number;
  holdTapsW80: number;
  holdTapsW100: number;
  holdTapsW120: number;
  holdTapsMedianMs: number;
  holdStartThresholdMs?: number;
  holdStartSource?: HoldStartSource;
};

const MIC_ERRORS = new Set([
  'NotAllowedError',
  'NotFoundError',
  'NotReadableError',
  'OverconstrainedError',
  'SecurityError',
  'AbortError',
  'InvalidStateError',
  'TypeError',
]);

/** The error's name if it is one a microphone request can fail with, else `other`. */
export const micErrorName = (error: unknown): string => {
  const name = error instanceof Error || error instanceof DOMException ? error.name : '';
  return MIC_ERRORS.has(name) ? name : 'other';
};

const ms = (value: number): number => Math.max(0, Math.round(value));
const safeMs = (value: number): number => (Number.isFinite(value) ? ms(value) : 0);

const MAX_HOLD_TAP_SAMPLES = 512;
export const NAMED_HOLD_SURFACES: readonly VoiceHoldSurface[] = ['composer', 'bot_avatar', 'main_bot_tab'];

export type PageHoldTapStats = {
  count: number;
  opened: number;
  w50: number;
  w80: number;
  w100: number;
  w120: number;
  samples: number[];
  sampleCursor: number;
  lastHoldStart: HoldStartApplied | undefined;
};

const emptyPageHoldTaps = (): PageHoldTapStats => ({
  count: 0,
  opened: 0,
  w50: 0,
  w80: 0,
  w100: 0,
  w120: 0,
  samples: [],
  sampleCursor: 0,
  lastHoldStart: undefined,
});

export const pageHoldTapBuckets = new Map<VoiceHoldSurface, PageHoldTapStats>();

const medianMs = (samples: readonly number[]): number => {
  const sorted = [...samples].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  if (sorted.length % 2 === 1) return sorted[mid]!;
  return Math.round((sorted[mid - 1]! + sorted[mid]!) / 2);
};

export const summarizeHoldTaps = (stats: PageHoldTapStats): VoiceHoldTapSummary => ({
  holdTaps: stats.count,
  holdTapsOpen: stats.opened,
  holdTapsW50: stats.w50,
  holdTapsW80: stats.w80,
  holdTapsW100: stats.w100,
  holdTapsW120: stats.w120,
  holdTapsMedianMs: medianMs(stats.samples),
  ...(stats.lastHoldStart
    ? { holdStartThresholdMs: stats.lastHoldStart.ms, holdStartSource: stats.lastHoldStart.source }
    : {}),
});

/** Records a page hold-to-talk press lifted before the hold was recognised (a plain click/tap),
 *  to be flushed in aggregate under `holdTapsBySurface` on the next capture trace. */
export const notePageHoldTap = (tap: {
  durationMs: number;
  opened: boolean;
  holdSurface: VoiceHoldSurface;
  holdStart?: HoldStartApplied | null;
}): void => {
  let bucket = pageHoldTapBuckets.get(tap.holdSurface);
  if (!bucket) {
    bucket = emptyPageHoldTaps();
    pageHoldTapBuckets.set(tap.holdSurface, bucket);
  }
  const duration = safeMs(tap.durationMs);
  bucket.count += 1;
  if (tap.opened) bucket.opened += 1;
  if (duration >= 50) bucket.w50 += 1;
  if (duration >= 80) bucket.w80 += 1;
  if (duration >= 100) bucket.w100 += 1;
  if (duration >= 120) bucket.w120 += 1;
  if (bucket.samples.length < MAX_HOLD_TAP_SAMPLES) {
    bucket.samples.push(duration);
  } else {
    bucket.samples[bucket.sampleCursor] = duration;
    bucket.sampleCursor = (bucket.sampleCursor + 1) % MAX_HOLD_TAP_SAMPLES;
  }
  if (tap.holdStart && Number.isFinite(tap.holdStart.ms)) {
    bucket.lastHoldStart = { ms: ms(tap.holdStart.ms), source: tap.holdStart.source };
  }
};

export const VOICE_CONTEXT_BEFORE_CHARS = 500;
export const VOICE_CONTEXT_AFTER_CHARS = 200;

export type VoiceInsertionSnapshot = {
  text: string;
  start: number;
  end: number;
  before: string;
  after: string;
  leftBoundary?: string;
  rightBoundary?: string;
};

type VoiceInsertionBoundaries = {
  left?: string;
  right?: string;
};

const boundedSelection = (text: string, start: number, end: number): [number, number] => {
  const safeStart = Math.max(0, Math.min(text.length, Math.floor(start)));
  const safeEnd = Math.max(safeStart, Math.min(text.length, Math.floor(end)));
  return [safeStart, safeEnd];
};

export const voiceInsertionSnapshot = (
  text: string,
  start: number,
  end: number,
  boundaries: VoiceInsertionBoundaries = {},
): VoiceInsertionSnapshot => {
  const [safeStart, safeEnd] = boundedSelection(text, start, end);
  return {
    text,
    start: safeStart,
    end: safeEnd,
    before: text.slice(Math.max(0, safeStart - VOICE_CONTEXT_BEFORE_CHARS), safeStart),
    after: text.slice(safeEnd, safeEnd + VOICE_CONTEXT_AFTER_CHARS),
    leftBoundary: boundaries.left,
    rightBoundary: boundaries.right,
  };
};
