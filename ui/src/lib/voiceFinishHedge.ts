import type { VoiceRealtimeFinal } from './voiceRealtime';
import {
  VoiceTranscriptionError,
  type VoiceCleanupOutcome,
  type VoiceDictationResult,
  type VoiceTranscriptionSegment,
} from './voiceTranscription';

/** How long a finished realtime dictation waits for the final WebSocket result before starting
 *  a parallel full-take HTTP fallback. Normal takes settle in 0.5–2 s (zero extra requests);
 *  a stalled socket finishes via HTTP right after this delay instead of waiting out the 20 s
 *  WebSocket finish timeout. */
export const VOICE_REALTIME_FINISH_HEDGE_MS = 4_000;

export type RealtimeFinishRaceOutcome =
  | { kind: 'ok'; text: string; cleanup: VoiceCleanupOutcome; viaRealtime: boolean }
  | { kind: 'fallback' }
  | { kind: 'both-failed'; error: unknown };

export type RealtimeFinishRaceOptions<TSegment extends VoiceTranscriptionSegment> = {
  signal: AbortSignal;
  realtime: {
    finish: () => Promise<VoiceRealtimeFinal>;
    abort: () => void;
  };
  segments: readonly TSegment[];
  immediateHedge: boolean;
  hedgeDelayMs?: number;
  allowRealtimeAfterHedge?: boolean;
  finalizeHttp: (
    clonedSegments: TSegment[],
    hedgeSignal: AbortSignal,
  ) => Promise<VoiceDictationResult>;
  onHedgeStart?: () => void;
  onRealtimeSettled?: () => void;
  onRealtimeError?: (error: unknown) => void;
  onHedgeWon?: () => void;
  onSettled?: () => void;
};

/**
 * Starts the realtime-finish vs. full-take HTTP hedge race and invokes `onOutcome` once with the
 * single winner (aborting the loser so nothing double-lands or returns a partial segment set).
 *
 * Uses a direct callback rather than an extra Promise hop so callers that need exact microtask
 * ordering (such as Lexical focus/caret restoration on `Composer`) preserve their existing timing.
 */
export function startRealtimeFinishRace<TSegment extends VoiceTranscriptionSegment>(
  options: RealtimeFinishRaceOptions<TSegment>,
  onOutcome: (outcome: RealtimeFinishRaceOutcome) => void,
): void {
  const {
    signal,
    realtime,
    segments,
    immediateHedge,
    hedgeDelayMs = VOICE_REALTIME_FINISH_HEDGE_MS,
    allowRealtimeAfterHedge = true,
    finalizeHttp,
    onHedgeStart,
    onRealtimeSettled,
    onRealtimeError,
    onHedgeWon,
    onSettled,
  } = options;

  let settled = false;
  let hedgeTimer: ReturnType<typeof setTimeout> | null = null;
  let hedgeStarted = false;
  let hedgeDone = false;
  let realtimeDone = false;
  let realtimeFailure: unknown;
  let hedgeFailure: unknown;
  let hedgeAbort: AbortController | null = null;
  let hedgeSegments: TSegment[] | null = null;

  const cancelledError = () => new VoiceTranscriptionError('cancelled');

  const syncHedgeReceipts = () => {
    if (!hedgeSegments) return;
    for (let i = 0; i < hedgeSegments.length && i < segments.length; i += 1) {
      const cloned = hedgeSegments[i];
      const target = segments[i] as TSegment & { transcriptionStarted?: boolean };
      if (!cloned.final && cloned.receipt && !cloned.error && !target.receipt) {
        target.receipt = cloned.receipt;
        target.transcriptionStarted = true;
      }
    }
  };

  const finish = (outcome: RealtimeFinishRaceOutcome) => {
    if (settled) return;
    settled = true;
    onSettled?.();
    if (hedgeTimer !== null) {
      clearTimeout(hedgeTimer);
      hedgeTimer = null;
    }
    signal.removeEventListener('abort', onParentAbort);
    onOutcome(outcome);
  };

  const onParentAbort = () => {
    hedgeAbort?.abort();
    realtime.abort();
    finish({ kind: 'both-failed', error: cancelledError() });
  };

  if (signal.aborted) {
    finish({ kind: 'both-failed', error: cancelledError() });
    return;
  }
  signal.addEventListener('abort', onParentAbort, { once: true });

  const startHedge = () => {
    if (settled || hedgeStarted || signal.aborted) return;
    hedgeStarted = true;
    onHedgeStart?.();
    hedgeAbort = new AbortController();
    if (!allowRealtimeAfterHedge) {
      realtimeDone = true;
      onHedgeWon?.();
      realtime.abort();
    }
    hedgeSegments = segments.map((segment) => ({
      ...segment,
      task: Promise.resolve(),
      transcriptionStarted: false,
      error: undefined,
    }));
    void finalizeHttp(hedgeSegments, hedgeAbort.signal).then((result) => {
      hedgeDone = true;
      if (settled) return;
      if (signal.aborted) {
        finish({ kind: 'both-failed', error: cancelledError() });
        return;
      }
      if (!result.text.trim()) {
        hedgeFailure = new VoiceTranscriptionError('empty');
        if (realtimeDone) {
          finish({ kind: 'both-failed', error: hedgeFailure });
        }
        return;
      }
      onHedgeWon?.();
      realtime.abort();
      finish({ kind: 'ok', text: result.text, cleanup: result.cleanup, viaRealtime: false });
    }, (error) => {
      hedgeDone = true;
      syncHedgeReceipts();
      if (settled) return;
      if (signal.aborted) {
        finish({ kind: 'both-failed', error: cancelledError() });
        return;
      }
      hedgeFailure = error;
      if (realtimeDone) {
        finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
      }
    });
  };

  if (immediateHedge && !allowRealtimeAfterHedge) {
    startHedge();
    return;
  }

  let rawRealtimePromise: Promise<VoiceRealtimeFinal> | undefined;
  try {
    rawRealtimePromise = realtime.finish();
  } catch (error) {
    rawRealtimePromise = Promise.reject(error);
  }
  const realtimePromise = Promise.resolve(rawRealtimePromise);

  if (immediateHedge) {
    startHedge();
  } else {
    hedgeTimer = setTimeout(() => {
      hedgeTimer = null;
      startHedge();
    }, hedgeDelayMs);
  }

  void realtimePromise.then((result: VoiceRealtimeFinal | undefined) => {
    realtimeDone = true;
    onRealtimeSettled?.();
    if (settled) return;
    if (signal.aborted) {
      hedgeAbort?.abort();
      finish({ kind: 'both-failed', error: cancelledError() });
      return;
    }
    if (hedgeStarted && !allowRealtimeAfterHedge) return;
    if (!result?.text?.trim()) {
      realtimeFailure = new VoiceTranscriptionError('empty');
      onRealtimeError?.('empty');
      if (!hedgeStarted) {
        finish({ kind: 'fallback' });
        return;
      }
      if (hedgeDone) {
        finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
      }
      return;
    }
    hedgeAbort?.abort();
    finish({ kind: 'ok', text: result.text, cleanup: result.cleanup, viaRealtime: true });
  }, (error) => {
    realtimeDone = true;
    onRealtimeSettled?.();
    if (settled) return;
    if (signal.aborted) {
      hedgeAbort?.abort();
      finish({ kind: 'both-failed', error: cancelledError() });
      return;
    }
    realtimeFailure = error;
    onRealtimeError?.(error);
    if (!hedgeStarted) {
      finish({ kind: 'fallback' });
      return;
    }
    if (hedgeDone) {
      finish({ kind: 'both-failed', error: hedgeFailure ?? realtimeFailure });
    }
  });
}

/** Promise wrapper around `startRealtimeFinishRace`. */
export function raceRealtimeFinishWithHttp<TSegment extends VoiceTranscriptionSegment>(
  options: RealtimeFinishRaceOptions<TSegment>,
): Promise<RealtimeFinishRaceOutcome> {
  return new Promise((resolve) => {
    startRealtimeFinishRace(options, resolve);
  });
}
