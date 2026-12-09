import { useEffect } from 'react';
import { CloudOff, Loader2, Mic, MicOff, Paperclip, RotateCcw, Send, Undo2, X } from 'lucide-react';
import clsx from 'clsx';
import { Trans, useTranslation } from 'react-i18next';

import { isDesktopShell } from '@/lib/desktopShell';
import { isApplePlatform } from '@/lib/platform';
import type { VoiceLevelSource } from '@/lib/voiceLevel';
import type { VoiceCaptureState } from '@/lib/voiceRecording';
import { Button } from '../ui/button';
import {
  LOCKED_WARN_SECONDS,
  UNDO_CANCEL_WINDOW_MS,
  type HoldOutcome,
  type HoldOver,
  type HoldSettleFor,
  type VoiceArcGeo,
  type useHoldToTalk,
} from './useHoldToTalk';
import { fallbackVoiceArc, viewportArcRoot } from './voiceArc';
import { PendingVoiceTakes } from './PendingVoiceTakes';
import { VoiceArcOverlay } from './VoiceArcOverlay';
import { VoiceCard, VoiceHalo, VoiceClose, type VoiceTarget } from './VoiceCard';
import { VoiceMeter } from './VoiceMeter';

// Holding an empty composer to talk (ui/design: composer/hold-desktop/*, composer/hold-mobile/*):
// the take's card above the 3-target arc (Lock up-left, Cancel straight up, Edit up-right), the
// composer box itself as a live recorder bar (with Send on the right when locked), and the note
// a press that sent nothing leaves behind (including 5s undo after cancelling a locked take).

/** What these parts draw from a hold. */
export type ComposerHoldView = Pick<
  ReturnType<typeof useHoldToTalk>,
  'phase' | 'interruptReason' | 'text' | 'stash' | 'seconds' | 'progress' | 'outcome' | 'canRetry' | 'sendInterrupted' | 'retry' | 'discard' | 'dismiss'
> & {
  /** Which target the pointer is over while holding. */
  over?: HoldOver;
  /** What a settling take is finishing for (`send` or `edit`). */
  settleFor?: HoldSettleFor | null;
  /** Measured arc geometry for the live hold; falls back to viewport defaults in static frames. */
  geo?: VoiceArcGeo | null;
  /** True during the 5-second undo window after tapping Cancel while locked or interrupted. */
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
  /** How the take is recorded: through Web Audio, without it, or without it and getting no sound. */
  captureState?: VoiceCaptureState;
};

/** What pressed: a mouse (the ring, arc + leave-to-cancel, Esc) or a finger or pen (slide arc). */
export type HoldPointer = 'mouse' | 'touch';

const live = (phase: ComposerHoldView['phase']) => phase === 'listening' || phase === 'recording' || phase === 'armed';
const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;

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
}: {
  hold: ComposerHoldView;
  pointer: HoldPointer;
  to: VoiceTarget;
  /** The names of the files staged in the composer: they go with the spoken message. */
  attachments?: string[];
  /** Fallback for putting an interrupted take's text into the draft when `editLocked` is absent. */
  onEditFirst: () => void;
  /** The takes kept on this device for this conversation whose words have not landed
   *  (ui/design: composer/pending-voice/*), shown while no take or note is. */
  pending?: {
    target: string | null;
    onInsert: (text: string) => boolean;
    onSend?: (text: string) => Promise<boolean>;
  };
}) {
  const { t, i18n } = useTranslation();
  const { phase, outcome, dismiss, canUndoCancel = false } = hold;
  const quiet = outcome === 'cancelled' || outcome === 'kept' || outcome === 'too-short' || outcome === 'asking';
  useEffect(() => {
    if (!quiet) return;
    const timer = setTimeout(dismiss, outcome === 'cancelled' && canUndoCancel ? UNDO_CANCEL_WINDOW_MS : NOTE_MS);
    return () => clearTimeout(timer);
  }, [canUndoCancel, dismiss, outcome, quiet]);
  const card = live(phase) || phase === 'locked' || phase === 'settling' || phase === 'interrupted';
  const note = !card && outcome && outcome !== 'sent' ? outcome : null;
  if (!card && !note) {
    if (!pending?.target) return null;
    return (
      <div className="absolute inset-x-0 bottom-full z-40 mb-3 flex flex-col items-center">
        <PendingVoiceTakes target={pending.target} onInsert={pending.onInsert} onSend={pending.onSend} />
      </div>
    );
  }
  const heard = Boolean(`${hold.text}${hold.stash}`.trim());
  const over: HoldOver = hold.over ?? (phase === 'armed' ? (pointer === 'mouse' ? 'away' : 'cancel') : 'home');
  const label = to.title ?? t('voice.to', { name: to.name });

  if (card) {
    const geo = hold.geo ?? fallbackVoiceArc('composer', viewportArcRoot());
    const cardNode = (
      <VoiceCard
        to={to}
        phase={phase as Exclude<ComposerHoldView['phase'], 'idle' | 'pressing' | 'editing'>}
        text={hold.text}
        stash={hold.stash}
        seconds={hold.seconds}
        reason={hold.interruptReason ?? 'dropped'}
        level={hold.level}
        liveUnavailable={hold.liveUnavailable}
        captureState={hold.captureState}
        onCancel={hold.cancelSettling}
        actions={
          phase === 'interrupted' && hold.canRetry ? (
            <Button type="button" variant="outline" size="sm" className="gap-1.5" onClick={hold.retry}>
              <RotateCcw className="size-3.5" />
              {t('voice.retry')}
            </Button>
          ) : undefined
        }
      />
    );
    const attachmentBadge = attachments.length > 0 ? (
      <VoiceHalo>
        <span className="flex max-w-full items-center gap-1.5 rounded-full border border-edge bg-popover px-3 py-1 text-xs text-muted shadow-elevation-2">
          <Paperclip className="size-3.5 shrink-0" />
          <span className="min-w-0 truncate">
            <Trans
              i18nKey="voice.composer.withAttachments"
              values={{ names: new Intl.ListFormat(i18n.language, { style: 'short', type: 'conjunction' }).format(attachments) }}
              components={{ names: <span className="font-medium text-foreground" /> }}
            />
          </span>
        </span>
      </VoiceHalo>
    ) : undefined;

    return (
      <VoiceArcOverlay
        geo={geo}
        phase={phase as Exclude<ComposerHoldView['phase'], 'idle' | 'pressing' | 'editing'>}
        over={over}
        pointer={pointer}
        seconds={hold.seconds}
        heard={heard}
        interruptReason={hold.interruptReason}
        card={cardNode}
        extraAboveArc={attachmentBadge}
        onSend={hold.sendLocked ?? hold.sendInterrupted}
        onCancel={hold.cancelLocked ?? hold.discard}
        onEdit={hold.editLocked ?? onEditFirst}
        dialogLabel={label}
      />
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
        {note === 'mic-failed' && <span className="text-foreground">{t('voice.micFailed')}</span>}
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
  point,
  over = 'home',
  seconds = 0,
  level,
  canSend = true,
  onSendLocked,
}: {
  phase: ComposerHoldView['phase'];
  pointer: HoldPointer;
  progress: number;
  /** Where the press is, in the box's own coordinates (the ring sits there). */
  point: { x: number; y: number } | null;
  over?: HoldOver;
  seconds?: number;
  level?: VoiceLevelSource | null;
  canSend?: boolean;
  onSendLocked?: () => void;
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
          <PressRing progress={progress} />
        </span>
      </div>
    );
  }
  if (phase === 'settling') {
    return (
      <div className="pointer-events-none absolute -inset-px z-10 flex items-center justify-center rounded-2xl border border-border-strong bg-surface-2 text-muted shadow-elevation-0" aria-hidden="true">
        <Loader2 className="size-4 animate-spin" />
      </div>
    );
  }
  if (phase === 'locked' || phase === 'interrupted') {
    const cut = phase === 'interrupted';
    const nearCap = phase === 'locked' && seconds >= LOCKED_WARN_SECONDS;
    return (
      <div
        className={clsx(
          'pointer-events-auto absolute -inset-px z-10 flex items-center gap-2.5 rounded-2xl border-2 bg-surface-2 pl-3.5 pr-1.5 transition-colors',
          cut
            ? 'border-gold text-gold-ink'
            : nearCap
              ? 'border-gold text-gold-ink shadow-glow-md-gold'
              : 'voice-box-breathe border-mint text-mint-ink shadow-glow-md-mint',
        )}
      >
        <span
          className={clsx(
            'size-2.5 shrink-0 rounded-full',
            cut
              ? 'bg-gold'
              : nearCap
                ? 'voice-rec-dot bg-gold shadow-glow-dot-gold'
                : 'voice-rec-dot bg-mint shadow-glow-xs-mint',
          )}
          aria-hidden="true"
        />
        <div className="mx-auto min-w-0 max-w-[520px] flex-1">
          <VoiceMeter level={level} mode={cut ? 'still' : 'live'} fill className="h-5" />
        </div>
        <button
          type="button"
          aria-label={t('voice.send')}
          disabled={cut && !canSend}
          onClick={onSendLocked}
          className="voice-target-snap pointer-events-auto grid size-11 shrink-0 place-items-center rounded-full bg-primary text-primary-foreground shadow-glow-md-mint transition active:scale-92 disabled:opacity-40 disabled:shadow-none"
        >
          <Send className="size-5" />
        </button>
      </div>
    );
  }

  // Holding: the box itself becomes a live recorder bar (pulsing mic, level, clock).
  const awayMouse = over === 'away';
  const offHome = !awayMouse && (over !== 'home' || phase === 'armed');
  return (
    <div
      className={clsx(
        'pointer-events-none absolute -inset-px z-10 flex items-center gap-3 rounded-2xl border-2 px-3.5 text-sm font-semibold transition-colors',
        awayMouse
          ? 'border-destructive/70 bg-[color-mix(in_srgb,var(--destructive)_10%,var(--surface-2))] text-destructive-ink shadow-[0_0_0_5px_color-mix(in_srgb,var(--destructive)_16%,transparent)]'
          : offHome
            ? 'border-border-strong bg-surface-2 text-muted'
            : 'border-mint bg-[color-mix(in_srgb,var(--mint)_12%,var(--surface-2))] text-mint-ink shadow-[0_0_0_5px_color-mix(in_srgb,var(--mint)_18%,transparent),var(--shadow-glow-md-mint)]',
      )}
      aria-hidden="true"
    >
      <span
        className={clsx(
          'relative grid size-[34px] shrink-0 place-items-center rounded-full',
          awayMouse
            ? 'bg-destructive text-destructive-foreground'
            : offHome
              ? 'bg-field-hover text-muted'
              : 'bg-mint text-primary-foreground',
        )}
      >
        {!offHome && (
          <span
            className={clsx(
              'voice-ring-ping pointer-events-none absolute inset-0 rounded-full border-2',
              awayMouse ? 'border-destructive' : 'border-mint',
            )}
          />
        )}
        {awayMouse ? <X className="size-4" /> : <Mic className="size-4" />}
      </span>
      <div className="mx-auto min-w-0 max-w-[520px] flex-1">
        <VoiceMeter level={level} mode={awayMouse ? 'armed' : offHome ? 'still' : 'live'} fill className="h-5" />
      </div>
      <span className="shrink-0 font-mono text-[13px] font-semibold">{clock(seconds)}</span>
    </div>
  );
}

/** The ring a mouse press fills, from the gesture's ring delay to its hold. */
export function PressRing({ progress }: { progress: number }) {
  const circumference = 2 * Math.PI * 15;
  return (
    <span className="relative grid size-9 place-items-center rounded-full bg-surface shadow-glow-sm-mint">
      <svg viewBox="0 0 36 36" className="absolute inset-0 size-9 -rotate-90" aria-hidden="true">
        <circle cx="18" cy="18" r="15" fill="none" strokeWidth="3" className="stroke-border-strong" />
        <circle
          cx="18"
          cy="18"
          r="15"
          fill="none"
          strokeWidth="3"
          strokeLinecap="round"
          className="stroke-mint"
          strokeDasharray={`${circumference * Math.min(1, Math.max(0, progress))} ${circumference}`}
        />
      </svg>
      <Mic className="size-4 text-mint-ink" />
    </span>
  );
}
