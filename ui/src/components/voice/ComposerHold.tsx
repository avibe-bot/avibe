import { Suspense, useEffect, useState, type CSSProperties } from 'react';
import { CloudOff, Loader2, Mic, MicOff, Undo2 } from 'lucide-react';
import clsx from 'clsx';
import { Trans, useTranslation } from 'react-i18next';

import { isDesktopShell } from '@/lib/desktopShell';
import { isApplePlatform } from '@/lib/platform';
import { preloadableLazy } from '@/lib/preloadableLazy';
import type { VoiceLevelSource } from '@/lib/voiceLevel';
import type { VoiceCaptureState } from '@/lib/voiceRecording';
import { ErrorBoundary } from '../ui/error-boundary';
import {
  UNDO_CANCEL_WINDOW_MS,
  type HoldLiveStore,
  type HoldOutcome,
  type HoldOver,
  type HoldSettleFor,
  type VoiceArcGeo,
  type useHoldToTalk,
} from './useHoldToTalk';
import { VoiceClose, VoiceHalo, type VoiceTarget } from './VoicePrimitives';
import { isBrowserVoiceBlockedByLockdown } from './voiceLockdown';

export const LazyComposerHoldActiveCard = preloadableLazy(() =>
  import('./ComposerHoldActiveCard').then((m) => m.ComposerHoldActiveCard),
);
export const LazyComposerHoldActiveSurface = preloadableLazy(() =>
  import('./ComposerHoldActiveSurface').then((m) => m.ComposerHoldActiveSurface),
);
const LazyPendingVoiceTakes = preloadableLazy(() =>
  import('./PendingVoiceTakes').then((m) => m.PendingVoiceTakes),
);

// Holding an empty composer to talk (ui/design: composer/hold-desktop/*, composer/hold-mobile/*):
// the take's card above the 3-target arc (Lock up-left, Cancel straight up, Edit up-right), the
// composer box itself as a live recorder bar (with Send on the right when locked), and the note
// a press that sent nothing leaves behind (including 5s undo after cancelling a take that holds words).

/** What these parts draw from a hold. */
export type ComposerHoldView = Pick<
  ReturnType<typeof useHoldToTalk>,
  'phase' | 'interruptReason' | 'text' | 'stash' | 'seconds' | 'progress' | 'outcome' | 'canRetry' | 'sendInterrupted' | 'retry' | 'discard' | 'dismiss'
> & {
  /** Live store for isolated high-frequency hold updates (`text`, `stash`, `seconds`, `over`). */
  liveStore?: HoldLiveStore;
  /** Remaining ms for the CSS-driven press ring animation, or null when static. */
  ringDurationMs?: number | null;
  /** Which target the pointer is over while holding. */
  over?: HoldOver;
  /** The words have left as a message, and its answer is awaited. */
  sendOut?: boolean;
  /** True while a long hold-to-send take is streaming tidied stretches in place. */
  streamingTidy?: boolean;
  /** What a settling take is finishing for (`send` or `edit`). */
  settleFor?: HoldSettleFor | null;
  /** Measured arc geometry for the live hold; falls back to viewport defaults in static frames. */
  geo?: VoiceArcGeo | null;
  /** True during the 5-second undo window after a cancel that can be taken back. */
  canUndoCancel?: boolean;
  /** Stops waiting for a finishing take's words (the card's ×); absent or null when it cannot. */
  cancelSettling?: (() => void) | null;
  /** Tap actions in locked / interrupted states. */
  sendLocked?: () => void;
  cancelLocked?: () => void;
  editLocked?: () => void;
  undoCancel?: () => void;
  /** The microphone's loudness for the card's meter. */
  level?: VoiceLevelSource | null;
  /** Live recognition is not working for this take. */
  liveUnavailable?: boolean;
  /** Sent speech went 3 s without any live preview echo. */
  weakConnection?: boolean;
  /** True while an iOS `voiceHold` 4+ take is still waiting for `live` past its grace window. */
  micStarting?: boolean;
  /** True while an iOS `voiceHold` 4+ take is still waiting for `live` (including before 300 ms). */
  awaitingLive?: boolean;
  /** How the take is recorded: through Web Audio, without it, or without it and getting no sound. */
  captureState?: VoiceCaptureState;
};

/** What pressed: a mouse (the ring, arc + leave-to-cancel, Esc) or a finger or pen (slide arc). */
export type HoldPointer = 'mouse' | 'touch';

const live = (phase: ComposerHoldView['phase']) => phase === 'starting' || phase === 'listening' || phase === 'recording' || phase === 'armed';

// How long a note that needs nothing stays up.
const NOTE_MS = 3_000;

/** Above the composer: the take's card, the 3-target arc (or locked tap buttons), attachments
 *  badge, and one hint line; or the note a press left (including 「已取消 · 撤销」 for 5 s). */
export function ComposerHoldCard({
  hold,
  pointer,
  to,
  attachments = [],
  onEditFirst,
  pending,
  drawsSent = false,
}: {
  hold: ComposerHoldView;
  pointer: HoldPointer;
  to: VoiceTarget;
  /** The names of the files staged in the composer: they go with the spoken message. */
  attachments?: string[];
  /** The page draws the spoken message that is on its way: from then on the card would say the same words twice.
   *  Did it not go, the card is back with them. */
  drawsSent?: boolean;
  /** Fallback for putting an interrupted take's text into the draft when `editLocked` is absent. */
  onEditFirst: () => void;
  /** The takes kept on this device for this conversation whose words have not landed
   *  (ui/design: composer/pending-voice/*), shown while no take or note is. */
  pending?: {
    target: string | null;
    onInsert: (text: string) => boolean;
    onSend?: (text: string, extraMetadata?: Record<string, unknown> | null) => Promise<boolean>;
    readSendMetadata?: () => Record<string, unknown> | null | undefined;
  };
}) {
  const { phase, outcome, dismiss, canUndoCancel = false } = hold;
  // Drawn once, it stays there until the answer, as the sent row or as the server's own, which can come first.
  const [drawn, setDrawn] = useState(false);
  const out = phase === 'settling' && Boolean(hold.sendOut);
  if (drawn !== (out && (drawn || drawsSent))) setDrawn(!drawn);
  const quiet = outcome === 'cancelled' || outcome === 'kept' || outcome === 'too-short' || outcome === 'asking';
  useEffect(() => {
    if (phase === 'pressing') {
      void LazyComposerHoldActiveCard.preload().catch(() => undefined);
      void LazyComposerHoldActiveSurface.preload().catch(() => undefined);
    }
  }, [phase]);
  useEffect(() => {
    if (!quiet) return;
    const timer = setTimeout(dismiss, outcome === 'cancelled' && canUndoCancel ? UNDO_CANCEL_WINDOW_MS : NOTE_MS);
    return () => clearTimeout(timer);
  }, [canUndoCancel, dismiss, outcome, quiet]);
  const card = live(phase) || phase === 'locked' || phase === 'settling' || phase === 'interrupted';
  if (out && (drawn || drawsSent)) return null;
  const note = !card && outcome && outcome !== 'sent' ? outcome : null;
  if (!card && !note) {
    if (!pending?.target) return null;
    return (
      <div className="absolute inset-x-0 bottom-full z-40 mb-3 flex flex-col items-center">
        <ErrorBoundary variant="inline" onError={LazyPendingVoiceTakes.reset} fallback={() => null}>
          <Suspense fallback={null}>
            <LazyPendingVoiceTakes
              target={pending.target}
              onInsert={pending.onInsert}
              onSend={pending.onSend}
              readSendMetadata={pending.readSendMetadata}
            />
          </Suspense>
        </ErrorBoundary>
      </div>
    );
  }

  if (card) {
    return (
      <ErrorBoundary
        variant="inline"
        onError={() => {
          LazyComposerHoldActiveCard.reset();
          hold.discard();
        }}
        fallback={() => null}
      >
        <Suspense fallback={null}>
          <ComposerHoldActiveCardSlot
            hold={hold}
            pointer={pointer}
            to={to}
            attachments={attachments}
            onEditFirst={onEditFirst}
          />
        </Suspense>
      </ErrorBoundary>
    );
  }

  return (
    <div className="absolute inset-x-0 bottom-full z-50 mb-3 flex flex-col items-center">
      {note && (
        <HoldNote
          note={note}
          pointer={pointer}
          canUndoCancel={canUndoCancel}
          onUndoCancel={hold.undoCancel}
          onDismiss={dismiss}
        />
      )}
    </div>
  );
}

function ComposerHoldActiveCardSlot(props: {
  hold: ComposerHoldView;
  pointer: HoldPointer;
  to: VoiceTarget;
  attachments: string[];
  onEditFirst: () => void;
}) {
  return <LazyComposerHoldActiveCard {...props} />;
}

/** Kept for callers that render a standalone mouse hint outside the arc. */
export function MouseHint({ armed, box = 'composer' }: { armed: boolean; box?: 'composer' | 'avatar' }) {
  const { t } = useTranslation();
  return (
    <VoiceHalo>
      <span
        className={clsx(
          'flex items-center gap-1.5 rounded-full border bg-popover px-3 py-1 text-xs font-semibold shadow-elevation-2',
          armed ? 'border-destructive/50 text-destructive-ink' : 'border-edge text-muted',
        )}
      >
        {armed ? (
          t(box === 'avatar' ? 'voice.avatar.mouseArmed' : 'voice.composer.mouseArmed')
        ) : (
          <Trans
            i18nKey={box === 'avatar' ? 'voice.avatar.mouseHint' : 'voice.composer.mouseHint'}
            components={{ key: <kbd className="rounded border border-edge bg-surface-2 px-1 font-mono text-2xs text-foreground shadow-elevation-0" /> }}
          />
        )}
      </span>
    </VoiceHalo>
  );
}

/** What a press that sent nothing leaves: one line where the card was; typing is always the way on. */
function HoldNote({
  note,
  pointer,
  canUndoCancel,
  onUndoCancel,
  onDismiss,
}: {
  note: Exclude<HoldOutcome, 'sent'>;
  pointer: HoldPointer;
  canUndoCancel?: boolean;
  onUndoCancel?: () => void;
  onDismiss: () => void;
}) {
  const { t } = useTranslation();
  if (note === 'cancelled' && canUndoCancel && onUndoCancel) {
    return (
      <div
        role="status"
        className="flex w-full max-w-sm items-center gap-2.5 rounded-2xl border border-border-strong bg-surface-2 px-3.5 py-3 text-xs leading-relaxed shadow-elevation-2"
      >
        <span className="font-bold text-foreground">{t('voice.cancelledShort')}</span>
        <button
          type="button"
          onClick={onUndoCancel}
          className="-my-3 ml-auto flex min-h-11 shrink-0 items-center gap-1 px-1.5 font-bold text-mint-ink"
        >
          <Undo2 className="size-3.5" />
          {t('voice.undo')}
        </button>
      </div>
    );
  }
  return (
    <div
      role="status"
      className={clsx(
        'flex w-full max-w-sm items-start gap-3 rounded-2xl border bg-surface-2 px-3.5 py-3 shadow-elevation-2',
        note === 'denied' ? 'border-destructive/35' : note === 'asking' ? 'border-mint/40 shadow-glow-md-mint' : 'border-edge',
      )}
    >
      {note === 'asking' && <Mic className="mt-0.5 size-4 shrink-0 text-mint-ink" />}
      {(note === 'cancelled' || note === 'kept') && <Undo2 className="mt-0.5 size-4 shrink-0 text-muted" />}
      {note === 'too-short' && <MicOff className="mt-0.5 size-4 shrink-0 text-muted" />}
      {(note === 'no-sound' || note === 'mic-busy' || note === 'no-device' || note === 'mic-failed') && <MicOff className="mt-0.5 size-4 shrink-0 text-gold-ink" />}
      {note === 'denied' && <MicOff className="mt-0.5 size-4 shrink-0 text-destructive-ink" />}
      {note === 'unavailable' && <CloudOff className="mt-0.5 size-4 shrink-0 text-muted" />}
      <div className="flex min-w-0 flex-1 flex-col gap-0.5 text-xs leading-relaxed">
        {note === 'cancelled' && <span className="text-foreground">{t('voice.cancelled')}</span>}
        {note === 'kept' && <span className="text-foreground">{t('voice.composer.cancelledKept')}</span>}
        {note === 'too-short' && <span className="text-foreground">{t('voice.composer.tooShort')}</span>}
        {note === 'no-sound' && <span className="text-foreground">{t('voice.composer.noSound')}</span>}
        {note === 'mic-busy' && <span className="text-foreground">{t('voice.composer.micBusy')}</span>}
        {note === 'no-device' && <span className="text-foreground">{t('voice.noDevice')}</span>}
        {note === 'mic-failed' && <span className="text-foreground">{t(isBrowserVoiceBlockedByLockdown() ? 'voice.lockdownBlocked' : 'voice.micFailed')}</span>}
        {note === 'asking' && <span className="text-foreground">{t('voice.asking')}</span>}
        {note === 'denied' && (
          <>
            <span className="font-semibold text-foreground">{t('voice.deniedTitle')}</span>
            <span className="text-muted">{t(isDesktopShell()
              ? isApplePlatform() ? 'voice.deniedDesktop' : 'voice.deniedDesktopOther'
              : pointer === 'mouse' ? 'voice.composer.deniedBrowser' : 'voice.composer.deniedSystem')}</span>
          </>
        )}
        {note === 'unavailable' && <span className="text-foreground">{t('pet.voice.cloudRequired')}</span>}
      </div>
      <VoiceClose label={t('voice.dismiss')} onClick={onDismiss} />
    </div>
  );
}

/** In the composer's box while it is held, locked, interrupted, or settling.
 *  - Pressing: touch glow / desktop PressRing from 100 ms.
 *  - Holding: live recorder bar (pulsing mic badge, live 24-bar level, mono clock); dims when
 *    sliding onto an arc target, turns red when a mouse leaves both box and arc.
 *  - Locked / Interrupted: blinking rec dot (static gold when cut), live/still level, and the
 *    44 px mint Send button at the right end of the box. */
export function ComposerHoldSurface({
  phase,
  pointer,
  progress,
  ringDurationMs,
  point,
  over = 'home',
  seconds = 0,
  level,
  liveStore,
  starting = false,
  canSend = true,
  onSendLocked,
  onOverlayError,
}: {
  phase: ComposerHoldView['phase'];
  pointer: HoldPointer;
  progress: number;
  /** Remaining ms for the CSS-driven press ring animation, or null when static. */
  ringDurationMs?: number | null;
  /** Where the press is, in the box's own coordinates (the ring sits there). */
  point: { x: number; y: number } | null;
  over?: HoldOver;
  seconds?: number;
  level?: VoiceLevelSource | null;
  liveStore?: HoldLiveStore;
  starting?: boolean;
  canSend?: boolean;
  onSendLocked?: () => void;
  onOverlayError?: () => void;
}) {
  const { t } = useTranslation();
  if (phase === 'idle' || phase === 'editing') return null;
  if (phase === 'pressing') {
    if (progress <= 0) return null;
    if (pointer === 'touch') return <div className="pointer-events-none absolute -inset-px z-10 rounded-2xl bg-mint/10 ring-2 ring-mint/45" aria-hidden="true" />;
    return (
      <div className="pointer-events-none absolute -inset-px z-10 rounded-2xl ring-2 ring-mint/45" aria-hidden="true">
        <span
          className="absolute flex -translate-x-1/2 -translate-y-1/2 flex-col items-center"
          style={{ left: point?.x ?? '50%', top: point?.y ?? '50%' }}
        >
          <span className="absolute bottom-full mb-4 whitespace-nowrap rounded-full border border-edge bg-popover px-2.5 py-1 text-xs font-semibold text-foreground shadow-elevation-2">
            {t('voice.composer.keepHolding')}
          </span>
          <PressRing progress={progress} durationMs={ringDurationMs} />
        </span>
      </div>
    );
  }
  if (phase === 'settling') {
    return (
      <div className="pointer-events-none absolute -inset-px z-10 flex items-center justify-center rounded-2xl border border-border-strong bg-surface text-muted shadow-elevation-0" aria-hidden="true">
        <Loader2 className="size-4 animate-spin" />
      </div>
    );
  }
  return (
    <ErrorBoundary
      variant="inline"
      onError={() => {
        LazyComposerHoldActiveSurface.reset();
        onOverlayError?.();
      }}
      fallback={() => null}
    >
      <Suspense fallback={null}>
        <LazyComposerHoldActiveSurface
          phase={phase}
          over={over}
          seconds={seconds}
          level={level}
          liveStore={liveStore}
          starting={starting}
          canSend={canSend}
          onSendLocked={onSendLocked}
        />
      </Suspense>
    </ErrorBoundary>
  );
}

/** How far the ring closes before the microphone is open. A full one says "speak now", and words spoken then were
 *  lost with a slow device (Product, 2026-12-30): the card takes the ring's place at the moment it opens. */
const RING_BEFORE_MIC = 0.9;

/** The ring a mouse press fills, from the gesture's ring delay to its hold. It stands until the microphone is open. */
export function PressRing({ progress, durationMs }: { progress: number; durationMs?: number | null }) {
  const circumference = 2 * Math.PI * 15;
  const gap = circumference * (1 - RING_BEFORE_MIC);
  const animated = durationMs != null && durationMs > 0 && progress < 1;
  return (
    <span
      className="relative grid size-9 place-items-center rounded-full bg-surface shadow-glow-sm-mint"
      style={{ contain: 'layout style' }}
    >
      <svg viewBox="0 0 36 36" className="absolute inset-0 size-9 -rotate-90" aria-hidden="true">
        <circle cx="18" cy="18" r="15" fill="none" strokeWidth="3" className="stroke-border-strong" />
        <circle
          cx="18"
          cy="18"
          r="15"
          fill="none"
          strokeWidth="3"
          strokeLinecap="round"
          className={animated ? 'stroke-mint voice-press-ring-fill' : 'stroke-mint'}
          strokeDasharray={animated ? circumference : `${circumference * RING_BEFORE_MIC * Math.min(1, Math.max(0, progress))} ${circumference}`}
          // Where the animation ends, and where the ring stands when motion is reduced.
          strokeDashoffset={animated ? gap : undefined}
          style={animated ? ({
            '--voice-press-ring-circumference': String(circumference),
            '--voice-press-ring-gap': String(gap),
            '--voice-press-ring-duration': `${durationMs}ms`,
          } as CSSProperties) : undefined}
        />
      </svg>
      <Mic className="size-4 text-mint-ink" />
    </span>
  );
}
