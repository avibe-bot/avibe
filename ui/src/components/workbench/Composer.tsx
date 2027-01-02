import { desktopVoiceLock } from '../../lib/desktopVoiceLock';
import type { TranslationKey } from '@/i18n/types';
import {
  forwardRef,
  memo,
  Suspense,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import { useTranslation } from 'react-i18next';
import { Check, Clock, CloudOff, Copy, Loader2, Mic, Paperclip, Plus, RotateCcw, Send, Trash2, X } from 'lucide-react';
import clsx from 'clsx';

import { useToast } from '../../context/ToastContext';
import { apiFetch } from '../../lib/apiFetch';
import { primeCloudToken } from '../../lib/avibeFetch';
import { getLoadedVoiceRealtimeStandby, loadVoiceRealtimeStandby } from '../../lib/voiceRealtimeStandbyLoader';
import { UNSELECTABLE_CONTROLS } from '../../lib/fingerHold';
import { isComposingKey } from '../../lib/imeComposition';
import { hasNativeVoiceCapture, isAndroidCompatibility, nativeHapticImpact } from '../../lib/native';
import { isBrowserVoiceBlockedByLockdown } from '../voice/voiceLockdown';
import { dismissSoftKeyboard, isKeyboardCarried, isSoftKeyboardOpen, isTouchCapableDevice } from '../../lib/softKeyboard';
import { cn, copyTextToClipboard } from '../../lib/utils';
import {
  actionShortcutMatches,
  isPlainEscape,
  useActionShortcutLabel,
  useActionShortcuts,
} from '../../lib/actionShortcuts';
import type {
  VoiceCleanupOutcome,
  VoiceTranscriptionQueue,
  VoiceTranscriptionSegment,
} from '../../lib/voiceTranscription';
import type { VoiceActivity } from '../../lib/voiceActivity';
import type { VoiceTakeKeeper } from '../../lib/voiceTakeKeeper';
import {
  emitVoiceTelemetry,
  type VoiceTelemetryOutcome,
} from '../../lib/voiceTelemetry';
import type { VoiceRecordingPipeline } from '../../lib/voiceRecording';
import type { VoiceRealtimeSession } from '../../lib/voiceRealtime';
import type { VoiceLiveLiveness } from '../../lib/voiceLiveLiveness';
import {
  appRecordsEveryTake,
  claimVoiceCapture,
  deleteMapValueIfCurrent,
  isVoiceControlDisabled,
  micErrorName,
  VOICE_SEGMENT_MS,
  VOICE_SETTLE_RETRY_WINDOW_MS,
  VOICE_TRANSCRIPTION_CONCURRENCY,
  voiceInsertionSnapshot,
  VoiceTranscriptionError,
  type VoiceCaptureClaim,
  type VoiceCaptureClass,
  type VoiceInsertionSnapshot,
} from '../../lib/voiceRuntimeCore';
import {
  getLoadedVoiceRuntime,
  isAnyVoiceCaptureActive,
  loadVoiceRuntime,
} from '../../lib/voiceRuntimeLoader';
import { resolveVoiceContext, type VoiceContext, type VoiceContextSource } from '../../lib/voiceContext';
import { VOICE_MESSAGE_METADATA, type VoiceMessageMetadata } from '../../lib/voiceMessage';
import { readDraftInputSurface, writeDraftInputSurface, type DraftInputSurface } from '../../lib/draftInputSurface';
import {
  ComposerHoldCard,
  ComposerHoldSurface,
  type HoldPointer,
} from '../voice/ComposerHold';
import { MOUSE_HOLD_GESTURE, useHoldToTalk } from '../voice/useHoldToTalk';
import type { VoiceTarget } from '../voice/VoicePrimitives';
import {
  MAX_WORKBENCH_ATTACHMENT_BYTES,
  isWorkbenchUploadRetryable,
  uploadWorkbenchAttachment,
  workbenchUploadErrorTranslationKey,
} from '../../lib/workbenchUpload';
import { Button } from '../ui/button';
import { useImageViewer } from '../ui/image-viewer-context';
import { inForegroundSurface } from './chatShortcuts';
import { COMPOSER_COLUMN } from './composerColumn';
import { useRouteSurfaceWindowEvent } from '../../lib/routeSurfaceActivity';
import { useLatestRef } from '../../lib/useLatestRef';
import { useKeepComposerAboveKeyboard } from '../../lib/nativeKeyboard';
import { registerPendingVoiceReader } from '../../lib/pendingTopicCreate';
import {
  sessionDraftAttachmentsCache,
  type SessionDraftAttachment,
} from '../../lib/sessionDraftAttachmentsCache';
import type {
  MentionSearchResult,
  MentionEditorHandle,
  SessionSearchResult,
} from './MentionEditor';
import { DeferredMentionEditor } from './deferredMentionEditor';
import type { MentionReference } from '../../lib/mentions';
import {
  getConfirmedHomeIdentity,
  isRemoteHostContext,
  isSameReaderOwner,
  LOCAL_HOME_MARK,
  ownerKeyOf,
  parseOwnerKey,
  resolveWorkSendOriginSync,
  sameHomeIdentity,
  subscribeConfirmedHomeIdentity,
  unmarkedWorkDisposition,
  type HomeIdentity,
} from '../../lib/homeIdentity';
import {
  getLocalSnapshotPrincipal,
  subscribeLocalSnapshotForget,
  subscribeLocalSnapshotPrincipal,
} from '../../lib/localSnapshots';
import { beginVoiceStatusRead, knownVoiceStatus } from '../../lib/voiceAvailability';
import { requestVoiceInputStream } from '../../lib/voiceInput';
import { beginVoiceConsentRead, noteVoiceStatus, resolveVoicePress, voiceConsentForPress } from '../../lib/voiceConsent';

export type ComposerAttachment = {
  localId: string;
  token: string;
  name: string;
  mime: string;
  size: number;
  kind: 'image' | 'file';
  url: string;
  // Source pixel size for images, returned by the upload endpoint when it could
  // read them — carried through to the persisted attachment so the renderer
  // reserves the image box and loading never shifts the transcript.
  width?: number;
  height?: number;
  status: 'staged' | 'uploading' | 'ready' | 'error';
  /** Original file for a home draft; uploaded only after explicit Send. */
  file?: File;
  retryable?: boolean;
};

// Parallel-upload pool size. Multipart keeps each request binary, but bounded
// concurrency still prevents a large drop from saturating the connection.
const UPLOAD_CONCURRENCY = 4;

// Unique-enough id for an optimistic attachment chip before the server token
// lands. Date.now() collides within a batch, so the random suffix separates
// files staged in the same tick.
const newLocalId = () => (
  globalThis.crypto?.randomUUID?.()
  ?? `${Date.now()}-${Math.random().toString(36).slice(2, 14)}`
);

const toSessionDraftAttachment = (attachment: ComposerAttachment): SessionDraftAttachment => ({
  token: attachment.token,
  name: attachment.name,
  mime: attachment.mime,
  size: attachment.size,
  kind: attachment.kind,
  url: attachment.url,
  ...(attachment.width !== undefined ? { width: attachment.width } : {}),
  ...(attachment.height !== undefined ? { height: attachment.height } : {}),
});

const readySessionDraftAttachments = (
  attachments: readonly ComposerAttachment[],
): SessionDraftAttachment[] => attachments
  .filter((attachment) => attachment.status === 'ready')
  .map(toSessionDraftAttachment);

// The leading slot of a staged-attachment chip: the spinner while the file
// uploads, the paperclip for anything that is not a rendered image, and the
// thumbnail once an image upload has its media URL.
//
// That last case is also the preview trigger (#2100): a screenshot has to be
// inspectable at full size BEFORE it is sent, and the thumbnail is the thing on
// screen that means "this image". It is a real button so the keyboard reaches
// it, named after the file so two staged screenshots are told apart, and it
// opens the shared lightbox over the staged images alone — the composer's own
// set, never the transcript's.
//
// Only a ``ready`` chip previews. ``uploading`` and ``error`` have no media URL
// to show, and the home composer's ``staged`` chips carry a local blob URL the
// viewer's download action cannot serve — they keep the plain thumbnail they
// render today. Where no lightbox is mounted at all the trigger is not rendered
// either, rather than a focusable control that would do nothing.
const AttachmentThumbnail = ({ att, gallery }: { att: ComposerAttachment; gallery: string[] }) => {
  const { t } = useTranslation();
  const imageViewer = useImageViewer();
  if (att.status === 'uploading') {
    return (
      <span className="grid size-7 place-items-center rounded text-muted">
        <Loader2 className="size-4 animate-spin" />
      </span>
    );
  }
  if (att.kind !== 'image' || !att.url) {
    return (
      <span className="grid size-7 place-items-center rounded bg-cyan/15 text-cyan-ink">
        <Paperclip className="size-3.5" />
      </span>
    );
  }
  const thumbnail = <img src={att.url} alt="" className="size-7 rounded object-cover" />;
  if (att.status !== 'ready' || !imageViewer) return thumbnail;
  return (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      onClick={() => imageViewer.open(att.url, { gallery })}
      aria-label={t('chat.compose.previewAttachment', { name: att.name })}
      className="size-7 shrink-0 cursor-zoom-in overflow-hidden rounded p-0 hover:bg-transparent"
    >
      {thumbnail}
    </Button>
  );
};

type VoiceSegment = VoiceTranscriptionSegment & {
  task: Promise<void>;
  transcriptionStarted?: boolean;
};

type VoiceRecordingSession = {
  lockToken: number;
  stopWatchingLock?: () => void;
  sessionId: string;
  dictationId: string;
  /** What the take's microphone delivered (lib/voiceCaptureTrace), for an honest note. */
  captureClass?: () => VoiceCaptureClass;
  /** Part of the take was recorded in a form this browser could not decode: the silence gate cannot
   *  speak for it. */
  unjudgedAudio?: boolean;
  abortController: AbortController;
  /** Aborted when capture stops: segments sent while recording stop retrying on their own, and
   *  finalization takes them over within its bounded window. */
  captureRetries: AbortController;
  segments: VoiceSegment[];
  status: 'recording' | 'transcribing' | 'failed' | 'ready';
  /** When the user pressed the mic button or voice shortcut (`Date.now()`), unified anchor for
   *  `firstPreviewMs` and `firstSpeechMs`. */
  pressedAt?: number;
  startedAt?: number;
  stoppedAt?: number;
  backlogAtStop?: number;
  finalizedSegmentCount?: number;
  finalizedFailedSegmentCount?: number;
  retryCount: number;
  reportedAttemptCount?: number;
  reportedInsertionAttemptCount?: number;
  transcript?: string;
  error?: unknown;
  captureError?: unknown;
  finalization?: Promise<void>;
  transcriptionQueue: VoiceTranscriptionQueue;
  insertion: VoiceInsertionSnapshot;
  previewInsertion?: VoiceInsertionSnapshot;
  cleanupOutcome?: VoiceCleanupOutcome;
  cleanupElapsedMs?: number;
  realtime?: VoiceRealtimeSession;
  realtimeState?: 'connecting' | 'active' | 'failed' | 'finalized';
  /** First non-empty preview word timestamp (`Date.now()`). */
  realtimeFirstPreviewAt?: number;
  /** First preview frame timestamp regardless of empty text (2-week `legacyFirstPreviewMs` bridge). */
  realtimeFirstAnyPreviewAt?: number;
  /** A live preview carried words: the take held speech, whatever its levels say. */
  realtimeHeardWords?: boolean;
  realtimeFinalAt?: number;
  /** Tracks 3 s no-echo weak connection and immediate 0 ms release HTTP fallback. */
  liveness?: VoiceLiveLiveness;
  /** The conversation this dictation is spoken into, read once when it starts: realtime
   *  recognition, its HTTP fallback, and a retry all send the same. */
  context: Promise<VoiceContext>;
  /** How much of what the microphone heard was loud enough to be speech. */
  activity: VoiceActivity;
  /** True if capture fell back from live Web Audio/native PCM to post-stop MediaRecorder blobs,
   *  where audio onset wall-clock timing is unavailable. */
  recorderFallback?: boolean;
  /** The take kept on the device until its text is inserted (lib/voiceTakeStore). */
  keeper?: VoiceTakeKeeper;
  /** Originating home+person captured when this recording was made (undefined while remote provisional v2). */
  origin?: HomeIdentity | null;
  /** Provisional owner key captured at recording start before live `/api/session` answered. */
  fallbackOwnerKey: string | null;
};

// Composer remounts when the user switches chats. Keep pending or retryable
// audio outside the component; successful finalization retains transcript only.
const voiceSessionsById = new Map<string, VoiceRecordingSession>();

const voiceSessionBelongsToCurrentReader = (session?: VoiceRecordingSession | null): boolean => {
  if (!session) return false;
  if (session.origin === undefined) {
    const active = getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal());
    const activeKey = active ? ownerKeyOf(active) : getLocalSnapshotPrincipal();
    if (!session.fallbackOwnerKey) return !isRemoteHostContext();
    return Boolean(activeKey && isSameReaderOwner(session.fallbackOwnerKey, activeKey));
  }
  if (session.origin === null) {
    return !isRemoteHostContext() || unmarkedWorkDisposition() === 'legacy-passthrough';
  }
  const active = getConfirmedHomeIdentity() ?? parseOwnerKey(getLocalSnapshotPrincipal());
  if (!active) {
    return session.origin.homeMark === LOCAL_HOME_MARK && !isRemoteHostContext();
  }
  return sameHomeIdentity(active, session.origin);
};

const getOwnedVoiceSession = (voiceKey: string | null | undefined): VoiceRecordingSession | undefined => {
  if (!voiceKey) return undefined;
  const session = voiceSessionsById.get(voiceKey);
  return voiceSessionBelongsToCurrentReader(session) ? session : undefined;
};

const voiceSessionLocksDraft = (session?: VoiceRecordingSession): boolean => (
  session != null
  && voiceSessionBelongsToCurrentReader(session)
  && ['recording', 'transcribing', 'ready'].includes(session.status)
);

registerPendingVoiceReader(() => Array.from(voiceSessionsById.values())
  .filter((session) => voiceSessionBelongsToCurrentReader(session))
  .map((session) => session.sessionId));

subscribeLocalSnapshotForget((departingOwner) => {
  const departing = parseOwnerKey(departingOwner);
  for (const [key, session] of [...voiceSessionsById.entries()]) {
    const matchesDeparting = departing
      ? (session.origin == null || sameHomeIdentity(session.origin, departing))
      : !voiceSessionBelongsToCurrentReader(session);
    if (!matchesDeparting) continue;
    session.liveness?.stop();
    session.abortController.abort();
    session.realtime?.abort();
    voiceSessionsById.delete(key);
  }
});

const newVoiceDictationId = (): string => (
  globalThis.crypto?.randomUUID?.()
  ?? `voice-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 14)}`
);

const settleVoiceSession = async (
  session: VoiceRecordingSession,
  retryAnchorMs?: number,
): Promise<void> => {
  const startedAt = Date.now();
  try {
    session.finalizedSegmentCount = session.segments.filter((segment) => segment.blob).length;
    const result = await (async () => {
      try {
        const { finalizeVoiceDictation } = await loadVoiceRuntime();
        return await finalizeVoiceDictation(session.segments, {
          dictationId: session.dictationId,
          before: session.insertion.before,
          after: session.insertion.after,
        }, {
          signal: session.abortController.signal,
          context: session.context,
          origin: session.origin,
          fallbackOwnerKey: session.fallbackOwnerKey,
          retryUntil: (retryAnchorMs ?? session.stoppedAt ?? startedAt) + VOICE_SETTLE_RETRY_WINDOW_MS,
        });
      } finally {
        session.finalizedFailedSegmentCount = session.segments.filter(
          (segment) => segment.error,
        ).length;
      }
    })();
    if (session.abortController.signal.aborted) return;
    session.cleanupOutcome = result.cleanup;
    session.cleanupElapsedMs = Date.now() - startedAt;
    session.transcript = result.text;
    session.segments = [];
    session.error = undefined;
    session.status = 'ready';
    session.keeper?.transcribed(result.text);
  } catch (error) {
    session.cleanupElapsedMs = Date.now() - startedAt;
    session.transcript = undefined;
    session.error = error;
    session.status = 'failed';
    session.keeper?.pending();
  }
};

const runVoiceFinalization = async (session: VoiceRecordingSession): Promise<void> => {
  await Promise.all(session.segments.map((segment) => segment.task));
  if (session.abortController.signal.aborted) {
    deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
    return;
  }
  // A capture that broke midway keeps what it recorded until then: only one that recorded
  // nothing (or only silence) fails here.
  if (session.captureError !== undefined && !voiceSessionHasAudio(session)) {
    session.transcript = undefined;
    session.error = session.captureError;
    session.status = 'failed';
    return;
  }
  await settleVoiceSession(session);
  if (session.abortController.signal.aborted) {
    deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
  }
};

const finalizeVoiceSession = (session: VoiceRecordingSession): Promise<void> => {
  if (session.finalization) return session.finalization;
  session.status = 'transcribing';
  session.finalization = runVoiceFinalization(session);
  return session.finalization;
};

// Sends the kept audio again, through whichever path works now: finalization sends the segments
// that have no receipt yet, then the last one.
const retryStoredVoiceSession = (session: VoiceRecordingSession): Promise<void> => {
  if (!canRetryVoiceSession(session)) return Promise.resolve();
  session.retryCount += 1;
  session.status = 'transcribing';
  session.error = undefined;
  const retryPressedAt = Date.now();
  session.finalization = (async () => {
    if (session.abortController.signal.aborted) {
      deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
      return;
    }
    await settleVoiceSession(session, retryPressedAt);
    if (session.abortController.signal.aborted) {
      deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
    }
  })();
  return session.finalization;
};

/** A take with nothing to transcribe: a microphone that delivered no sound, or one the system
 *  held, is said so; only a take that heard silence is "no speech". */
const emptyVoiceTranslationKey = (session: VoiceRecordingSession): TranslationKey => {
  const delivered = session.captureClass?.();
  if (delivered === 'no_frames') return 'chat.compose.voiceNoSound';
  if (delivered === 'muted') return 'chat.compose.voiceMicBusy';
  return 'chat.compose.voiceEmpty';
};

const voiceErrorTranslationKey = (session: VoiceRecordingSession): TranslationKey => {
  const { error } = session;
  if (voiceSessionVoicedEmpty(session)) return 'chat.compose.voiceEmptyKept';
  if (!(error instanceof VoiceTranscriptionError)) return 'chat.compose.voiceFailed';
  if (error.code === 'too_large') return 'chat.compose.voiceTooLarge';
  if (error.code === 'timeout') return 'chat.compose.voiceTimedOut';
  if (error.code === 'unavailable') return 'chat.compose.voiceUnavailable';
  if (error.code === 'empty') return emptyVoiceTranslationKey(session);
  return 'chat.compose.voiceFailed';
};

const voiceTelemetryOutcome = (error: unknown): VoiceTelemetryOutcome =>
  error instanceof VoiceTranscriptionError ? error.code : 'failed';

/** Whether the session recorded audio worth transcribing: some segment, and not a capture
 *  whose graph never rendered a frame (silence). */
function voiceSessionHasAudio(session: VoiceRecordingSession): boolean {
  if (session.captureError instanceof VoiceTranscriptionError && session.captureError.code === 'empty') {
    return false;
  }
  return session.segments.some((segment) => segment.blob !== null);
}

/** Whether the empty transcript of this session is a recognition that failed: the microphone
 *  heard sound loud enough for speech. */
/** The take may hold speech: a moment loud enough for it, or audio whose sound was never judged. */
const voiceSessionMayHoldSpeech = (session: VoiceRecordingSession): boolean => (
  session.activity.voiced() || session.unjudgedAudio === true
);

const voiceSessionVoicedEmpty = (session: VoiceRecordingSession): boolean => (
  session.error instanceof VoiceTranscriptionError
  && session.error.code === 'empty'
  && voiceSessionMayHoldSpeech(session)
);

// A take keeps its audio and can be sent again unless there is nothing to send: no audio, or an
// empty transcript of a take that was silent, or the reader has changed.
function canRetryVoiceSession(session: VoiceRecordingSession): boolean {
  if (!voiceSessionBelongsToCurrentReader(session)) return false;
  if (!voiceSessionHasAudio(session)) return false;
  return !(
    session.error instanceof VoiceTranscriptionError
    && session.error.code === 'empty'
    && !voiceSessionMayHoldSpeech(session)
  );
}

const voiceTimingFields = (session: VoiceRecordingSession) => {
  const pressAnchor = session.pressedAt ?? session.startedAt;
  const firstPreviewMs = session.realtimeFirstPreviewAt == null || pressAnchor == null
    ? undefined
    : Math.max(0, Math.round(session.realtimeFirstPreviewAt - pressAnchor));
  // Temporary 2-week bridge (remove after 2027-01-16) preserving the prior tap algorithm
  // (first preview frame including empty frames, measured from post-pipeline `startedAt`).
  const legacyFirstPreviewMs = session.realtimeFirstAnyPreviewAt == null || session.startedAt == null
    ? undefined
    : Math.max(0, Math.round(session.realtimeFirstAnyPreviewAt - session.startedAt));
  const speechAt = session.recorderFallback ? undefined : session.activity.firstSpeechAt();
  const firstSpeechMs = speechAt == null || pressAnchor == null
    ? undefined
    : Math.max(0, Math.round(speechAt - pressAnchor));
  return {
    ...(firstPreviewMs !== undefined ? { firstPreviewMs } : {}),
    ...(legacyFirstPreviewMs !== undefined ? { legacyFirstPreviewMs } : {}),
    ...(firstSpeechMs !== undefined ? { firstSpeechMs } : {}),
  };
};

const realtimeTimingFields = (session: VoiceRecordingSession) => {
  const timings = session.realtime?.timings?.();
  if (!timings) return {};
  if (session.realtimeState === 'finalized') return timings;
  const { asrFinishMs: _asrFinishMs, cleanupMs: _cleanupMs, ...handshakeTimings } = timings;
  return handshakeTimings;
};

const reportVoiceFinalization = (
  session: VoiceRecordingSession,
  outcome: VoiceTelemetryOutcome,
): void => {
  const attemptCount = session.retryCount + 1;
  if (session.reportedAttemptCount === attemptCount) return;
  emitVoiceTelemetry({
    event: 'dictation_finalized',
    outcome,
    dictationId: session.dictationId,
    providerStage: 'finalization',
    attemptCount,
    segmentCount: session.finalizedSegmentCount ?? session.segments.length,
    failedSegmentCount: (
      session.finalizedFailedSegmentCount
      ?? session.segments.filter((segment) => segment.error).length
    ),
    elapsedMs: session.cleanupElapsedMs,
    backlogAtStop: session.backlogAtStop,
    totalDurationMs: session.stoppedAt == null || session.startedAt == null
      ? undefined
      : session.stoppedAt - session.startedAt,
    realtime: session.realtimeState !== undefined,
    ...voiceTimingFields(session),
    stopToFinalMs: session.realtimeFinalAt == null || session.stoppedAt == null
      ? undefined
      : session.realtimeFinalAt - session.stoppedAt,
    ...realtimeTimingFields(session),
    retry: session.retryCount > 0,
  });
  session.reportedAttemptCount = attemptCount;
};

const reportVoiceInsertion = (session: VoiceRecordingSession): void => {
  const attemptCount = session.retryCount + 1;
  if (session.reportedInsertionAttemptCount === attemptCount) return;
  emitVoiceTelemetry({
    event: 'dictation_inserted',
    outcome: 'success',
    dictationId: session.dictationId,
    providerStage: 'finalization',
    attemptCount,
    segmentCount: session.finalizedSegmentCount ?? session.segments.length,
    backlogAtStop: session.backlogAtStop,
    totalDurationMs: session.stoppedAt == null || session.startedAt == null
      ? undefined
      : session.stoppedAt - session.startedAt,
    realtime: session.realtimeState !== undefined,
    ...voiceTimingFields(session),
    stopToFinalMs: session.realtimeFinalAt == null || session.stoppedAt == null
      ? undefined
      : session.realtimeFinalAt - session.stoppedAt,
    ...realtimeTimingFields(session),
    stopToInsertionMs: session.stoppedAt == null
      ? undefined
      : Date.now() - session.stoppedAt,
    retry: session.retryCount > 0,
  });
  session.reportedInsertionAttemptCount = attemptCount;
};

const formatRecordingDuration = (seconds: number): string => {
  const minutes = Math.floor(seconds / 60);
  return `${minutes}:${String(seconds % 60).padStart(2, '0')}`;
};

/** Status line shown above the composer during tap-to-dictate / ⌥Z once sent speech goes
 *  without a live preview echo; never written into the draft. */
export function VoiceWeakConnectionBanner({ className }: { className?: string }) {
  const { t } = useTranslation();
  return (
    <div
      className={cn('flex items-center gap-1.5 px-2 text-xs text-muted', className)}
      role="status"
      data-voice-weak-connection
    >
      <CloudOff className="size-3.5 shrink-0" />
      {t('voice.weakConnection')}
    </div>
  );
}

export interface ComposerProps {
  /** Fired with the trimmed text (+ ready attachments) when the user sends.
   *  Return (or resolve to) ``false`` to signal the send couldn't start, so the
   *  box keeps the text + attachments. ``'kept'``: it did not go either, and the
   *  caller gives it back itself, under the message begun since. */
  onSend: (
    text: string,
    attachments?: ComposerAttachment[],
    references?: MentionReference[],
    /** Set on spoken messages (``{ input: 'voice' }`` plus optional ``held_revision`` when supplied). */
    metadata?: Record<string, unknown>,
  ) => boolean | 'kept' | void | Promise<boolean | 'kept' | void>;
  /** A turn is running: the box says so, and a message may wait for it. Ignored while
   *  ``disabled`` (see the ``busyControls`` note in the body). */
  busy?: boolean;
  /** Seed the box once from a saved draft (chat sessions). */
  initialDraft?: string | null;
  /** Persist draft changes (chat sessions). */
  onDraftChange?: (text: string) => void;
  /** Idle placeholder override; while busy the chat "working" placeholder wins —
   *  except while ``disabled``, where this override always wins so the caller's
   *  reason (e.g. "archived, read-only") is what the user reads. */
  placeholder?: string;
  /** The "working" placeholder override (a Bot's conversation names the Bot). */
  busyPlaceholder?: string;
  /** The idle placeholder where a hold would record, when the caller overrides
   *  ``placeholder`` (it names the gesture: "…, or hold to talk"). */
  holdPlaceholder?: string;
  /** Who a message spoken by holding the composer goes to, for its card: a Bot
   *  (its name and avatar) or a Session (``title``). */
  voiceTarget?: VoiceTarget;
  /** A message sent while busy reaches the running Turn at once instead of
   *  waiting for it (a Bot's conversation, docs/plans/bots.md D4): the button
   *  then says Send, without the "later" badge. */
  busySendsNow?: boolean;
  /** Disable sending (e.g. while the caller creates a session + navigates).
   *  Also suppresses every live-turn control — see ``busyControls``. */
  disabled?: boolean;
  /** Keep a retained draft editable while an uncertain send is inspected. */
  sendDisabled?: boolean;
  /** The page draws a spoken message that is on its way to the server now. */
  drawsSent?: boolean;
  /** Override the row container — e.g. a narrower max-width on the home canvas. */
  className?: string;
  /** ``inline`` (default): one row — Attach and Voice, the input, Send.
   *  ``stacked``: the input takes the whole first row; the action row below keeps
   *  Attach on the left and ``actions``, Voice and Send on the right, so the text
   *  gets the full width and no control moves as it grows. */
  layout?: 'inline' | 'stacked';
  /** Caller-owned controls for the stacked action row, placed just before Voice
   *  (the chat's Agent/model picker). Ignored by the inline layout. */
  actions?: React.ReactNode;
  /** Upload + retained voice scope for an existing chat session. */
  sessionId?: string;
  /** Home drafts stage local files and transcribe voice without a server session. */
  stageMedia?: boolean;
  /** Observe live attachment list changes (e.g. keeping a pending topic alive while files are staged). */
  onAttachmentsChange?: (attachments: ComposerAttachment[]) => void;
  /** Declarative signal of whether the composer currently holds any unsent text, attachment, or voice capture. */
  onUnsentContentChange?: (hasUnsent: boolean) => void;
  /** What stands above the box and goes with the message: the quote he chose. */
  above?: React.ReactNode;
  /** Focus the textarea on mount (desktop only — skipped on touch devices so it
   *  never pops the on-screen keyboard). The chat composer remounts per session,
   *  so this also covers opening / switching sessions. */
  autoFocus?: boolean;
  /** When BOTH are provided, the input upgrades to the rich mention editor:
   *  `@` autocompletes enabled Agents, `#` autocompletes Sessions. Leaving them
   *  unset keeps the plain textarea (e.g. the Workbench home). */
  onSearchAgents?: (query: string) => Promise<MentionSearchResult[]>;
  onSearchSessions?: (query: string) => Promise<SessionSearchResult[]>;
  /** The conversation this composer writes into (its Agent's latest reply, the user's previous
   *  message), read when a dictation starts (a tap, ⌥Z, or a hold) and sent to recognition.
   *  Surfaces without a conversation leave it unset. */
  readVoiceContext?: () => VoiceContextSource;
  /** The Bot message revisions this surface holds right now, as metadata of a send: read at the press for
   *  hold-to-talk and at the Send tap for a kept voice take. Surfaces showing no messages
   *  (such as the main-Bot home) leave it unset. */
  readHeldRevisions?: () => Record<string, unknown> | null;
  /** Fires once the underlying input (MentionEditor or plain textarea) is mounted and ready to
   *  take over a carried keyboard. */
  onInputReady?: () => void;
}

/** A message given back to the composer: what it held when it was sent. */
export type UnsentSubmission = { text: string; attachments: readonly SessionDraftAttachment[] };

export interface ComposerHandle {
  /** Stage + upload files from outside the composer — e.g. a chat-page-wide
   *  drag-and-drop that drops onto the transcript rather than the input row. */
  addFiles: (files: File[]) => void;
  /** `addFiles` for a caller that must know whether the composer took the
   *  files: false while it refuses them (disabled, a send in flight, voice
   *  capture owns the draft, no session). Upload failures still toast. */
  stageFiles: (files: File[], surface?: 'ask_vibey') => boolean;
  /** Insert a `#<session>` reference chip at the cursor (e.g. "reference this
   *  session" from the sidebar). No-op when the mention editor isn't active
   *  (the plain-textarea home composer). */
  insertSessionReference: (sessionId: string, title?: string | null) => void;
  /** Append text to the end of the composer (e.g. a quoted chat selection),
   *  with a separating space when the composer is non-empty. No-op when the
   *  mention editor isn't active (the plain-textarea home composer). */
  appendText: (text: string) => void;
  /** Put text at the cursor, as if he had typed it, with a space where two words
   *  would run together; words he has selected stay. The text that stood before it,
   *  or null, changing nothing, while voice capture owns the draft or without the
   *  mention editor (the plain-textarea home composer). */
  insertText: (text: string) => { before: string; after: string } | null;
  /** Append text on its own line after whatever is already there (typed text
   *  and staged attachments stay), then focus with the caret at the end. It
   *  never sends. False while voice capture owns the draft. */
  appendLine: (text: string, surface?: 'ask_vibey') => boolean;
  /** `appendLine` for a sentence the page offers him to send (the Show Page
   *  entry): when any line of the draft already is that sentence it is not added
   *  again, only focused with the caret at the end. It never sends. False, changing
   *  nothing, while the box is disabled, sending, or voice capture owns it. */
  stageLine: (text: string) => boolean;
  /** Replace the whole draft from outside and focus the input with the caret at
   *  the end — the home's suggestion cards seed a starting task the user then
   *  edits. It never sends, and refuses while voice capture owns the draft. */
  setDraft: (text: string) => void;
  /** Put back a message whose send was never answered (the page that sent it
   *  closed first): its text and attachments return to the box as a refused
   *  send's do, without focus. Text the box holds stays, and the message follows
   *  it on a new paragraph. False, changing nothing, while the box is disabled,
   *  sending, or voice capture owns the draft. */
  restoreUnsent: (unsent: UnsentSubmission) => boolean;
  /** Whether ``restoreUnsent`` would take a message now. */
  canRestoreUnsent: () => boolean;
  /** Take a restored message back out of the box once the conversation shows
   *  it after all, only while the box holds exactly it. True when it emptied. */
  withdrawUnsent: (unsent: UnsentSubmission) => boolean;
  /** Handle the Chat page's configured voice chord. Starting may be gated by
   *  the page, while an active recording can always be completed. */
  handleVoiceShortcut: (event: KeyboardEvent, allowStart: boolean) => boolean;
  /** Return keyboard focus to the composer input (plain textarea or rich editor). */
  focusInput: () => void;
  /** True once the underlying textarea or rich mention editor has mounted. */
  isInputReady: () => boolean;
  /** Take over text buffered by the keyboard carrier across a new-topic transition, focusing the
   *  input with the caret behind it. */
  receiveCarriedText: (text: string) => void;
  /** What stands in the box now. */
  readText: () => string;
  /** True when the user has typed text, staged attachments, voice capture, or an in-flight send. */
  hasUnsentContent: () => boolean;
}

/** A press on one of the box's controls is that control's, never a hold. */
const isInteractiveTarget = (target: EventTarget | null): boolean => (
  target instanceof Element
  && Boolean(target.closest('button, a, input, select, label, [role="button"], [role="menuitem"], [role="option"], [data-mention-picker]'))
);

const isEditableTarget = (target: EventTarget | null): boolean => (
  target instanceof HTMLTextAreaElement || (target instanceof HTMLElement && target.isContentEditable)
);

/** Keep focus on the editor/textarea while pressing a composer action button so
 *  the press does not blur the input and collapse HomeLayout before click lands.
 *  Handled on mousedown (not pointerdown/touchstart): canceling pointerdown on
 *  touch suppresses WebKit's synthesized click, whereas mousedown.preventDefault()
 *  blocks focus transfer without blocking tap activation. */
const keepInputFocusOnMouseDown = (event: React.MouseEvent<HTMLButtonElement>) => {
  if (event.button === 0 && !event.currentTarget.disabled) event.preventDefault();
};

// The chat-style input row: an auto-growing textarea + a Send/Stop icon button,
// plus (when ``sessionId`` is set) attachment upload and voice input on the left.
// Shared by the chat view (ChatPage) and the Workbench home so both use one input
// component instead of each hand-rolling its own. Owns its draft value; callers
// react via onSend / onDraftChange. ui/design: chat/composer/draft.
export const Composer = memo(forwardRef<ComposerHandle, ComposerProps>(function Composer({
  onSend,
  busy = false,
  initialDraft = null,
  onDraftChange,
  placeholder,
  busyPlaceholder,
  holdPlaceholder,
  voiceTarget,
  busySendsNow = false,
  disabled = false,
  sendDisabled = false,
  drawsSent = false,
  className,
  layout = 'inline',
  actions,
  sessionId,
  stageMedia = false,
  onAttachmentsChange,
  onUnsentContentChange,
  above,
  autoFocus = false,
  onSearchAgents,
  onSearchSessions,
  readVoiceContext,
  readHeldRevisions,
  onInputReady,
}, ref) {
  const { t } = useTranslation();
  const { voiceInput: voiceInputShortcut } = useActionShortcuts();
  const voiceShortcutLabel = useActionShortcutLabel(voiceInputShortcut);
  const voiceShortcutHint = t('chat.compose.voiceShortcutHint', { shortcut: voiceShortcutLabel });
  const { showToast } = useToast();
  const [value, setValue] = useState('');
  const [homeVoiceKey] = useState(() => `draft:${newLocalId()}`);
  const prevSessionIdRef = useRef<string | undefined>(sessionId);
  const migratedVoiceKeyRef = useRef<string | null>(null);
  const voiceKey = sessionId ?? (stageMedia ? homeVoiceKey : undefined);
  const currentVoiceKey = useRef(voiceKey);
  useEffect(() => { currentVoiceKey.current = voiceKey; }, [voiceKey]);
  // Where a take spoken here is kept until its words land (lib/voiceTakeStore): this Session, or
  // the Home draft, which a reload starts afresh under a new key but the same place.
  const voiceKeepTarget = sessionId ?? (stageMedia ? 'home' : null);
  const stagedUrlsRef = useRef(new Set<string>());
  // The mention editor (Lexical) OWNS its text, so we don't mirror every
  // keystroke into ``value`` there — a fast third-party IME (e.g. a voice
  // keyboard like Typeless) inserts text in bursts, and re-rendering on each
  // burst can interrupt its in-progress insertion and truncate the input. For
  // that path we keep the live text in ``valueRef`` and track only whether the
  // box is non-empty (``hasText``) for the Send button; ``value`` still backs the
  // plain-textarea (home) path. See onChange below.
  //
  // The mention editor seeds itself with the saved draft when it mounts, and the
  // change event for that seed may never come: Lexical's OnChangePlugin drops
  // the editor's first committed update, which a browser commits together with
  // the editor's initial state. So that text starts here, as the editor's does,
  // and a restored draft can be sent (or queued) without being edited first.
  const useMentions = Boolean(onSearchAgents && onSearchSessions);
  const [hasText, setHasText] = useState(() => useMentions && Boolean(initialDraft?.trim()));
  const composerRootRef = useRef<HTMLDivElement | null>(null);
  const standbySurfaceRef = useRef<{ nudge: () => void; release: () => void } | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const valueRef = useRef(useMentions ? initialDraft ?? '' : '');
  // The saved draft the box was last seeded with, and whether the user has
  // edited it since it mounted. A later ``initialDraft`` (the saved draft read
  // again, e.g. when a chat painted from its snapshot gets its bootstrap)
  // replaces an untouched draft as a seed; it never overwrites the user's input.
  const seededDraftRef = useRef<string | null>(initialDraft);
  const draftEditedRef = useRef(false);
  // Blocks a same-tick double-submit before the optimistic clear re-renders.
  const pendingRef = useRef(false);
  // Tracks voice sends that are in flight or queued behind an earlier voice send: lets a follow-up
  // plain voice hold begin immediately, while still blocking typed and kept-voice sends from
  // jumping ahead or colliding on pending-topic creation.
  const voiceSendsInFlightRef = useRef(0);
  const [voiceSendsInFlight, setVoiceSendsInFlight] = useState(0);
  // The origin belongs to this draft, never to the Session or future messages.
  const inputSurfaceRef = useRef<DraftInputSurface>(readDraftInputSurface(sessionId));
  useEffect(() => {
    inputSurfaceRef.current = readDraftInputSurface(sessionId);
  }, [sessionId]);
  const setInputSurface = (surface: DraftInputSurface) => {
    inputSurfaceRef.current = surface;
    writeDraftInputSurface(sessionId, surface);
  };
  // Set by setDraft; consumed by the layout effect that focuses after the seeded
  // text has rendered.
  const seedFocusRef = useRef(false);
  const revealComposerAboveKeyboard = useKeepComposerAboveKeyboard(composerRootRef);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const attachmentFilesRef = useRef(new Map<string, File>());
  const [attachments, setAttachments] = useState<ComposerAttachment[]>(() => (
    sessionId
      ? sessionDraftAttachmentsCache.read(sessionId).map((attachment): ComposerAttachment => ({
        ...attachment,
        localId: newLocalId(),
        status: 'ready',
      }))
      : []
  ));
  const attachmentsHydratedRef = useRef(true);
  // Voice starts from the last known ``/api/asr/status`` answer for this reader
  // (lib/voiceAvailability), so the control is in place from the first frame;
  // the live read below then decides. Once shown, the control keeps its place
  // for this mount: a live "unavailable" disables it instead of removing it, so
  // nothing around it moves.
  const [asrAvailable, setAsrAvailable] = useState(() => (
    (Boolean(sessionId) || stageMedia) && knownVoiceStatus()?.available === true
  ));
  const [voiceSlotHeld, setVoiceSlotHeld] = useState(asrAvailable);
  const [asrMaxFileBytes, setAsrMaxFileBytes] = useState<number | null>(() => knownVoiceStatus()?.maxFileBytes ?? null);
  const [recordingStarting, setRecordingStarting] = useState(false);
  const [recording, setRecording] = useState(false);
  const [restoringRecording, setRestoringRecording] = useState(() => (
    voiceKey != null && voiceSessionLocksDraft(voiceSessionsById.get(voiceKey))
  ));
  const [recordingSeconds, setRecordingSeconds] = useState(0);
  const [realtimeAnnouncement, setRealtimeAnnouncement] = useState('');
  const [transcribing, setTranscribing] = useState(false);
  const [voiceWeakConnection, setVoiceWeakConnection] = useState(false);
  const [voiceRetainedSession, setVoiceRetainedSession] = useState<VoiceRecordingSession | null>(null);
  const transcribingRef = useRef(false);
  const recorderRef = useRef<VoiceRecordingPipeline | null>(null);
  const voiceCaptureClaimRef = useRef<VoiceCaptureClaim | null>(null);
  const recordingSessionRef = useRef<VoiceRecordingSession | null>(null);
  const recordingStartRef = useRef(false);
  const pendingVoicePressRef = useRef<{ insertion: VoiceInsertionSnapshot; pressedAt: number } | null>(null);
  const focusNextVoiceControlRef = useRef(false);
  const voiceEditorFocusReturnRef = useRef<{
    target: HTMLElement;
    previousFocus: Element | null;
  } | null>(null);
  const voiceTextareaCaretRef = useRef<{ start: number; end: number } | null>(null);
  const finishVoiceControlRef = useRef<HTMLButtonElement | null>(null);
  const recordingTickerRef = useRef<ReturnType<typeof setInterval> | null>(null);
  const unmountedRef = useRef(false);
  const disabledRef = useRef(disabled);
  const onInputReadyRef = useLatestRef(onInputReady);

  const mediaEnabled = Boolean(sessionId) || stageMedia;
  const voiceDraftReadOnly = recordingStarting || recording || restoringRecording || transcribing;

  useLayoutEffect(() => {
    disabledRef.current = disabled;
  }, [disabled]);

  const clearRecordingTimers = useCallback(() => {
    if (recordingTickerRef.current != null) clearInterval(recordingTickerRef.current);
    recordingTickerRef.current = null;
  }, []);

  // Mentions upgrade the plain textarea to a Lexical editor (chat composer only,
  // gated on the caller wiring both search sources). The editor owns the rich
  // content; ``valueRef`` holds its live serialized marker text for the
  // send/draft path (``hasText`` gates the Send button) and ``referencesRef``
  // holds the resolved sidecar for the send payload.
  const mentionRef = useRef<MentionEditorHandle | null>(null);
  const referencesRef = useRef<MentionReference[]>([]);

  useEffect(() => {
    // The mention editor seeds itself from ``initialText`` on mount; the
    // textarea path, and every later saved draft, seed here.
    if (initialDraft == null) return;
    const mountSeed = useMentions && seededDraftRef.current === initialDraft;
    seededDraftRef.current = initialDraft;
    if (mountSeed || draftEditedRef.current || initialDraft === valueRef.current) return;
    // Voice capture owns the draft while it runs.
    if (
      recordingStartRef.current
      || recordingSessionRef.current !== null
      || transcribingRef.current
      || (voiceKey != null && voiceSessionLocksDraft(voiceSessionsById.get(voiceKey)))
    ) return;
    valueRef.current = initialDraft;
    setHasText(initialDraft.trim().length > 0);
    if (useMentions) mentionRef.current?.seedText(initialDraft);
    else setValue(initialDraft);
  }, [initialDraft, useMentions, voiceKey]);

  // Keep a ref of the latest value so the async voice-fill can append without a
  // stale closure. The mention path keeps ``valueRef`` current itself (in
  // onChange), since it doesn't drive ``value`` — so don't clobber it here.
  useEffect(() => {
    if (useMentions) return;
    valueRef.current = value;
  }, [value, useMentions]);

  // Auto-grow the textarea with its content. ``min-h-9`` floors it at the 36px
  // send-button height so a single line sits vertically centered against the
  // button; ``max-h-40`` (160px) caps it, after which it scrolls.
  useEffect(() => {
    const el = textareaRef.current;
    if (!el) return;
    el.style.height = 'auto';
    el.style.height = `${Math.min(el.scrollHeight, 160)}px`;
  }, [value]);

  // Desktop only: focus the textarea on mount so opening a chat (and — via the
  // per-session remount — switching sessions) lands the cursor in the input.
  // Skipped on touch devices so it never pops the on-screen keyboard, and while a
  // keyboard carrier stands (so the carrier owns the focus transfer and preserves IME).
  useEffect(() => {
    if (useMentions) return;
    if (autoFocus && !isTouchCapableDevice() && !isKeyboardCarried()) {
      textareaRef.current?.focus();
    }
    onInputReadyRef.current?.();
  }, [autoFocus, onInputReadyRef, useMentions]);

  // The mic button only appears when transcription is wired up (Vibe Cloud
  // paired + enabled), so it never dead-ends on click.
  useEffect(() => {
    if (!mediaEnabled) return;
    // Prepare the AudioWorklet while the Chat page is idle. No microphone is
    // opened here; this only removes worklet compilation from the first word.
    // Not in the iOS App, which records every take itself: an audio context of the page's
    // there shares the App's audio session, and made the next take's microphone open a second late.
    // Whether it does is known with the status below (the instance can turn it off).
    if (!hasNativeVoiceCapture()) {
      const loadedRuntime = getLoadedVoiceRuntime();
      if (loadedRuntime) void loadedRuntime.prewarmVoiceCapture().catch(() => undefined);
      else void loadVoiceRuntime().then((rt) => rt.prewarmVoiceCapture()).catch(() => undefined);
    }
    let alive = true;
    const statusRead = beginVoiceStatusRead();
    const consentRead = beginVoiceConsentRead();
    apiFetch('/api/asr/status')
      .then((res) => (res.ok ? res.json() : null))
      .then((data) => {
        // A failed read says nothing about availability: keep what is known.
        if (!alive || !data) return;
        const available = Boolean(data.available);
        const maxFileBytes = typeof data?.max_file_bytes === 'number'
          && Number.isFinite(data.max_file_bytes)
          && data.max_file_bytes > 0
          ? Math.floor(data.max_file_bytes)
          : null;
        setAsrAvailable(available);
        if (available) setVoiceSlotHeld(true);
        setAsrMaxFileBytes(maxFileBytes);
        statusRead.remember({ available, maxFileBytes });
        noteVoiceStatus(data, consentRead);
        // In the App with its own recording turned off, tap takes are the page's again.
        if (hasNativeVoiceCapture() && !appRecordsEveryTake()) {
          const loadedRuntime = getLoadedVoiceRuntime();
          if (loadedRuntime) void loadedRuntime.prewarmVoiceCapture().catch(() => undefined);
          else void loadVoiceRuntime().then((rt) => rt.prewarmVoiceCapture()).catch(() => undefined);
        }
        // Prewarm the cloud token so the first recording uploads straight to
        // avibe.bot with no mint latency (no-op when the cloud is unavailable).
        // The instance mints none before this account allowed voice input.
        if (available && voiceConsentForPress() === 'granted') primeCloudToken();
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, [mediaEnabled]);

  // Keep one idle realtime voice standby socket warm while a recent voice user is on a
  // foreground chat page; closes on leave, background, or 85 s idle (no auto-renew).
  // Loaded dynamically on first mount (zero bytes on chat first load) and used synchronously
  // once cached so chat-to-chat remounts never race the departing Composer's leave timer.
  useEffect(() => {
    if (!asrAvailable) return;
    let cancelled = false;
    let handle: { nudge: () => void; release: () => void } | null = null;
    const loaded = getLoadedVoiceRealtimeStandby();
    if (loaded) {
      handle = loaded.retainVoiceRealtimeStandbySurface();
      standbySurfaceRef.current = handle;
    } else {
      void loadVoiceRealtimeStandby().then((mod) => {
        if (cancelled) return;
        handle = mod.retainVoiceRealtimeStandbySurface();
        standbySurfaceRef.current = handle;
      }).catch(() => undefined);
    }
    return () => {
      cancelled = true;
      if (standbySurfaceRef.current === handle) standbySurfaceRef.current = null;
      handle?.release();
    };
  }, [asrAvailable]);

  // Finish capture + suppress post-unmount setState if the composer unmounts.
  // Chat navigation is not a discard action: the session-keyed batch continues
  // finalizing and is restored when the user returns.
  useEffect(() => {
    // Reset on setup (StrictMode runs cleanup→setup twice on mount, so a stale
    // ``true`` from the first cleanup would otherwise wedge voice input).
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      if (recordingSessionRef.current) {
        recordingSessionRef.current.previewInsertion = undefined;
      }
      try {
        if (recordingStartRef.current) {
          recordingSessionRef.current?.abortController.abort();
          recorderRef.current?.abort();
        } else {
          recorderRef.current?.finish();
        }
      } catch {
        /* already stopped */
      }
      // Stop the weak-connection liveness timer without aborting an active recording:
      // `recorderRef.current.finish()` above flushes and finalizes the take on navigation.
      recordingSessionRef.current?.liveness?.stop();
      voiceCaptureClaimRef.current?.release();
      voiceCaptureClaimRef.current = null;
      clearRecordingTimers();
    };
  }, [clearRecordingTimers]);

  // Restore only durable ready chips when the session changes. In-flight uploads
  // intentionally stay in this mount's state and disappear on navigation.
  // When a pending topic adopts its real sessionId on the same mounted Composer
  // Upload one already-staged file, then flip its chip to ready or retryable.
  // ``sid`` is threaded in so the fan-out below stays typed after the guard.
  const uploadOne = useCallback(async (file: File, localId: string, sid: string) => {
    try {
      const json = await uploadWorkbenchAttachment(sid, file, localId);
      if (attachmentFilesRef.current.get(localId) !== file) return;
      attachmentFilesRef.current.delete(localId);
      setAttachments((cur) =>
        cur.map((a) =>
          a.localId === localId
            ? {
                ...a,
                token: json.token,
                url: json.url,
                mime: json.mime || a.mime,
                size: json.size ?? a.size,
                kind: json.kind || a.kind,
                width: typeof json.width === 'number' ? json.width : undefined,
                height: typeof json.height === 'number' ? json.height : undefined,
                status: 'ready',
                retryable: undefined,
              }
            : a,
        ),
      );
    } catch (error) {
      if (attachmentFilesRef.current.get(localId) !== file) return;
      const retryable = isWorkbenchUploadRetryable(error);
      if (!retryable) attachmentFilesRef.current.delete(localId);
      setAttachments((cur) => cur.map((a) => (
        a.localId === localId ? { ...a, status: 'error', retryable } : a
      )));
      showToast(t(workbenchUploadErrorTranslationKey(error)), 'error');
    }
  }, [showToast, t]);
  const uploadOneRef = useLatestRef(uploadOne);

  const onDraftChangeRef = useLatestRef(onDraftChange);
  const onSendRef = useLatestRef(onSend);
  const attachmentsRef = useLatestRef(attachments);
  // Reset attachments on navigation; when adopting a newly created topic from pending
  // (undefined -> realId), promote in-memory staged attachments into the normal upload-and-cache
  // lifecycle so files added before adoption survive navigation just like files added afterward.
  // Split from voiceKey restoration so finishing a voice take (voiceKey: homeVoiceKey -> realId)
  // never resets staged attachments while sessionId stays on the same adopted chat.
  useEffect(() => {
    const prevSessionId = prevSessionIdRef.current;
    prevSessionIdRef.current = sessionId;
    const adoptedFromPending = prevSessionId === undefined && sessionId !== undefined;
    attachmentsHydratedRef.current = false;
    if (!adoptedFromPending) {
      attachmentFilesRef.current.clear();
    }
    const restored = sessionId
      ? sessionDraftAttachmentsCache.read(sessionId).map((attachment): ComposerAttachment => ({
        ...attachment,
        localId: newLocalId(),
        status: 'ready',
      }))
      : [];
    if (adoptedFromPending) {
      const liveVoice = getOwnedVoiceSession(homeVoiceKey);
      if (liveVoice) {
        voiceSessionsById.delete(homeVoiceKey);
        liveVoice.sessionId = sessionId;
        liveVoice.keeper?.retarget(sessionId);
        voiceSessionsById.set(sessionId, liveVoice);
        currentVoiceKey.current = sessionId;
        migratedVoiceKeyRef.current = sessionId;
      } else if (recordingSessionRef.current?.sessionId === homeVoiceKey) {
        // Capture startup (mic permission / pipeline.start()) spanned adoption: retarget now so
        // registration, keeper durability, and error/stop handlers bind to the adopted session.
        recordingSessionRef.current.sessionId = sessionId;
        recordingSessionRef.current.keeper?.retarget(sessionId);
        currentVoiceKey.current = sessionId;
        migratedVoiceKeyRef.current = sessionId;
      }
      const pendingStaged = attachmentsRef.current.filter(
        (item): item is ComposerAttachment & { file: File } => item.status === 'staged' && Boolean(item.file),
      );
      const stagedIds = new Set(pendingStaged.map((item) => item.localId));
      for (const item of pendingStaged) {
        attachmentFilesRef.current.set(item.localId, item.file);
      }
      setAttachments((cur) => {
        const kept = cur
          .filter((item) => item.status === 'staged' || item.status === 'uploading')
          .map((item) => (
            stagedIds.has(item.localId)
              ? { ...item, status: 'uploading' as const, file: undefined }
              : item
          ));
        return kept.length > 0 ? [...restored, ...kept] : restored;
      });
      if (pendingStaged.length > 0) {
        const queue = pendingStaged.map(({ file, localId }) => ({ file, localId }));
        const worker = async () => {
          let next = queue.shift();
          while (next) {
            await uploadOneRef.current(next.file, next.localId, sessionId);
            next = queue.shift();
          }
        };
        void Promise.all(Array.from({ length: Math.min(UPLOAD_CONCURRENCY, queue.length) }, worker));
      }
    } else {
      setAttachments(restored);
    }
    attachmentsHydratedRef.current = true;
  }, [attachmentsRef, homeVoiceKey, sessionId, uploadOneRef]);

  useEffect(() => {
    setRealtimeAnnouncement('');
    if (voiceKey && migratedVoiceKeyRef.current === voiceKey) {
      migratedVoiceKeyRef.current = null;
      return;
    }
    setVoiceRetainedSession(null);
    setRestoringRecording(
      voiceKey != null && voiceSessionLocksDraft(voiceSessionsById.get(voiceKey)),
    );
  }, [voiceKey]);

  useEffect(() => {
    onAttachmentsChange?.(attachments);
  }, [attachments, onAttachmentsChange]);

  // Attachment persistence is independent from text draft CAS. It also covers
  // image-only/file-only drafts, where the text callback never fires.
  useEffect(() => {
    if (!sessionId || !attachmentsHydratedRef.current) return;
    sessionDraftAttachmentsCache.write(sessionId, readySessionDraftAttachments(attachments));
  }, [attachments, sessionId]);

  useEffect(() => () => {
    for (const url of stagedUrlsRef.current) URL.revokeObjectURL(url);
    // A home draft has no durable chat to restore into after a real departure.
    const voice = voiceSessionsById.get(homeVoiceKey);
    // Its audio stays on the device, for the Home composer's pending voice items.
    voice?.keeper?.release();
    voice?.abortController.abort();
    voiceSessionsById.delete(homeVoiceKey);
  }, [homeVoiceKey]);

  const removeAttachment = (localId: string) => {
    const url = attachments.find((attachment) => attachment.localId === localId)?.url;
    if (url && stagedUrlsRef.current.delete(url)) URL.revokeObjectURL(url);
    attachmentFilesRef.current.delete(localId);
    const next = attachments.filter((attachment) => attachment.localId !== localId);
    if (!next.length && !valueRef.current.trim()) setInputSurface(undefined);
    setAttachments(next);
    if (sessionId && !pendingRef.current) {
      sessionDraftAttachmentsCache.write(sessionId, readySessionDraftAttachments(next));
    }
  };

  const retryAttachment = (localId: string) => {
    if (!sessionId || disabledRef.current || voiceDraftReadOnly) return;
    const file = attachmentFilesRef.current.get(localId);
    if (!file) return;
    setAttachments((cur) => cur.map((a) => (
      a.localId === localId ? { ...a, status: 'uploading', retryable: undefined } : a
    )));
    void uploadOne(file, localId, sessionId);
  };

  // Upload a whole batch — multi-select from the picker or a chat-page drag-drop
  // (handed in via the imperative handle below). Stage every chip up front in one
  // update so the user sees the full batch at once, then upload with bounded
  // concurrency so a big drop of large files doesn't flood memory / the endpoint.
  const uploadFiles = async (files: File[]) => {
    if (!mediaEnabled || disabledRef.current || pendingRef.current || voiceDraftLocked()) return;
    if (stageMedia && !sessionId) {
      const staged: ComposerAttachment[] = [];
      for (const file of files) {
        if (!file.size || file.size > MAX_WORKBENCH_ATTACHMENT_BYTES) {
          showToast(t(file.size ? 'chat.compose.attachmentTooLarge' : 'chat.compose.attachmentEmpty'), 'error');
          continue;
        }
        const url = file.type.startsWith('image/') ? URL.createObjectURL(file) : '';
        if (url) stagedUrlsRef.current.add(url);
        staged.push({ localId: newLocalId(), file, token: '', name: file.name,
          mime: file.type || 'application/octet-stream', size: file.size,
          kind: file.type.startsWith('image/') ? 'image' : 'file', url, status: 'staged' });
      }
      setAttachments((cur) => [...cur, ...staged]);
      return;
    }
    if (!sessionId) return;
    const sid = sessionId;
    const staged = files.map((file) => ({ file, localId: newLocalId() }));
    for (const { file, localId } of staged) attachmentFilesRef.current.set(localId, file);
    setAttachments((cur) => [
      ...cur,
      ...staged.map(({ file, localId }) => ({
        localId,
        token: '',
        name: file.name,
        mime: file.type || 'application/octet-stream',
        size: file.size,
        kind: file.type.startsWith('image/') ? ('image' as const) : ('file' as const),
        url: '',
        status: 'uploading' as const,
      })),
    ]);
    const queue = [...staged];
    const worker = async () => {
      let item = queue.shift();
      while (item) {
        await uploadOne(item.file, item.localId, sid);
        item = queue.shift();
      }
    };
    await Promise.all(Array.from({ length: Math.min(UPLOAD_CONCURRENCY, queue.length) }, worker));
  };

  // Expose file staging so a chat-page-wide drop zone (ChatPage) can hand off
  // files dropped onto the transcript — the picker + chips still live here. No
  // deps array → always runs the latest uploadFiles closure for this session.
  const voiceDraftLocked = () => (
    recordingStartRef.current
    || recordingSessionRef.current !== null
    || transcribingRef.current
    || (
      voiceKey != null
      && voiceSessionLocksDraft(voiceSessionsById.get(voiceKey))
    )
  );
  const captureVoiceInsertion = useCallback((): VoiceInsertionSnapshot => {
    if (useMentions) {
      return mentionRef.current?.captureSelection()
        ?? voiceInsertionSnapshot(valueRef.current, valueRef.current.length, valueRef.current.length);
    }
    const editor = textareaRef.current;
    return voiceInsertionSnapshot(
      valueRef.current,
      editor?.selectionStart ?? valueRef.current.length,
      editor?.selectionEnd ?? valueRef.current.length,
    );
  }, [useMentions]);

  const insertVoiceTranscript = useCallback((session: VoiceRecordingSession): boolean => {
    // Replace the active preview (or the original captured range when realtime
    // never produced one) with the finalized transcript as one draft edit.
    if (useMentions) {
      const inserted = mentionRef.current?.commitVoicePreview(
        session.insertion,
        session.transcript ?? '',
      ) ?? null;
      if (inserted !== null) setRealtimeAnnouncement('');
      return inserted !== null;
    }
    const current = valueRef.current;
    const runtime = getLoadedVoiceRuntime();
    if (!runtime) return false;
    const result = runtime.applyVoiceInsertionWithSnapshot(
      current,
      session.previewInsertion ?? session.insertion,
      session.transcript ?? '',
      session.insertion,
    );
    if (result === null) return false;
    session.previewInsertion = undefined;
    valueRef.current = result.text;
    setValue(result.text);
    setRealtimeAnnouncement('');
    draftEditedRef.current = true;
    onDraftChange?.(result.text);
    const caret = session.insertion.start + result.insertion.length;
    voiceTextareaCaretRef.current = { start: caret, end: caret };
    requestAnimationFrame(() => textareaRef.current?.setSelectionRange(caret, caret));
    return true;
  }, [onDraftChange, useMentions]);

  const restoreRealtimePreview = useCallback((session: VoiceRecordingSession): void => {
    setRealtimeAnnouncement('');
    if (useMentions) {
      mentionRef.current?.restoreVoicePreview();
      return;
    }
    const preview = session.previewInsertion;
    session.previewInsertion = undefined;
    voiceTextareaCaretRef.current = {
      start: session.insertion.start,
      end: session.insertion.end,
    };
    if (preview === undefined || valueRef.current !== preview.text) return;
    valueRef.current = session.insertion.text;
    setValue(session.insertion.text);
  }, [useMentions]);

  const showRealtimePreview = useCallback((
    session: VoiceRecordingSession,
    preview: string,
  ): void => {
    const normalized = preview.trim();
    if (!normalized) {
      restoreRealtimePreview(session);
      return;
    }
    if (useMentions) {
      if (mentionRef.current?.showVoicePreview(session.insertion, normalized)) {
        setRealtimeAnnouncement(normalized);
      }
      return;
    }
    const current = valueRef.current;
    const runtime = getLoadedVoiceRuntime();
    if (!runtime) return;
    const result = runtime.applyVoiceInsertionWithSnapshot(
      current,
      session.previewInsertion ?? session.insertion,
      normalized,
      session.insertion,
    );
    if (result === null) return;
    session.previewInsertion = result.snapshot;
    valueRef.current = result.text;
    setValue(result.text);
    setRealtimeAnnouncement(normalized);
  }, [restoreRealtimePreview, useMentions]);

  const retainSettledVoiceSession = useCallback((session: VoiceRecordingSession): void => {
    restoreRealtimePreview(session);
    setVoiceRetainedSession(session);
  }, [restoreRealtimePreview]);

  const queueVoiceSegment = (
    session: VoiceRecordingSession,
    blob: Blob,
    durationMs: number,
    overlapMs?: number,
    final = false,
  ) => {
    if (session.abortController.signal.aborted) return;
    const segment: VoiceSegment = {
      blob,
      sequence: session.segments.length,
      final,
      durationMs,
      overlapMs,
      task: Promise.resolve(),
    };
    session.segments.push(segment);
    session.keeper?.segment(segment, blob);
    if (session.realtimeState === 'connecting' || session.realtimeState === 'active') {
      return;
    }
    segment.transcriptionStarted = true;
    segment.task = session.transcriptionQueue.enqueue(segment);
  };

  const activateHttpFallback = (session: VoiceRecordingSession): void => {
    if (session.realtimeState === 'failed') {
      for (const segment of session.segments) {
        if (!segment.transcriptionStarted && segment.blob && !segment.final) {
          segment.transcriptionStarted = true;
          segment.task = session.transcriptionQueue.enqueue(segment);
        }
      }
    }
  };

  const presentVoiceSession = useCallback((session: VoiceRecordingSession) => {
    if (session.abortController.signal.aborted) return;
    const activeHere = (
      !unmountedRef.current
      && currentVoiceKey.current === session.sessionId
      && voiceSessionsById.get(session.sessionId) === session
      && voiceSessionBelongsToCurrentReader(session)
    );
    if (session.status === 'ready' && session.transcript) {
      reportVoiceFinalization(session, session.cleanupOutcome ?? 'success');
    } else if (session.status === 'failed') {
      reportVoiceFinalization(session, voiceTelemetryOutcome(session.error));
    }
    if (!activeHere) return;

    if (session.status === 'ready' && session.transcript) {
      if (disabledRef.current) {
        retainSettledVoiceSession(session);
        return;
      }
      if (!insertVoiceTranscript(session)) {
        retainSettledVoiceSession(session);
        showToast(t('chat.compose.voiceDraftChanged'), 'error');
        return;
      }
      voiceSessionsById.delete(session.sessionId);
      setVoiceRetainedSession(null);
      session.keeper?.forget();
      reportVoiceInsertion(session);
      return;
    }
    if (session.status === 'failed') {
      retainSettledVoiceSession(session);
      showToast(t(voiceErrorTranslationKey(session)), 'error');
    }
  }, [insertVoiceTranscript, retainSettledVoiceSession, showToast, t]);
  const presentVoiceSessionRef = useLatestRef(presentVoiceSession);

  const finishVoiceSession = async (session: VoiceRecordingSession) => {
    const activeHere = !unmountedRef.current && currentVoiceKey.current === session.sessionId;
    if (activeHere) {
      transcribingRef.current = true;
      setTranscribing(true);
      setVoiceRetainedSession(session);
    }
    try {
      await finalizeVoiceSession(session);
      presentVoiceSessionRef.current(session);
    } finally {
      session.stopWatchingLock?.();
      if (recordingSessionRef.current === session) recordingSessionRef.current = null;
      if (activeHere && desktopVoiceLock.current(session.lockToken)) {
        transcribingRef.current = false;
        if (!unmountedRef.current) setTranscribing(false);
      }
    }
  };

  const finishRealtimeVoiceSession = async (
    session: VoiceRecordingSession,
    voiceRuntime: Awaited<ReturnType<typeof loadVoiceRuntime>>,
  ) => {
    const activeHere = !unmountedRef.current && currentVoiceKey.current === session.sessionId;
    if (activeHere) {
      transcribingRef.current = true;
      setTranscribing(true);
      setVoiceRetainedSession(session);
    }
    session.status = 'transcribing';
    session.finalization = new Promise<void>((resolveFinalization, rejectFinalization) => {
      if (session.captureError !== undefined || !session.realtime) {
        if (session.abortController.signal.aborted) { resolveFinalization(); return; }
        session.realtimeState = 'failed';
        activateHttpFallback(session);
        session.status = 'transcribing';
        void runVoiceFinalization(session).then(resolveFinalization, rejectFinalization);
        return;
      }
      voiceRuntime.startRealtimeFinishRace({
        signal: session.abortController.signal,
        realtime: session.realtime,
        segments: session.segments,
        immediateHedge: session.liveness?.isBehind() ?? false,
        hedgeDelayMs: voiceRuntime.VOICE_REALTIME_FINISH_HEDGE_MS,
        finalizeHttp: (clonedSegments, hedgeSignal) => voiceRuntime.finalizeVoiceDictation(clonedSegments, {
          dictationId: session.dictationId,
          before: session.insertion.before,
          after: session.insertion.after,
        }, {
          signal: hedgeSignal,
          context: session.context,
          origin: session.origin,
          fallbackOwnerKey: session.fallbackOwnerKey,
          retryUntil: (session.stoppedAt ?? Date.now()) + VOICE_SETTLE_RETRY_WINDOW_MS,
        }),
      }, (outcome) => {
        if (session.abortController.signal.aborted) {
          deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
          resolveFinalization();
          return;
        }
        if (outcome.kind === 'ok') {
          session.realtimeState = outcome.viaRealtime ? 'finalized' : 'failed';
          session.realtimeFinalAt = Date.now();
          session.cleanupOutcome = outcome.cleanup;
          session.cleanupElapsedMs = session.realtimeFinalAt - (session.stoppedAt ?? session.realtimeFinalAt);
          session.finalizedSegmentCount = session.segments.filter((segment) => segment.blob).length;
          session.finalizedFailedSegmentCount = 0;
          session.transcript = outcome.text;
          session.segments = [];
          session.error = undefined;
          session.status = 'ready';
          session.keeper?.transcribed(outcome.text);
          resolveFinalization();
          return;
        }
        if (outcome.kind === 'both-failed') {
          session.realtimeState = 'failed';
          session.finalizedSegmentCount = session.segments.filter((segment) => segment.blob).length;
          session.finalizedFailedSegmentCount = session.segments.filter((segment) => segment.error).length;
          session.transcript = undefined;
          session.error = outcome.error;
          session.status = 'failed';
          session.keeper?.pending();
          resolveFinalization();
          return;
        }
        session.realtimeState = 'failed';
        activateHttpFallback(session);
        session.status = 'transcribing';
        void runVoiceFinalization(session).then(resolveFinalization, rejectFinalization);
      });
    });
    try {
      await session.finalization;
      presentVoiceSessionRef.current(session);
    } finally {
      session.stopWatchingLock?.();
      if (recordingSessionRef.current === session) recordingSessionRef.current = null;
      if (activeHere && desktopVoiceLock.current(session.lockToken)) {
        transcribingRef.current = false;
        if (!unmountedRef.current) setTranscribing(false);
      }
    }
  };

  const retryVoiceSession = async (session: VoiceRecordingSession) => {
    if (!desktopVoiceLock.allowed() || unmountedRef.current || transcribingRef.current) return;
    if (!voiceSessionBelongsToCurrentReader(session)) {
      setVoiceRetainedSession((current) => (current === session ? null : current));
      return;
    }
    const lockToken = desktopVoiceLock.token();
    transcribingRef.current = true;
    setTranscribing(true);
    try {
      await retryStoredVoiceSession(session);
      if (!unmountedRef.current && currentVoiceKey.current === session.sessionId && voiceSessionsById.get(session.sessionId) === session) {
        if (desktopVoiceLock.current(lockToken)) presentVoiceSession(session);
        else retainSettledVoiceSession(session);
      }
    } finally {
      const owner = voiceSessionsById.get(session.sessionId);
      if (!unmountedRef.current && currentVoiceKey.current === session.sessionId && (!owner || owner === session)) {
        transcribingRef.current = false;
        setTranscribing(false);
      }
    }
  };

  const discardVoiceSession = useCallback((session: VoiceRecordingSession) => {
    session.liveness?.stop();
    session.keeper?.forget();
    session.abortController.abort();
    restoreRealtimePreview(session);
    deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
    setVoiceRetainedSession((current) => (current === session ? null : current));
    setVoiceWeakConnection(false);
  }, [restoreRealtimePreview]);

  const copyReadyVoiceTranscript = useCallback(async (session: VoiceRecordingSession) => {
    if (!desktopVoiceLock.allowed() || !session.transcript) return;
    if (await copyTextToClipboard(session.transcript)) {
      showToast(t('chat.compose.voiceTranscriptCopied'), 'success');
    }
  }, [showToast, t]);

  useEffect(() => {
    if (!voiceKey) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const restore = () => {
      if (!alive) return;
      const session = getOwnedVoiceSession(voiceKey);
      if (!session) {
        setRestoringRecording(false);
        setVoiceRetainedSession((current) => (
          current && !voiceSessionBelongsToCurrentReader(current) ? null : current
        ));
        return;
      }
      if (session.status === 'recording') {
        setRestoringRecording(true);
        timer = setTimeout(restore, 50);
        return;
      }
      setRestoringRecording(false);
      if (session.status === 'transcribing' && session.finalization) {
        transcribingRef.current = true;
        setTranscribing(true);
        setVoiceRetainedSession(session);
        void session.finalization.finally(() => {
          if (!alive) return;
          transcribingRef.current = false;
          setTranscribing(false);
          presentVoiceSession(session);
        });
        return;
      }
      presentVoiceSession(session);
    };
    restore();
    const stopPrincipal = subscribeLocalSnapshotPrincipal(() => restore());
    const stopConfirmed = subscribeConfirmedHomeIdentity(() => restore());
    return () => {
      alive = false;
      stopPrincipal();
      stopConfirmed();
      if (timer != null) clearTimeout(timer);
    };
  }, [presentVoiceSession, voiceKey]);

  const startRecording = async (
    capturedInsertion?: VoiceInsertionSnapshot,
    capturedPressedAt?: number,
  ) => {
    if (!desktopVoiceLock.allowed()) return;
    const lockToken = desktopVoiceLock.token();
    if (
      !voiceKey
      || recordingStartRef.current
      || getOwnedVoiceSession(voiceKey) !== undefined
    ) {
      return;
    }
    const insertion = capturedInsertion ?? captureVoiceInsertion();
    if (!useMentions) {
      voiceTextareaCaretRef.current = {
        start: insertion.start,
        end: insertion.end,
      };
    }
    const hadConsentAtPress = voiceConsentForPress() === 'granted';
    const pressStartAt = capturedPressedAt ?? Date.now();
    const context = resolveVoiceContext(readVoiceContext?.());
    // Voice goes to a third-party AI service: the mic button and ⌥Z ask until this account
    // said yes, and record nothing meanwhile. The draft's caret and the
    // conversation are taken first, as they were when the press came (ui/design: composer/voice-consent/*).
    const [consent, runtimeResult] = await Promise.all([
      resolveVoicePress(),
      loadVoiceRuntime().then(
        (runtime) => ({ ok: true as const, runtime }),
        (error: unknown) => ({ ok: false as const, error }),
      ),
    ]);
    if (consent !== 'granted' || !desktopVoiceLock.current(lockToken)) return;
    const pressedAt = hadConsentAtPress ? pressStartAt : Date.now();
    if (recordingStartRef.current || voiceSessionsById.has(voiceKey)) return;
    if (!runtimeResult.ok) {
      if (!unmountedRef.current) {
        showToast(t(isBrowserVoiceBlockedByLockdown() ? 'voice.lockdownBlocked' : 'chat.compose.voiceStartFailed'), 'error');
      }
      return;
    }
    const voiceRuntime = runtimeResult.runtime;
    // Start compiling the capture graph in parallel with the permission and
    // lock steps. The microphone is still requested only by getUserMedia below.
    if (!appRecordsEveryTake()) void voiceRuntime.prewarmVoiceCapture().catch(() => undefined);
    recordingStartRef.current = true;
    setRecordingStarting(true);
    let stream: MediaStream | null = null;
    let startingPipeline: VoiceRecordingPipeline | null = null;
    let startingSession: VoiceRecordingSession | null = null;
    const captureClaim = claimVoiceCapture(() => {
      try {
        if (startingPipeline) startingPipeline.finish();
        else stream?.getTracks().forEach((track) => track.stop());
      } catch {
        startingPipeline?.abort();
        stream?.getTracks().forEach((track) => track.stop());
      }
    });
    voiceCaptureClaimRef.current = captureClaim;
    const stopWatchingLock = desktopVoiceLock.onInvalidate(() => {
      const session = startingSession;
      session?.liveness?.stop();
      session?.abortController.abort();
      session?.captureRetries.abort();
      session?.realtime?.abort();
      session?.keeper?.forget();
      startingPipeline?.abort();
      stream?.getTracks().forEach((track) => track.stop());
      captureClaim.release();
      if (session) {
        restoreRealtimePreview(session);
        deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
      }
      if (recordingSessionRef.current === session) recordingSessionRef.current = null;
      if (recorderRef.current === startingPipeline) recorderRef.current = null;
      if (voiceCaptureClaimRef.current === captureClaim) voiceCaptureClaimRef.current = null;
      clearRecordingTimers();
      recordingStartRef.current = false;
      transcribingRef.current = false;
      if (!unmountedRef.current) {
        setRecording(false); setRecordingStarting(false); setTranscribing(false); setVoiceWeakConnection(false);
        setVoiceRetainedSession((current) => current === session ? null : current);
      }
      stopWatchingLock();
    });
    // The take's capture, from here to the end of its microphone (lib/voiceCaptureTrace).
    const dictationId = newVoiceDictationId();
    const trace = new voiceRuntime.VoiceCaptureTrace('tap', dictationId);
    let micRequestedAt: number | null = null;
    try {
      await captureClaim.ready;
      if (!desktopVoiceLock.current(lockToken)) return;
      // In the iOS App the App records this take too, asking natively when supported
      // (lib/nativeVoiceCapture): one owner of the audio session, and no microphone of the page's.
      micRequestedAt = trace.mark();
      const nativeCapture = await voiceRuntime.ensureNativeCapturePermission();
      if (!desktopVoiceLock.current(lockToken)) return;
      if (isAndroidCompatibility() && !nativeCapture) {
        captureClaim.release();
        if (voiceCaptureClaimRef.current === captureClaim) voiceCaptureClaimRef.current = null;
        showToast(t('voice.micFailed'), 'error');
        return;
      }
      stream = nativeCapture ? voiceRuntime.emptyVoiceStream() : await requestVoiceInputStream();
      // The App's capture settles its own microphone.
      if (!nativeCapture) trace.micSettled(micRequestedAt);
      if (!captureClaim.isCurrent() || unmountedRef.current || disabledRef.current) {
        stream.getTracks().forEach((track) => track.stop());
        trace.finish('cancelled');
        return;
      }

      const abortController = new AbortController();
      const captureRetries = new AbortController();
      const fallbackOwnerKey = getLocalSnapshotPrincipal();
      const resolvedOrigin = resolveWorkSendOriginSync({
        fallbackOwnerKey,
      }).origin;
      const origin = resolvedOrigin === null && isRemoteHostContext() ? undefined : resolvedOrigin;
      const session: VoiceRecordingSession = {
        lockToken,
        stopWatchingLock,
        sessionId: voiceKey,
        dictationId,
        captureClass: () => trace.captureClass(),
        abortController,
        captureRetries,
        segments: [],
        status: 'recording',
        pressedAt,
        retryCount: 0,
        insertion,
        context,
        activity: voiceRuntime.createVoiceActivity(),
        keeper: voiceKeepTarget ? new voiceRuntime.VoiceTakeKeeper(dictationId, { target: voiceKeepTarget, intent: 'insert' }) : undefined,
        origin,
        fallbackOwnerKey,
        transcriptionQueue: new voiceRuntime.VoiceTranscriptionQueue({
          concurrency: VOICE_TRANSCRIPTION_CONCURRENCY,
          signal: abortController.signal,
          retrySignal: captureRetries.signal,
          dictationId,
          context,
          origin,
          fallbackOwnerKey,
        }),
      };
      session.realtimeState = 'connecting';
      session.liveness = new voiceRuntime.VoiceLiveLiveness({
        onWeakConnection: (weak) => {
          if (recordingSessionRef.current !== session || unmountedRef.current || session.abortController.signal.aborted) return;
          setVoiceWeakConnection(weak);
        },
      });
      session.realtime = new voiceRuntime.VoiceRealtimeSession({
        before: insertion.before,
        after: insertion.after,
        context,
        origin,
        fallbackOwnerKey,
        signal: abortController.signal,
        onWireSend: (backedUp) => {
          if (recordingSessionRef.current !== session || unmountedRef.current || session.abortController.signal.aborted) return;
          session.liveness?.noteWireSend(backedUp);
        },
        onWireEcho: (kind) => {
          if (recordingSessionRef.current !== session || unmountedRef.current || session.abortController.signal.aborted) return;
          session.liveness?.noteWireEcho(kind);
        },
        onReady: () => {
          if (recordingSessionRef.current !== session || unmountedRef.current || session.abortController.signal.aborted) return;
          session.liveness?.noteWireEcho('ready');
        },
        onPreview: (preview) => {
          if (
            recordingSessionRef.current !== session
            || unmountedRef.current
            || session.abortController.signal.aborted
            || session.liveness?.shouldSuppressPreview()
          ) return;
          const combined = `${preview.text}${preview.stash}`.trim();
          if (session.liveness && !session.liveness.notePreview(combined)) return;
          const previewNow = Date.now();
          session.realtimeFirstAnyPreviewAt ??= previewNow;
          if (combined) {
            session.realtimeHeardWords = true;
            session.realtimeFirstPreviewAt ??= previewNow;
          }
          showRealtimePreview(session, combined);
        },
        onError: (error) => {
          if (abortController.signal.aborted) return;
          session.realtimeState = 'failed';
          if (session.status !== 'recording') return;
          if (voiceRuntime.isRealtimeNetworkError(error)) session.liveness?.noteNetworkFailure();
          else session.liveness?.stop();
          startingPipeline?.enableProgressiveFallback?.();
          activateHttpFallback(session);
        },
      });
      void session.realtime.start().then(() => {
        if (abortController.signal.aborted) return;
        session.realtimeState = 'active';
      }).catch((error: unknown) => {
        if (abortController.signal.aborted) return;
        session.realtimeState = 'failed';
        if (session.status !== 'recording') return;
        if (voiceRuntime.isRealtimeNetworkError(error)) session.liveness?.noteNetworkFailure();
        else session.liveness?.stop();
        startingPipeline?.enableProgressiveFallback?.();
        activateHttpFallback(session);
      });
      startingSession = session;
      session.keeper?.begin();
      const pipeline = new voiceRuntime.VoiceRecordingPipeline({
        stream,
        trace,
        ...(nativeCapture ? { createCapture: voiceRuntime.nativeCaptureFactory } : {}),
        segmentMs: VOICE_SEGMENT_MS,
        maxFileBytes: asrMaxFileBytes,
        onSegment: (blob, metadata) => {
          if (metadata.unjudged) session.unjudgedAudio = true;
          queueVoiceSegment(session, blob, metadata.durationMs, metadata.overlapMs, metadata.final);
        },
        onPcm: (samples, endAtMs) => {
          if (session.abortController.signal.aborted) return;
          // What would be transcribed, its flushed tail included, is what the gate judges.
          session.activity.observePcm(samples, session.recorderFallback ? null : endAtMs);
          if (session.realtimeState === 'connecting' || session.realtimeState === 'active') {
            session.liveness?.observePcm(samples);
            if (session.realtime?.sendPcm(samples) === false) {
              session.realtimeState = 'failed';
              session.realtime.abort();
              session.liveness?.noteNetworkFailure();
              pipeline.enableProgressiveFallback?.();
              activateHttpFallback(session);
            }
          }
        },
        onStopRequested: (reason, metadata) => {
          session.liveness?.stop();
          if (!unmountedRef.current) setVoiceWeakConnection(false);
          if (reason === 'abort') return;
          session.stoppedAt = metadata.requestedAt;
          session.backlogAtStop = session.segments.filter(
            (segment) => !segment.final && !segment.receipt && !segment.error,
          ).length;
        },
        onCaptureState: (state) => {
          if (session.abortController.signal.aborted) return;
          if (state !== 'live') session.recorderFallback = true;
          // Recorded without Web Audio: no live PCM, so its words come over HTTP when it ends.
          if (state !== 'live' && session.realtime && session.realtimeState !== 'failed') {
            session.liveness?.stop();
            if (!unmountedRef.current) setVoiceWeakConnection(false);
            session.realtimeState = 'failed';
            session.realtime.abort();
            activateHttpFallback(session);
          }
        },
        onError: (error) => {
          if (session.abortController.signal.aborted) return;
          session.captureError = error;
          session.liveness?.stop();
          if (!unmountedRef.current) setVoiceWeakConnection(false);
          if (session.realtime) {
            session.realtimeState = 'failed';
            session.realtime.abort();
            activateHttpFallback(session);
          }
          if (!getOwnedVoiceSession(session.sessionId)) {
            voiceSessionsById.set(session.sessionId, session);
          }
        },
        onStopped: (reason, metadata) => {
          session.liveness?.stop();
          if (session.abortController.signal.aborted && (reason !== 'abort' || !desktopVoiceLock.current(lockToken))) {
            captureClaim.release(); stopWatchingLock(); return;
          }
          session.captureRetries.abort();
          captureClaim.release();
          if (voiceCaptureClaimRef.current === captureClaim) voiceCaptureClaimRef.current = null;
          if (recorderRef.current === pipeline) recorderRef.current = null;
          if (recordingSessionRef.current === session) recordingSessionRef.current = null;
          clearRecordingTimers();
          if (!unmountedRef.current) {
            setRecording(false);
            setVoiceWeakConnection(false);
          }

          if (reason === 'abort' || !desktopVoiceLock.current(lockToken)) {
            stopWatchingLock();
            session.keeper?.forget();
            session.abortController.abort();
            session.realtime?.abort();
            restoreRealtimePreview(session);
            deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
            return;
          }
          session.backlogAtStop = (session.backlogAtStop ?? 0) + metadata.pendingSegmentCount;
          // Nothing recorded, or a take that neither showed live words nor got as loud as a
          // soft syllable (the silence gate, lib/voiceActivity): no speech, and recognition is
          // not asked, since on near-silence it can return its hotwords as text.
          const silent = session.activity.silent() && !session.realtimeHeardWords && !session.unjudgedAudio;
          if (silent) voiceRuntime.reportVoiceSilenceGate(session.activity, session.stoppedAt === undefined || session.startedAt === undefined ? undefined : session.stoppedAt - session.startedAt);
          if ((!session.segments.length && session.captureError === undefined) || silent) {
            session.keeper?.forget();
            session.abortController.abort();
            session.realtime?.abort();
            restoreRealtimePreview(session);
            reportVoiceFinalization(session, 'empty');
            if (!unmountedRef.current && currentVoiceKey.current === session.sessionId) {
              showToast(t(emptyVoiceTranslationKey(session)), 'error');
            }
            deleteMapValueIfCurrent(voiceSessionsById, session.sessionId, session);
            return;
          }
          if (session.segments.length && !session.segments.at(-1)?.final) {
            const marker: VoiceSegment = {
              blob: null,
              sequence: session.segments.length,
              final: true,
              durationMs: 0,
              task: Promise.resolve(),
            };
            session.segments.push(marker);
            session.keeper?.segment(marker, null);
          }
          session.keeper?.pending();
          if (session.realtime && session.realtimeState !== 'failed') {
            void finishRealtimeVoiceSession(session, voiceRuntime);
          } else {
            void finishVoiceSession(session);
          }
        },
      });
      startingPipeline = pipeline;
      recordingSessionRef.current = session;
      recorderRef.current = pipeline;
      const captureActive = await pipeline.start();
      if (!captureActive) return;
      if (!captureClaim.isCurrent()) {
        if (!desktopVoiceLock.current(lockToken)) { pipeline.abort(); return; }
        pipeline.finish();
        return;
      }
      if (unmountedRef.current || disabledRef.current) {
        pipeline.abort();
        return;
      }
      const startedAt = Date.now();
      session.startedAt = startedAt;

      const activeVoiceKey = prevSessionIdRef.current ?? session.sessionId;
      if (session.sessionId === homeVoiceKey && activeVoiceKey !== homeVoiceKey) {
        session.sessionId = activeVoiceKey;
        session.keeper?.retarget(activeVoiceKey);
        currentVoiceKey.current = activeVoiceKey;
      }
      const targetVoiceKey = session.sessionId;
      const previous = getOwnedVoiceSession(targetVoiceKey);
      if (previous) {
        // A retained batch for this reader may have settled while microphone setup
        // was pending. Preserve it until the user explicitly retries or discards it.
        pipeline.abort();
        return;
      }
      voiceSessionsById.set(targetVoiceKey, session);
      setVoiceRetainedSession(null);
      setVoiceWeakConnection(false);
      setRecordingSeconds(0);
      recordingTickerRef.current = setInterval(() => {
        setRecordingSeconds(Math.floor((Date.now() - startedAt) / 1000));
      }, 1000);
      setRecording(true);
    } catch (error) {
      // The microphone never opened (refused, missing, or held by something else), or the take
      // failed before its pipeline logged it: logged once either way.
      if (micRequestedAt !== null && !stream) trace.micSettled(micRequestedAt, error);
      trace.finish('failed');
      // getUserMedia may have handed us a live stream before capture setup
      // threw. Release it so the mic does not stay on.
      startingSession?.liveness?.stop();
      startingSession?.keeper?.forget();
      startingSession?.abortController.abort();
      startingSession?.realtime?.abort();
      if (startingSession && desktopVoiceLock.current(lockToken)) restoreRealtimePreview(startingSession);
      if (recorderRef.current === startingPipeline) recorderRef.current = null;
      if (recordingSessionRef.current === startingSession) recordingSessionRef.current = null;
      captureClaim.release();
      if (voiceCaptureClaimRef.current === captureClaim) voiceCaptureClaimRef.current = null;
      clearRecordingTimers();
      stream?.getTracks().forEach((track) => track.stop());
      if (!unmountedRef.current && desktopVoiceLock.current(lockToken)) {
        setRecording(false);
        setVoiceWeakConnection(false);
        const permissionDenied = micErrorName(error) === 'NotAllowedError';
        showToast(t(
          !permissionDenied && isBrowserVoiceBlockedByLockdown()
            ? 'voice.lockdownBlocked'
            : !permissionDenied && stream
              ? 'chat.compose.voiceStartFailed'
              : 'chat.compose.voicePermissionFailed',
        ), 'error');
      }
    } finally {
      if (recorderRef.current !== startingPipeline || recordingSessionRef.current !== startingSession) {
        captureClaim.release();
        if (voiceCaptureClaimRef.current === captureClaim) voiceCaptureClaimRef.current = null;
      }
      if (!startingSession || startingSession.abortController.signal.aborted) stopWatchingLock();
      if (desktopVoiceLock.current(lockToken)) {
        recordingStartRef.current = false;
        if (!unmountedRef.current) setRecordingStarting(false);
      }
    }
  };

  const stopRecording = useCallback(() => {
    recorderRef.current?.finish();
  }, []);
  const abortRecording = useCallback(() => {
    // Abort the realtime session BEFORE aborting the shared signal so cancellation cleanly
    // re-warms the next standby socket instead of routing through socket-close failure.
    recordingSessionRef.current?.realtime?.abort();
    recordingSessionRef.current?.abortController.abort();
    recorderRef.current?.abort();
  }, []);
  const toggleRecording = (pointerActivation: boolean) => {
    const pointerPress = pointerActivation ? pendingVoicePressRef.current : null;
    pendingVoicePressRef.current = null;
    if (recording) stopRecording();
    else void startRecording(pointerPress?.insertion ?? captureVoiceInsertion(), pointerPress?.pressedAt);
  };

  // ESC aborts an in-progress recording (discard, no transcribe).
  useRouteSurfaceWindowEvent('keydown', (event) => {
    if (isPlainEscape(event)) {
      event.preventDefault();
      abortRecording();
    }
  }, recording);

  const trimmed = value.trim();
  const readyAttachments = attachments.filter((a) => a.status === 'ready' || a.status === 'staged');
  const uploading = attachments.some((a) => a.status === 'uploading');
  // What a thumbnail preview pages through: the uploaded images staged right
  // here, in attachment order. Derived from the same list the chips render, so
  // the viewer's order is the row's order by construction.
  const stagedImageUrls = attachments
    .filter((a) => a.status === 'ready' && a.kind === 'image' && a.url)
    .map((a) => a.url);
  // The mention path doesn't mirror its text into ``value`` (see onChange), so
  // its "is there text?" signal comes from ``hasText``; the textarea path reads
  // ``value`` directly.
  const hasComposerText = useMentions ? hasText : trimmed.length > 0;
  // Send on text OR a ready attachment (attachment-only runs a turn so the agent
  // reads the files); blocked while an upload is still in flight, and while
  // recording so neither the Send button nor the Enter key can fire mid-record.
  const canSubmit =
    (hasComposerText || readyAttachments.length > 0)
    && !uploading
    && !sendDisabled
    && !disabled
    && !voiceDraftReadOnly;
  // ``busy && disabled`` is an incoherent pair for ANY caller: ``disabled`` means
  // this composer may not act on the session, yet the busy branch renders an
  // ENABLED Stop button (it never consulted ``disabled``) and its "working"
  // placeholder overrides the caller's own reason for disabling. Resolve it here,
  // at the shared component, so no call site has to remember to pre-clear ``busy``.
  //
  // It is reachable, not theoretical: archiving a session with a running turn
  // commits the status flip and only THEN cancels the controller turn over the
  // internal socket (``archive_session``'s docstring — it can't join the
  // transaction). ChatPage bootstraps ``busy`` from the controller's
  // ``turn_state.foreground``, not the row's ``agent_status``, so an archived chat
  // opened inside that window loads read-only AND busy.
  const busyControls = busy && !disabled;
  const voiceProcessing = transcribing || recordingStarting || restoringRecording;
  const voiceControlMode = voiceProcessing
    ? 'loading'
    : recording
      ? 'finish'
      : voiceRetainedSession?.status === 'ready'
        ? 'copy'
        : voiceRetainedSession && canRetryVoiceSession(voiceRetainedSession)
          ? 'retry'
          : asrAvailable
            ? 'record'
            : voiceSlotHeld
              ? 'unavailable'
              : null;
  const voiceFlowActive = (
    recording
    || voiceProcessing
    || voiceRetainedSession !== null
  );
  const voiceCaptureActive = recording || voiceProcessing;
  const voiceDiscardAvailable = recording || voiceRetainedSession !== null;
  const voiceShortcutAvailable = (
    (voiceControlMode === 'record' || voiceControlMode === 'finish')
    && !isVoiceControlDisabled(
      disabled,
      recording,
      voiceProcessing,
      Boolean(voiceRetainedSession),
    )
  );
  // Hold the empty composer to talk (ui/design: composer/hold-desktop/*, composer/hold-mobile/*):
  // a press that stays put records, and releasing sends what was heard to this conversation,
  // with any staged files. Only while the box is empty and no tap dictation owns it; on a touch
  // screen also only while the keyboard is down, since a focused field's long press is the
  // system's (caret, selection, Paste). The mic button and the voice shortcut stay the tap
  // dictation into the draft.
  const [coarsePointer] = useState(
    () => typeof window !== 'undefined' && !!window.matchMedia?.('(pointer: coarse)').matches,
  );
  // What pressed last: a mouse holds by the ring and cancels by leaving; a finger or pen slides up.
  const [holdPointer, setHoldPointer] = useState<HoldPointer>(coarsePointer ? 'touch' : 'mouse');
  const boxRef = useRef<HTMLDivElement | null>(null);
  const [inputFocused, setInputFocused] = useState(false);
  const [holdPoint, setHoldPoint] = useState<{ x: number; y: number } | null>(null);
  // A tap that should raise the keyboard: focused again in touchend, where iOS allows it.
  const tapFocusRef = useRef(false);
  // A mouse hold on a focused, empty box: if the take moves focus away, it comes back when the take ends.
  const holdRefocusRef = useRef(false);
  const holdOpen = (
    mediaEnabled
    && asrAvailable
    && !disabled
    && !sendDisabled
    && !voiceFlowActive
    && !hasComposerText
    && !uploading
  );
  const editorFocused = useCallback(() => {
    const active = document.activeElement;
    return active instanceof HTMLElement
      && Boolean(boxRef.current?.contains(active))
      && (active instanceof HTMLTextAreaElement || active.isContentEditable);
  }, []);
  const focusInput = useCallback(() => {
    if (useMentions) {
      // The DOM focus first, inside the gesture (iOS raises the keyboard only then); then the
      // editor's own, which syncs its selection.
      boxRef.current?.querySelector<HTMLElement>('[contenteditable="true"]')?.focus();
      mentionRef.current?.focus();
    } else {
      textareaRef.current?.focus();
    }
  }, [useMentions]);
  const pendingEditFocusRef = useRef(false);
  /** Spoken words into the end of the draft, to edit before sending. Reads the live draft: a
   *  kept take lands after an asynchronous claim, and edits made meanwhile stay. Caret lands at
   *  the end, scrolled to the bottom, keyboard up. */
  const appendToDraft = (words: string) => {
    const current = valueRef.current;
    const next = current.trim() ? `${current.replace(/\s+$/, '')} ${words}` : words;
    valueRef.current = next;
    setHasText(true);
    if (useMentions) {
      mentionRef.current?.setText(next);
      mentionRef.current?.focus();
    } else {
      setValue(next);
      seedFocusRef.current = true;
      requestAnimationFrame(() => {
        const ta = textareaRef.current;
        if (!ta) return;
        ta.focus({ preventScroll: true });
        ta.setSelectionRange(ta.value.length, ta.value.length);
        ta.scrollTop = ta.scrollHeight;
      });
    }
    draftEditedRef.current = true;
    onDraftChange?.(next);
  };
  const canHoldNow = (pointerType: string) => (
    holdOpen && !pendingRef.current && (pointerType === 'mouse' || !editorFocused())
  );
  const readHoldSendMetadata = (): Record<string, unknown> | undefined => {
    try {
      return readHeldRevisions?.() ?? undefined;
    } catch {
      return undefined;
    }
  };
  const prepareVoiceSend = () => {
    // Staged files go with at most one message, and any typed or staged-attachment submit in
    // flight blocks voice sends until settled.
    if (pendingRef.current) {
      return {
        send: async () => false,
        cancel: () => {},
      };
    }
    const sent = readyAttachments;
    const ownsPending = sent.length > 0;
    const surface = inputSurfaceRef.current;
    if (ownsPending) pendingRef.current = true;
    voiceSendsInFlightRef.current += 1;
    if (!unmountedRef.current) setVoiceSendsInFlight(voiceSendsInFlightRef.current);
    const sendGeneration = ownsPending && sessionId
      ? sessionDraftAttachmentsCache.clear(sessionId)
      : undefined;
    let finished = false;
    const releaseCounters = () => {
      if (finished) return;
      finished = true;
      if (ownsPending) pendingRef.current = false;
      voiceSendsInFlightRef.current = Math.max(0, voiceSendsInFlightRef.current - 1);
      if (!unmountedRef.current) setVoiceSendsInFlight(voiceSendsInFlightRef.current);
    };
    const restoreStaged = () => {
      if (ownsPending && sessionId && sendGeneration !== undefined) {
        sessionDraftAttachmentsCache.writeIfGeneration(
          sessionId,
          sendGeneration,
          sent.map(toSessionDraftAttachment),
        );
      }
    };
    return {
      cancel: () => {
        restoreStaged();
        releaseCounters();
      },
      send: async (text: string, metadata: VoiceMessageMetadata) => {
        let started: boolean | 'kept' | void; // A spoken one is never `kept`: its take keeps the words.
        try {
          // Read the newest `onSend` at dispatch time so a queued voice take in a pending topic
          // sends through the adopted real-session handler once take 1 finishes topic creation.
          started = await onSendRef.current(text, sent, undefined,
            surface ? { ...metadata, input_surface: surface } : metadata);
          if (started !== false && (ownsPending || !pendingRef.current)) setInputSurface(undefined);
        } catch {
          started = false;
        } finally {
          releaseCounters();
        }
        if (started === false) {
          restoreStaged();
          // Here, the take keeps the words (interrupted, send again). If the user has since left this
          // conversation, the take went with the composer: the words go to this session's draft,
          // as a refused typed message's do, unless a new draft was started.
          if (unmountedRef.current && !valueRef.current.trim()) {
            valueRef.current = text;
            onDraftChangeRef.current?.(text);
          }
          return false;
        }
        if (ownsPending) {
          // The staged files went with the message.
          const sentIds = new Set(sent.map((attachment) => attachment.localId));
          for (const attachment of sent) {
            attachmentFilesRef.current.delete(attachment.localId);
            if (stagedUrlsRef.current.delete(attachment.url)) URL.revokeObjectURL(attachment.url);
          }
          if (!unmountedRef.current) setAttachments((current) => current.filter((attachment) => !sentIds.has(attachment.localId)));
        }
        return true;
      },
    };
  };
  const hold = useHoldToTalk({
    sendMetadata: readHeldRevisions ? readHoldSendMetadata : undefined,
    prepareSend: prepareVoiceSend,
    send: async (text: string, metadata: VoiceMessageMetadata) => prepareVoiceSend().send(text, metadata),
    canHold: canHoldNow,
    onTap: () => {
      // A click on the input has already placed the caret where it landed; focusing again would
      // rewrite that selection while the button is still down.
      if (editorFocused()) return;
      tapFocusRef.current = true;
      focusInput();
    },
    gesture: (pointerType) => (pointerType === 'mouse' ? MOUSE_HOLD_GESTURE : {}),
    bounds: () => boxRef.current?.getBoundingClientRect() ?? null,
    arcAnchor: () => boxRef.current?.getBoundingClientRect() ?? null,
    arcFollowsPressX: true,
    onEditStart: () => {
      pendingEditFocusRef.current = true;
      focusInput();
    },
    onEdit: (words: string) => {
      appendToDraft(words);
    },
    // The iOS App may recognise a hold on the input itself: the box's buttons are not a hold.
    surface: () => boxRef.current?.querySelector<HTMLElement>('textarea, [contenteditable="true"]') ?? null,
    onSystemInterrupt: 'interrupt',
    context: () => readVoiceContext?.(),
    keep: () => (voiceKeepTarget ? { target: voiceKeepTarget } : null),
    holdSurface: 'composer',
    isolateLiveState: true,
  });
  const holdBusy = hold.phase !== 'idle';
  const holdPhaseRef = useLatestRef(hold.phase);
  const hasAnyUnsentContent = hasComposerText || attachments.length > 0 || voiceFlowActive || holdBusy || voiceSendsInFlight > 0;
  useEffect(() => {
    onUnsentContentChange?.(hasAnyUnsentContent);
  }, [hasAnyUnsentContent, onUnsentContentChange]);
  // A take owns the box from the press to its end, and any in-flight voice send keeps typed sends
  // in order behind it: Enter and Send wait, so staged files and pending-topic creation stay single-file.
  const canSubmitNow = canSubmit && !holdBusy && voiceSendsInFlight === 0;
  // The touch styles that keep the system's long press (callout, selection, scroll) off a box a
  // hold may start on, kept through the press it took; never on a box with text or focus, which
  // the system owns.
  const holdTouchable = holdOpen && !inputFocused && hold.phase !== 'interrupted' && hold.phase !== 'locked' && hold.phase !== 'editing';
  // A touch press the hold took, decided at its pointerdown (which comes before its touchstart),
  // so the touch stays suppressed however soon the hold's own state lands.
  const touchHeldRef = useRef(false);
  useEffect(() => {
    if (hold.phase !== 'idle' || !holdRefocusRef.current) return;
    holdRefocusRef.current = false;
    if (!unmountedRef.current && !disabledRef.current && !editorFocused()) focusInput();
  }, [editorFocused, focusInput, hold.phase]);
  // iOS raises the keyboard only inside a user-activation event: retry focus on touchend / click.
  useEffect(() => {
    const retry = () => {
      if (!pendingEditFocusRef.current) return;
      pendingEditFocusRef.current = false;
      focusInput();
    };
    window.addEventListener('touchend', retry, true);
    window.addEventListener('click', retry, true);
    return () => {
      window.removeEventListener('touchend', retry, true);
      window.removeEventListener('click', retry, true);
    };
  }, [focusInput]);
  // Where a hold would record, the placeholder says so; while busy the caller's line still wins.
  const holdHint = holdOpen && hold.phase !== 'interrupted' && (!coarsePointer || !inputFocused);
  const idlePlaceholder = holdHint
    ? holdPlaceholder ?? (placeholder === undefined ? t('voice.composer.placeholder') : placeholder)
    : placeholder ?? t('chat.compose.placeholder');
  const holdTarget: VoiceTarget = voiceTarget ?? { name: '', title: t('voice.composer.toHere') };
  const putHeardInDraft = () => {
    const heard = (hold.liveStore?.getSnapshot().text ?? hold.text).trim();
    if (!heard) return;
    appendToDraft(heard);
    hold.discard();
  };
  // A kept take's words (ui/design: composer/pending-voice/*): into the draft unless voice owns
  // it right now, or sent as the spoken message they were meant to be. They land after an
  // asynchronous claim, so this reads the composer as it is then: one that is gone, or that a
  // take started on meanwhile, refuses them and the take stays kept.
  const insertKeptVoiceText = (words: string): boolean => {
    if (unmountedRef.current || disabledRef.current || voiceDraftLocked() || holdPhaseRef.current !== 'idle') return false;
    appendToDraft(words);
    return true;
  };
  const prevHoldSessionIdRef = useRef(sessionId);
  const { retarget: retargetHold } = hold;
  useEffect(() => {
    const prev = prevHoldSessionIdRef.current;
    prevHoldSessionIdRef.current = sessionId;
    if (prev === undefined && sessionId !== undefined) {
      retargetHold(sessionId);
    }
  }, [retargetHold, sessionId]);

  const sendKeptVoiceText = async (
    words: string,
    extraMetadata?: Record<string, unknown> | null,
  ): Promise<boolean> => {
    // A send whose outcome is still unknown (`sendDisabled`) or an active voice send holds this back.
    if (pendingRef.current || voiceSendsInFlightRef.current > 0 || disabledRef.current || sendDisabled) return false;
    pendingRef.current = true;
    try {
      const metadata = extraMetadata && Object.keys(extraMetadata).length > 0
        ? { ...extraMetadata, ...VOICE_MESSAGE_METADATA }
        : VOICE_MESSAGE_METADATA;
      return (await onSend(words, [], undefined, metadata)) !== false;
    } catch {
      return false;
    } finally {
      pendingRef.current = false;
    }
  };
  const holdHandlers = mediaEnabled ? {
    onPointerDown: (event: React.PointerEvent<HTMLDivElement>) => {
      touchHeldRef.current = false;
      // The controls in the box are buttons, never a hold.
      if (isInteractiveTarget(event.target)) return;
      // The same conditions the hook takes a press on (including when an earlier voice send is
      // settling in the background after transcription finished).
      const holdAcceptsPress = hold.acceptsPress ?? hold.phase === 'idle';
      const takes = event.button === 0 && holdAcceptsPress && canHoldNow(event.pointerType) && !isAnyVoiceCaptureActive();
      touchHeldRef.current = takes && event.pointerType !== 'mouse';
      if (takes) {
        const rect = event.currentTarget.getBoundingClientRect();
        setHoldPoint({ x: event.clientX - rect.left, y: event.clientY - rect.top });
        setHoldPointer(event.pointerType === 'mouse' ? 'mouse' : 'touch');
        holdRefocusRef.current = event.pointerType === 'mouse' && editorFocused();
      }
      hold.bind.onPointerDown(event);
    },
    // The click a held press ends with is spent; every other click is the box's own.
    onClick: hold.bind.onClick,
    onPointerMove: hold.bind.onPointerMove,
    onPointerUp: hold.bind.onPointerUp,
    onPointerCancel: hold.bind.onPointerCancel,
    onLostPointerCapture: hold.bind.onLostPointerCapture,
    onContextMenu: (event: React.MouseEvent<HTMLDivElement>) => {
      // Only a live press keeps the menu away; at rest a right-click is the system's (Paste).
      if (hold.phase !== 'idle' && hold.phase !== 'interrupted') hold.bind.onContextMenu(event);
    },
    onFocus: (event: React.FocusEvent<HTMLDivElement>) => {
      if (isEditableTarget(event.target)) setInputFocused(true);
    },
    onBlur: (event: React.FocusEvent<HTMLDivElement>) => {
      if (isEditableTarget(event.target)) setInputFocused(false);
    },
  } : {};
  const holdBoxStyle: React.CSSProperties | undefined = holdTouchable
    ? { touchAction: 'none', WebkitTouchCallout: 'none' }
    : undefined;
  // React's touch listeners are passive, so the one that keeps iOS from focusing, selecting, or
  // showing its menu on a press that may become a hold is attached here.
  useEffect(() => {
    const box = boxRef.current;
    if (!box || !mediaEnabled) return;
    const onTouchStart = (event: TouchEvent) => {
      // Only a press the hold took: one it refused keeps its tap (focus) and its menu.
      if (touchHeldRef.current) event.preventDefault();
    };
    const onTouchEnd = () => {
      touchHeldRef.current = false;
      if (!tapFocusRef.current) return;
      tapFocusRef.current = false;
      focusInput();
    };
    const onTouchCancel = () => {
      touchHeldRef.current = false;
    };
    box.addEventListener('touchstart', onTouchStart, { passive: false });
    box.addEventListener('touchend', onTouchEnd);
    box.addEventListener('touchcancel', onTouchCancel);
    return () => {
      box.removeEventListener('touchstart', onTouchStart);
      box.removeEventListener('touchend', onTouchEnd);
      box.removeEventListener('touchcancel', onTouchCancel);
    };
    // The box is a different element per layout.
  }, [focusInput, layout, mediaEnabled]);

  useLayoutEffect(() => {
    if (!focusNextVoiceControlRef.current) return;
    if (voiceControlMode === 'finish') {
      finishVoiceControlRef.current?.focus({ preventScroll: true });
      focusNextVoiceControlRef.current = false;
    } else if (voiceControlMode !== 'loading') {
      focusNextVoiceControlRef.current = false;
    }
  }, [voiceControlMode]);

  // Wait for MentionEditor's editable effect before returning keyboard focus.
  useEffect(() => {
    if (voiceDraftReadOnly || voiceEditorFocusReturnRef.current === null) return;
    const { target, previousFocus } = voiceEditorFocusReturnRef.current;
    voiceEditorFocusReturnRef.current = null;
    const activeElement = document.activeElement;
    if (
      !disabled
      && target.isConnected
      && (
        activeElement === previousFocus
        || activeElement === null
        || activeElement === document.body
        || !activeElement.isConnected
      )
    ) {
      if (useMentions) {
        // A DOM focus call is not enough for Lexical: it can leave the editor's
        // internal selection detached from the contenteditable after a voice
        // update completed while the editor was blurred. Restore through the
        // editor bridge so the caret committed by commitVoicePreview is synced
        // back to the DOM before the next Enter key.
        mentionRef.current?.focus();
      } else {
        target.focus({ preventScroll: true });
        if (target instanceof HTMLTextAreaElement && voiceTextareaCaretRef.current !== null) {
          const { start, end } = voiceTextareaCaretRef.current;
          target.setSelectionRange(start, end);
        }
      }
    }
  }, [disabled, useMentions, voiceDraftReadOnly]);

  const handleVoiceShortcut = useCallback((event: KeyboardEvent, allowStart: boolean): boolean => {
    if (
      holdBusy
      || !voiceShortcutAvailable
      || event.defaultPrevented
      || event.repeat
      || Boolean(composerRootRef.current?.querySelector('[data-mention-picker]'))
      || !actionShortcutMatches(event, voiceInputShortcut)
    ) {
      return false;
    }
    if (
      voiceControlMode === 'record'
      && (!allowStart || inForegroundSurface(event.target as Element | null))
    ) return false;

    event.preventDefault();
    if (voiceControlMode === 'finish') {
      const target = textareaRef.current
        ?? composerRootRef.current?.querySelector<HTMLElement>('[role="textbox"]');
      if (target && !inForegroundSurface(event.target as Element | null)) {
        // Finishing from anywhere on Chat should leave the draft ready for Enter,
        // unless the user moves focus elsewhere while transcription is pending.
        voiceEditorFocusReturnRef.current = { target, previousFocus: document.activeElement };
      }
      stopRecording();
    } else {
      const activeElement = document.activeElement;
      const editorFocus = (
        activeElement === textareaRef.current
        || (
          activeElement instanceof HTMLElement
          && activeElement.getAttribute('contenteditable') === 'true'
          && composerRootRef.current?.contains(activeElement)
        )
      ) ? activeElement as HTMLElement : null;
      voiceEditorFocusReturnRef.current = editorFocus
        ? { target: editorFocus, previousFocus: editorFocus }
        : null;
      // Keep the page's current focus when the shortcut started outside the
      // editor. Editor starts still move to Finish, then restore the caret.
      focusNextVoiceControlRef.current = editorFocus !== null;
      void startRecording(captureVoiceInsertion());
    }
    return true;
  }, [
    captureVoiceInsertion,
    holdBusy,
    startRecording,
    stopRecording,
    voiceControlMode,
    voiceInputShortcut,
    voiceShortcutAvailable,
  ]);

  // Home has no ChatPage shortcut owner. Scope its chord to the retained route
  // so Settings and foreground picker dialogs keep their own keyboard input.
  useRouteSurfaceWindowEvent('keydown', (event) => {
    handleVoiceShortcut(event, true);
  }, stageMedia);

  // ChatPage owns the window listener because the shortcut applies across that
  // page, while the composer remains the sole owner of voice state and actions.
  // No deps array keeps every exposed operation on the latest render state.
  const appendPlain = (text: string, separator: string) => {
    const next = valueRef.current ? `${valueRef.current}${separator}${text}` : text;
    draftEditedRef.current = true;
    valueRef.current = next;
    setHasText(next.trim().length > 0);
    setValue(next);
    onDraftChange?.(next);
    seedFocusRef.current = true;
  };
  const appendDraftLine = (text: string, surface?: 'ask_vibey') => {
    setInputSurface(surface ?? inputSurfaceRef.current);
    draftEditedRef.current = true;
    if (useMentions) {
      mentionRef.current?.append(text, '\n');
      mentionRef.current?.focus();
      return;
    }
    appendPlain(text, '\n');
  };

  useImperativeHandle(ref, () => ({
    addFiles: (files: File[]) => void uploadFiles(files),
    stageFiles: (files: File[], surface?: 'ask_vibey') => {
      if (!mediaEnabled || disabledRef.current || pendingRef.current || voiceDraftLocked()) return false;
      void uploadFiles(files);
      setInputSurface(surface ?? inputSurfaceRef.current);
      return true;
    },
    insertSessionReference: (refSessionId: string, title?: string | null) => {
      if (voiceDraftLocked()) return;
      // Same node a typed `#` pick yields: trigger `#`, label = title or untitled
      // fallback, data carries the stable sessionId → serializes to `#<id>` + a session ref.
      const trimmed = title?.trim() ?? '';
      if (!trimmed) {
        mentionRef.current?.insertMention('#', t('workbench.untitledSession'), {
          sessionId: refSessionId,
          untitled: true,
        });
      } else {
        mentionRef.current?.insertMention('#', trimmed, { sessionId: refSessionId });
      }
    },
    appendText: (text: string) => {
      if (voiceDraftLocked()) return;
      if (useMentions) mentionRef.current?.append(text);
      else appendPlain(text, ' ');
    },
    insertText: (text: string) => {
      const at = voiceDraftLocked() ? undefined : mentionRef.current?.captureSelection();
      return at && mentionRef.current!.replaceSelection({ ...at, start: at.end }, text) ? { before: at.text.slice(0, at.end), after: at.text.slice(at.end) } : null;
    },
    appendLine: (text: string, surface?: 'ask_vibey') => {
      if (voiceDraftLocked()) return false;
      appendDraftLine(text, surface);
      return true;
    },
    stageLine: (text: string) => {
      if (disabledRef.current || pendingRef.current || voiceDraftLocked()) return false;
      if (useMentions && !mentionRef.current) return false;
      const wanted = text.trim();
      if (!valueRef.current.split('\n').some((line) => line.trim() === wanted)) {
        appendDraftLine(text);
        return true;
      }
      if (useMentions) {
        // An empty insert after selecting the end moves the caret there.
        mentionRef.current?.append('', '');
        mentionRef.current?.focus();
      } else {
        const el = textareaRef.current;
        el?.focus();
        el?.setSelectionRange(el.value.length, el.value.length);
        revealComposerAboveKeyboard();
      }
      return true;
    },
    setDraft: (text: string) => {
      if (voiceDraftLocked()) return;
      draftEditedRef.current = true;
      valueRef.current = text;
      setHasText(text.trim().length > 0);
      if (useMentions) mentionRef.current?.setText(text);
      else setValue(text);
      onDraftChange?.(text);
      // Focus lands in the layout effect below, once the new text is in the DOM —
      // focusing here would put the caret at the pre-seed offset (0) instead of
      // after the text the user is meant to edit.
      seedFocusRef.current = true;
    },
    canRestoreUnsent: () => !(disabledRef.current || pendingRef.current || voiceDraftLocked()),
    restoreUnsent: ({ text, attachments: unsent }: UnsentSubmission) => {
      if (disabledRef.current || pendingRef.current || voiceDraftLocked()) return false;
      const typed = valueRef.current;
      if (text) {
        const next = typed.trim() ? `${typed}\n\n${text}` : text;
        draftEditedRef.current = true;
        valueRef.current = next;
        setHasText(next.trim().length > 0);
        if (useMentions) {
          // Appended, the typed text keeps its chips; an empty box takes it whole.
          if (typed.trim()) mentionRef.current?.append(text, '\n\n');
          else mentionRef.current?.setText(text, { focus: false });
        } else {
          setValue(next);
        }
        onDraftChange?.(next);
      }
      if (unsent.length) {
        setAttachments((current) => [
          ...current,
          ...unsent
            .filter((attachment) => !current.some((held) => held.token === attachment.token))
            .map((attachment): ComposerAttachment => ({ ...attachment, localId: newLocalId(), status: 'ready' })),
        ]);
      }
      return true;
    },
    withdrawUnsent: ({ text, attachments: unsent }: UnsentSubmission) => {
      if (pendingRef.current || voiceDraftLocked()) return false;
      if (valueRef.current.trim() !== text.trim()) return false;
      if (
        attachments.length !== unsent.length
        || attachments.some((attachment, index) => attachment.token !== unsent[index]?.token)
      ) return false;
      const focused = Boolean(composerRootRef.current?.contains(document.activeElement));
      valueRef.current = '';
      setValue('');
      setHasText(false);
      if (useMentions) mentionRef.current?.clear(focused ? undefined : { blur: true });
      setAttachments([]);
      setInputSurface(undefined);
      onDraftChange?.('');
      return true;
    },
    handleVoiceShortcut,
    focusInput: () => {
      if (disabledRef.current) return;
      focusInput();
    },
    isInputReady: () => (useMentions ? mentionRef.current !== null : textareaRef.current !== null),
    receiveCarriedText: (text: string) => {
      if (disabledRef.current) return;
      // Focus directly while the carrier is still mounted so a phone's soft keyboard never blinks.
      if (useMentions) boxRef.current?.querySelector<HTMLElement>('[contenteditable="true"]')?.focus({ preventScroll: true });
      else textareaRef.current?.focus({ preventScroll: true });
      if (text.length > 0 && !voiceDraftLocked()) {
        const next = valueRef.current ? `${valueRef.current}${text}` : text;
        draftEditedRef.current = true;
        valueRef.current = next;
        setHasText(next.trim().length > 0);
        if (useMentions) {
          mentionRef.current?.insertCarriedText(text);
          mentionRef.current?.focus();
        } else {
          setValue(next);
          if (textareaRef.current) {
            textareaRef.current.value = next;
            textareaRef.current.setSelectionRange(next.length, next.length);
          }
          seedFocusRef.current = true;
        }
        onDraftChange?.(next);
      } else if (useMentions) {
        mentionRef.current?.focus();
      }
    },
    readText: () => valueRef.current,
    hasUnsentContent: () =>
      valueRef.current.trim().length > 0
      || attachments.length > 0
      || voiceDraftLocked()
      || pendingRef.current,
  }));

  useLayoutEffect(() => {
    if (!seedFocusRef.current) return;
    seedFocusRef.current = false;
    if (useMentions) {
      mentionRef.current?.focus();
    } else {
      const el = textareaRef.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    }
    revealComposerAboveKeyboard();
  }, [value, useMentions, revealComposerAboveKeyboard]);

  const update = (next: string) => {
    if (!next.trim() && !attachments.length) setInputSurface(undefined);
    draftEditedRef.current = true;
    valueRef.current = next;
    setValue(next);
    onDraftChange?.(next);
  };

  const submit = async () => {
    if (!canSubmitNow || pendingRef.current || voiceSendsInFlightRef.current > 0) return;
    // Mention path: the live text lives in valueRef (value isn't mirrored there).
    const submitted = (useMentions ? valueRef.current : value).trim();
    const sent = readyAttachments;
    const sentRefs = referencesRef.current;
    const inputSurface = inputSurfaceRef.current;
    setInputSurface(undefined);
    pendingRef.current = true;
    draftEditedRef.current = true;
    const sendGeneration = sessionId
      ? sessionDraftAttachmentsCache.clear(sessionId)
      : undefined;
    // Clear optimistically so the box can't be re-submitted and a slow send can't
    // wipe text typed in the meantime.
    valueRef.current = '';
    setValue('');
    setHasText(false);
    onDraftChange?.('');
    setAttachments([]);
    attachmentFilesRef.current.clear();
    referencesRef.current = [];
    // On a phone, sending ends the typing: the soft keyboard closes as the
    // message leaves, not when the server answers. A desktop, or a tablet on a
    // hardware keyboard, keeps the field focused for the next message.
    const closeKeyboard = isSoftKeyboardOpen();
    if (useMentions) mentionRef.current?.clear({ blur: closeKeyboard });
    if (closeKeyboard) dismissSoftKeyboard();
    try {
      // If the caller reports the send couldn't start (home no-project nudge),
      // restore the prompt + attachments for retry — unless the user typed anew.
      // `kept`: it did not go, and the page itself puts it back under what was typed since.
      let started: boolean | 'kept' | void;
      try {
        started = await onSend(submitted, sent, useMentions ? sentRefs : undefined,
          inputSurface ? { input_surface: inputSurface } : undefined);
        if (started !== false && started !== 'kept') standbySurfaceRef.current?.nudge();
      } catch {
        showToast(t('chat.compose.sendFailed'), 'error');
        started = false;
      }
      if (started === false) {
        const adoptedNow = sessionId === undefined && prevSessionIdRef.current !== undefined;
        const adoptedId = adoptedNow ? prevSessionIdRef.current : undefined;
        if (sessionId && sendGeneration !== undefined) {
          sessionDraftAttachmentsCache.writeIfGeneration(
            sessionId,
            sendGeneration,
            sent.map(toSessionDraftAttachment),
          );
        }
        if (!unmountedRef.current) {
          const restoredFromCache = adoptedId
            ? sessionDraftAttachmentsCache.read(adoptedId).map((attachment): ComposerAttachment => ({
              ...attachment,
              localId: newLocalId(),
              status: 'ready',
            }))
            : [];
          const restoredAttachments = restoredFromCache.length > 0 ? restoredFromCache : sent;
          setAttachments((cur) => (cur.length ? cur : restoredAttachments));
        }
        if (!valueRef.current.trim()) {
          // Only restore when the user hasn't started a new draft during the
          // in-flight send. Persist the restored text as a draft too: the
          // optimistic blank was already cached before onSend rejected it. The
          // callback still runs after navigation unmounts this Composer, because
          // the original session's local draft must survive even though its UI
          // state no longer exists.
          setInputSurface(inputSurface);
          valueRef.current = submitted;
          if (!unmountedRef.current) {
            setValue(submitted);
            setHasText(Boolean(submitted));
            if (useMentions) {
              // Chips re-resolve when re-picked; the content is never lost. The
              // keyboard closed with the send stays closed: the text comes back
              // without focus, and a tap on the field opens the keyboard again.
              referencesRef.current = sentRefs;
              mentionRef.current?.setText(submitted, { focus: !closeKeyboard });
            }
          }
          const notifyDraft = adoptedNow ? onDraftChangeRef.current : onDraftChange;
          notifyDraft?.(submitted);
        }
      } else if (started !== 'kept') {
        void nativeHapticImpact('light');
        for (const attachment of sent) {
          if (stagedUrlsRef.current.delete(attachment.url)) URL.revokeObjectURL(attachment.url);
        }
      }
    } finally {
      pendingRef.current = false;
    }
  };

  // The media controls and the input itself, named so both box layouts below
  // compose the same controls instead of duplicating them. Attach stays in the
  // first idle slot and withdraws once a voice flow starts. The inline box keeps
  // Attach and Voice together on the left; the stacked box splits them — Attach
  // bottom-left, Voice beside Send.
  const stacked = layout === 'stacked';
  const attachControl = (
    <>
      <input
        ref={fileInputRef}
        type="file"
        multiple
        disabled={disabled || voiceDraftReadOnly}
        className="hidden"
        onChange={(e) => {
          if (e.target.files?.length) void uploadFiles(Array.from(e.target.files));
          e.target.value = '';
        }}
      />
      {!voiceFlowActive && (
        /* Attach uses a generic plus rather than a paperclip so it reads
           as the general "add anything" entry point. */
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onMouseDown={keepInputFocusOnMouseDown}
          onClick={() => fileInputRef.current?.click()}
          disabled={disabled}
          aria-label={t('chat.compose.attach')}
          className={stacked ? 'size-9 shrink-0' : 'h-9 w-7 shrink-0'}
        >
          <Plus className="size-4" />
        </Button>
      )}
    </>
  );
  const voiceControl = (
    <>
      {voiceControlMode === 'record' && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onMouseDown={keepInputFocusOnMouseDown}
          onPointerDown={() => {
            if (!appRecordsEveryTake()) {
              const loadedRuntime = getLoadedVoiceRuntime();
              if (loadedRuntime) void loadedRuntime.prewarmVoiceCapture().catch(() => undefined);
              else void loadVoiceRuntime().then((rt) => rt.prewarmVoiceCapture()).catch(() => undefined);
            }
            pendingVoicePressRef.current = {
              insertion: captureVoiceInsertion(),
              pressedAt: Date.now(),
            };
          }}
          onPointerCancel={() => {
            pendingVoicePressRef.current = null;
          }}
          onContextMenu={() => {
            pendingVoicePressRef.current = null;
          }}
          onClick={(event) => {
            focusNextVoiceControlRef.current = true;
            toggleRecording(event.detail > 0);
          }}
          disabled={holdBusy || isVoiceControlDisabled(
            disabled,
            recording,
            voiceProcessing,
            Boolean(voiceRetainedSession),
          )}
          aria-label={t('chat.compose.voice')}
          title={voiceShortcutAvailable ? voiceShortcutHint : t('chat.compose.voice')}
          className="size-9 shrink-0"
        >
          <Mic className="size-4" />
        </Button>
      )}
      {voiceControlMode === 'unavailable' && (
        // Shown from the last known state, then refused by the live read: the
        // control keeps its place, disabled, until the composer next mounts.
        <Button
          type="button"
          variant="ghost"
          size="icon"
          disabled
          aria-label={t('chat.compose.voice')}
          title={t('chat.compose.voice')}
          className="size-9 shrink-0"
        >
          <Mic className="size-4" />
        </Button>
      )}
      {voiceControlMode === 'finish' && (
        <Button
          ref={finishVoiceControlRef}
          type="button"
          variant="default"
          size="icon"
          onMouseDown={keepInputFocusOnMouseDown}
          onClick={stopRecording}
          aria-label={t('chat.compose.stopRecording')}
          title={voiceShortcutAvailable ? voiceShortcutHint : t('chat.compose.stopRecording')}
          className="h-9 w-12 shrink-0"
        >
          <Check className="size-[18px]" strokeWidth={2.5} />
        </Button>
      )}
      {voiceControlMode === 'loading' && (
        <Button
          type="button"
          variant="secondary"
          size="icon"
          disabled
          aria-label={t('chat.compose.voiceProcessing')}
          className="size-9 shrink-0"
        >
          <Loader2 className="size-4 animate-spin" />
        </Button>
      )}
      {voiceControlMode === 'retry' && voiceRetainedSession && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onMouseDown={keepInputFocusOnMouseDown}
          onClick={() => void retryVoiceSession(voiceRetainedSession)}
          aria-label={t('chat.compose.voiceRetry')}
          title={t('chat.compose.voiceRetry')}
          className="size-9 shrink-0"
        >
          <RotateCcw className="size-4" />
        </Button>
      )}
      {voiceControlMode === 'copy' && voiceRetainedSession && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          onMouseDown={keepInputFocusOnMouseDown}
          onClick={() => void copyReadyVoiceTranscript(voiceRetainedSession)}
          aria-label={t('chat.compose.voiceCopyTranscript')}
          title={t('chat.compose.voiceCopyTranscript')}
          className="size-9 shrink-0"
        >
          <Copy className="size-4" />
        </Button>
      )}
      {recording && (
        <span
          className="flex h-9 w-10 items-center justify-center text-xs tabular-nums text-muted"
          aria-live="off"
        >
          {formatRecordingDuration(recordingSeconds)}
        </span>
      )}
    </>
  );
  const mediaControls = mediaEnabled && (
    <div className={cn('flex items-end', UNSELECTABLE_CONTROLS)}>
      {attachControl}
      {voiceControl}
    </div>
  );

  const attachmentsLengthRef = useLatestRef(attachments.length);
  const uploadFilesRef = useLatestRef(uploadFiles);
  const submitRef = useLatestRef(submit);

  const handleMentionChange = useCallback(
    (
      text: string,
      references: MentionReference[],
      isDraftSeed?: boolean,
      isVoicePreview?: boolean,
      isProgrammaticClear?: boolean,
    ) => {
      // The editor owns the text; keep the live copy in a ref (no
      // re-render) so a fast IME isn't interrupted mid-insert, and only
      // re-render when the empty/non-empty state actually flips (React
      // bails on an unchanged boolean). Send/draft read valueRef/text.
      valueRef.current = text;
      referencesRef.current = references;
      setHasText(text.trim().length > 0);
      // A mount-time draft RESTORE is not a user edit: re-persisting it
      // is at best a redundant write, and under a stale-props remount it
      // would save the previous session's draft under this session id
      // (mirrors the plain-textarea path, whose seeding never saves).
      if (!isDraftSeed && !isProgrammaticClear) draftEditedRef.current = true;
      if (!isDraftSeed && !isProgrammaticClear && !text.trim() && !attachmentsLengthRef.current) {
        setInputSurface(undefined);
      }
      if (!isDraftSeed && !isVoicePreview && !isProgrammaticClear) onDraftChangeRef.current?.(text);
    },
    [attachmentsLengthRef, onDraftChangeRef],
  );
  const handleMentionSubmit = useCallback(() => {
    void submitRef.current();
  }, [submitRef]);
  const handleMentionPasteFiles = useCallback(
    (files: File[]) => {
      void uploadFilesRef.current(files);
    },
    [uploadFilesRef],
  );
  const canPasteMentionFiles = mediaEnabled && !disabled && !voiceDraftReadOnly;
  const editorPlaceholder = busyControls ? busyPlaceholder ?? t('chat.compose.placeholderBusy') : idlePlaceholder;
  const inputControl = (
    <>
        {useMentions ? (
          // Reserve the single-line MentionEditor height (min-h-9, 36 px) while
          // the lazy editor chunk loads so opening a chat does not shrink the
          // transcript viewport after its initial pin-to-bottom.
          <Suspense
            fallback={(
              <div
                aria-hidden="true"
                className="relative min-h-9 min-w-0 flex-1 py-2 text-[13px] leading-5"
              >
                <div className="pointer-events-none absolute inset-x-0 top-2 truncate select-none text-[13px] leading-5 text-muted">
                  {editorPlaceholder}
                </div>
              </div>
            )}
          >
          <DeferredMentionEditor
            ref={mentionRef}
            className="flex-1"
            placeholder={editorPlaceholder}
            disabled={disabled || voiceDraftReadOnly}
            autoFocus={autoFocus}
            initialText={initialDraft}
            onSearchAgents={onSearchAgents!}
            onSearchSessions={onSearchSessions!}
            // Paste-to-upload: only when this composer has an upload target
            // (a session), mirroring the picker + drag-drop. uploadFiles itself
            // no-ops without a session, so this gate is also defense in depth.
            // ``!disabled`` for the same reason the picker and mic are gated: a
            // pasted file could never be sent, and the upload endpoint has no
            // archive guard, so it would persist an orphan attachment. The
            // editor is also set non-editable while disabled, which should keep
            // the paste event from reaching Lexical at all — this is the
            // explicit gate rather than a reliance on that.
            onPasteFiles={canPasteMentionFiles ? handleMentionPasteFiles : undefined}
            onReady={() => onInputReadyRef.current?.()}
            onChange={handleMentionChange}
            onSubmit={handleMentionSubmit}
          />
          </Suspense>
        ) : (
          <textarea
            ref={textareaRef}
            value={value}
            onChange={(e) => update(e.target.value)}
            onPaste={(event) => {
              const files = Array.from(event.clipboardData.files);
              if (mediaEnabled && files.length && !disabled && !voiceDraftReadOnly) {
                event.preventDefault();
                void uploadFiles(files);
              }
            }}
            onDragOver={(event) => { if (mediaEnabled && event.dataTransfer.types.includes('Files')) event.preventDefault(); }}
            onDrop={(event) => {
              if (!mediaEnabled || !event.dataTransfer.files.length) return;
              event.preventDefault();
              void uploadFiles(Array.from(event.dataTransfer.files));
            }}
            onKeyDown={(e) => {
              // Enter sends, Shift+Enter newline — EXCEPT while the on-screen
              // keyboard is open (mobile), where Enter inserts a newline and Send is
              // the button. Hardware keyboards (no soft keyboard) keep Enter-to-send.
              // ``isComposingKey`` guards against submitting mid-IME composition (CJK).
              if (e.key === 'Enter' && !e.shiftKey && !isComposingKey(e) && !isSoftKeyboardOpen()) {
                e.preventDefault();
                submit();
              }
            }}
            rows={1}
            // The MentionEditor path honours ``disabled``; this plain path never
            // did, so a disabled composer still accepted typing (only the Send
            // button was inert). Fixed here so every caller inherits it.
            disabled={disabled}
            readOnly={voiceDraftReadOnly}
            placeholder={editorPlaceholder}
            aria-label={editorPlaceholder}
            className="max-h-40 min-h-9 min-w-0 flex-1 resize-none bg-transparent py-2 text-[13px] leading-5 text-foreground outline-none placeholder:text-muted"
          />
        )}
    </>
  );

  // Send / Stop / Queue controls stay at the trailing edge of the action row.
  // Voice discard is rendered separately so the destructive action can stay at
  // the opposite edge from the primary voice control in the two-row layout.
  //
  // A running agent turn keeps its Stop escape hatch even during voice capture.
  // Queue/Send withdraw while capture owns the draft.
  const voiceDiscardControl = voiceDiscardAvailable && (
    <Button
      type="button"
      variant="destructive-soft"
      size="icon"
      onMouseDown={keepInputFocusOnMouseDown}
      onClick={() => {
        if (recording) abortRecording();
        else if (voiceRetainedSession) discardVoiceSession(voiceRetainedSession);
      }}
      aria-label={t(
        recording
          ? 'chat.compose.cancelRecording'
          : 'chat.compose.voiceDiscard',
      )}
      className="size-9 shrink-0"
    >
      <Trash2 className="size-4" />
    </Button>
  );

  // One send button, working or not. What is sent while a Turn runs may have to wait for it (the
  // server enqueues it): then the button says so, with a small clock on the plane.
  const sendsLater = busyControls && !busySendsNow;
  const sendLabel = t(sendsLater ? 'chat.compose.queueSend' : 'chat.compose.send');
  const sendControls = !voiceCaptureActive && hold.phase !== 'locked' && hold.phase !== 'interrupted' ? (
    <Button
      type="button"
      variant="default"
      size="icon"
      onMouseDown={keepInputFocusOnMouseDown}
      onClick={submit}
      disabled={!canSubmitNow}
      aria-label={sendLabel}
      title={busyControls ? sendLabel : undefined}
      className="size-9 shrink-0"
    >
      <span className="relative inline-flex">
        <Send className="size-4" />
        {sendsLater && (
          <Clock
            className="absolute -bottom-1 -right-1 size-2.5 rounded-full bg-primary"
            strokeWidth={2.5}
          />
        )}
      </span>
    </Button>
  ) : null;

  // While the microphone is open, locked, interrupted, or settling, the box stays above the shield
  // and halo so the live recorder bar and its Send button remain bright and interactive.
  const holdRaised = (
    hold.phase === 'starting'
    || hold.phase === 'listening'
    || hold.phase === 'recording'
    || hold.phase === 'armed'
    || hold.phase === 'locked'
    || hold.phase === 'interrupted'
    || hold.phase === 'settling'
  );
  const holdLiveScale = hold.phase === 'starting' || hold.phase === 'listening' || hold.phase === 'recording' || hold.phase === 'armed' || hold.phase === 'locked';
  const holdLayer = mediaEnabled && (
    <ComposerHoldCard
      hold={hold}
      pointer={holdPointer}
      to={holdTarget}
      attachments={readyAttachments.map((attachment) => attachment.name)}
      onEditFirst={putHeardInDraft}
      drawsSent={drawsSent}
      pending={{
        target: voiceKeepTarget,
        onInsert: insertKeptVoiceText,
        onSend: sendKeptVoiceText,
        ...(readHeldRevisions ? { readSendMetadata: readHoldSendMetadata } : {}),
      }}
    />
  );
  const holdSurface = mediaEnabled && (
    <ComposerHoldSurface
      phase={hold.phase}
      pointer={holdPointer}
      progress={hold.progress}
      ringDurationMs={hold.ringDurationMs}
      point={holdPoint}
      over={hold.over}
      seconds={hold.seconds}
      level={hold.level}
      liveStore={hold.liveStore}
      starting={hold.micStarting}
      canSend={Boolean((hold.liveStore?.getSnapshot().text ?? hold.text).trim())}
      onSendLocked={hold.sendLocked ?? hold.sendInterrupted}
      onOverlayError={hold.discard}
    />
  );
  // VoiceOver / Switch Control action: starts a take directly in the locked state (all tap buttons).
  const holdHandsFreeControl = mediaEnabled && holdOpen && hold.phase === 'idle' && (
    <button
      type="button"
      onClick={() => void hold.startLocked?.()}
      aria-label={t('voice.recordHandsFree')}
      className="sr-only focus:not-sr-only focus:absolute focus:-top-9 focus:left-2 focus:z-50 focus:rounded-full focus:border focus:border-edge focus:bg-popover focus:px-3 focus:py-1 focus:text-xs focus:font-semibold focus:text-foreground focus:shadow-elevation-2"
    >
      {t('voice.recordHandsFree')}
    </button>
  );
  // The box a hold is pressed on, measured for leave-to-cancel; raised above the card's halo while held.
  // The box is its own stacking context (`isolate`): below a transcript that scrolls, WebKit (the
  // macOS Desktop app, Safari) otherwise keeps an empty input's caret but never draws it until a
  // key is typed.
  const boxHoldProps = {
    ref: boxRef,
    ...holdHandlers,
    style: holdBoxStyle,
    'data-hold-to-talk': holdHint ? 'ready' : undefined,
  };
  const workingSweep = busyControls ? (
    <span aria-hidden="true" className="composer-edge-sweep">
      <span className="composer-edge-sweep-beam" />
    </span>
  ) : null;

  return (
    <div
      ref={composerRootRef}
      data-composer-root
      onPointerDownCapture={() => standbySurfaceRef.current?.nudge()}
      onFocusCapture={() => standbySurfaceRef.current?.nudge()}
      className={cn('relative', COMPOSER_COLUMN, holdBusy && 'z-50', className)}
    >
      {holdLayer}
      {above}
      {mediaEnabled && attachments.length > 0 && (
        <div className={cn('flex flex-wrap gap-2', UNSELECTABLE_CONTROLS)}>
          {attachments.map((att) => (
            <div
              key={att.localId}
              className="flex items-center gap-2 rounded-lg border border-edge bg-surface-2 py-1 pl-1.5 pr-1 text-[12px] shadow-elevation-0"
            >
              <AttachmentThumbnail att={att} gallery={stagedImageUrls} />
              <span className={clsx('max-w-[160px] truncate', att.status === 'error' ? 'text-pink-ink' : 'text-foreground')}>
                {att.name}
              </span>
              {att.status === 'error' && att.retryable && (
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  disabled={disabled || voiceDraftReadOnly}
                  onClick={() => retryAttachment(att.localId)}
                  aria-label={t('chat.compose.retryAttachment')}
                  className="size-5 shrink-0 text-muted hover:text-foreground"
                >
                  <RotateCcw className="size-3.5" />
                </Button>
              )}
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={() => removeAttachment(att.localId)}
                aria-label={t('chat.compose.removeAttachment')}
                className="size-5 shrink-0 text-muted hover:text-foreground"
              >
                <X className="size-3.5" />
              </Button>
            </div>
          ))}
        </div>
      )}
      <div className="sr-only" role="status" aria-live="polite" aria-atomic="true">
        {realtimeAnnouncement ? `${t('chat.compose.voicePreview')}: ${realtimeAnnouncement}` : ''}
      </div>
      {recording && voiceWeakConnection && <VoiceWeakConnectionBanner />}
      {holdHandsFreeControl}
      {stacked ? (
        /* Two-row box: the input across the top, then the action row — Attach
           (or, mid-voice, Discard) on the left; the caller's actions, Voice and
           Send on the right. */
        <div
          {...boxHoldProps}
          data-working={busyControls || undefined}
          className={cn(
            'composer-edge relative isolate flex w-full flex-col gap-1 rounded-2xl border p-2 shadow-composer transition-transform focus-within:shadow-composer-focus data-working:shadow-composer-focus',
            holdRaised && 'z-50',
            holdLiveScale && 'scale-[1.015]',
          )}
        >
          {workingSweep}
          {holdSurface}
          <div className="flex w-full min-w-0 px-1.5">{inputControl}</div>
          <div className={cn('flex w-full items-center justify-between gap-2', UNSELECTABLE_CONTROLS)}>
            <div className="flex shrink-0 items-center gap-1">
              {voiceDiscardControl}
              {mediaEnabled && <div className="flex items-end">{attachControl}</div>}
            </div>
            <div className="flex min-w-0 items-center justify-end gap-1">
              {actions}
              {mediaEnabled && <div className="flex items-end">{voiceControl}</div>}
              {sendControls}
            </div>
          </div>
        </div>
      ) : (
        <div
          {...boxHoldProps}
          data-working={busyControls || undefined}
          className={cn(
            'composer-edge relative isolate flex w-full items-end gap-1.5 rounded-2xl border py-2 pr-2 shadow-composer transition-transform focus-within:shadow-composer-focus data-working:shadow-composer-focus',
            mediaEnabled ? 'pl-1.5' : 'pl-3.5',
            holdRaised && 'z-50',
            holdLiveScale && 'scale-[1.015]',
          )}
        >
          {workingSweep}
          {holdSurface}
          {mediaControls}
          {inputControl}
          <div className={cn('contents', UNSELECTABLE_CONTROLS)}>
            {sendControls}
            {voiceDiscardControl}
          </div>
        </div>
      )}
    </div>
  );
}));
