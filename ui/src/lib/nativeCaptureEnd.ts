// Why the App ended a capture on its own. Apart from lib/nativeVoiceCapture, which brings the
// whole recording and sending of a take along: a hold reads these on the first screen, and that
// loads on demand (lib/voiceRuntimeLoader).
import type { VoiceNativeEnd } from './voiceCaptureTrace';

const NATIVE_ENDS = new Set<VoiceNativeEnd>(['interrupted', 'route', 'background', 'gone', 'replaced', 'action_button']);
export const nativeEnd = (reason: string | undefined): VoiceNativeEnd => (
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
