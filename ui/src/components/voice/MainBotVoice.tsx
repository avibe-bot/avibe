import { useEffect, useRef, type RefObject } from 'react';
import { ArrowUpRight, CloudOff, MicOff, RotateCcw, Send, Undo2 } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { isDesktopShell } from '@/lib/desktopShell';
import { isApplePlatform } from '@/lib/platform';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useIsDesktop } from '@/lib/useIsDesktop';
import type { VoiceLevelSource } from '@/lib/voiceLevel';
import type { VoiceCaptureState } from '@/lib/voiceRecording';
import { BotAvatar } from '../ui/bot-avatar';
import { Button } from '../ui/button';
import {
  UNDO_CANCEL_WINDOW_MS,
  type HoldOver,
  type HoldSettleFor,
  type VoiceArcGeo,
  type useHoldToTalk,
} from './useHoldToTalk';
import { fallbackVoiceArc, viewportArcRoot } from './voiceArc';
import { VoiceArcOverlay } from './VoiceArcOverlay';
import { VoiceCard, VoiceClose, VoiceEditCard } from './VoiceCard';
import { VoiceMark } from './VoiceMark';

// Holding the main Bot in the middle of the phone's tab bar (ui/design: mobile/main-bot-voice/*):
// the take's card above the 3-target arc (Lock up-left, Cancel straight up, Edit up-right), the
// in-place editable card when Edit is chosen, and afterwards one toast above the bar (including
// 「已取消 · 撤销」 for 5 s after cancelling a locked take).

/** What the overlay and the toast draw from a hold: its state and the choices it offers. */
export type HoldView = Pick<
  ReturnType<typeof useHoldToTalk>,
  'phase' | 'interruptReason' | 'text' | 'stash' | 'seconds' | 'outcome' | 'canRetry' | 'sendInterrupted' | 'retry' | 'discard' | 'dismiss'
> & {
  over?: HoldOver;
  settleFor?: HoldSettleFor | null;
  editText?: string;
  setEditText?: (next: string) => void;
  geo?: VoiceArcGeo | null;
  canUndoCancel?: boolean;
  pointer?: 'touch' | 'mouse';
  /** Stops waiting for a finishing take's words (the card's ×); absent or null when it cannot. */
  cancelSettling?: (() => void) | null;
  sendLocked?: () => void;
  cancelLocked?: () => void;
  editLocked?: () => void;
  undoCancel?: () => void;
  sendEdited?: () => void;
  cancelEdit?: () => void;
  /** The microphone's loudness for the card's meter. */
  level?: VoiceLevelSource | null;
  /** Live recognition is not working for this take. */
  liveUnavailable?: boolean;
  /** How the take is recorded: through Web Audio, without it, or without it and getting no sound. */
  captureState?: VoiceCaptureState;
};
type Hold = HoldView;
type MainBot = { name: string; avatar: BotAvatarSpec | null };

/** A take with nothing heard that could not be transcribed: the design's toast, not the card. */
const failedQuietly = (hold: Hold) => hold.phase === 'interrupted' && hold.interruptReason === 'failed' && !hold.text.trim();

/** The inline edit card's full-screen container, mounted only while editing so `useIosKeyboardInset`
 *  never attaches listeners or scrolls unrelated inputs while the overlay is closed. */
function MainBotEditSurface({
  hold,
  bot,
  settling,
  sending,
  editInputRef,
}: {
  hold: Hold;
  bot: MainBot;
  settling: boolean;
  sending: boolean;
  editInputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const editSurfaceRef = useRef<HTMLDivElement | null>(null);
  useIosKeyboardInset(editSurfaceRef);
  return (
    <div>
      <div className="fixed inset-0 z-40 touch-none" aria-hidden="true" />
      <div
        ref={editSurfaceRef}
        className="pointer-events-none fixed inset-0 z-50 flex flex-col justify-end"
      >
        <div
          className="pointer-events-auto mx-auto w-full max-w-[560px] px-5"
          style={{ paddingBottom: 'max(env(safe-area-inset-bottom, 0px), 12px)' }}
        >
          <VoiceEditCard
            to={{ name: bot.name, avatar: bot.avatar }}
            value={hold.editText ?? hold.text}
            onChange={(next) => hold.setEditText?.(next)}
            settling={settling}
            sending={sending}
            onCancel={() => (hold.cancelEdit ? hold.cancelEdit() : hold.discard())}
            onSend={() => hold.sendEdited?.()}
            inputRef={editInputRef}
          />
        </div>
      </div>
    </div>
  );
}

/** The card, 3-target arc, or inline edit card while the take runs, locks, edits, settles, or
 *  waits after being cut off. */
export function MainBotHoldOverlay({
  hold,
  bot,
  editInputRef,
}: {
  hold: Hold;
  bot: MainBot;
  editInputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const { t } = useTranslation();
  const desktop = useIsDesktop();
  const { phase } = hold;
  if (phase === 'idle' || phase === 'pressing' || failedQuietly(hold)) return null;

  if (phase === 'editing' || (phase === 'settling' && (hold.settleFor === 'edit' || hold.settleFor === 'edit-send'))) {
    const sending = phase === 'settling' && hold.settleFor === 'edit-send';
    const settling = phase === 'settling' && hold.settleFor === 'edit';
    return (
      <MainBotEditSurface
        hold={hold}
        bot={bot}
        settling={settling}
        sending={sending}
        editInputRef={editInputRef}
      />
    );
  }

  const geo = hold.geo ?? fallbackVoiceArc('avatar', viewportArcRoot());
  const over: HoldOver = hold.over ?? (phase === 'armed' ? 'cancel' : 'home');
  const heard = Boolean(`${hold.text}${hold.stash}`.trim());
  const showDesktopSend = desktop && (phase === 'locked' || (phase === 'interrupted' && heard));
  const showRetry = phase === 'interrupted' && hold.canRetry;
  const card = (
    <VoiceCard
      to={{ name: bot.name, avatar: bot.avatar }}
      phase={phase}
      text={hold.text}
      stash={hold.stash}
      seconds={hold.seconds}
      reason={hold.interruptReason ?? 'dropped'}
      level={hold.level}
      liveUnavailable={hold.liveUnavailable}
      captureState={hold.captureState}
      onCancel={hold.cancelSettling}
      actions={
        showRetry || showDesktopSend ? (
          <>
            {showRetry && (
              <Button type="button" variant="outline" size="sm" className="gap-1.5" onClick={hold.retry}>
                <RotateCcw className="size-3.5" />
                {t('voice.retry')}
              </Button>
            )}
            {showDesktopSend && (
              <Button type="button" size="sm" className="gap-1.5" onClick={() => hold.sendLocked?.()}>
                <Send className="size-3.5" />
                {t('voice.send')}
              </Button>
            )}
          </>
        ) : undefined
      }
    />
  );

  return (
    <VoiceArcOverlay
      geo={geo}
      phase={phase}
      over={over}
      pointer={hold.pointer ?? 'touch'}
      seconds={hold.seconds}
      heard={heard}
      interruptReason={hold.interruptReason}
      card={card}
      onSend={hold.sendLocked ?? hold.sendInterrupted}
      onCancel={hold.cancelLocked ?? hold.discard}
      onEdit={hold.editLocked}
      dialogLabel={t('voice.to', { name: bot.name })}
    />
  );
}

// How long an outcome stays up. A failure that can be retried waits for the reader.
const TOAST_MS = 4_000;

/** What the last press led to, as one toast above the bar. Errors leave typing as the way on:
 *  a tap on the main Bot opens its conversation. `bar`: the phone tab bar's center, which only a
 *  phone has. `shell`: a Bot's avatar anywhere, so a desktop shows it too, where the app's toasts
 *  go (bottom right). */
export function MainBotVoiceToast({ hold, bot, onView, placement = 'bar' }: { hold: Hold; bot: MainBot; onView: () => void; placement?: 'bar' | 'shell' }) {
  const { t } = useTranslation();
  const { outcome, dismiss, canUndoCancel = false } = hold;
  const failed = failedQuietly(hold);
  const undoable = outcome === 'cancelled' && canUndoCancel && Boolean(hold.undoCancel);
  useEffect(() => {
    if (!outcome) return;
    const timer = setTimeout(dismiss, undoable ? UNDO_CANCEL_WINDOW_MS : TOAST_MS);
    return () => clearTimeout(timer);
  }, [outcome, dismiss, undoable]);
  if (!outcome && !failed) return null;
  if (undoable) {
    return (
      <div
        className={clsx(
          'pointer-events-none fixed inset-x-0 bottom-(--mobile-nav-height) z-50 flex justify-center px-4 pb-9',
          placement === 'bar' ? 'md:hidden' : 'md:inset-x-auto md:right-4 md:bottom-4 md:w-sm md:px-0 md:pb-0',
        )}
        role="status"
      >
        <div className="pointer-events-auto flex w-full max-w-sm items-center gap-2.5 rounded-2xl border border-border-strong bg-surface-2 px-3.5 py-3 text-xs leading-relaxed shadow-elevation-2">
          <span className="font-bold text-foreground">{t('voice.cancelledShort')}</span>
          <button
            type="button"
            onClick={hold.undoCancel}
            className="-my-3 ml-auto flex min-h-11 shrink-0 items-center gap-1 px-1.5 font-bold text-mint-ink"
          >
            <Undo2 className="size-3.5" />
            {t('voice.undo')}
          </button>
        </div>
      </div>
    );
  }
  const tone = outcome === 'denied' || failed ? 'border-destructive/35' : outcome === 'sent' ? 'border-mint/40 shadow-glow-md-mint' : 'border-edge';
  return (
    <div
      className={clsx(
        'pointer-events-none fixed inset-x-0 bottom-(--mobile-nav-height) z-50 flex justify-center px-4 pb-9',
        placement === 'bar' ? 'md:hidden' : 'md:inset-x-auto md:right-4 md:bottom-4 md:w-sm md:px-0 md:pb-0',
      )}
      role="status"
    >
      <div className={clsx('pointer-events-auto flex w-full max-w-sm items-start gap-3 rounded-2xl border bg-surface-2 px-3.5 py-3 shadow-elevation-2', tone)}>
        {outcome === 'sent' && <BotAvatar avatar={bot.avatar} name={bot.name} size={28} />}
        {(outcome === 'cancelled' || outcome === 'kept') && <Undo2 className="mt-0.5 size-4 shrink-0 text-muted" />}
        {(outcome === 'too-short' || outcome === 'asking') && <MicOff className="mt-0.5 size-4 shrink-0 text-muted" />}
        {(outcome === 'no-sound' || outcome === 'mic-busy' || outcome === 'no-device' || outcome === 'mic-failed') && <MicOff className="mt-0.5 size-4 shrink-0 text-gold-ink" />}
        {(outcome === 'denied' || failed) && <MicOff className="mt-0.5 size-4 shrink-0 text-destructive-ink" />}
        {outcome === 'unavailable' && <CloudOff className="mt-0.5 size-4 shrink-0 text-muted" />}
        <div className="flex min-w-0 flex-1 flex-col gap-0.5 text-xs leading-relaxed">
          {failed ? (
            <>
              <span className="font-semibold text-foreground">{t('pet.voice.failed')}</span>
              <span className="text-muted">{t('voice.failedBody')}</span>
            </>
          ) : (
            <>
              {outcome === 'sent' && (
                <>
                  <span className="flex items-center gap-1.5 font-semibold text-foreground">
                    {t('voice.sent', { name: bot.name })}
                    <VoiceMark />
                  </span>
                  <span className="line-clamp-1 text-muted">{hold.text}</span>
                </>
              )}
              {outcome === 'cancelled' && <span className="text-foreground">{t('voice.cancelled')}</span>}
              {outcome === 'kept' && <span className="text-foreground">{t('voice.cancelledKept', { name: bot.name })}</span>}
              {outcome === 'too-short' && <span className="text-foreground">{t('voice.tooShort')}</span>}
              {outcome === 'no-sound' && <span className="text-foreground">{t('voice.noSound')}</span>}
              {outcome === 'mic-busy' && <span className="text-foreground">{t('voice.micBusy')}</span>}
              {outcome === 'no-device' && <span className="text-foreground">{t('voice.noDevice')}</span>}
              {outcome === 'mic-failed' && <span className="text-foreground">{t('voice.micFailed')}</span>}
              {outcome === 'asking' && <span className="text-foreground">{t('voice.asking')}</span>}
              {outcome === 'denied' && (
                <>
                  <span className="font-semibold text-foreground">{t('voice.deniedTitle')}</span>
                  <span className="text-muted">{t(isDesktopShell()
                    ? isApplePlatform() ? 'voice.deniedDesktop' : 'voice.deniedDesktopOther'
                    : 'voice.deniedBody', { name: bot.name })}</span>
                </>
              )}
              {outcome === 'unavailable' && (
                <>
                  <span className="text-foreground">{t('pet.voice.cloudRequired')}</span>
                  <span className="text-muted">{t('voice.tapToType', { name: bot.name })}</span>
                </>
              )}
            </>
          )}
        </div>
        {outcome === 'sent' && !failed && (
          <button type="button" onClick={() => { dismiss(); onView(); }} className="-my-3 flex min-h-11 shrink-0 items-center gap-0.5 self-center px-1.5 text-xs font-semibold text-mint-ink">
            {t('voice.view')}
            <ArrowUpRight className="size-3.5" />
          </button>
        )}
        {failed && hold.canRetry && (
          <button type="button" onClick={hold.retry} className="-my-3 flex min-h-11 shrink-0 items-center gap-1 self-center px-1.5 text-xs font-semibold text-mint-ink">
            <RotateCcw className="size-3.5" />
            {t('voice.retry')}
          </button>
        )}
        {failed ? <VoiceClose label={t('voice.discard')} onClick={hold.discard} /> : <VoiceClose label={t('voice.dismiss')} onClick={dismiss} />}
      </div>
    </div>
  );
}
