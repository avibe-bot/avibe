import { desktopVoiceLock } from '../../lib/desktopVoiceLock';
import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type CSSProperties, type MouseEvent as ReactMouseEvent, type PointerEvent as ReactPointerEvent } from 'react';
import { flushSync } from 'react-dom';

import { apiFetch } from '../../lib/apiFetch';
import { beginBackgroundWorkPause } from '../../lib/backgroundWorkPause';
import { primeCloudToken } from '../../lib/avibeFetch';
import { getLoadedVoiceRealtimeStandby, loadVoiceRealtimeStandby } from '../../lib/voiceRealtimeStandbyLoader';
import { appHoldStartMs, appVoiceEnabled, HOLD_START_DEFAULT_MS, MOUSE_HOLD_START_DEFAULT_MS, mouseHoldStartMs } from '../../lib/appVoice';
import { ignoreDesktopMicAuthorization, isDesktopMicAuthorized } from '../../lib/desktopMicAuthorization';
import { hasDesktopNativeVoiceCapture, isDesktopShell } from '../../lib/desktopShell';
import { desktopVoiceStart, desktopVoiceStop } from '../../lib/desktopVoiceCapture';
import {
  watchNativeCompatibilityReady,
  hasNativeVoiceCapture,
  hasNativeVoiceHold,
  hasNativeVoiceHoldLive,
  hasNativeVoicePermissionRequest,
  isAndroidCompatibility,
  isAndroidNativeShell,
  nativeHapticImpact,
  nativeHapticNotify,
  nativeVoiceCaptureKeepAwake,
  nativeVoiceCapturePrepare,
  nativeVoiceHoldReject,
  nativeVoicePermission,
  nativeVoiceRequestPermission,
  VOICE_HOLD_STARTING_CARD,
  type NativeImpactStyle,
} from '../../lib/native';
import { nativeCaptureEndReason } from '../../lib/nativeCaptureEnd';
import {
  holdFollowed,
  holdMissReason,
  NATIVE_HOLD_GRACE_MS,
  refreshHoldSurfaces,
  registerHoldSurface,
  type HoldMiss,
} from '../../lib/nativeVoiceHold';
import { IS_APPLE, isIosDevice } from '../../lib/platform';
import type { ShowPageVoiceDictation } from '../../lib/showPageVoiceDictation';
import {
  readVoiceInputSelection,
  requestVoiceInputStream,
  SYSTEM_DEFAULT_VOICE_INPUT,
} from '../../lib/voiceInput';
import type { VoiceContextSource } from '../../lib/voiceContext';
import { consumeCertainSendRefusal } from '../../lib/voiceSendIdentity';
import { clientMessageMetadata, newClientMessageId } from '../workbench/usePendingSends';
import type { VoiceTakeKeep } from '../../lib/voiceTakeKeeper';
import { createVoiceLevel } from '../../lib/voiceLevel';
import { VOICE_MESSAGE_METADATA, type VoiceMessageMetadata } from '../../lib/voiceMessage';
import type { VoiceCaptureState } from '../../lib/voiceRecording';
import { emitVoiceTelemetry, type VoiceTelemetryEvent, type VoiceTelemetryOutcome } from '../../lib/voiceTelemetry';
import {
  appRecordsEveryTake,
  micErrorName,
  notePageHoldTap,
  VoiceTranscriptionError,
  type HoldStartApplied,
  type VoiceHoldSurface,
} from '../../lib/voiceRuntimeCore';
import {
  getLoadedVoiceRuntime,
  isAnyVoiceCaptureActive,
  loadVoiceRuntime,
  type VoiceRuntime,
} from '../../lib/voiceRuntimeLoader';
import { beginVoiceConsentRead, noteVoiceStatus, resolveVoicePress, subscribeVoiceConsent, voiceConsentForPress } from '../../lib/voiceConsent';
import {
  hitVoiceArc,
  LOCKED_MAX_SECONDS,
  LOCKED_WARN_SECONDS,
  measureVoiceArc,
  UNDO_CANCEL_WINDOW_MS,
  viewportArcRoot,
  type HoldOver,
  type VoiceArcGeo,
} from './voiceArc';

export { LOCKED_MAX_SECONDS, LOCKED_WARN_SECONDS, UNDO_CANCEL_WINDOW_MS };
export type { HoldOver, VoiceArcGeo };

// Press and hold to talk (ui/design: mobile/main-bot-voice/*, composer/hold-*): one gesture
// and one take, from the press to the sent message. A press that reaches `holdMs` opens the
// microphone; the shipped dictation pipeline (the one Chat and the desktop pet use) streams
// the transcript; releasing sends it, sliding into the cancel zone and releasing cancels.
// There is no time limit. A take cut off on the way keeps what was heard until the user
// sends it, retries, or discards it. While its words are being finalized, the card's × (or Esc)
// stops waiting for them (ui/design: composer/hold-*/f-settling). The surface (the tab bar's main
// Bot, a composer) draws the phases; this hook owns the gesture, the microphone, the transcript,
// and the send.

/** Where a hold is: pressing (not yet `holdMs`), starting (iOS `voiceHold` 4+: recognised,
 *  waiting > 300 ms for the microphone's first real audio), listening (the microphone is open, no
 *  words yet), recording, armed (released now, it cancels), locked (hands-free recording, tap
 *  buttons), settling (released or tapped, the final tidied text is on its way for send or edit),
 *  editing (avatar entry: tidied text editable in place before send), or interrupted (the take
 *  ended without a send; its text is kept). */
export type HoldPhase = 'idle' | 'pressing' | 'starting' | 'listening' | 'recording' | 'armed' | 'locked' | 'settling' | 'editing' | 'interrupted';

/** Why a take is interrupted: the connection or the microphone dropped, the transcription
 *  failed, the system took the press (background, focus, a stolen pointer), the send failed,
 *  or a locked take reached its 5-minute limit (`cap`). */
export type HoldInterruptReason = 'dropped' | 'failed' | 'system' | 'send-failed' | 'cap';

/** What a settling take is finishing for: sending immediately, landing tidied text to edit, or
 *  sending the user's edited text from the avatar inline edit card. */
export type HoldSettleFor = 'send' | 'edit' | 'edit-send';

/** High-frequency hold state (`text`, `stash`, `seconds`, `over`) exposed via an external
 *  subscription store so heavy hosts such as `Composer` can opt out of per-preview / per-second
 *  / per-slide React re-renders while active overlay components stay live. */
export type HoldLiveSnapshot = {
  text: string;
  stash: string;
  seconds: number;
  over: HoldOver;
};

export type HoldLiveStore = {
  getSnapshot: () => HoldLiveSnapshot;
  subscribe: (listener: () => void) => () => void;
};

const NOOP_LIVE_SUBSCRIBE = () => () => undefined;
const EMPTY_LIVE_SNAPSHOT: HoldLiveSnapshot = { text: '', stash: '', seconds: 0, over: 'home' };
const getEmptyLiveSnapshot = (): HoldLiveSnapshot => EMPTY_LIVE_SNAPSHOT;

/** Subscribes to `store` when present, else falls back to the caller-supplied props (static
 *  design frames and mocked hook tests). */
export function useHoldLive(
  store: HoldLiveStore | undefined,
  fallback: HoldLiveSnapshot,
): HoldLiveSnapshot {
  const snapshot = useSyncExternalStore(
    store ? store.subscribe : NOOP_LIVE_SUBSCRIBE,
    store ? store.getSnapshot : getEmptyLiveSnapshot,
    store ? store.getSnapshot : getEmptyLiveSnapshot,
  );
  return store ? snapshot : fallback;
}

/** How the last press ended, for the surface's toast or note. `kept`: cancelled while its words
 *  were finalized, and its recording kept on the device for the pending voice items. `too-short`:
 *  nothing said (a slip, or silence). `no-sound`: the microphone delivered no sound at all.
 *  `mic-busy`: the system, or another app, held the microphone. */
export type HoldOutcome = 'sent' | 'cancelled' | 'kept' | 'too-short' | 'no-sound' | 'mic-busy' | 'no-device' | 'mic-failed' | 'asking' | 'denied' | 'unavailable';

export type HoldGesture = {
  /** How long a press is held before the microphone opens. */
  holdMs: number;
  /** When a desktop's ring starts filling (`progress` stays 0 before it). */
  ringDelayMs: number;
  /** Moving this far before `holdMs` gives the press back (a scroll, a click). */
  slopPx: number;
  /** Touch: slide up to cancel. Mouse: move out of `bounds`. Esc cancels in both. */
  cancel: 'slide-up' | 'leave';
  /** Slide-up: how far up arms cancel. Leave: how far outside the bounds. */
  cancelPx: number;
  /** Below this (slide-up) or within this of the bounds (leave), an armed take disarms. */
  uncancelPx: number;
};

/** A finger (owner decision, 2026-11-04): the microphone opens at 200 ms; a surface that draws the
 *  press's progress shows it from 100 ms. */
export const HOLD_GESTURE: HoldGesture = { holdMs: 200, ringDelayMs: 100, slopPx: 10, cancel: 'slide-up', cancelPx: 80, uncancelPx: 60 };
/** A mouse holds longer than a finger, so a slow click or a trackpad press never records:
 *  350 ms, with the ring from 100 ms (owner decision, 2026-11-04); leaving the held box (or Esc)
 *  cancels (ui/design: composer/hold-desktop/b-pressing). Every surface a mouse can
 *  hold uses these numbers: a composer and a Bot's avatar alike. */
export const MOUSE_HOLD_GESTURE: Partial<HoldGesture> = {
  holdMs: 350,
  ringDelayMs: 100,
  slopPx: 6,
  cancel: 'leave',
  cancelPx: 16,
  uncancelPx: 0,
};
/** When a press in a page starts the microphone, in ms after it began, so the take records from
 *  the hold on instead of waiting for the device then: for a mouse press, `audio_asr.mouse_hold_start_ms`
 *  when set, else `audio_asr.app_hold_start_ms`, else the mouse's default; touch and pen use
 *  `audio_asr.app_hold_start_ms`, else theirs. Nothing is recorded before the hold; a press
 *  that ends first closes it. */
const pressMicStart = (pointerType: string): HoldStartApplied => {
  if (pointerType === 'mouse') {
    const mouseConfigured = mouseHoldStartMs();
    if (mouseConfigured !== undefined) return { ms: mouseConfigured, source: 'mouse_status' };
  }
  const configured = appHoldStartMs();
  return configured !== undefined
    ? { ms: configured, source: 'status' }
    : { ms: pointerType === 'mouse' ? MOUSE_HOLD_START_DEFAULT_MS : HOLD_START_DEFAULT_MS, source: 'default' };
};
/** A take shorter than this is a slip, not a message. */
export const HOLD_MIN_TAKE_MS = 500;
/** A slid cancel shorter than this, with no words heard yet, was a slip: there is nothing to take back. */
const UNDO_MIN_TAKE_MS = 1_000;
/** On iOS `voiceHold` 4+, how long after `recognised` the card waits for `live` before saying the
 *  microphone is still starting. A `live` within this grace never shows the starting words. */
export const NATIVE_LIVE_GRACE_MS = 300;
/** On iOS `voiceHold` 4+, how long after `recognised` without real audio before the card switches
 *  from starting to the silent-microphone state (`captureState: 'no_sound'`, drawing 4e) and the
 *  clock starts running from `recognised`. The take does not end by itself. */
export const NATIVE_NO_SOUND_MS = 5_000;

export type HoldToTalkPreparedSend =
  | ((text: string, metadata: VoiceMessageMetadata) => Promise<boolean>)
  | {
      send: (text: string, metadata: VoiceMessageMetadata) => Promise<boolean>;
      cancel?: () => void;
    };

export type HoldToTalkOptions = {
  /** Sends the final text; resolves true once the message is accepted. */
  send: (text: string, metadata: VoiceMessageMetadata) => Promise<boolean>;
  /** Optional synchronous snapshot of the send target/attachments captured when delivery begins
   *  (before any FIFO queue wait behind an earlier in-flight send). */
  prepareSend?: () => HoldToTalkPreparedSend;
  /** Called synchronously inside `onPointerDown` only after all refusal guards pass, right before
   *  measuring `arcAnchor`, so multi-target surfaces bind their target only for accepted presses. */
  onPressAccepted?: () => void;
  /** Called if a press started over an in-flight background send ends as a tap/scroll/cancel
   *  before hold recognition and re-attaches the earlier send. */
  onPressReattached?: () => void;
  /** Extra metadata captured when a press is accepted (before the hold threshold) and carried
   *  on every send of that take (release, lock, interruption, retry, and undo-resume). */
  sendMetadata?: () => Record<string, unknown> | null | undefined;
  /** Whether this press may become a hold; false leaves it to the system. `pointerType` is the
   *  press's (`mouse`, `touch`, `pen`): one surface can get both on a touchscreen laptop. */
  canHold?: (pointerType: string) => boolean;
  /** A press released before `holdMs` without moving: called inside pointerup, so it may focus. */
  onTap?: () => void;
  /** A send failed when its card was no longer there to say so: a new hold had begun, or this surface was gone.
   *  `kept`: the words wait above the input box of the one it was spoken to. Not called while App Lock is on. */
  onUnsentAway?: (kept: boolean) => void;
  /** Called once when the press enters the ring-filling state (`ringDelayMs`, or immediately if `ringDelayMs <= 0`). */
  onRingStart?: () => void;
  /** The gesture's numbers, or the numbers for a press's `pointerType` (a mouse and a finger
   *  on one surface hold differently). Read when the press starts. */
  gesture?: Partial<HoldGesture> | ((pointerType: string) => Partial<HoldGesture>);
  /** The box `leave` measures against, when it is not the pressed element. */
  bounds?: () => DOMRect | null;
  /** The box the 3-target arc (Lock / Cancel / Edit) anchors around. Defaults to `bounds?.()`. */
  arcAnchor?: () => DOMRect | null;
  /** On wide layouts, centre the arc cluster horizontally on the pointer press X (clamped to the
   *  anchor's column and viewport) instead of the anchor box's midpoint. Used by the composer. */
  arcFollowsPressX?: boolean;
  /** Called synchronously inside the release/tap gesture when Edit is chosen, so a mobile WebView
   *  can focus the field and raise the keyboard before the tidied text arrives. */
  onEditStart?: () => void;
  /** Composer entry: lands the tidied text in the input box instead of sending it. */
  onEdit?: (text: string) => void;
  /** Avatar entry: Edit turns the preview card into an editable text field in place with Send. */
  inlineEdit?: boolean;
  /** The system taking the press (background, window blur, a lost or cancelled pointer):
   *  cancel the take, or keep what was heard as an interrupted take. */
  onSystemInterrupt?: 'cancel' | 'interrupt';
  /** The conversation the take is spoken into (its Agent's last reply, the user's previous
   *  message), read when the microphone opens and sent to recognition; it may still be loading. */
  context?: () => VoiceContextSource;
  /** Where a take's words go, read when the microphone opens: the take is kept on the device
   *  (lib/voiceTakeStore) until they land, so a reload or a surface that goes away loses none
   *  of it. The intent is always `send`. */
  keep?: () => Omit<VoiceTakeKeep, 'intent'> | null;
  /** The element whose box the iOS App may follow a hold on (lib/nativeVoiceHold): every touch
   *  inside it is this hold's, so the surface's own controls are left out. Without it (and
   *  without `attachSurface` on an element) the page recognises the hold itself, as elsewhere. */
  surface?: () => Element | null;
  /** Whether, in the iOS App, a touch on this surface is to open no microphone: the App then
   *  starts recording when it recognises the hold. Unsaid, the App's default (at touch-down). */
  startsAtRecognition?: () => boolean;
  /** Which page press-and-hold surface this hook serves, so its click and hold measurements stay
   *  separable in the capture trace (lib/voiceCaptureTrace). */
  holdSurface?: VoiceHoldSurface;
  /** When true, high-frequency live updates (`text`, `stash`, `seconds`, `over`) publish through
   *  `liveStore` without re-rendering the calling host component on every preview or tick. */
  isolateLiveState?: boolean;
};

/** Whether an avatar hold is in its in-place edit flow (hides the phone tab bar). */
export const isAvatarEditing = (hold: { phase: HoldPhase; settleFor?: HoldSettleFor | null }) => (
  hold.phase === 'editing' || (hold.phase === 'settling' && (hold.settleFor === 'edit' || hold.settleFor === 'edit-send'))
);

const HOLD_STYLE: CSSProperties = {
  touchAction: 'none',
  WebkitTouchCallout: 'none',
  WebkitUserSelect: 'none',
  userSelect: 'none',
};

type Press = {
  pointerId: number;
  /** The numbers this press holds by, resolved for its pointer when it started. */
  gesture: HoldGesture;
  x: number;
  y: number;
  element: HTMLElement;
  startedAt: number;
  timer: ReturnType<typeof setTimeout>;
  ringTimer: ReturnType<typeof setTimeout> | null;
  /** Stops the window following a press the element has not captured (a mouse before `holdMs`). */
  unfollow: (() => void) | null;
  /** Stops the window hearing a finger's moves, release and cancel, which it does for the whole press. */
  ends: (() => void) | null;
  /** The iOS App follows this press (lib/nativeVoiceHold): its word is waited for a moment past
   *  `holdMs` before the page recognises the hold itself. */
  followed: boolean;
  /** Why the App did not follow it, or could not record it, for the trace. */
  miss?: HoldMiss;
  /** The page's own recognition has begun (its timer ran): it runs once. */
  reached: boolean;
  /** The App's take was taken for this press: the page's own recognition stops where it is. */
  taken: boolean;
  /** A mouse (or trackpad) press: the App times a finger, and its word is not for this one. */
  mouse: boolean;
  /** The microphone this press opened (`pressMicStart`), until its take takes it at the hold. */
  mic: Promise<MediaStream> | null;
  /** The macOS Desktop native early take started at `pressMicStart`, until adopted or stopped. */
  earlyNativeTake: string | null;
  micTimer: ReturnType<typeof setTimeout> | null;
  /** The hold-start threshold actually applied to this press, when its timer was armed. */
  holdStart: HoldStartApplied | null;
  /** Extra send metadata captured when this press was accepted (before `holdMs`). */
  sendMetadata: Record<string, unknown> | null;
  /** An earlier in-flight background send suspended during `'pressing'`; detached only if this
   *  press becomes a real hold, or re-attached if it ends as a tap/scroll/slop. */
  overSend: InFlightSend | null;
};

/** Whether the words of a take whose send failed wait above the input box of the one it was spoken to. */
const keptForLater = (take: Take | null): boolean => Boolean(take?.hasKeep && !take.discarded);

type InFlightSend = {
  take: Take | null;
  /** The words have left: it no longer waits behind an earlier one. */
  out?: boolean;
  detachedPriors: Take[];
  words: string;
  seconds: number;
  detachable: boolean;
  detached: boolean;
  suspended: boolean;
  pendingOutcome?: { ok: boolean; words: string; blockedByLock: boolean };
};

/** What the gesture reads from a pointer event, React's or the window's. */
type PointerAt = { pointerId: number; clientX: number; clientY: number };

type Take = {
  dictation: ShowPageVoiceDictation;
  /** True when this take was started with a `keep` target (voiceTakeStore / PendingVoiceTakes). */
  hasKeep: boolean;
  /** Thrown away while its send was out: nothing of it is kept any more. */
  discarded?: boolean;
  startedAt: number;
  /** The microphone is open and the pipeline running. */
  started: boolean;
  /** The release (or the system) has decided how this take ends. */
  ending: 'none' | 'send' | 'edit' | 'cancel' | 'system' | 'cap' | 'undo-hold';
  /** The permission answer before opening: a release before the pipeline starts is a prompt then. */
  granted: boolean;
  heard: { text: string; stash: string };
  /** True once a long hold-to-send take entered in-place streaming cleanup on release. */
  streamingCleanup?: boolean;
  /** How many endings this take has logged (a take retried after an interruption ends again). */
  reports: number;
  /** The App's take this one takes: a hold the App recognised itself, recording since touch-down. */
  adopt?: string;
  /** On iOS `voiceHold` 4+: true from `recognised` (or page take start inside the App) until
   *  real audio (`live` event or first non-zero PCM sample) arrives. */
  awaitingLive?: boolean;
  /** True when the page itself started this `voiceHold` 4+ take (Bot strip, unfollowed surface,
   *  or `gone` fallback) so the page watches for first non-zero samples and vibrates on them. */
  pageLiveWait?: boolean;
  /** When real audio arrived (`Date.now()`): the clock and 4:30 / 5:00 limits count from here,
   *  while the 500 ms minimum length stays counted from `startedAt` (`recognised`). */
  liveAt?: number;
  /** True once `NATIVE_LIVE_GRACE_MS` elapsed without `live` (the starting words were shown). */
  startingShown?: boolean;
  /** True once `NATIVE_NO_SOUND_MS` elapsed without real audio (`captureState: 'no_sound'`,
   *  clock running from `recognised` without jumping back if sound arrives later). */
  noSoundShown?: boolean;
  /** The macOS Desktop early native take adopted by this take at hold recognition. */
  desktopAdopt?: string;
  /** This take was locked (hands-free) before or after the microphone opened. */
  locked?: boolean;
  /** Seconds already elapsed before a cancel-undo resumed this take. */
  offsetSeconds: number;
  /** Words already heard before a cancel-undo resumed this take. */
  prefixText: string;
  /** When a non-live locked take was cancelled with undo, its in-flight finalization (composed
   *  across repeated Cancel/Undo cycles; aborted if the 5 s undo window closes without Undo). */
  priorPromise?: Promise<string | null>;
  priorTakes?: Take[];
  /** Set when a non-live undo-held prior take failed background transcription, so delivery detaches
   *  it for recovery in pending voice items instead of deleting its audio with `landed()`. */
  priorFailed?: boolean;
  /** Extra send metadata captured at the first press that began this take (or null if none). */
  sendMetadata: Record<string, unknown> | null;
  /** `client_message_id` kept across retries/detaches after an uncertain send (5xx / lost link). */
  sendClientId?: string;
  /** Exact words bound to `sendClientId`, so editing words before retrying starts a new id. */
  sendClientWords?: string;
};

type UndoSnapshot = {
  /** Where the take was cancelled; `slid`: a hold let go on Cancel (or outside, or ended by Esc). */
  phase: 'locked' | 'interrupted' | 'slid';
  /** The slid take itself, its audio shelved (`dictation.shelve`). */
  shelvedTake?: Take;
  interruptReason: HoldInterruptReason | null;
  text: string;
  stash: string;
  seconds: number;
  canRetry: boolean;
  pointer: 'touch' | 'mouse';
  geo: VoiceArcGeo | null;
  /** Kept only when `phase === 'interrupted'` (capture already stopped). */
  interruptedTake: Take | null;
  /** Words heard before Cancel while locked, prepended if Undo resumes recording. */
  prefixText: string;
  /** Background finalization of non-live locked take(s) cancelled with undo. */
  priorPromise?: Promise<string | null>;
  priorTakes?: Take[];
  /** First press's extra send metadata preserved across cancel/undo. */
  sendMetadata: Record<string, unknown> | null;
  timer: ReturnType<typeof setTimeout>;
};

const normalizeSendMetadata = (
  value: Record<string, unknown> | null | undefined,
): Record<string, unknown> | null => {
  if (!value) return null;
  const entries = Object.entries(value).filter(([, entry]) => entry !== undefined);
  return entries.length > 0 ? Object.fromEntries(entries) : null;
};

/** The undo offer is over: what it kept is thrown away. */
const abortUndo = (saved: UndoSnapshot): void => {
  saved.shelvedTake?.dictation.abort();
  saved.interruptedTake?.dictation.abort();
  saved.priorTakes?.forEach((prior) => prior.dictation.abort());
};

const joinVoiceText = (prefix: string, next: string): string => {
  const a = prefix.trim();
  const b = next.trim();
  if (!a) return b;
  if (!b) return a;
  if (/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]$/.test(a) || /^[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(b)) {
    return `${a}${b}`;
  }
  return `${a} ${b}`;
};

/** Combines a resumed-take prefix with a streamed cleanup stretch without trimming
 *  trailing spaces or newlines (paragraph/list breaks) at the moving seam. */
const joinStreamedVoiceText = (prefix: string, tidied: string, following: string): string => {
  const a = prefix.trim();
  if (!a) return tidied;
  const nextHead = tidied || following;
  if (!nextHead) return a;
  const needsSpace = !/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]$/.test(a)
    && !/^[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef\s]/.test(nextHead);
  return needsSpace ? `${a} ${tidied}` : `${a}${tidied}`;
};

/** A hold's outcome as the reliability log names it. */
const TELEMETRY_OUTCOME: Record<HoldOutcome, VoiceTelemetryOutcome> = {
  sent: 'sent',
  cancelled: 'cancelled',
  kept: 'kept',
  'too-short': 'too_short',
  'no-sound': 'no_frames',
  'mic-busy': 'muted',
  'no-device': 'unavailable',
  'mic-failed': 'failed',
  asking: 'asking',
  denied: 'denied',
  unavailable: 'unavailable',
};

/** How a hold ended, for the reliability log (`dictation_finalized`, entry `hold`), with what its
 *  microphone delivered; a press that never became a take logs its outcome alone. */
const reportHold = (
  outcome: VoiceTelemetryOutcome,
  current: Take | null,
  extra: Pick<VoiceTelemetryEvent, 'interruptReason'> = {},
): void => {
  try {
    const event: VoiceTelemetryEvent = { event: 'dictation_finalized', outcome, entry: 'hold', providerStage: 'finalization', ...extra };
    if (current) {
      current.reports += 1;
      event.dictationId = current.dictation.id;
      event.captureClass = current.dictation.captureClass();
      event.attemptCount = current.reports;
      event.retry = current.reports > 1;
      if (current.started) event.totalDurationMs = Math.max(0, Date.now() - current.startedAt);
      const metrics = current.dictation.metrics?.();
      if (metrics) {
        if (metrics.stopToFinalMs !== undefined) {
          event.realtime = metrics.realtime;
          event.stopToFinalMs = metrics.stopToFinalMs;
        }
        if (metrics.asrFinishMs !== undefined) event.asrFinishMs = metrics.asrFinishMs;
        if (metrics.cleanupMs !== undefined) event.cleanupMs = metrics.cleanupMs;
        if (metrics.firstPreviewMs !== undefined) {
          event.firstPreviewMs = metrics.firstPreviewMs;
        }
        if (metrics.legacyFirstPreviewMs !== undefined) {
          event.legacyFirstPreviewMs = metrics.legacyFirstPreviewMs;
        }
        if (metrics.firstSpeechMs !== undefined) {
          event.firstSpeechMs = metrics.firstSpeechMs;
        }
        if (metrics.tokenMs !== undefined) event.tokenMs = metrics.tokenMs;
        if (metrics.wsOpenMs !== undefined) event.wsOpenMs = metrics.wsOpenMs;
        if (metrics.readyMs !== undefined) event.readyMs = metrics.readyMs;
        if (metrics.realtimeHedged) event.realtimeHedged = true;
        if (metrics.realtimeError !== undefined) event.realtimeError = metrics.realtimeError;
      }
    }
    emitVoiceTelemetry(event);
  } catch {
    // Instrumentation cannot change how the hold ended.
  }
};

/** Why a take that could not be transcribed stopped, for the card: the network or the service
 *  failed (`dropped`), recognition did (`failed`), the system took the press (`system`), or a
 *  native take was interrupted by the OS before any audio arrived (`mic-interrupted`). */
const failureReason = (take: Take, error: unknown): HoldInterruptReason | 'mic-interrupted' => {
  if (take.ending === 'cap') return 'cap';
  if (take.ending === 'system') return 'system';
  if (nativeCaptureEndReason(error) !== null) {
    const delivered = take.dictation.captureClass();
    if (take.awaitingLive || (!take.dictation.voiced() && (delivered === 'no_frames' || delivered === 'no_microphone'))) {
      return 'mic-interrupted';
    }
    return VOICE_HOLD_STARTING_CARD ? 'system' : 'dropped';
  }
  const failed = error instanceof VoiceTranscriptionError && (error.code === 'failed' || error.code === 'too_large' || error.code === 'empty');
  return failed ? 'failed' : 'dropped';
};

const vibrate = () => {
  try {
    navigator.vibrate?.(10);
  } catch {
    // Haptics are a nicety; a browser that refuses them changes nothing.
  }
};

/** `elsewhere`: whether a browser without the App's haptics buzzes instead. Its one buzz cannot
 *  tell two crossings apart, so only the crossing into cancel has it, as before. */
const impactFeedback = (style: NativeImpactStyle, elsewhere = true) => {
  void nativeHapticImpact(style).then((handled) => {
    if (!handled && elsewhere) vibrate();
  });
};

const cancelFeedback = () => {
  void nativeHapticNotify('warning').then((handled) => {
    if (!handled) vibrate();
  });
};

// The user allowed the microphone when a hold asked, in this page. iOS Safari can go on
// answering `prompt` to the permission query after that, which would turn every later press
// into another ask that never records; the stream it handed over is the better answer.
let allowedOnAsk = false;
// A take in this page opened the microphone: where the page cannot read the permission (Desktop
// cannot tell the Mac's own), a press may open it before the hold. Only a hold brings up a question.
let micOpenedHere = false;
// On Desktop the answer is the Mac's, kept by the system across launches: a macOS shell
// injects its document-start authorization snapshot (`window.__AVIBE_DESKTOP_MIC__`), and once
// a take opens the microphone the stored flag remembers it too, so a page's first press opens
// the microphone ahead of the hold. A Mac that withdrew it refuses with no question, and the
// page forgets both for the rest of its life.
const DESKTOP_MIC_OPENED_KEY = 'avibe.voice.desktopMicOpened';
const desktopStorage = (): Storage | null => {
  if (!isDesktopShell()) return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
};
const micOpenedBefore = (): boolean => {
  if (micOpenedHere || isDesktopMicAuthorized()) return true;
  try {
    return desktopStorage()?.getItem(DESKTOP_MIC_OPENED_KEY) === '1';
  } catch {
    return false;
  }
};
const noteMicOpened = (opened: boolean): void => {
  micOpenedHere = opened;
  if (!opened) ignoreDesktopMicAuthorization();
  try {
    const storage = desktopStorage();
    if (opened) storage?.setItem(DESKTOP_MIC_OPENED_KEY, '1');
    else storage?.removeItem(DESKTOP_MIC_OPENED_KEY);
  } catch {
    // Not kept: this page still knows.
  }
};

const isDesktopNativeVoice = (): boolean => hasDesktopNativeVoiceCapture() && appVoiceEnabled();

const newDesktopEarlyTakeId = (): string =>
  `d${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`;

const stopStream = (stream: MediaStream) => stream.getTracks().forEach((track) => track.stop());
/** Closes a microphone a press opened and no take used. */
const closeMic = (mic: Promise<MediaStream> | null) => {
  if (mic) void mic.then(stopStream, () => undefined);
};

let surfaceCount = 0;

const permissionState = async (): Promise<PermissionState | null> => {
  const native = await nativeVoicePermission();
  if (native) return native;
  // Desktop's website permission is not a fresh macOS TCC answer. An explicit
  // hold must reach getUserMedia, including after System Settings changed.
  if (isDesktopShell()) return null;
  try {
    const status = await navigator.permissions?.query({ name: 'microphone' as PermissionName });
    return status?.state ?? null;
  } catch {
    return null;
  }
};

/** Prompts the system for microphone access once: natively through the App whenever
 *  `voicePermissionRequest` is advertised (one road regardless of Lockdown Mode), or
 *  through WebKit's `getUserMedia` on older Apps and browsers. */
const requestMicrophonePermission = async (): Promise<void> => {
  if (hasNativeVoicePermissionRequest()) {
    const state = await nativeVoiceRequestPermission();
    if (state === 'granted') return;
    if (state === 'denied') throw new DOMException('Microphone permission denied', 'NotAllowedError');
    throw new TypeError('Microphone permission unavailable');
  }
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new TypeError('Microphone capture unavailable');
  }
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  stream.getTracks().forEach((track) => track.stop());
};

const microphoneFailure = (error: unknown): 'denied' | 'no-device' | 'mic-busy' | 'mic-failed' => {
  switch (micErrorName(error)) {
    case 'NotAllowedError':
    case 'SecurityError':
      return 'denied';
    case 'NotFoundError':
      return 'no-device';
    case 'NotReadableError':
      return 'mic-busy';
    default:
      return 'mic-failed';
  }
};

/** Distance from a point to a box: 0 inside. */
const outside = (box: DOMRect, x: number, y: number) =>
  Math.hypot(Math.max(box.left - x, 0, x - box.right), Math.max(box.top - y, 0, y - box.bottom));

export function useHoldToTalk(options: HoldToTalkOptions) {
  const latest = useRef(options);
  useEffect(() => {
    latest.current = options;
  });
  // In the iOS App the App records the take (lib/nativeVoiceCapture): its audio session is set
  // up here, with nothing started (no microphone indicator), so a hold starts at once.
  useEffect(() => {
    const prepare = () => {
      if (hasNativeVoiceCapture()) void nativeVoiceCapturePrepare();
    };
    return watchNativeCompatibilityReady(prepare);
  }, []);

  const [phase, setPhase] = useState<HoldPhase>('idle');
  const [over, setOverState] = useState<HoldOver>('home');
  const [settleFor, setSettleForState] = useState<HoldSettleFor | null>(null);
  const settleForRef = useRef<HoldSettleFor | null>(null);
  const [canDetachSend, setCanDetachSend] = useState(false);
  const [sendOut, setSendOut] = useState(false);
  const [streamingTidy, setStreamingTidy] = useState(false);
  const [interruptReason, setInterruptReason] = useState<HoldInterruptReason | null>(null);
  const [text, setText] = useState('');
  const [stash, setStash] = useState('');
  const [editText, setEditText] = useState('');
  const [seconds, setSeconds] = useState(0);
  const [progress, setProgress] = useState(0);
  const [ringDurationMs, setRingDurationMs] = useState<number | null>(null);
  const [outcome, setOutcome] = useState<HoldOutcome | null>(null);
  const [canUndoCancel, setCanUndoCancel] = useState(false);
  const [geo, setGeoState] = useState<VoiceArcGeo | null>(null);
  const [pointer, setPointerState] = useState<'touch' | 'mouse'>('touch');
  const [available, setAvailable] = useState<boolean | null>(null);
  const [canRetry, setCanRetry] = useState(false);
  // Settling, the take's words are still being transcribed (not yet on their way as a message):
  // the card offers to stop waiting for them.
  const [finalizing, setFinalizingState] = useState(false);
  // Live recognition stopped working during this take (lib/showPageVoiceDictation onLiveChange):
  // the card says so, and that the take is still being kept.
  const [liveUnavailable, setLiveUnavailable] = useState(false);
  // Sent speech went 3 s without any live preview echo (lib/showPageVoiceDictation onWeakConnection):
  // the card says so in the preview area while recording keeps going.
  const [weakConnection, setWeakConnection] = useState(false);
  // On iOS `voiceHold` 4+, true after `NATIVE_LIVE_GRACE_MS` without `live`, until `live` arrives
  // (keeps locked and armed cards showing the starting words and animation too).
  const [micStarting, setMicStarting] = useState(false);
  // True on iOS `voiceHold` 4+ from `recognised` / start until real audio (`live`) arrives, so
  // locked cards hide the "Tap to send" hint until the microphone is live.
  const [awaitingLiveState, setAwaitingLiveState] = useState(false);
  // How this take is recorded (lib/voiceRecording): through Web Audio, without it (no live words,
  // no level), or without it and getting no sound from the microphone.
  const [captureState, setCaptureState] = useState<VoiceCaptureState>('live');
  // The microphone's loudness for the card's meter: written as the take records, read each frame.
  const [level] = useState(createVoiceLevel);
  const maxFileBytes = useRef<number | null>(null);
  const availableRef = useRef<boolean | null>(null);

  const phaseRef = useRef<HoldPhase>('idle');
  const overRef = useRef<HoldOver>('home');
  const geoRef = useRef<VoiceArcGeo | null>(null);
  const pointerRef = useRef<'touch' | 'mouse'>('touch');
  const secondsRef = useRef(0);
  const textRef = useRef('');
  const stashRef = useRef('');
  const editTextRef = useRef('');
  const liveSnapshotRef = useRef<HoldLiveSnapshot>({ text: '', stash: '', seconds: 0, over: 'home' });
  const liveListenersRef = useRef(new Set<() => void>());
  const [liveStore] = useState<HoldLiveStore>(() => ({
    getSnapshot: () => liveSnapshotRef.current,
    subscribe: (listener) => {
      liveListenersRef.current.add(listener);
      return () => {
        liveListenersRef.current.delete(listener);
      };
    },
  }));
  const notifyLive = useCallback(() => {
    const prev = liveSnapshotRef.current;
    if (
      prev.text === textRef.current
      && prev.stash === stashRef.current
      && prev.seconds === secondsRef.current
      && prev.over === overRef.current
    ) return;
    liveSnapshotRef.current = {
      text: textRef.current,
      stash: stashRef.current,
      seconds: secondsRef.current,
      over: overRef.current,
    };
    for (const listener of [...liveListenersRef.current]) listener();
  }, []);
  const liveUnavailableRef = useRef(false);
  const undoRef = useRef<UndoSnapshot | null>(null);
  const press = useRef<Press | null>(null);
  const take = useRef<Take | null>(null);
  const retryingKeptTake = useRef(false);
  const retainedRetryText = useRef<{ take: Take; text: string } | null>(null);
  const clock = useRef<ReturnType<typeof setInterval> | null>(null);
  const startingTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const noSoundTimer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const armed = useRef(false);
  // Set while this hook releases the pointer itself, so its lostpointercapture is not the system's.
  const releasing = useRef(false);
  // The last pointer press was the gesture's (a tap it answered, a hold, a press given back, or a
  // press while a take is pending).
  const handled = useRef(false);
  const mounted = useRef(true);
  // A permission answer may arrive after another press, dismissal, or unmount.
  // Its stream is always stopped, but its error belongs only to the original ask.
  const permissionAsk = useRef<symbol | null>(null);
  // Reads the App's microphone answer again (below): the first allow is given to WebKit.
  const askMicRef = useRef<() => void>(() => undefined);
  // Triggers finishing the take on the 5-minute locked cap from inside the clock interval.
  const finishTakeRef = useRef<(how: 'send' | 'edit' | 'cancel' | 'system' | 'cap') => void>(() => undefined);

  const releaseBackgroundPause = useRef<(() => void) | null>(null);
  const toPhase = useCallback((next: HoldPhase) => {
    phaseRef.current = next;
    if (next === 'idle') {
      releaseBackgroundPause.current?.();
      releaseBackgroundPause.current = null;
    } else if (!releaseBackgroundPause.current) {
      releaseBackgroundPause.current = beginBackgroundWorkPause();
    }
    if (mounted.current) setPhase(next);
  }, []);
  const setOver = useCallback((next: HoldOver) => {
    if (overRef.current === next) return;
    overRef.current = next;
    notifyLive();
    if (mounted.current && !latest.current.isolateLiveState) setOverState(next);
  }, [notifyLive]);
  const setSettleFor = useCallback((next: HoldSettleFor | null) => {
    settleForRef.current = next;
    if (mounted.current) setSettleForState(next);
  }, []);
  const setGeo = useCallback((next: VoiceArcGeo | null) => {
    geoRef.current = next;
    if (mounted.current) setGeoState(next);
  }, []);
  const updateText = useCallback((next: string) => {
    if (textRef.current === next) return;
    textRef.current = next;
    notifyLive();
    if (mounted.current && !latest.current.isolateLiveState) setText(next);
  }, [notifyLive]);
  const updateStash = useCallback((next: string) => {
    if (stashRef.current === next) return;
    stashRef.current = next;
    notifyLive();
    if (mounted.current && !latest.current.isolateLiveState) setStash(next);
  }, [notifyLive]);
  const updateEditText = useCallback((next: string) => {
    editTextRef.current = next;
    if (mounted.current) setEditText(next);
  }, []);
  const updateSeconds = useCallback((next: number) => {
    if (secondsRef.current === next) return;
    secondsRef.current = next;
    notifyLive();
    if (mounted.current && !latest.current.isolateLiveState) setSeconds(next);
  }, [notifyLive]);
  const finalizingRef = useRef(false);
  const setFinalizing = useCallback((next: boolean) => {
    finalizingRef.current = next;
    if (mounted.current) setFinalizingState(next);
  }, []);

  const detachedPriorsRef = useRef<Take[]>([]);
  /** Hold takes set aside while creation was still pending (`target: 'home'`), so adoption
   *  migrates their persisted recovery target onto the real session id too. */
  const setAsideDictationsRef = useRef<Set<ShowPageVoiceDictation>>(new Set());
  const detachedSendMetadataRef = useRef<Record<string, unknown> | null>(null);
  const pendingPriorRef = useRef<{ promise: Promise<string | null>; token: symbol } | null>(null);
  const restoredSettleRef = useRef<symbol | null>(null);
  const activeSendRef = useRef<InFlightSend | null>(null);
  const inFlightSendsRef = useRef<Set<InFlightSend>>(new Set());
  const sendQueueRef = useRef<Promise<void> | null>(null);
  const attachPendingPrior = useCallback((promise: Promise<string | null>) => {
    const token = Symbol('restored-prior');
    pendingPriorRef.current = { promise, token };
    void promise.catch(() => null).then((prior) => {
      if (pendingPriorRef.current?.token !== token) return;
      pendingPriorRef.current = null;
      if (!mounted.current || phaseRef.current !== 'interrupted') return;
      if (prior?.trim()) updateText(joinVoiceText(prior.trim(), textRef.current));
    });
  }, [updateText]);
  const settlePriorTake = (prior: Take) => {
    if (prior.priorFailed) prior.dictation.detach();
    else prior.dictation.landed();
  };
  const landDetachedPriors = useCallback(() => {
    const priors = detachedPriorsRef.current;
    detachedPriorsRef.current = [];
    for (const prior of priors) settlePriorTake(prior);
  }, []);
  const abortDetachedPriors = useCallback(() => {
    const priors = detachedPriorsRef.current;
    detachedPriorsRef.current = [];
    for (const prior of priors) prior.dictation.abort();
  }, []);

  const clearUndo = useCallback((abortHeld = true) => {
    const saved = undoRef.current;
    undoRef.current = null;
    if (saved) {
      clearTimeout(saved.timer);
      if (abortHeld) {
        abortUndo(saved);
      }
    }
    if (mounted.current) setCanUndoCancel(false);
  }, []);

  /** Offers 「已取消 · 撤销」 for what was just cancelled; after 5 s it is thrown away. */
  const offerUndo = useCallback((saved: Omit<UndoSnapshot, 'timer'>) => {
    const timer = setTimeout(() => {
      const current = undoRef.current;
      if (!current || current.timer !== timer) return;
      undoRef.current = null;
      abortUndo(current);
      if (mounted.current) {
        setCanUndoCancel(false);
        if (phaseRef.current === 'idle') setOutcome((prev) => (prev === 'cancelled' ? null : prev));
      }
    }, UNDO_CANCEL_WINDOW_MS);
    undoRef.current = { ...saved, timer };
    if (mounted.current) {
      setOutcome('cancelled');
      setCanUndoCancel(true);
    }
  }, []);

  // Keep the screen awake for the whole length of a locked take (native iOS idleTimer + Web Wake Lock).
  useEffect(() => {
    if (phase !== 'locked') return;
    let cancelled = false;
    let sentinel: { release?: () => Promise<void> } | null = null;
    void nativeVoiceCaptureKeepAwake(true);
    const wakeLock = typeof navigator !== 'undefined'
      ? (navigator as Navigator & { wakeLock?: { request?: (type: 'screen') => Promise<{ release?: () => Promise<void> }> } }).wakeLock
      : undefined;
    if (wakeLock?.request) {
      void wakeLock.request('screen').then((lock) => {
        if (cancelled) void lock?.release?.().catch(() => undefined);
        else sentinel = lock;
      }).catch(() => undefined);
    }
    return () => {
      cancelled = true;
      void nativeVoiceCaptureKeepAwake(false);
      if (sentinel) void sentinel.release?.().catch(() => undefined);
    };
  }, [phase]);

  // Whether voice can work at all here: read once, as the composer does.
  useEffect(() => {
    mounted.current = true;
    let alive = true;
    const setAsideDictations = setAsideDictationsRef.current;
    const consentRead = beginVoiceConsentRead();
    apiFetch('/api/asr/status')
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => {
        if (!alive) return;
        const ok = Boolean(data?.available);
        availableRef.current = ok;
        setAvailable(ok);
        maxFileBytes.current = typeof data?.max_file_bytes === 'number' && data.max_file_bytes > 0 ? Math.floor(data.max_file_bytes) : null;
        noteVoiceStatus(data, consentRead);
        if (ok && voiceConsentForPress() === 'granted') primeCloudToken();
      })
      .catch(() => {
        if (!alive) return;
        availableRef.current = false;
        setAvailable(false);
      });
    return () => {
      alive = false;
      mounted.current = false;
      releaseBackgroundPause.current?.();
      releaseBackgroundPause.current = null;
      setAsideDictations.clear();
    };
  }, []);

  const stopClock = useCallback(() => {
    if (clock.current) clearInterval(clock.current);
    clock.current = null;
  }, []);

  const startClockFor = useCallback((current: Take) => {
    stopClock();
    clock.current = setInterval(() => {
      if (!mounted.current || take.current !== current) return;
      if (current.awaitingLive && !current.noSoundShown) return;
      const clockOrigin = current.liveAt ?? current.startedAt;
      const elapsed = current.offsetSeconds + Math.floor((Date.now() - clockOrigin) / 1000);
      if (phaseRef.current === 'locked' && elapsed >= LOCKED_MAX_SECONDS) {
        updateSeconds(LOCKED_MAX_SECONDS);
        finishTakeRef.current('cap');
        return;
      }
      updateSeconds(elapsed);
    }, 250);
  }, [stopClock, updateSeconds]);

  const clearLiveTimers = useCallback(() => {
    if (startingTimer.current) clearTimeout(startingTimer.current);
    startingTimer.current = null;
    if (noSoundTimer.current) clearTimeout(noSoundTimer.current);
    noSoundTimer.current = null;
  }, []);

  const releasePointer = useCallback(() => {
    const current = press.current;
    press.current = null;
    if (!current) return;
    clearTimeout(current.timer);
    if (current.ringTimer) clearTimeout(current.ringTimer);
    current.ringTimer = null;
    if (mounted.current) {
      setProgress(0);
      setRingDurationMs(null);
    }
    current.unfollow?.();
    current.ends?.();
    if (current.micTimer) clearTimeout(current.micTimer);
    closeMic(current.mic);
    current.mic = null;
    if (current.earlyNativeTake) {
      void desktopVoiceStop(current.earlyNativeTake);
      current.earlyNativeTake = null;
    }
    releasing.current = true;
    try {
      if (current.element.hasPointerCapture?.(current.pointerId)) current.element.releasePointerCapture(current.pointerId);
    } catch {
      // The pointer is already gone.
    } finally {
      releasing.current = false;
    }
  }, []);

  const reset = useCallback(() => {
    stopClock();
    clearLiveTimers();
    level.reset();
    armed.current = false;
    setOver('home');
    geoRef.current = null;
    liveUnavailableRef.current = false;
    setFinalizing(false);
    settleForRef.current = null;
    if (!mounted.current) return;
    setSettleForState(null);
    setCanDetachSend(false);
    setSendOut(false);
    setStreamingTidy(false);
    setGeoState(null);
    updateText('');
    updateStash('');
    updateEditText('');
    updateSeconds(0);
    setProgress(0);
    setRingDurationMs(null);
    setInterruptReason(null);
    setCanRetry(false);
    setLiveUnavailable(false);
    setWeakConnection(false);
    setMicStarting(false);
    setAwaitingLiveState(false);
    setCaptureState('live');
  }, [clearLiveTimers, level, setFinalizing, setOver, stopClock, updateEditText, updateSeconds, updateStash, updateText]);

  /** Permanently detaches a suspended or active background send once a genuine new hold begins
   *  (or an explicit non-tap outcome replaces the surface). */
  const commitDetachedSend = useCallback((sending: InFlightSend | null) => {
    if (!sending) return;
    sending.suspended = false;
    sending.detached = true;
    if (activeSendRef.current === sending) {
      activeSendRef.current = null;
      if (mounted.current) {
        setCanDetachSend(false);
        setSendOut(false);
      }
    }
    if (sending.pendingOutcome) {
      const { ok, blockedByLock } = sending.pendingOutcome;
      sending.pendingOutcome = undefined;
      if (!ok) {
        for (const prior of sending.detachedPriors) prior.dictation.detach();
        sending.take?.priorTakes?.forEach((prior) => prior.dictation.detach());
        if (sending.take) sending.take.priorTakes = undefined;
        sending.take?.dictation.detach();
        if (!blockedByLock) latest.current.onUnsentAway?.(keptForLater(sending.take));
      }
    }
    detachedSendMetadataRef.current = null;
    pendingPriorRef.current = null;
    restoredSettleRef.current = null;
  }, []);

  /** Re-attaches an earlier in-flight send when a press started over it ends as a tap, scroll, or
   *  pre-hold cancel, replaying any outcome that arrived while the finger was down. */
  const reattachSuspendedSend = useCallback((sending: InFlightSend | null): boolean => {
    if (!sending || sending.detached) return false;
    sending.suspended = false;
    latest.current.onPressReattached?.();
    if (sending.pendingOutcome) {
      const { ok, words, blockedByLock } = sending.pendingOutcome;
      sending.pendingOutcome = undefined;
      if (!mounted.current) return true;
      if (ok) {
        take.current = null;
        detachedSendMetadataRef.current = null;
        reset();
        updateText(words);
        toPhase('idle');
        setOutcome('sent');
        return true;
      }
      if (blockedByLock && sending.detachable) {
        for (const prior of sending.detachedPriors) prior.dictation.detach();
        sending.take?.priorTakes?.forEach((prior) => prior.dictation.detach());
        if (sending.take) sending.take.priorTakes = undefined;
        sending.take?.dictation.detach();
        take.current = null;
        reset();
        toPhase('idle');
        return true;
      }
      take.current = sending.take;
      if (sending.detachedPriors.length) detachedPriorsRef.current.push(...sending.detachedPriors);
      setFinalizing(false);
      setSettleFor(null);
      setMicStarting(false);
      setAwaitingLiveState(false);
      setInterruptReason('send-failed');
      updateText(words);
      updateStash('');
      setCanRetry(false);
      toPhase('interrupted');
      return true;
    }
    if (activeSendRef.current === sending && mounted.current) {
      take.current = sending.take;
      updateText(sending.words);
      updateStash('');
      updateSeconds(sending.seconds);
      setFinalizing(false);
      setSettleFor('send');
      setCanDetachSend(sending.detachable);
      setSendOut(Boolean(sending.out));
      toPhase('settling');
      return true;
    }
    return false;
  }, [reset, setFinalizing, setSettleFor, toPhase, updateSeconds, updateStash, updateText]);

  /** The press is over with nothing to keep: back to rest, saying how it ended. */
  const end = useCallback((
    how: HoldOutcome | null,
    telemetry?: { outcome: VoiceTelemetryOutcome; interruptReason?: VoiceTelemetryEvent['interruptReason'] },
  ) => {
    const stashedSend = press.current?.overSend ?? null;
    if (press.current) press.current.overSend = null;
    if (how !== 'asking') permissionAsk.current = null;
    if (telemetry) {
      reportHold(
        telemetry.outcome,
        take.current,
        telemetry.interruptReason ? { interruptReason: telemetry.interruptReason } : {},
      );
    } else if (how) {
      reportHold(TELEMETRY_OUTCOME[how], take.current);
    }
    // Over before the page had taken the App's take: the App drops it now, not after its wait.
    if (take.current?.adopt && !take.current.started) void nativeVoiceHoldReject(take.current.adopt);
    if (take.current?.desktopAdopt && !take.current.started) void desktopVoiceStop(take.current.desktopAdopt);
    // Nothing of the take is kept: its stored copy goes too (a no-op once it was discarded).
    // Ruling 7: on any non-cancel ending (no-sound, too-short, mic failure, interruption), a
    // failed earlier recording from Cancel + Undo is detached to pending voice items so it can
    // still be retried; only the user's own Cancel or App Lock (`how` is null or 'cancelled')
    // deletes it.
    pendingPriorRef.current = null;
    restoredSettleRef.current = null;
    detachedSendMetadataRef.current = null;
    const preserveFailedPrior = how !== null && how !== 'cancelled';
    if (preserveFailedPrior) {
      const priors = detachedPriorsRef.current;
      detachedPriorsRef.current = [];
      for (const prior of priors) {
        if (prior.priorFailed) prior.dictation.detach();
        else prior.dictation.abort();
      }
      take.current?.priorTakes?.forEach((prior) => {
        if (prior.priorFailed) prior.dictation.detach();
        else prior.dictation.abort();
      });
    } else {
      abortDetachedPriors();
      take.current?.priorTakes?.forEach((prior) => prior.dictation.abort());
    }
    take.current?.dictation.abort();
    take.current = null;
    retryingKeptTake.current = false;
    retainedRetryText.current = null;
    releasePointer();
    reset();
    if (how === null && stashedSend && !stashedSend.detached) {
      if (reattachSuspendedSend(stashedSend)) return;
    } else if (stashedSend) {
      commitDetachedSend(stashedSend);
    }
    toPhase('idle');
    if (how && mounted.current) setOutcome(how);
  }, [abortDetachedPriors, commitDetachedSend, reattachSuspendedSend, releasePointer, reset, toPhase]);

  useEffect(() => desktopVoiceLock.onInvalidate(() => {
    // Retrying an already kept take owns no microphone; preserve that take but
    // invalidate the new attempt's UI/send continuation.
    if (retryingKeptTake.current) {
      setFinalizing(false); toPhase('interrupted'); return;
    }
    // Already submitted work and explicitly kept interrupted takes are not retracted.
    if (press.current || phaseRef.current === 'pressing' || phaseRef.current === 'listening'
      || phaseRef.current === 'recording' || phaseRef.current === 'armed' || phaseRef.current === 'locked'
      || (phaseRef.current === 'settling' && finalizingRef.current)) end(null);
  }), [end, setFinalizing, toPhase]);

  useEffect(() => desktopVoiceLock.onUnlock(() => {
    const retained = retainedRetryText.current;
    retainedRetryText.current = null;
    if (retained && take.current === retained.take && phaseRef.current === 'interrupted') {
      updateText(retained.text); updateStash(''); setCanRetry(false);
    }
  }), [updateStash, updateText]);

  /** The take ended without a send: keep what was heard until the user decides. */
  const interrupt = useCallback((
    reason: HoldInterruptReason,
    heard: string,
    telemetryOverride?: VoiceTelemetryEvent['interruptReason'],
  ) => {
    const telemetryReason = telemetryOverride ?? (reason === 'cap' ? 'system' : reason);
    reportHold('interrupted', take.current, { interruptReason: telemetryReason });
    stopClock();
    clearLiveTimers();
    level.reset();
    releasePointer();
    armed.current = false;
    setOver('home');
    setSettleFor(null);
    setFinalizing(false);
    if (!mounted.current) return;
    setMicStarting(false);
    setAwaitingLiveState(false);
    setInterruptReason(reason);
    updateText(heard);
    updateStash('');
    setCanRetry(Boolean(take.current?.dictation.canRetry()));
    toPhase('interrupted');
  }, [clearLiveTimers, level, releasePointer, setFinalizing, setOver, setSettleFor, stopClock, toPhase, updateStash, updateText]);

  /** True once a take's words have left for the server (`deliver(..., 'send')` awaiting `send`),
   *  are fully backed by its own durable `keep` take (no memory-only Cancel+Undo prefix/prior),
   *  and no longer own transcription or inline editing: a new hold is accepted immediately so a
   *  slow `POST /messages` never deadlocks the microphone without risking word loss. */
  const isSendingInBackground = useCallback(() => (
    phaseRef.current === 'settling'
    && !finalizingRef.current
    && settleForRef.current === 'send'
    && Boolean(activeSendRef.current?.detachable)
  ), []);

  /** Suspends the active background send during `'pressing'` without detaching it yet, so a tap
   *  or scroll that never becomes a hold seamlessly restores its `'settling'` / outcome state. */
  const suspendInFlightSend = useCallback((): InFlightSend | null => {
    const sending = activeSendRef.current;
    if (!sending || !sending.detachable) return null;
    sending.suspended = true;
    take.current = null;
    return sending;
  }, []);

  /** Releases the surface immediately for a hands-free (`startLocked`) hold over an in-flight send. */
  const detachInFlightSend = useCallback(() => {
    commitDetachedSend(activeSendRef.current);
    take.current = null;
    reset();
    toPhase('idle');
  }, [commitDetachedSend, reset, toPhase]);

  const deliver = useCallback(async (words: string, mode: 'send' | 'edit-send' = 'send') => {
    const current = take.current;
    const extraMetadata = current ? current.sendMetadata : detachedSendMetadataRef.current;
    const baseMetadata: VoiceMessageMetadata = extraMetadata
      ? { ...extraMetadata, ...VOICE_MESSAGE_METADATA }
      : VOICE_MESSAGE_METADATA;
    const ownedDetachedPriors = detachedPriorsRef.current.splice(0);
    // Only allow a follow-up hold to detach this send when its own durable keeper holds 100% of
    // `words` (never when Cancel+Undo prefixText, prior takes, or a keep-less pending topic own
    // words that `dictation.detach()` alone would not preserve).
    const detachable = mode === 'send'
      && current !== null
      && current.hasKeep
      && !current.prefixText.trim()
      && !current.priorPromise
      && !(current.priorTakes?.length)
      && ownedDetachedPriors.length === 0;
    const inFlight: InFlightSend = {
      take: current,
      detachedPriors: ownedDetachedPriors,
      words,
      seconds: secondsRef.current,
      detachable,
      detached: false,
      suspended: false,
    };
    inFlightSendsRef.current.add(inFlight);
    if (mounted.current) setSendOut(false);
    if (mode === 'send') {
      activeSendRef.current = inFlight;
      if (mounted.current) setCanDetachSend(detachable);
    } else if (mounted.current) {
      setCanDetachSend(false);
    }
    // The words are on their way as a message: a cancel could no longer take it back.
    setFinalizing(false);
    setSettleFor(mode);
    toPhase('settling');
    // Snapshot multi-target send recipients and staged composer attachments synchronously before
    // any FIFO queue wait.
    const prepared = latest.current.prepareSend?.();
    const sendFn = typeof prepared === 'function' ? prepared : prepared?.send;
    const cancelPrepared = typeof prepared === 'function' ? undefined : prepared?.cancel;
    // Serialize outgoing voice sends in strict FIFO order so a fast second take can never
    // overtake a slow earlier send on the wire, while keeping hold capture free immediately.
    const priorSend = sendQueueRef.current;
    let releaseSendQueue!: () => void;
    const queueSlot = new Promise<void>((resolve) => { releaseSendQueue = resolve; });
    sendQueueRef.current = queueSlot;
    let ok = false;
    let blockedByLock = false;
    let invoked = false;
    let sendClientId: string | undefined;
    try {
      if (priorSend) await priorSend;
      if (mounted.current && desktopVoiceLock.allowed()) {
        invoked = true;
        inFlight.out = true;
        if (activeSendRef.current === inFlight) setSendOut(true);
        let sendMetadata: VoiceMessageMetadata = baseMetadata;
        if (current && (current.hasKeep || current.sendClientId)) {
          sendClientId = current.sendClientId && current.sendClientWords === words
            ? current.sendClientId
            : newClientMessageId();
          current.sendClientId = sendClientId;
          current.sendClientWords = words;
          current.dictation.setSendClientId?.(sendClientId);
          sendMetadata = { ...baseMetadata, ...clientMessageMetadata(sendClientId) };
        }
        ok = await (sendFn ?? latest.current.send)(words, sendMetadata).catch(() => false);
      } else if (mounted.current && !desktopVoiceLock.allowed()) {
        blockedByLock = true;
      }
    } finally {
      if (!invoked) cancelPrepared?.();
      if (sendQueueRef.current === queueSlot) sendQueueRef.current = null;
      releaseSendQueue();
    }
    inFlightSendsRef.current.delete(inFlight);
    if (activeSendRef.current === inFlight) {
      activeSendRef.current = null;
      if (mounted.current) {
        setCanDetachSend(false);
        setSendOut(false);
      }
    }
    // The words landed: the kept copy goes, whether or not this surface is still here.
    if (ok) {
      for (const prior of inFlight.detachedPriors) settlePriorTake(prior);
      current?.priorTakes?.forEach(settlePriorTake);
      if (current) current.priorTakes = undefined;
      current?.dictation.landed();
      reportHold('sent', current);
      if (inFlight.suspended && !inFlight.detached) {
        inFlight.pendingOutcome = { ok: true, words, blockedByLock: false };
        return;
      }
      if (!mounted.current || inFlight.detached || take.current !== current) return;
      take.current = null;
      detachedSendMetadataRef.current = null;
      reset();
      updateText(words);
      toPhase('idle');
      setOutcome('sent');
      return;
    }
    // A certain refusal (4xx / explicitly retired Delivery) proves the server did not take this
    // client_message_id (or will refuse it for good): clear it before detaching or offering retry
    // so the next attempt uses a fresh id. An uncertain 5xx / lost connection keeps it persisted.
    if (sendClientId && consumeCertainSendRefusal(sendClientId)) {
      if (current && current.sendClientId === sendClientId) {
        current.sendClientId = undefined;
        current.sendClientWords = undefined;
      }
      current?.dictation.setSendClientId?.(undefined);
    }
    if (inFlight.suspended && !inFlight.detached) {
      inFlight.pendingOutcome = { ok: false, words, blockedByLock };
      return;
    }
    // If App Lock blocked a keeper-backed queued send, or a new hold took over (or the surface
    // unmounted) while this send was in flight, never clobber the active take or show an error card
    // over a locked screen: release the kept voice take(s) into pending voice messages. When App
    // Lock blocks a non-detachable send (e.g. Cancel+Undo prefix only in memory), keep the
    // send-failed card so zero words are lost.
    if ((blockedByLock && inFlight.detachable) || inFlight.detached || !mounted.current || take.current !== current) {
      for (const prior of inFlight.detachedPriors) prior.dictation.detach();
      current?.priorTakes?.forEach((prior) => prior.dictation.detach());
      if (current) current.priorTakes = undefined;
      current?.dictation.detach();
      if (blockedByLock && inFlight.detachable && !inFlight.detached && mounted.current && take.current === current) {
        take.current = null;
        detachedSendMetadataRef.current = null;
        reset();
        toPhase('idle');
      }
      if (!blockedByLock && desktopVoiceLock.allowed()) latest.current.onUnsentAway?.(keptForLater(current));
      return;
    }
    // Still attached to this surface: restore prior takes so "Send again" settles them on retry.
    if (inFlight.detachedPriors.length) {
      detachedPriorsRef.current.push(...inFlight.detachedPriors);
    }
    interrupt('send-failed', words);
    // A failed send has nothing to transcribe again: it is sent again.
    setCanRetry(false);
  }, [interrupt, reset, setFinalizing, setSettleFor, toPhase, updateText]);

  /** Finishes an Edit choice with the tidied (or raw fallback) words: composer lands in draft and
   *  returns to idle; avatar enters inline `editing` in the card. */
  const landEdit = useCallback((current: Take | null, words: string) => {
    const cleaned = words.trim();
    if (!cleaned) {
      end('too-short');
      return;
    }
    setFinalizing(false);
    setSettleFor(null);
    if (latest.current.onEdit) {
      landDetachedPriors();
      current?.priorTakes?.forEach(settlePriorTake);
      if (current) current.priorTakes = undefined;
      current?.dictation.landed();
      if (take.current === current) {
        take.current = null;
        detachedSendMetadataRef.current = null;
      }
      reset();
      toPhase('idle');
      latest.current.onEdit(cleaned);
      return;
    }
    // Avatar inline edit: keep the take until Send or Cancel so a failed send can still recover.
    if (!mounted.current) return;
    updateEditText(editTextRef.current || cleaned);
    updateText(cleaned);
    updateStash('');
    toPhase('editing');
  }, [end, landDetachedPriors, reset, setFinalizing, setSettleFor, toPhase, updateEditText, updateStash, updateText]);

  const resolveCombinedWords = useCallback(async (current: Take, words: string): Promise<string> => {
    const prior = current.priorPromise ? (await current.priorPromise.catch(() => null))?.trim() ?? '' : '';
    return joinVoiceText(joinVoiceText(prior, current.prefixText), words);
  }, []);

  const settle = useCallback((current: Take, words: string) => {
    if (take.current !== current || current.ending === 'cancel' || current.ending === 'undo-hold') return;
    void resolveCombinedWords(current, words).then((combined) => {
      if (take.current !== current || current.ending === 'cancel' || current.ending === 'undo-hold') return;
      if (current.ending === 'edit') {
        const heard = combined.trim() || joinVoiceText(current.prefixText, `${current.heard.text}${current.heard.stash}`.trim());
        landEdit(current, heard);
        return;
      }
      // Only a release (or Send tap) sends. A take that ended any other way — the system took the
      // press, the 5-minute locked cap elapsed, or another voice surface took the microphone
      // mid-hold and finished it — keeps its words.
      if (current.ending !== 'send') {
        const reason: HoldInterruptReason = current.ending === 'cap' ? 'cap' : 'system';
        if (current.ending === 'none') current.ending = 'system';
        const heard = combined.trim() || joinVoiceText(current.prefixText, `${current.heard.text}${current.heard.stash}`.trim());
        if (heard) interrupt(reason, heard);
        else end('cancelled');
        return;
      }
      const finalWords = combined.trim();
      if (!finalWords) {
        end('too-short');
        return;
      }
      if (
        current.streamingCleanup
        && mounted.current
        && current.dictation.cleanupOutcome?.() !== 'fallback'
      ) {
        // Flip the final stretch to normal ink before sending when cleanup succeeded
        // (the server stops one character shy of the end when streaming). When cleanup
        // fell back mid-stream, keep the untidied rest muted and the card still until
        // the message lands so untidied words never flash as finished.
        updateText(finalWords);
        updateStash('');
      }
      void deliver(finalWords);
    });
  }, [deliver, end, interrupt, landEdit, resolveCombinedWords, updateStash, updateText]);

  const fail = useCallback((current: Take, error: unknown) => {
    if (take.current !== current || current.ending === 'cancel' || current.ending === 'undo-hold') return;
    if (error instanceof VoiceTranscriptionError && error.code === 'cancelled') {
      // Never leave a settling hold-to-talk card stuck on "finishing" when an
      // inner transcription rejects with cancelled while the user already let go.
      if (current.ending === 'send' || current.ending === 'edit') {
        const localRaw = `${current.heard.text}${current.heard.stash}`.trim();
        const combined = joinVoiceText(current.prefixText, localRaw).trim();
        if (current.ending === 'edit' && combined) {
          landEdit(current, combined);
        } else {
          interrupt('failed', combined);
        }
      }
      return;
    }
    const nativeInterrupted = nativeCaptureEndReason(error) !== null;
    // Ruling 6: a start that never answered keeps today's `micFailed` (except an awaiting-live
    // take whose native capture ended as interrupted before `adopt` resolved).
    if (!current.started && !(current.awaitingLive && nativeInterrupted)) {
      // The microphone never opened while the press was still on: refused, or no microphone.
      allowedOnAsk = false;
      // Refused: not known to be allowed any more. Busy or missing says nothing of the answer:
      // this page forgets it (as before), a later page keeps it.
      if (microphoneFailure(error) === 'denied') noteMicOpened(false);
      else micOpenedHere = false;
      // If this was an undo-resumed take that already carried prior words, keep them as
      // interrupted instead of dropping them when restarting the microphone fails.
      if (current.prefixText.trim() || current.priorPromise) {
        if (current.priorPromise) {
          void resolveCombinedWords(current, '').then((combined) => {
            if (take.current !== current) return;
            if (combined.trim()) interrupt('system', combined.trim());
            else end(microphoneFailure(error));
          });
          return;
        }
        interrupt('system', current.prefixText.trim());
        return;
      }
      end(microphoneFailure(error));
      return;
    }
    const localRaw = `${current.heard.text}${current.heard.stash}`.trim();
    const handleResolvedFailure = (combined: string) => {
      if (take.current !== current || current.ending === 'cancel' || current.ending === 'undo-hold') return;
      const trimmed = combined.trim();
      // Edit fallback: if the tidy pass fails, land the raw words already heard.
      if (current.ending === 'edit' && trimmed) {
        landEdit(current, trimmed);
        return;
      }
      // Finding 1 / Ruling 3 / Ruling 7: if still awaiting real audio and no words reached the
      // card, report `mic-interrupted` and show `noSound` instead of blaming the user for silence
      // (`end()` detaches any failed prior recording to pending voice items).
      if (current.awaitingLive && !trimmed) {
        end('no-sound', { outcome: 'interrupted', interruptReason: 'mic-interrupted' });
        return;
      }
      // Nothing recognized in a take the microphone heard as silence: if an undo-resumed take
      // already had prior words, deliver/edit them instead of dropping them as silence.
      if (error instanceof VoiceTranscriptionError && error.code === 'empty' && !current.dictation.voiced()) {
        if (trimmed) {
          if (current.ending === 'edit') landEdit(current, trimmed);
          else if (current.ending === 'send') void deliver(trimmed);
          else interrupt(current.ending === 'cap' ? 'cap' : 'system', trimmed);
          return;
        }
        // A microphone that delivered no sound at all, or one the system held, is not a silence.
        const delivered = current.dictation.captureClass();
        end(delivered === 'no_frames' ? 'no-sound' : delivered === 'muted' ? 'mic-busy' : 'too-short');
        return;
      }
      const reason = failureReason(current, error);
      if (reason === 'mic-interrupted') {
        if (trimmed) {
          if (VOICE_HOLD_STARTING_CARD) interrupt('system', trimmed);
          else interrupt('dropped', trimmed, 'mic-interrupted');
          return;
        }
        if (VOICE_HOLD_STARTING_CARD) {
          end('no-sound', { outcome: 'interrupted', interruptReason: 'mic-interrupted' });
        } else {
          // Ruling 7 stays on even with the new look off: detach any failed prior take so it goes
          // to pending voice items rather than being stranded on an empty interrupted card.
          if (current.priorTakes?.length) {
            const remaining: Take[] = [];
            for (const prior of current.priorTakes) {
              if (prior.priorFailed) prior.dictation.detach();
              else remaining.push(prior);
            }
            current.priorTakes = remaining.length ? remaining : undefined;
          }
          interrupt('dropped', '', 'mic-interrupted');
        }
        return;
      }
      interrupt(reason, trimmed);
    };
    if (current.priorPromise) {
      void resolveCombinedWords(current, localRaw).then(handleResolvedFailure);
      return;
    }
    handleResolvedFailure(joinVoiceText(current.prefixText, localRaw));
  }, [deliver, end, interrupt, landEdit, resolveCombinedWords]);

  type StartTakeExtra = {
    locked?: boolean;
    offsetSeconds?: number;
    prefixText?: string;
    priorPromise?: Promise<string | null>;
    priorTakes?: Take[];
    sendMetadata?: Record<string, unknown> | null;
    /** Preserves the original recognition timestamp across `NATIVE_HOLD_GONE` recovery. */
    recognisedAt?: number;
  };
  // The take's own start, for the one case where a take starts another (below).
  const restartTake = useRef<(
    granted: boolean,
    pressedAt: number,
    sendMetadata: Record<string, unknown> | null,
    recognisedAt?: number,
    locked?: boolean,
  ) => void>(() => undefined);

  /** Real audio has arrived for a `voiceHold` 4+ take (App `live` event, first non-zero PCM
   *  sample on a page-started take, or live transcript words on the card): leave any starting or
   *  no-sound state, start the clock from now (unless it already started at 5 s from `recognised`),
   *  and give the one speak-now vibration when the App did not. */
  const markTakeLive = useCallback((current: Take, opts?: { vibrate?: boolean }) => {
    if (take.current !== current || !current.awaitingLive || current.ending !== 'none') return;
    clearLiveTimers();
    current.awaitingLive = false;
    current.startingShown = false;
    const hadNoSound = Boolean(current.noSoundShown);
    current.noSoundShown = false;
    // Rule 11: if the clock already started running from `recognised` at 5 s, keep that origin so
    // the clock never jumps back when sound arrives later.
    if (!hadNoSound) current.liveAt = Date.now();
    if (mounted.current) {
      setMicStarting(false);
      setAwaitingLiveState(false);
      if (hadNoSound) setCaptureState('live');
    }
    if (phaseRef.current === 'starting') {
      const heard = joinVoiceText(current.prefixText, `${current.heard.text}${current.heard.stash}`.trim());
      toPhase(heard ? 'recording' : 'listening');
    }
    // Ruling 9: the vibration at `live` comes wherever the finger is, on every surface.
    if (opts?.vibrate) {
      impactFeedback('medium');
    }
  }, [clearLiveTimers, toPhase]);

  // `adopt`: the App recognised this hold itself and has been recording since touch-down; the
  // take is that one, taken.
  const startTakeWithRuntime = useCallback((
    voiceRuntime: VoiceRuntime,
    granted: boolean,
    pressedAt: number,
    adopt?: string,
    extra: StartTakeExtra = {},
  ) => {
    const overSend = press.current?.overSend ?? null;
    if (press.current) press.current.overSend = null;
    if (overSend) commitDetachedSend(overSend);
    const startupAsk = isDesktopShell() ? Symbol('capture-start') : null;
    if (startupAsk) permissionAsk.current = startupAsk;
    const keep = latest.current.keep?.();
    const desktopNative = isDesktopNativeVoice();
    const nativeCapture = desktopNative
      ? true
      : (hasNativeVoiceCapture() && !hasDesktopNativeVoiceCapture() && (granted || isAndroidNativeShell()));
    const desktopAdopt = !adopt && desktopNative ? press.current?.earlyNativeTake ?? null : null;
    const pageMic = !adopt && !nativeCapture;
    // Ruling 1: inside the App with `voiceHold` 4+, even holds the App does not follow (Bot strip,
    // unfollowed surfaces, `gone` fallback) show the card at start and wait for first non-zero
    // samples before vibrating and leaving the starting state.
    const pageLiveWait = !adopt && nativeCapture && hasNativeVoiceHoldLive();
    const awaitingLive = Boolean((adopt || pageLiveWait) && hasNativeVoiceHoldLive());
    const now = Date.now();
    const recognisedAt = extra.recognisedAt ?? now;
    const elapsedSinceRecognised = Math.max(0, now - recognisedAt);
    const alreadyNoSound = awaitingLive && elapsedSinceRecognised >= NATIVE_NO_SOUND_MS;
    const alreadyPastGrace = awaitingLive && !alreadyNoSound && elapsedSinceRecognised >= NATIVE_LIVE_GRACE_MS;
    // The microphone the press opened is this take's from here: it records from now on.
    const opened = pageMic ? press.current?.mic ?? null : null;
    const holdStart = (pageMic || desktopNative) ? press.current?.holdStart ?? null : null;
    if (press.current) {
      if (press.current.micTimer) clearTimeout(press.current.micTimer);
      press.current.micTimer = null;
      if (opened) press.current.mic = null;
      if (desktopAdopt) press.current.earlyNativeTake = null;
    }
    const prefixText = extra.prefixText ?? '';
    const offsetSeconds = extra.offsetSeconds ?? 0;
    const dictation = new voiceRuntime.ShowPageVoiceDictation({
      entry: 'hold',
      pressedAt,
      // The page's own take of a press the App did not follow, or could not record: why.
      ...(!adopt && press.current?.miss ? { holdMiss: press.current.miss } : {}),
      ...(holdStart ? { holdStart } : {}),
      ...((pageMic || desktopNative) && latest.current.holdSurface ? { holdSurface: latest.current.holdSurface } : {}),
      ...(adopt
        ? { nativeCapture: { adopt } }
        : desktopAdopt
          ? { nativeCapture: { desktopAdopt } }
          : nativeCapture
            ? { nativeCapture: true }
            : {}),
      before: prefixText,
      after: '',
      context: latest.current.context?.(),
      ...(opened ? { stream: opened } : {}),
      maxFileBytes: maxFileBytes.current,
      ...(keep ? { keep: { ...keep, intent: 'send' as const } } : {}),
      onLiveChange: (live) => {
        if (take.current === current && mounted.current) {
          liveUnavailableRef.current = !live;
          setLiveUnavailable(!live);
        }
      },
      onWeakConnection: (weak) => {
        if (take.current === current && current.ending === 'none' && mounted.current) {
          setWeakConnection(weak);
        }
      },
      onCaptureState: (state) => {
        if (take.current !== current || !mounted.current) return;
        if (current.noSoundShown && state === 'live') return;
        setCaptureState(state);
      },
      ...(pageLiveWait
        ? {
            onAudio: () => {
              markTakeLive(current, { vibrate: true });
            },
          }
        : {}),
      onLevel: (rms) => {
        if (take.current !== current) return;
        if (current.pageLiveWait && current.awaitingLive && rms > 0) {
          markTakeLive(current, { vibrate: true });
        }
        level.set(rms);
      },
      onPreviewParts: (preview) => {
        if (take.current !== current || current.ending !== 'none') return;
        current.heard = preview;
        if (!mounted.current) return;
        updateText(joinVoiceText(current.prefixText, preview.text));
        updateStash(preview.stash);
        if (`${preview.text}${preview.stash}`.trim()) {
          if (current.awaitingLive) {
            markTakeLive(current, { vibrate: Boolean(current.locked || current.pageLiveWait) });
          }
          if (phaseRef.current === 'listening' || phaseRef.current === 'starting') toPhase('recording');
        }
      },
      onCleanupProgress: (progress) => {
        if (take.current !== current || current.ending !== 'send' || !mounted.current) return;
        if (!current.streamingCleanup) return;
        updateText(joinStreamedVoiceText(current.prefixText, progress.text, progress.rest));
        updateStash(progress.rest);
      },
    });
    const current: Take = {
      dictation,
      hasKeep: Boolean(keep),
      startedAt: recognisedAt,
      started: false,
      ending: 'none',
      granted,
      heard: { text: '', stash: '' },
      reports: 0,
      locked: extra.locked,
      offsetSeconds,
      prefixText,
      ...(extra.priorPromise ? { priorPromise: extra.priorPromise } : {}),
      ...(extra.priorTakes?.length ? { priorTakes: extra.priorTakes } : {}),
      ...(adopt ? { adopt } : {}),
      ...(awaitingLive ? { awaitingLive: true, startingShown: alreadyPastGrace, noSoundShown: alreadyNoSound } : {}),
      ...(pageLiveWait ? { pageLiveWait: true } : {}),
      ...(desktopAdopt ? { desktopAdopt } : {}),
      sendMetadata: extra.sendMetadata ?? null,
    };
    take.current = current;
    detachedSendMetadataRef.current = null;
    stopClock();
    clearLiveTimers();
    if (mounted.current) {
      setWeakConnection(false);
      setStreamingTidy(false);
      setMicStarting(alreadyPastGrace);
      setAwaitingLiveState(awaitingLive);
      setCaptureState(alreadyNoSound ? 'no_sound' : 'live');
    }
    // The last take's words (kept for its toast) are not this one's (except when undo-resuming).
    updateText(prefixText);
    updateStash('');
    const initialSeconds = alreadyNoSound
      ? offsetSeconds + Math.floor(elapsedSinceRecognised / 1000)
      : offsetSeconds;
    updateSeconds(initialSeconds);
    // The card appears at once at `recognised` (or page take start on `voiceHold` 4+). On
    // `voiceHold` 4+, if real audio (`live`) has not arrived after `NATIVE_LIVE_GRACE_MS`, the
    // card says the microphone is still starting; a `live` within that grace never shows those
    // words. After `NATIVE_NO_SOUND_MS` without real audio, the card switches to drawing 4e
    // (`captureState: 'no_sound'`) and the clock runs from `recognised` (Rule 11).
    if (extra.locked) toPhase('locked');
    else if (adopt || pageLiveWait) toPhase(armed.current ? 'armed' : alreadyPastGrace ? 'starting' : 'listening');
    if (awaitingLive && !alreadyNoSound) {
      if (!alreadyPastGrace) {
        startingTimer.current = setTimeout(() => {
          startingTimer.current = null;
          if (take.current !== current || !current.awaitingLive || current.noSoundShown || current.ending !== 'none') return;
          current.startingShown = true;
          if (mounted.current) setMicStarting(true);
          if (phaseRef.current === 'listening') toPhase('starting');
        }, NATIVE_LIVE_GRACE_MS - elapsedSinceRecognised);
      }
      noSoundTimer.current = setTimeout(() => {
        noSoundTimer.current = null;
        if (take.current !== current || !current.awaitingLive || current.ending !== 'none') return;
        current.startingShown = false;
        current.noSoundShown = true;
        if (mounted.current) {
          setMicStarting(false);
          setCaptureState('no_sound');
        }
        if (phaseRef.current === 'starting') {
          const heard = joinVoiceText(current.prefixText, `${current.heard.text}${current.heard.stash}`.trim());
          toPhase(heard ? 'recording' : 'listening');
        }
        const elapsed = current.offsetSeconds + Math.floor((Date.now() - current.startedAt) / 1000);
        if (phaseRef.current === 'locked' && elapsed >= LOCKED_MAX_SECONDS) {
          updateSeconds(LOCKED_MAX_SECONDS);
          finishTakeRef.current('cap');
          return;
        }
        updateSeconds(elapsed);
        startClockFor(current);
      }, NATIVE_NO_SOUND_MS - elapsedSinceRecognised);
    } else if (alreadyNoSound) {
      startClockFor(current);
    }
    void dictation.done.then((words) => settle(current, words), (error: unknown) => fail(current, error));
    void dictation.start().then(() => {
      if (take.current !== current || current.ending !== 'none') {
        dictation.abort();
        return;
      }
      current.started = true;
      if (pageMic || desktopNative) noteMicOpened(true);
      // The take runs from here: setup time is not speech, so it cannot carry a slip past the
      // minimum. A `voiceHold` 4+ take (adopted or page-started) counts its 500 ms minimum from
      // recognition, and its clock / 4:30 / 5:00 limits from `live`.
      if (!adopt && !pageLiveWait) current.startedAt = Date.now();
      // The speak-now cue (the haptic and the listening card) only now that the microphone is
      // capturing: on an iPhone it opens about 0.5 s (p90 1 s) after the hold, and words spoken at
      // an earlier cue were lost (11-20). Until then the press stays as it was, its ring not quite closed.
      // Armed (released now, it cancels): no speak-now cue; the card shows once disarmed.
      // On `voiceHold` 4+, the speak-now vibration comes only at `live` / first non-zero audio.
      if (current.locked) {
        if (phaseRef.current !== 'locked') toPhase('locked');
        void nativeVoiceCaptureKeepAwake(true);
      } else if (!adopt && !pageLiveWait && !armed.current) {
        toPhase('listening');
        impactFeedback('medium');
      }
      startClockFor(current);
    }, (error: unknown) => {
      // The App no longer had the take (it waits a second for the page, or the system ended it):
      // while the finger is still down, the page starts the take itself, as it does elsewhere.
      if ((adopt || desktopAdopt) && voiceRuntime.isNativeHoldGone(error) && take.current === current && current.ending === 'none' && mounted.current) {
        if (press.current) press.current.miss = 'gone';
        take.current = null;
        dictation.abort();
        restartTake.current(true, pressedAt, current.sendMetadata, current.startedAt, Boolean(current.locked));
        return;
      }
      // A macOS alert can take the press before its answer arrives. Keep that
      // answer visible only while the original asking note still owns feedback.
      if (startupAsk && permissionAsk.current === startupAsk && take.current !== current
        && mounted.current && !(error instanceof VoiceTranscriptionError && error.code === 'cancelled')) {
        permissionAsk.current = null;
        allowedOnAsk = false;
        const outcome = microphoneFailure(error);
        reportHold(TELEMETRY_OUTCOME[outcome], null);
        setOutcome(outcome);
      }
      fail(current, error);
      dictation.abort();
    });
  }, [clearLiveTimers, commitDetachedSend, fail, level, markTakeLive, settle, startClockFor, stopClock, toPhase, updateSeconds, updateStash, updateText]);
  const startTake = useCallback((granted: boolean, pressedAt: number, adopt?: string, extra: StartTakeExtra = {}) => {
    const loaded = getLoadedVoiceRuntime();
    if (loaded) {
      startTakeWithRuntime(loaded, granted, pressedAt, adopt, extra);
      return;
    }
    if (adopt) {
      void nativeVoiceHoldReject(adopt);
      return;
    }
    const pendingPress = press.current;
    void loadVoiceRuntime().then((voiceRuntime) => {
      if (!mounted.current) return;
      if (pendingPress && press.current !== pendingPress) return;
      startTakeWithRuntime(voiceRuntime, granted, pressedAt, undefined, extra);
    }, () => {
      if (!mounted.current) return;
      if (pendingPress && press.current !== pendingPress) return;
      end('mic-failed');
    });
  }, [end, startTakeWithRuntime]);
  useEffect(() => {
    restartTake.current = (granted, pressedAt, sendMetadata, recognisedAt, locked) => {
      startTake(granted, pressedAt, undefined, {
        sendMetadata,
        ...(recognisedAt !== undefined ? { recognisedAt } : {}),
        ...(locked ? { locked } : {}),
      });
    };
  }, [startTake]);

  const holdReached = useCallback(async () => {
    const current = press.current;
    if (!current || current.reached) return;
    current.reached = true;
    // A press the App was following, and whose word did not come by now: the page's own take.
    if (current.followed && !current.taken && !current.miss) current.miss = 'unanswered';
    if (current.ringTimer) clearTimeout(current.ringTimer);
    current.ringTimer = null;
    if (current.unfollow) {
      // A hold now: the pointer is the element's until the press ends, wherever it goes. If the
      // capture is refused, the window goes on following it.
      try {
        current.element.setPointerCapture?.(current.pointerId);
        current.unfollow();
        current.unfollow = null;
      } catch {
        // Followed by the window instead.
      }
    }
    setProgress(1);
    setRingDurationMs(null);
    if (isAndroidCompatibility() && !hasNativeVoiceCapture()) {
      end('mic-failed');
      return;
    }
    if (availableRef.current === false) {
      end('unavailable');
      return;
    }
    // Voice goes to a third-party AI service: nothing is recorded before this account said yes
    // (ui/design: composer/voice-consent/*). The question, asked again after a "no", takes this
    // press, as the system's microphone question does: after Allow, the next press records.
    // The App's word may come while these two are read (a busy page): its take then is the
    // press's, and this recognition stops here, before a start of its own.
    const [consent, runtimeResult] = await Promise.all([
      resolveVoicePress(),
      loadVoiceRuntime().then(
        (runtime) => ({ ok: true as const, runtime }),
        (error: unknown) => ({ ok: false as const, error }),
      ),
    ]);
    if (press.current !== current || current.taken) return;
    if (consent !== 'granted') {
      end(null);
      return;
    }
    if (!runtimeResult.ok) {
      end('mic-failed');
      return;
    }
    const voiceRuntime = runtimeResult.runtime;
    if (voiceRuntime.isVoiceCaptureActive()) {
      end(null);
      return;
    }
    const permission = await permissionState();
    if (press.current !== current || current.taken) return;
    // Android asks from captureStart so only the selected main frame can start a take.
    if (hasNativeVoiceCapture() && isAndroidNativeShell()) {
      startTake(permission === 'granted', current.startedAt, undefined, { sendMetadata: current.sendMetadata });
      return;
    }
    if (permission === 'denied') {
      end('denied');
      return;
    }
    // macOS Desktop prompts macOS TCC natively during desktop_voice_start.
    if (isDesktopNativeVoice()) {
      startTake(permission === 'granted', current.startedAt, undefined, { sendMetadata: current.sendMetadata });
      return;
    }
    if (permission === 'prompt' && (hasNativeVoicePermissionRequest() || !allowedOnAsk)) {
      // The system's question takes this press; the next one records. The answer can come
      // long after the press ended: the stream it brings is only proof, and is closed at once.
      end('asking');
      const ask = Symbol('permission-ask');
      permissionAsk.current = ask;
      const trace = new voiceRuntime.VoiceCaptureTrace('hold');
      if (current.holdStart) trace.holdStart(current.holdStart.ms, current.holdStart.source);
      if (!hasNativeVoiceCapture() && latest.current.holdSurface) trace.holdSurface(latest.current.holdSurface);
      const requestedAt = trace.mark();
      void requestMicrophonePermission().then(
        () => {
          if (!hasNativeVoicePermissionRequest()) allowedOnAsk = true;
          // The App's microphone is allowed with it: its surface can be named from here.
          askMicRef.current();
          trace.micSettled(requestedAt);
          // A permission probe records no audio; `mic: ok` is only a grant.
          void trace.finishWithInputDevices('asking');
        },
        (error: unknown) => {
          trace.micSettled(requestedAt, error);
          void trace.finishWithInputDevices('failed');
          reportHold(TELEMETRY_OUTCOME[microphoneFailure(error)], null);
          if (mounted.current && permissionAsk.current === ask) {
            setOutcome(microphoneFailure(error));
          }
        },
      );
      return;
    }
    startTake(permission === 'granted', current.startedAt, undefined, { sendMetadata: current.sendMetadata });
  }, [end, startTake]);

  /** The App recognised this press as a hold (lib/nativeVoiceHold) and gave the cue: the take it
   *  has been recording since touch-down becomes this press's. Nothing is awaited between its word
   *  and the take: consent and the microphone were settled when the surface was named. False when
   *  the press is not one to take (it ended, moved on to the page's own recognition, or voice may
   *  not record now); the App then drops what it recorded. */
  const adoptHold = useCallback((nativeTake: string): boolean => {
    const current = press.current;
    // The page's own recognition may be under way (its timer ran, its checks are being read):
    // until it has started a take of its own, the App's, recorded since touch-down, is the better one.
    if (!current || current.mouse || current.taken || take.current || phaseRef.current !== 'pressing') return false;
    if (availableRef.current !== true || voiceConsentForPress() !== 'granted') return false;
    // Refuse adoption when the deferred voice runtime chunk is still cold: returning false
    // lets the App drop its native recording immediately rather than risking a leaked mic if
    // the finger lifts before the chunk finishes loading.
    if (!getLoadedVoiceRuntime()) return false;
    current.taken = true;
    current.reached = true;
    clearTimeout(current.timer);
    if (current.ringTimer) clearTimeout(current.ringTimer);
    current.ringTimer = null;
    setProgress(1);
    setRingDurationMs(null);
    startTake(true, current.startedAt, nativeTake, { sendMetadata: current.sendMetadata });
    return true;
  }, [startTake]);

  /** The App's first real audio has arrived for this take (`voiceHold` 4+): leave any starting
   *  state and start the clock from this cue. When locked (finger up), the App gives no vibration,
   *  so the page gives it here. */
  const holdLive = useCallback((nativeTake: string) => {
    const current = take.current;
    if (!current || current.adopt !== nativeTake) return;
    markTakeLive(current, { vibrate: Boolean(current.locked) });
  }, [markTakeLive]);

  /** The App could not open the microphone for the press it follows: the page recognises this
   *  hold itself, at its own threshold, and its own start says what is wrong. */
  const holdUnfollowed = useCallback(() => {
    const current = press.current;
    if (!current || current.reached) return;
    current.followed = false;
    current.miss = 'failed';
    clearTimeout(current.timer);
    current.timer = setTimeout(() => void holdReached(), Math.max(0, current.gesture.holdMs - (Date.now() - current.startedAt)));
  }, [holdReached]);

  // The App follows a hold on this surface only where one may record now: voice works, this
  // account allowed it, the App's microphone is allowed, and a press here would be taken.
  const [, setMicAllowed] = useState(false);
  const micAllowedRef = useRef(false);
  const surfaceElement = useRef<Element | null>(null);
  const attachSurface = useCallback((element: Element | null) => {
    surfaceElement.current = element;
    refreshHoldSurfaces();
  }, []);
  const [surfaceId] = useState(() => {
    surfaceCount += 1;
    return `hold-${surfaceCount}`;
  });
  const followable = hasNativeVoiceHold();
  const askMic = useCallback(() => {
    if (!hasNativeVoiceHold() || micAllowedRef.current) return;
    void nativeVoicePermission().then((state) => {
      if (state !== 'granted' || !mounted.current) return;
      micAllowedRef.current = true;
      setMicAllowed(true);
    });
  }, []);
  useEffect(() => {
    askMicRef.current = askMic;
  }, [askMic]);
  useEffect(() => {
    // Asked until it is allowed, after each press: the first answer is to WebKit's question.
    if (followable && phase === 'idle') askMic();
  }, [askMic, followable, phase]);
  const adoptHoldRef = useRef(adoptHold);
  const holdLiveRef = useRef(holdLive);
  const holdUnfollowedRef = useRef(holdUnfollowed);
  useEffect(() => {
    adoptHoldRef.current = adoptHold;
    holdLiveRef.current = holdLive;
    holdUnfollowedRef.current = holdUnfollowed;
  });
  useEffect(() => {
    if (!followable) return;
    const touch = latest.current.gesture;
    const unregister = registerHoldSurface(surfaceId, {
      holdMs: { ...HOLD_GESTURE, ...(typeof touch === 'function' ? touch('touch') : touch) }.holdMs,
      element: () => {
        // A take being finalized, edited, or cut off owns the surface; once a send's words have
        // left for the server, the surface accepts the next hold immediately.
        if (phaseRef.current !== 'idle' && !isSendingInBackground()) return null;
        if (availableRef.current !== true || !micAllowedRef.current || voiceConsentForPress() !== 'granted') return null;
        if (latest.current.canHold && !latest.current.canHold('touch')) return null;
        return latest.current.surface?.() ?? surfaceElement.current;
      },
      startsAtRecognition: () => latest.current.startsAtRecognition?.() === true,
      // A press already down (or locked) keeps its surface to its end, whatever a new press would be told.
      live: () => {
        const at = phaseRef.current;
        return at === 'pressing' || at === 'starting' || at === 'listening' || at === 'recording' || at === 'armed' || at === 'locked';
      },
      recognised: (nativeTake) => adoptHoldRef.current(nativeTake),
      micLive: (nativeTake) => holdLiveRef.current(nativeTake),
      failed: () => holdUnfollowedRef.current(),
    });
    const unsubscribe = subscribeVoiceConsent(refreshHoldSurfaces);
    return () => {
      unsubscribe();
      unregister();
    };
  }, [followable, isSendingInBackground, surfaceId]);
  // Each commit may have moved the surface, or changed whether a hold may record on it.
  useEffect(() => {
    if (followable) refreshHoldSurfaces();
  });

  /** Release (or Esc, or tap, or the system, or 5-min cap) decides how the take ends. */
  const finishTake = useCallback((how: 'send' | 'edit' | 'cancel' | 'system' | 'cap', opts?: { plainRelease?: boolean; byUser?: boolean }) => {
    const current = take.current;
    if (!current || current.ending !== 'none') return;
    current.ending = how;
    clearLiveTimers();
    const pressStartedAt = press.current?.startedAt ?? null;
    const hasPrefix = Boolean(current.prefixText.trim() || current.priorPromise);
    const hasHeard = Boolean(`${current.heard.text}${current.heard.stash}`.trim());
    const shortPlainRelease = Boolean(
      opts?.plainRelease
      && how === 'send'
      && !current.locked
      && !hasPrefix
      && !hasHeard
      && pressStartedAt !== null
      && Date.now() - pressStartedAt < HOLD_MIN_TAKE_MS,
    );
    releasePointer();
    if (how === 'cancel') {
      cancelFeedback();
      // The user's own cancel of a take that holds words can be taken back, as a locked one can.
      if (
        opts?.byUser
        && current.started
        && !current.awaitingLive
        && (hasHeard || (
          Date.now() - (current.liveAt ?? current.startedAt) >= UNDO_MIN_TAKE_MS && !current.dictation.isSilent()
        ))
      ) {
        const saved = { geo: geoRef.current, seconds: secondsRef.current, text: textRef.current, stash: stashRef.current };
        clearUndo(true);
        reportHold('cancelled', current);
        current.dictation.shelve();
        take.current = null;
        reset();
        toPhase('idle');
        offerUndo({
          phase: 'slid',
          shelvedTake: current,
          ...saved,
          interruptReason: null,
          canRetry: false,
          pointer: pointerRef.current,
          interruptedTake: null,
          prefixText: '',
          sendMetadata: current.sendMetadata,
        });
        return;
      }
      current.priorTakes?.forEach((prior) => prior.dictation.abort());
      current.dictation.abort();
      end('cancelled');
      return;
    }
    if (current.awaitingLive && !hasPrefix && !hasHeard) {
      // On `voiceHold` 4+, released or ended by the system before `live` (before any audio):
      // never settle or send, and never explain it as a network problem.
      current.ending = 'cancel';
      current.dictation.abort();
      if (shortPlainRelease && !current.startingShown && (current.granted || micOpenedBefore())) {
        reportHold('hold_tap', current);
        end(null);
        latest.current.onTap?.();
        return;
      }
      if (how === 'system') {
        end('no-sound', { outcome: 'interrupted', interruptReason: 'mic-interrupted' });
      } else {
        end('no-sound');
      }
      return;
    }
    if (!current.started || (current.awaitingLive && hasPrefix && !hasHeard)) {
      // Undo-resumed locked take ended (Send, Edit, interruption, or 5:00 cap) while the
      // replacement microphone was still opening or never received real audio: abort only the
      // replacement and settle/preserve the restored prior words (or detach a failed prior).
      if (hasPrefix) {
        stopClock();
        armed.current = false;
        setOver('home');
        current.dictation.abort();
        const settleRestored = (combined: string) => {
          if (take.current !== current) return;
          const trimmed = combined.trim();
          if (!trimmed) {
            if (current.awaitingLive) {
              if (how === 'system') end('no-sound', { outcome: 'interrupted', interruptReason: 'mic-interrupted' });
              else end('no-sound');
            } else {
              end(how === 'system' || !current.granted ? 'asking' : 'too-short');
            }
            return;
          }
          if (how === 'edit') landEdit(current, trimmed);
          else if (how === 'send') void deliver(trimmed);
          else interrupt(how === 'cap' ? 'cap' : 'system', trimmed);
        };
        if (current.priorPromise) {
          if (how === 'edit') {
            flushSync(() => {
              setFinalizing(true);
              setSettleFor('edit');
              toPhase('settling');
            });
            latest.current.onEditStart?.();
          } else {
            setFinalizing(true);
            setSettleFor('send');
            toPhase('settling');
          }
          void resolveCombinedWords(current, '').then(settleRestored);
          return;
        }
        if (how === 'edit') {
          flushSync(() => {
            landEdit(current, current.prefixText);
          });
          latest.current.onEditStart?.();
        } else {
          settleRestored(current.prefixText);
        }
        return;
      }
      // Over before the microphone opened: a permission prompt took the press, or it was a slip.
      // The system takes it for the prompt even when the query said granted: iOS asks again
      // once the microphone has been idle for about a minute.
      current.ending = 'cancel';
      current.dictation.abort();
      if (shortPlainRelease && (current.granted || micOpenedBefore())) {
        // Plain release within 500 ms of the press after crossing the hold threshold (not a
        // permission prompt): convert to a tap with no too-short note.
        reportHold('hold_tap', current);
        end(null);
        latest.current.onTap?.();
        return;
      }
      end(how === 'system' || !current.granted ? 'asking' : 'too-short');
      return;
    }
    const elapsedMs = Date.now() - current.startedAt;
    if (how === 'send' && !hasPrefix && !hasHeard && elapsedMs < HOLD_MIN_TAKE_MS) {
      current.ending = 'cancel';
      current.dictation.abort();
      if (shortPlainRelease) {
        reportHold('hold_tap', current);
        end(null);
        latest.current.onTap?.();
        return;
      }
      end('too-short');
      return;
    }
    if (how === 'edit' && !hasPrefix && !hasHeard && elapsedMs < HOLD_MIN_TAKE_MS) {
      current.ending = 'cancel';
      current.dictation.abort();
      end('too-short');
      return;
    }
    stopClock();
    armed.current = false;
    setOver('home');
    impactFeedback(how === 'cap' ? 'rigid' : 'light');
    if (how === 'edit') {
      // Commit the settling-edit state synchronously inside the release/tap gesture so avatar
      // edit cards already have their textarea mounted when `onEditStart` focuses it for iOS.
      flushSync(() => {
        setStreamingTidy(false);
        setFinalizing(true);
        setSettleFor('edit');
        toPhase('settling');
      });
      latest.current.onEditStart?.();
    } else {
      const spokenCurrent = `${current.heard.text}${current.heard.stash}`.trim();
      const minStreamChars = current.dictation.streamCleanupMinChars?.() ?? null;
      if (how === 'send' && minStreamChars !== null && spokenCurrent.length >= minStreamChars) {
        // Long take on a streaming-cleanup-capable server: keep spoken words in place,
        // turned lighter (in `stash`), so VoiceCard scrolls to line 1 and replaces them
        // sentence by sentence as tidied stretches arrive.
        current.streamingCleanup = true;
        setStreamingTidy(true);
        updateText(joinStreamedVoiceText(current.prefixText, '', spokenCurrent));
        updateStash(spokenCurrent);
      } else if (how === 'send') {
        // Short take or older server: stay in normal ink, unchanged from today.
        setStreamingTidy(false);
        updateText(joinVoiceText(current.prefixText, spokenCurrent));
        updateStash('');
      } else {
        setStreamingTidy(false);
      }
      setFinalizing(true);
      setSettleFor('send');
      toPhase('settling');
    }
    current.dictation.finish();
  }, [clearLiveTimers, clearUndo, deliver, end, interrupt, landEdit, offerUndo, releasePointer, reset, resolveCombinedWords, setFinalizing, setOver, setSettleFor, stopClock, toPhase, updateStash, updateText]);
  useEffect(() => {
    finishTakeRef.current = finishTake;
  }, [finishTake]);

  /** Slide-to-Lock released: recording goes on hands-free with tap buttons. */
  const lockTake = useCallback(() => {
    const current = take.current;
    if (!current || current.ending !== 'none') return;
    releasePointer();
    current.locked = true;
    armed.current = false;
    setOver('home');
    // Ruling 2: one vibration, and it means speak. Locking while still starting gives no
    // vibration; the page gives it when `live` arrives (the App gives none with the finger up).
    if (!current.awaitingLive) void nativeHapticNotify('success');
    const clockRunning = !current.awaitingLive || Boolean(current.noSoundShown);
    const clockOrigin = current.liveAt ?? current.startedAt;
    const elapsed = current.offsetSeconds + (current.started && clockRunning ? Math.floor((Date.now() - clockOrigin) / 1000) : 0);
    if (current.started && clockRunning && elapsed >= LOCKED_MAX_SECONDS) {
      updateSeconds(LOCKED_MAX_SECONDS);
      finishTake('cap');
      return;
    }
    toPhase('locked');
  }, [finishTake, releasePointer, setOver, toPhase, updateSeconds]);

  /** The card's × (or Esc) while the take's words are finalized: stop waiting for them. Every
   *  request and retry stops, nothing is sent, and the card closes. A take that held speech long
   *  enough stays on the device for the pending voice items (`kept`); a slip is discarded. */
  const cancelSettling = useCallback(() => {
    const current = take.current;
    const restoredToken = restoredSettleRef.current;
    if ((!current && !restoredToken) || phaseRef.current !== 'settling' || !finalizingRef.current) return;
    if (current) current.ending = 'cancel';
    const priors = [...(current?.priorTakes ?? []), ...detachedPriorsRef.current];
    if (current) current.priorTakes = undefined;
    detachedPriorsRef.current = [];
    take.current = null;
    restoredSettleRef.current = null;
    cancelFeedback();
    end(null);
    // Said once the take (and any retained undo-prior takes) is judged, releasing them to
    // pending voice items if they held speech long enough.
    const setAsideTargets = [
      ...(current ? [current.dictation] : []),
      ...priors.map((prior) => prior.dictation),
    ];
    const trackForAdoption = latest.current.keep?.()?.target === 'home';
    if (trackForAdoption) {
      for (const dictation of setAsideTargets) setAsideDictationsRef.current.add(dictation);
    }
    void Promise.all(setAsideTargets.map((dictation) => dictation.setAside())).then((results) => {
      if (trackForAdoption) {
        results.forEach((wasKept, index) => {
          if (!wasKept) setAsideDictationsRef.current.delete(setAsideTargets[index]!);
        });
      }
      const kept = results.some(Boolean);
      reportHold(kept ? 'kept' : 'cancelled', current);
      if (mounted.current && !take.current && phaseRef.current === 'idle') setOutcome(kept ? 'kept' : 'cancelled');
    });
  }, [end]);

  /** One tap on Cancel while locked or interrupted: cancels at once, then offers 「已取消 · 撤销」
   *  for 5 seconds to bring the take back. */
  const cancelLocked = useCallback(() => {
    const at = phaseRef.current;
    if (at !== 'locked' && at !== 'interrupted') return;
    const current = take.current;
    const savedSendMetadata = current ? current.sendMetadata : detachedSendMetadataRef.current;
    const savedGeo = geoRef.current;
    const savedSeconds = secondsRef.current;
    const savedText = textRef.current;
    const savedStash = stashRef.current;
    const savedReason = interruptReason;
    const savedCanRetry = canRetry;
    const savedPointer = pointerRef.current;
    clearUndo(true);
    cancelFeedback();
    stopClock();
    level.reset();
    releasePointer();
    armed.current = false;
    setFinalizing(false);
    take.current = null;
    detachedSendMetadataRef.current = null;

    let interruptedTake: Take | null = null;
    let prefixText = '';
    let priorPromise: Promise<string | null> | undefined;
    let priorTakes: Take[] | undefined;
    if (at === 'interrupted') {
      interruptedTake = current;
      const nested = current?.priorTakes ?? [];
      if (current) current.priorTakes = undefined;
      const combinedPriors = [...nested, ...detachedPriorsRef.current];
      detachedPriorsRef.current = [];
      if (combinedPriors.length) priorTakes = combinedPriors;
      if (pendingPriorRef.current) {
        priorPromise = pendingPriorRef.current.promise;
        pendingPriorRef.current = null;
      }
    } else if (current) {
      const existingPriors = current.priorTakes ?? [];
      const currentHeard = `${current.heard.text}${current.heard.stash}`.trim();
      prefixText = joinVoiceText(current.prefixText, currentHeard) || `${savedText}${savedStash}`.trim();
      if (!currentHeard && current.started && !current.awaitingLive) {
        // Locked take cancelled before any live preview arrived (non-live or pre-preview window):
        // stop the microphone immediately and keep finalizing in the background during the 5-second
        // undo window; fold any earlier prefixText into priorPromise so mixed cycles stay ordered.
        current.ending = 'undo-hold';
        const thisPromise = current.dictation.done.then(
          (words) => words.trim() || null,
          () => {
            current.priorFailed = true;
            return null;
          },
        );
        const earlierPrefix = prefixText;
        prefixText = '';
        priorPromise = current.priorPromise
          ? Promise.all([current.priorPromise, thisPromise]).then(
            ([a, b]) => joinVoiceText(joinVoiceText(a ?? '', earlierPrefix), b ?? '') || null,
          )
          : earlierPrefix
            ? thisPromise.then((b) => joinVoiceText(earlierPrefix, b ?? '') || null)
            : thisPromise;
        priorTakes = [...existingPriors, current];
        current.dictation.finish();
      } else if (current.priorPromise) {
        // Preserve any earlier non-live promise through the undo window; abort only the current take.
        priorPromise = current.priorPromise;
        priorTakes = existingPriors.length ? existingPriors : undefined;
        current.ending = 'cancel';
        current.dictation.abort();
      } else {
        current.ending = 'cancel';
        existingPriors.forEach((prior) => prior.dictation.abort());
        current.dictation.abort();
      }
    }

    reset();
    toPhase('idle');
    offerUndo({
      phase: at,
      interruptReason: savedReason,
      text: savedText,
      stash: savedStash,
      seconds: savedSeconds,
      canRetry: savedCanRetry,
      pointer: savedPointer,
      geo: savedGeo,
      interruptedTake,
      prefixText,
      priorPromise,
      priorTakes,
      sendMetadata: savedSendMetadata,
    });
  }, [canRetry, clearUndo, interruptReason, level, offerUndo, releasePointer, reset, setFinalizing, stopClock, toPhase]);

  /** Brings a cancelled locked or interrupted take back within the 5-second undo window. */
  const undoCancel = useCallback(() => {
    const saved = undoRef.current;
    if (!saved || phaseRef.current !== 'idle') return;
    undoRef.current = null;
    clearTimeout(saved.timer);
    if (mounted.current) {
      setCanUndoCancel(false);
      setOutcome(null);
    }
    // Its words land as any take's do, once `done` settles. Discarded meanwhile (App Lock):
    // nothing is left to bring back.
    if (saved.shelvedTake && !saved.shelvedTake.dictation.unshelve()) return;
    pointerRef.current = saved.pointer;
    if (mounted.current) setPointerState(saved.pointer);
    setGeo(saved.geo);
    if (!(saved.phase === 'locked' && hasNativeVoiceHoldLive())) void nativeHapticNotify('success');

    if (saved.shelvedTake) {
      // The finger is gone: its words come back to be read (the composer's draft, the avatar's
      // edit card), as if it had been let go on Edit. The microphone stays closed.
      const current = saved.shelvedTake;
      current.ending = 'edit';
      take.current = current;
      flushSync(() => {
        updateText(saved.text);
        updateStash(saved.stash);
        updateSeconds(saved.seconds);
        setFinalizing(true);
        setSettleFor('edit');
        toPhase('settling');
      });
      latest.current.onEditStart?.();
      return;
    }

    if (saved.phase === 'interrupted') {
      take.current = saved.interruptedTake;
      detachedSendMetadataRef.current = saved.interruptedTake ? null : saved.sendMetadata;
      if (saved.priorTakes?.length) {
        if (saved.interruptedTake) saved.interruptedTake.priorTakes = saved.priorTakes;
        else detachedPriorsRef.current = [...detachedPriorsRef.current, ...saved.priorTakes];
      }
      setInterruptReason(saved.interruptReason);
      updateText(saved.text);
      updateStash(saved.stash);
      updateSeconds(saved.seconds);
      setCanRetry(saved.canRetry);
      toPhase('interrupted');
      if (saved.priorPromise) attachPendingPrior(saved.priorPromise);
      return;
    }

    // Locked take: resume hands-free recording from where it stopped, keeping prior words & clock.
    // If another capture took the microphone meanwhile or the take already hit the 5-minute cap,
    // restore the saved words as interrupted rather than clobbering the other capture or dropping words.
    if (saved.seconds >= LOCKED_MAX_SECONDS || isAnyVoiceCaptureActive() || !desktopVoiceLock.allowed()) {
      const reason: HoldInterruptReason = saved.seconds >= LOCKED_MAX_SECONDS ? 'cap' : 'system';
      detachedSendMetadataRef.current = saved.sendMetadata;
      if (saved.priorTakes?.length) detachedPriorsRef.current = [...detachedPriorsRef.current, ...saved.priorTakes];
      setInterruptReason(reason);
      updateText(saved.prefixText);
      updateStash('');
      updateSeconds(Math.min(saved.seconds, LOCKED_MAX_SECONDS));
      setCanRetry(false);
      toPhase('interrupted');
      if (saved.priorPromise) attachPendingPrior(saved.priorPromise);
      return;
    }
    startTake(true, Date.now(), undefined, {
      locked: true,
      offsetSeconds: saved.seconds,
      prefixText: saved.prefixText,
      priorPromise: saved.priorPromise,
      priorTakes: saved.priorTakes,
      sendMetadata: saved.sendMetadata,
    });
  }, [attachPendingPrior, setFinalizing, setGeo, setSettleFor, startTake, toPhase, updateSeconds, updateStash, updateText]);

  const settlePendingPrior = useCallback((mode: 'send' | 'edit', newerWords: string): boolean => {
    const pending = pendingPriorRef.current;
    if (!pending) return false;
    pendingPriorRef.current = null;
    const settleToken = Symbol(`restored-${mode}`);
    restoredSettleRef.current = settleToken;
    if (mode === 'edit') {
      flushSync(() => {
        setFinalizing(true);
        setSettleFor('edit');
        toPhase('settling');
      });
      latest.current.onEditStart?.();
    } else {
      setFinalizing(true);
      setSettleFor('send');
      toPhase('settling');
    }
    void pending.promise.catch(() => null).then((prior) => {
      if (restoredSettleRef.current !== settleToken) return;
      restoredSettleRef.current = null;
      const combined = joinVoiceText(prior?.trim() ?? '', newerWords).trim();
      if (!combined) {
        if (detachedPriorsRef.current.some((p) => p.priorFailed)) {
          interrupt('failed', '');
          return;
        }
        end('too-short');
        return;
      }
      if (mode === 'edit') {
        landEdit(take.current, combined);
        return;
      }
      void deliver(combined);
    });
    return true;
  }, [deliver, end, interrupt, landEdit, setFinalizing, setSettleFor, toPhase]);

  /** Tap Send while locked or interrupted. */
  const sendLocked = useCallback(() => {
    if (!desktopVoiceLock.allowed()) return;
    if (phaseRef.current === 'locked') {
      finishTake('send');
      return;
    }
    if (phaseRef.current === 'interrupted') {
      const words = textRef.current.trim();
      if (settlePendingPrior('send', words)) return;
      if (!words) return;
      void deliver(words);
    }
  }, [deliver, finishTake, settlePendingPrior]);

  /** Tap Edit while locked or interrupted. */
  const editLocked = useCallback(() => {
    if (!desktopVoiceLock.allowed()) return;
    if (phaseRef.current === 'locked') {
      finishTake('edit');
      return;
    }
    if (phaseRef.current === 'interrupted') {
      const words = textRef.current.trim();
      if (settlePendingPrior('edit', words)) return;
      if (!words) return;
      flushSync(() => {
        landEdit(take.current, words);
      });
      latest.current.onEditStart?.();
    }
  }, [finishTake, landEdit, settlePendingPrior]);

  /** Sends the edited text from the avatar's inline edit card. */
  const sendEdited = useCallback(() => {
    if (!desktopVoiceLock.allowed() || phaseRef.current !== 'editing') return;
    const words = editTextRef.current.trim();
    if (!words) return;
    void deliver(words, 'edit-send');
  }, [deliver]);

  /** Cancels the avatar's inline edit card (or a settling edit) without undo. */
  const cancelEdit = useCallback(() => {
    const at = phaseRef.current;
    if (at !== 'editing' && at !== 'settling') return;
    if (at === 'settling' && settleFor === 'edit-send') return;
    cancelFeedback();
    end('cancelled');
  }, [end, settleFor]);

  /** VoiceOver / Switch Control accessibility action: starts a take directly in the locked state
   *  (all tap buttons, no slide needed). */
  const startLocked = useCallback(async () => {
    if (!desktopVoiceLock.allowed() || press.current) return;
    const startedOverSend = phaseRef.current !== 'idle';
    if (startedOverSend && !isSendingInBackground()) return;
    if (isAnyVoiceCaptureActive()) return;
    const canProceed = () => mounted.current && (
      phaseRef.current === 'idle' || (startedOverSend && isSendingInBackground())
    );
    const detachIfOverSend = () => {
      if (phaseRef.current !== 'idle' && isSendingInBackground()) detachInFlightSend();
    };
    if (isAndroidCompatibility() && !hasNativeVoiceCapture()) {
      detachIfOverSend();
      end('mic-failed');
      return;
    }
    if (availableRef.current === false) {
      detachIfOverSend();
      end('unavailable');
      return;
    }
    const capturedSendMetadata = normalizeSendMetadata(latest.current.sendMetadata?.());
    const coarse = typeof window !== 'undefined' && Boolean(window.matchMedia?.('(pointer: coarse)').matches);
    const nextPointer: 'touch' | 'mouse' = coarse ? 'touch' : 'mouse';
    const [consent, runtimeResult] = await Promise.all([
      resolveVoicePress(),
      loadVoiceRuntime().then(
        (runtime) => ({ ok: true as const, runtime }),
        (error: unknown) => ({ ok: false as const, error }),
      ),
    ]);
    if (!canProceed()) return;
    if (consent !== 'granted') return;
    if (!runtimeResult.ok) {
      detachIfOverSend();
      end('mic-failed');
      return;
    }
    const voiceRuntime = runtimeResult.runtime;
    if (voiceRuntime.isVoiceCaptureActive()) return;
    const permission = await permissionState();
    if (!canProceed()) return;
    detachIfOverSend();
    clearUndo(true);
    setOutcome(null);
    pointerRef.current = nextPointer;
    setPointerState(nextPointer);
    const anchor = latest.current.arcAnchor?.() ?? latest.current.bounds?.() ?? null;
    if (anchor) {
      setGeo(measureVoiceArc(anchor, viewportArcRoot(), { wide: !coarse }));
    }
    if (hasNativeVoiceCapture() && isAndroidNativeShell()) {
      startTake(permission === 'granted', Date.now(), undefined, { locked: true, sendMetadata: capturedSendMetadata });
      return;
    }
    if (permission === 'denied') {
      end('denied');
      return;
    }
    if (isDesktopNativeVoice()) {
      void nativeHapticNotify('success');
      startTake(permission === 'granted', Date.now(), undefined, { locked: true, sendMetadata: capturedSendMetadata });
      return;
    }
    if (permission === 'prompt' && (hasNativeVoicePermissionRequest() || !allowedOnAsk)) {
      end('asking');
      const ask = Symbol('permission-ask');
      permissionAsk.current = ask;
      void requestMicrophonePermission().then(
        () => {
          if (!hasNativeVoicePermissionRequest()) allowedOnAsk = true;
          askMicRef.current();
        },
        (error: unknown) => {
          reportHold(TELEMETRY_OUTCOME[microphoneFailure(error)], null);
          if (mounted.current && permissionAsk.current === ask) setOutcome(microphoneFailure(error));
        },
      );
      return;
    }
    // Ruling 10: a WebKit take inside the App (no native permission) keeps today's vibration at start.
    const willAwaitLive = hasNativeVoiceHoldLive() && permission === 'granted';
    if (!willAwaitLive) void nativeHapticNotify('success');
    startTake(permission === 'granted', Date.now(), undefined, { locked: true, sendMetadata: capturedSendMetadata });
  }, [clearUndo, detachInFlightSend, end, isSendingInBackground, setGeo, startTake]);

  const systemTook = useCallback(() => {
    if (press.current && !take.current) {
      end(null);
      return;
    }
    if (!take.current || take.current.ending !== 'none') return;
    // Locked takes always keep what was heard on interruption (call, screen lock, backgrounding).
    // Before the microphone opens, the system taking the press is the permission prompt.
    if (phaseRef.current === 'locked' || latest.current.onSystemInterrupt === 'interrupt' || !take.current.started) {
      finishTake('system');
    } else {
      finishTake('cancel');
    }
  }, [end, finishTake]);

  // While a press or locked take is live: Esc cancels wherever focus is, and the page leaving is
  // the system's. On desktop a locked take survives window blur (people switch windows while
  // dictating); on phone/touch, resign-active (Control Center, side button) interrupts it.
  const live = phase === 'pressing' || phase === 'starting' || phase === 'listening' || phase === 'recording' || phase === 'armed' || phase === 'locked';
  const stoppable = phase === 'settling' && finalizing;
  useEffect(() => {
    if (!stoppable) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      cancelSettling();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [cancelSettling, stoppable]);
  useEffect(() => {
    if (phase !== 'editing' && phase !== 'interrupted') return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      if (phaseRef.current === 'editing') cancelEdit();
      else cancelLocked();
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [cancelEdit, cancelLocked, phase]);
  useEffect(() => {
    if (!live) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || event.isComposing || event.keyCode === 229) return;
      event.preventDefault();
      if (phaseRef.current === 'locked') cancelLocked();
      else if (take.current) finishTake('cancel', { byUser: true });
      else end(null);
    };
    const onHidden = () => {
      // Desktop locked takes survive switching tabs or windows; phone/touch backgrounding ends them keeping words.
      if (phaseRef.current === 'locked' && pointerRef.current === 'mouse') return;
      if (document.visibilityState === 'hidden') systemTook();
    };
    const onBlur = () => {
      // Desktop locked takes survive window blur (switching windows while dictating).
      if (phaseRef.current === 'locked' && pointerRef.current === 'mouse') return;
      systemTook();
    };
    window.addEventListener('keydown', onKey, true);
    window.addEventListener('blur', onBlur);
    document.addEventListener('visibilitychange', onHidden);
    return () => {
      window.removeEventListener('keydown', onKey, true);
      window.removeEventListener('blur', onBlur);
      document.removeEventListener('visibilitychange', onHidden);
    };
  }, [cancelLocked, end, finishTake, live, systemTook]);

  // Leaving the page ends the take; nothing is sent from a surface that is gone. What was said
  // is not lost with it: a take the user meant to keep (recording, settling, or cut off) stays
  // on the device, for the pending voice items near its conversation's composer.
  useEffect(() => () => {
    const saved = undoRef.current;
    undoRef.current = null;
    if (saved) {
      clearTimeout(saved.timer);
      abortUndo(saved);
    }
    pendingPriorRef.current = null;
    restoredSettleRef.current = null;
    detachedSendMetadataRef.current = null;
    activeSendRef.current = null;
    const stashedSend = press.current?.overSend ?? null;
    if (press.current) press.current.overSend = null;
    for (const sending of inFlightSendsRef.current) {
      sending.suspended = false;
      sending.detached = true;
      sending.pendingOutcome = undefined;
      for (const prior of sending.detachedPriors) prior.dictation.detach();
      sending.take?.priorTakes?.forEach((prior) => prior.dictation.detach());
      if (sending.take && sending.take !== take.current) {
        sending.take.dictation.detach();
      }
    }
    if (stashedSend && !inFlightSendsRef.current.has(stashedSend)) {
      stashedSend.suspended = false;
      stashedSend.detached = true;
      const settledOutcome = stashedSend.pendingOutcome;
      stashedSend.pendingOutcome = undefined;
      if (!settledOutcome || !settledOutcome.ok) {
        for (const prior of stashedSend.detachedPriors) prior.dictation.detach();
        stashedSend.take?.priorTakes?.forEach((prior) => prior.dictation.detach());
        if (stashedSend.take) stashedSend.take.priorTakes = undefined;
        if (stashedSend.take && stashedSend.take !== take.current) {
          stashedSend.take.dictation.detach();
        }
        // It had failed under his finger, and nothing is left here to say so.
        if (settledOutcome && !settledOutcome.blockedByLock) latest.current.onUnsentAway?.(keptForLater(stashedSend.take));
      }
    }
    inFlightSendsRef.current.clear();
    const keepDetached = phaseRef.current === 'interrupted'
      || phaseRef.current === 'editing'
      || phaseRef.current === 'settling';
    for (const prior of detachedPriorsRef.current) {
      if (keepDetached) prior.dictation.detach();
      else prior.dictation.abort();
    }
    detachedPriorsRef.current = [];
    const current = take.current;
    take.current = null;
    if (current) {
      if (current.adopt && !current.started) void nativeVoiceHoldReject(current.adopt);
      if (current.ending !== 'cancel') current.priorTakes?.forEach((prior) => prior.dictation.detach());
      else current.priorTakes?.forEach((prior) => prior.dictation.abort());
      if (current.started && current.ending !== 'cancel' && current.ending !== 'undo-hold') {
        current.dictation.detach();
      } else {
        current.dictation.abort();
      }
      current.ending = 'cancel';
    }
    if (clock.current) clearInterval(clock.current);
    if (startingTimer.current) clearTimeout(startingTimer.current);
    if (noSoundTimer.current) clearTimeout(noSoundTimer.current);
    if (press.current) {
      clearTimeout(press.current.timer);
      if (press.current.ringTimer) clearTimeout(press.current.ringTimer);
      press.current.unfollow?.();
      press.current.ends?.();
      if (press.current.micTimer) clearTimeout(press.current.micTimer);
      closeMic(press.current.mic);
      if (press.current.earlyNativeTake) {
        void desktopVoiceStop(press.current.earlyNativeTake);
        press.current.earlyNativeTake = null;
      }
      press.current.mic = null;
    }
  }, []);

  const applyOver = useCallback((next: HoldOver, currentTake: Take) => {
    if (next === overRef.current) return;
    setOver(next);
    const isCancelArmed = next === 'cancel' || next === 'away';
    armed.current = isCancelArmed;
    // Ruling 9: sliding onto Lock, Cancel, or Edit is silent until `live`.
    if (!currentTake.awaitingLive) {
      // Into any target (or away) and back out of it feel different: rigid in, soft out.
      impactFeedback(next === 'home' ? 'soft' : 'rigid', next !== 'home');
    }
    const heard = joinVoiceText(currentTake.prefixText, `${currentTake.heard.text}${currentTake.heard.stash}`.trim());
    // Before the microphone is capturing, an unarmed press stays a press (no listening card yet);
    // a take that already showed its card (adopted or `voiceHold` 4+ page-started) stays starting
    // if still awaiting `live` past the grace, else listening.
    toPhase(
      isCancelArmed
        ? 'armed'
        : heard
          ? 'recording'
          : currentTake.startingShown && currentTake.awaitingLive
            ? 'starting'
            : currentTake.started || currentTake.adopt || currentTake.pageLiveWait
              ? 'listening'
              : 'pressing',
    );
  }, [setOver, toPhase]);

  /** Held like a message while the recording part (voiceRuntimeLoader) was still on its way: nothing was recorded, and
   *  that is said. As a tap it would open the keyboard, or a Bot's conversation, without a word. */
  const heldForNothing = useCallback((current: NonNullable<typeof press.current>) => (
    current.reached
    && !getLoadedVoiceRuntime()
    && availableRef.current !== false
    && voiceConsentForPress() === 'granted'
    && Date.now() - current.startedAt >= HOLD_MIN_TAKE_MS
  ), []);

  const onPointerMove = useCallback((event: PointerAt) => {
    const current = press.current;
    if (!current || event.pointerId !== current.pointerId) return;
    const { slopPx, cancel, cancelPx, uncancelPx } = current.gesture;
    if (!take.current) {
      // Before the hold: moving gives the press back to the page.
      if (phaseRef.current === 'pressing' && Math.hypot(event.clientX - current.x, event.clientY - current.y) > slopPx) end(heldForNothing(current) ? 'mic-failed' : null);
      return;
    }
    if (take.current.ending !== 'none') return;
    if (geoRef.current) {
      const next = hitVoiceArc(event.clientX, event.clientY, overRef.current, current.mouse ? 'mouse' : 'touch', geoRef.current);
      applyOver(next, take.current);
      return;
    }
    // Fallback when no real layout box is present (e.g. unmocked jsdom tests).
    const distance = cancel === 'slide-up'
      ? current.y - event.clientY
      : outside(latest.current.bounds?.() ?? current.element.getBoundingClientRect(), event.clientX, event.clientY);
    const nextArmed = armed.current ? distance > uncancelPx : distance > cancelPx;
    if (nextArmed === armed.current) return;
    applyOver(nextArmed ? (current.mouse ? 'away' : 'cancel') : 'home', take.current);
  }, [applyOver, end, heldForNothing]);

  const onPointerUp = useCallback((event: PointerAt) => {
    const current = press.current;
    if (!current || event.pointerId !== current.pointerId) return;
    if (!take.current) {
      if (phaseRef.current !== 'pressing') return;
      if (!current.reached && (!hasNativeVoiceCapture() || hasDesktopNativeVoiceCapture()) && availableRef.current !== false && latest.current.holdSurface) {
        notePageHoldTap({
          durationMs: Date.now() - current.startedAt,
          opened: Boolean(current.mic || current.earlyNativeTake),
          holdSurface: latest.current.holdSurface,
          holdStart: current.holdStart,
        });
      } else if (
        current.reached
        && availableRef.current !== false
        && voiceConsentForPress() === 'granted'
        && Date.now() - current.startedAt < HOLD_MIN_TAKE_MS
      ) {
        reportHold('hold_tap', null);
      }
      if (heldForNothing(current)) {
        end('mic-failed');
        return;
      }
      // Released before the hold: a tap, handled inside the gesture so it may focus.
      end(null);
      latest.current.onTap?.();
      return;
    }
    const finalOver: HoldOver = geoRef.current
      ? hitVoiceArc(event.clientX, event.clientY, overRef.current, current.mouse ? 'mouse' : 'touch', geoRef.current)
      : (armed.current ? (current.mouse ? 'away' : 'cancel') : overRef.current);
    if (finalOver === 'cancel' || finalOver === 'away') finishTake('cancel', { byUser: true });
    else if (finalOver === 'lock') lockTake();
    else if (finalOver === 'edit') finishTake('edit');
    else finishTake('send', { plainRelease: true });
  }, [end, finishTake, heldForNothing, lockTake]);

  const onPointerCancel = useCallback((event: Pick<PointerAt, 'pointerId'>) => {
    if (press.current && event.pointerId === press.current.pointerId) systemTook();
  }, [systemTook]);

  /** At `pressMicStart` into a press: open the microphone, so the take records from the hold on.
   *  Only where a take may record and the microphone is known to be allowed: a press never
   *  brings up a permission question (that stays the hold's, which records on the next one). */
  const openMic = useCallback(async (startedAt: number, permission: Promise<PermissionState | null>) => {
    const state = await permission.catch(() => null);
    // The surface may have gone while the permission was read: its cleanup closed what it had.
    if (!mounted.current) return;
    const current = press.current;
    if (!current || current.startedAt !== startedAt || current.reached || current.mic) return;
    if (availableRef.current !== true || voiceConsentForPress() !== 'granted') return;
    if (!desktopVoiceLock.allowed() || isAnyVoiceCaptureActive()) return;
    // WebKit on iOS can ask again even after Allow (after about a minute idle, or while it keeps
    // answering `prompt`): there a request is the hold's alone.
    if (isIosDevice()) return;
    // Allowed: the browser says so, or (where it cannot tell, as on Desktop) the Mac's
    // document-start snapshot or an earlier take says it is allowed.
    const allowed = state === 'granted' || (state === null && (micOpenedBefore() || allowedOnAsk));
    if (!allowed) return;
    const mic = requestVoiceInputStream();
    // Refused or failed: the take started on it at the hold says so. A refusal also means this
    // page no longer knows the microphone allowed (withdrawn in the system's settings).
    mic.catch((error: unknown) => {
      if (microphoneFailure(error) !== 'denied') return;
      noteMicOpened(false);
      allowedOnAsk = false;
    });
    current.mic = mic;
  }, []);

  /** At `pressMicStart` into a macOS Desktop press: start an early native AVAudioEngine take
   *  when TCC is already authorized so CoreAudio wakes up and buffers speech before `holdMs`. */
  const openEarlyNative = useCallback(async (startedAt: number, permission: Promise<PermissionState | null>) => {
    const state = await permission.catch(() => null);
    if (!mounted.current) return;
    const current = press.current;
    if (!current || current.startedAt !== startedAt || current.reached || current.earlyNativeTake) return;
    if (availableRef.current !== true || voiceConsentForPress() !== 'granted') return;
    if (!desktopVoiceLock.allowed() || isAnyVoiceCaptureActive()) return;
    if (!isDesktopNativeVoice()) return;
    const allowed = state === 'granted' || (state === null && (isDesktopMicAuthorized() || micOpenedBefore() || allowedOnAsk));
    if (!allowed) return;
    const earlyTakeId = newDesktopEarlyTakeId();
    current.earlyNativeTake = earlyTakeId;
    const selection = readVoiceInputSelection();
    const deviceUid = selection !== SYSTEM_DEFAULT_VOICE_INPUT ? selection : undefined;
    void desktopVoiceStart(earlyTakeId, { early: true, ...(deviceUid ? { deviceUid } : {}) }).then(
      () => {
        if ((press.current !== current || current.earlyNativeTake !== earlyTakeId) && take.current?.desktopAdopt !== earlyTakeId) {
          void desktopVoiceStop(earlyTakeId);
        }
      },
      (error: unknown) => {
        if (current.earlyNativeTake === earlyTakeId) current.earlyNativeTake = null;
        const reason = typeof error === 'string'
          ? error
          : error && typeof error === 'object' && typeof (error as { message?: unknown }).message === 'string'
            ? (error as { message: string }).message
            : '';
        if (reason === 'permission') {
          noteMicOpened(false);
          allowedOnAsk = false;
        }
      },
    );
  }, []);

  const onPointerDown = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    if (!desktopVoiceLock.allowed() || press.current) return;
    handled.current = false;
    if (event.button !== 0 || (IS_APPLE && event.ctrlKey)) return;
    // While locked or interrupted, tapping the avatar sends rather than starting a new hold;
    // let its click reach the button handler without spending it here.
    if (phaseRef.current === 'locked' || phaseRef.current === 'interrupted') return;
    // A take still finalizing, editing, edit-sending, or not durably backed by its own keeper owns
    // the element: its click must not navigate away and drop it. Once a kept plain send's words
    // have left for the server, suspend it during 'pressing' and detach only if this press becomes
    // a real hold (so taps and scrolls never swallow its outcome).
    let overSend: InFlightSend | null = null;
    if (phaseRef.current !== 'idle') {
      if (!isSendingInBackground()) {
        handled.current = true;
        return;
      }
      if (latest.current.canHold && !latest.current.canHold(event.pointerType)) return;
      if (isAnyVoiceCaptureActive()) return;
      overSend = suspendInFlightSend();
    }
    if (latest.current.canHold && !latest.current.canHold(event.pointerType)) return;
    // A tap dictation (or another hold) has the microphone: this press is the system's.
    if (isAnyVoiceCaptureActive()) return;
    clearUndo(true);
    permissionAsk.current = null;
    handled.current = true;
    latest.current.onPressAccepted?.();
    const capturedSendMetadata = normalizeSendMetadata(latest.current.sendMetadata?.());
    const element = event.currentTarget;
    const isMouse = event.pointerType === 'mouse';
    pointerRef.current = isMouse ? 'mouse' : 'touch';
    if (mounted.current) setPointerState(isMouse ? 'mouse' : 'touch');
    const anchorRect = latest.current.arcAnchor?.() ?? latest.current.bounds?.() ?? element.getBoundingClientRect();
    setGeo(measureVoiceArc(anchorRect, viewportArcRoot(), {
      wide: isMouse,
      ...(latest.current.arcFollowsPressX ? { anchorX: event.clientX } : {}),
    }));
    let unfollow: (() => void) | null = null;
    let ends: (() => void) | null = null;
    if (isMouse) {
      // A mouse press stays the browser's until it becomes a hold: its mouseup and click reach
      // what was pressed, so an editor places and shows its caret as on any click. The element
      // captures the pointer at `holdMs`; until then the window follows it off the element.
      window.addEventListener('pointermove', onPointerMove);
      window.addEventListener('pointerup', onPointerUp);
      window.addEventListener('pointercancel', onPointerCancel);
      unfollow = () => {
        window.removeEventListener('pointermove', onPointerMove);
        window.removeEventListener('pointerup', onPointerUp);
        window.removeEventListener('pointercancel', onPointerCancel);
      };
    } else {
      try {
        element.setPointerCapture?.(event.pointerId);
      } catch {
        // Without capture the hold still works while the pointer stays on the element.
      }
      // The window hears a finger's moves, release and cancel too: WebKit can lose the capture
      // during a slide without saying so, and from then on they go to wherever the finger is
      // (seen in the iOS hold smoke: pointer-up on the body, no lost-capture), which the element
      // never hears. A slide to a target is judged by those moves, so they count as well. Both
      // paths are safe to run for one event: a move changes nothing it already changed, and the
      // first to end the press clears it, so the other does nothing.
      window.addEventListener('pointermove', onPointerMove, true);
      window.addEventListener('pointerup', onPointerUp, true);
      window.addEventListener('pointercancel', onPointerCancel, true);
      ends = () => {
        window.removeEventListener('pointermove', onPointerMove, true);
        window.removeEventListener('pointerup', onPointerUp, true);
        window.removeEventListener('pointercancel', onPointerCancel, true);
      };
    }
    // The App's own capture needs no audio context of the page's; still load the voice runtime
    // during the hold delay so capture starts immediately once the hold threshold lands.
    // Also prime the cloud token and stale TLS preconnect hint at 0 ms touch-down so cold starts
    // overlap the ~200 ms hold delay instead of waiting for hold recognition.
    // When the runtime is already loaded, invoke prewarmVoiceCapture() synchronously on the
    // pointerdown call stack so Safari/WebKit preserves user activation for AudioContext.
    if (availableRef.current === true && voiceConsentForPress() === 'granted') {
      primeCloudToken();
      const loadedStandby = getLoadedVoiceRealtimeStandby();
      if (loadedStandby) {
        loadedStandby.warmVoiceRealtimeStandby({ allowWithoutChatSurface: true });
      } else {
        void loadVoiceRealtimeStandby().then((mod) => {
          mod.warmVoiceRealtimeStandby({ allowWithoutChatSurface: true });
        }).catch(() => undefined);
      }
    }
    const loadedRuntime = getLoadedVoiceRuntime();
    if (loadedRuntime) {
      if (!appRecordsEveryTake()) void loadedRuntime.prewarmVoiceCapture().catch(() => undefined);
    } else {
      void loadVoiceRuntime().then((rt) => {
        if (!appRecordsEveryTake()) void rt.prewarmVoiceCapture().catch(() => undefined);
      }).catch(() => undefined);
    }
    const startedAt = Date.now();
    const requested = latest.current.gesture;
    const gesture: HoldGesture = { ...HOLD_GESTURE, ...(typeof requested === 'function' ? requested(event.pointerType) : requested) };
    const { holdMs, ringDelayMs } = gesture;
    // A finger on a surface the App follows: the App recognises this hold, and its word normally
    // comes before the page's own timer. That timer waits a moment longer for it, then goes on alone.
    const followed = !isMouse && hasNativeVoiceHold() && holdFollowed(surfaceId, event.clientX, event.clientY);
    // For the trace: why the App did not follow a finger here.
    const miss = !isMouse && hasNativeVoiceHold() && !followed
      ? holdMissReason(surfaceId, event.clientX, event.clientY)
      : undefined;
    const current: Press = {
      pointerId: event.pointerId,
      gesture,
      x: event.clientX,
      y: event.clientY,
      element,
      startedAt,
      timer: setTimeout(() => void holdReached(), holdMs + (followed ? NATIVE_HOLD_GRACE_MS : 0)),
      ringTimer: null,
      unfollow,
      ends,
      followed,
      ...(miss ? { miss } : {}),
      reached: false,
      taken: false,
      mouse: isMouse,
      mic: null,
      earlyNativeTake: null,
      micTimer: null,
      holdStart: null,
      sendMetadata: capturedSendMetadata,
      overSend,
    };
    press.current = current;
    // The App records its own takes; in a page (or on macOS Desktop with early native capture),
    // the device is started while the press is held, where a take may record: nothing about the
    // microphone is asked before this account's yes. When the start value is at or above `holdMs`,
    // the microphone opens at recognition instead of racing a second timer against `holdReached`.
    const desktopNative = isDesktopNativeVoice();
    const useEarlyTimer = desktopNative || !hasNativeVoiceCapture() || hasDesktopNativeVoiceCapture();
    if (!isAndroidCompatibility() && useEarlyTimer && availableRef.current === true && voiceConsentForPress() === 'granted') {
      const start = pressMicStart(event.pointerType);
      current.holdStart = start;
      if (start.ms < holdMs) {
        const permission = permissionState();
        current.micTimer = setTimeout(
          () => void (desktopNative ? openEarlyNative(startedAt, permission) : openMic(startedAt, permission)),
          start.ms,
        );
      }
    }
    setOutcome(null);
    setOver('home');
    toPhase('pressing');
    if (ringDelayMs <= 0) {
      const remainingMs = Math.max(0, holdMs);
      setProgress(remainingMs > 0 ? 0.01 : 1);
      setRingDurationMs(remainingMs > 0 ? remainingMs : null);
      latest.current.onRingStart?.();
    } else {
      setProgress(0);
      setRingDurationMs(null);
      current.ringTimer = setTimeout(() => {
        if (press.current !== current || current.reached || current.taken || !mounted.current) return;
        current.ringTimer = null;
        const remainingMs = Math.max(0, current.gesture.holdMs - (Date.now() - current.startedAt));
        setProgress(remainingMs > 0 ? 0.01 : 1);
        setRingDurationMs(remainingMs > 0 ? remainingMs : null);
        latest.current.onRingStart?.();
      }, ringDelayMs);
    }
  }, [clearUndo, holdReached, isSendingInBackground, onPointerCancel, onPointerMove, onPointerUp, openEarlyNative, openMic, setGeo, setOver, surfaceId, suspendInFlightSend, toPhase]);

  const onLostPointerCapture = useCallback((event: ReactPointerEvent<HTMLElement>) => {
    if (releasing.current) return;
    if (press.current && event.pointerId === press.current.pointerId) systemTook();
  }, [systemTook]);

  // The click after a press the gesture answered is spent; any other click (a press the hook left
  // to the system, the keyboard) is the element's own, and stays its default.
  const onClick = useCallback((event: ReactMouseEvent<HTMLElement>) => {
    if (!handled.current || event.detail === 0) return;
    handled.current = false;
    event.preventDefault();
  }, []);

  // Whether a press can be taken at all (no take is pending). It does not ask `canHold`, so
  // `bind.style` is the touch styles whenever this is true: a surface whose `canHold` refuses
  // at times (an editable field with text) sets those styles itself instead of spreading it.
  const holdable = phase !== 'interrupted' && phase !== 'locked' && phase !== 'editing';
  const onContextMenu = useCallback((event: ReactMouseEvent<HTMLElement>) => {
    // A live press is the hold, not the system's menu (Android fires one on a long press).
    // Otherwise the menu is the element's: a right-click on an idle composer still pastes.
    const at = phaseRef.current;
    if (at === 'pressing' || at === 'starting' || at === 'listening' || at === 'recording' || at === 'armed') event.preventDefault();
  }, []);

  const sendInterrupted = useCallback(() => {
    if (!desktopVoiceLock.allowed() || phaseRef.current !== 'interrupted') return;
    const words = textRef.current.trim();
    if (settlePendingPrior('send', words)) return;
    if (!words) {
      take.current?.dictation.abort();
      end(null);
      return;
    }
    void deliver(words);
  }, [deliver, end, settlePendingPrior]);

  const retry = useCallback(() => {
    const current = take.current;
    if (!desktopVoiceLock.allowed() || retryingKeptTake.current || phaseRef.current !== 'interrupted' || !current || !current.dictation.canRetry()) return;
    const lockToken = desktopVoiceLock.token();
    const forEdit = current.ending === 'edit';
    retryingKeptTake.current = true;
    current.ending = forEdit ? 'edit' : 'send';
    setFinalizing(true);
    setSettleFor(forEdit ? 'edit' : 'send');
    toPhase('settling');
    void current.dictation.retry({ before: '', after: '' }).then(
      async (words) => {
        if (take.current !== current) return;
        const combined = await resolveCombinedWords(current, words);
        if (take.current !== current) return;
        retryingKeptTake.current = false;
        if (!desktopVoiceLock.current(lockToken)) {
          if (desktopVoiceLock.allowed()) { updateText(combined); updateStash(''); setCanRetry(false); }
          else retainedRetryText.current = { take: current, text: combined };
          return;
        }
        if (!combined.trim()) end('too-short');
        else if (forEdit) landEdit(current, combined.trim());
        else void deliver(combined.trim());
      },
      (error: unknown) => {
        if (take.current !== current) return;
        retryingKeptTake.current = false;
        if (!desktopVoiceLock.current(lockToken)) return;
        if (error instanceof VoiceTranscriptionError && error.code === 'cancelled') return;
        const reason = failureReason(current, error);
        interrupt(reason === 'mic-interrupted' ? 'system' : reason, textRef.current);
      },
    );
  }, [deliver, end, interrupt, landEdit, resolveCombinedWords, setFinalizing, setSettleFor, toPhase, updateStash, updateText]);

  const discard = useCallback(() => {
    clearUndo(true);
    abortDetachedPriors();
    take.current?.priorTakes?.forEach((prior) => prior.dictation.abort());
    take.current?.dictation.abort();
    if (take.current) take.current.discarded = true;
    end(null);
  }, [abortDetachedPriors, clearUndo, end]);

  const dismiss = useCallback(() => {
    permissionAsk.current = null;
    clearUndo(true);
    setOutcome(null);
  }, [clearUndo]);

  const retarget = useCallback((sessionId: string) => {
    const moveTake = (entry: Take | null | undefined) => {
      if (!entry) return;
      entry.dictation.retarget(sessionId);
      entry.priorTakes?.forEach((prior) => prior.dictation.retarget(sessionId));
    };
    moveTake(take.current);
    for (const prior of detachedPriorsRef.current) moveTake(prior);
    for (const sending of inFlightSendsRef.current) {
      moveTake(sending.take);
      for (const prior of sending.detachedPriors) moveTake(prior);
    }
    moveTake(undoRef.current?.interruptedTake);
    undoRef.current?.priorTakes?.forEach((prior) => moveTake(prior));
    for (const dictation of setAsideDictationsRef.current) dictation.retarget(sessionId);
    setAsideDictationsRef.current.clear();
  }, []);

  const acceptsPress = phase === 'idle' || (phase === 'settling' && !finalizing && settleFor === 'send' && canDetachSend);

  return {
    phase,
    acceptsPress,
    /** The words have left as a message and its answer is awaited; not while it waits behind an earlier one. */
    sendOut: phase === 'settling' && settleFor === 'send' && sendOut,
    /** True while a long hold-to-send take is streaming tidied stretches in place on the settling card. */
    streamingTidy: phase === 'settling' && streamingTidy,
    over,
    liveStore,
    retarget,
    settleFor,
    interruptReason,
    text,
    stash,
    editText,
    setEditText: updateEditText,
    seconds,
    progress,
    ringDurationMs,
    outcome,
    canUndoCancel,
    geo,
    pointer,
    available,
    holdable,
    canRetry,
    liveUnavailable,
    weakConnection,
    micStarting,
    awaitingLive: awaitingLiveState,
    /** How the take is recorded: through Web Audio, without it (no live words, no level), or
     *  without it and getting no sound from the microphone (lib/voiceRecording). */
    captureState,
    level,
    /** Settling, while the take's words are still being transcribed: stops waiting for them (the
     *  card's ×). Null otherwise, and once the words are on their way as a message. */
    cancelSettling: stoppable ? cancelSettling : null,
    bind: {
      onPointerDown,
      onPointerMove,
      onPointerUp,
      onPointerCancel,
      onLostPointerCapture,
      onContextMenu,
      onClick,
      style: holdable ? HOLD_STYLE : undefined,
    },
    /** The `ref` of the element a hold starts on, when every touch in its box is this hold's:
     *  the iOS App then recognises the hold there itself (lib/nativeVoiceHold). See `surface`. */
    attachSurface,
    sendInterrupted,
    sendLocked,
    cancelLocked,
    editLocked,
    undoCancel,
    sendEdited,
    cancelEdit,
    startLocked,
    retry,
    discard,
    dismiss,
  };
}
