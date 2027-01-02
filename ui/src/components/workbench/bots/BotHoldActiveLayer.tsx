import { useRef, type RefObject } from 'react';
import { RotateCcw, Send } from 'lucide-react';
import { clsx } from 'clsx';
import { useTranslation } from 'react-i18next';

import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { Button } from '../../ui/button';
import type { HoldPointer } from '../../voice/ComposerHold';
import type { HoldView } from '../../voice/MainBotVoice';
import type { HoldOver } from '../../voice/useHoldToTalk';
import { fallbackVoiceArc, measureVoiceArc, viewportArcRoot } from '../../voice/voiceArc';
import { VoiceArcOverlay } from '../../voice/VoiceArcOverlay';
import { VoiceCard, VoiceEditCard } from '../../voice/VoiceCard';
import { BotFace } from './BotFace';

/** The held avatar and its strip's row of avatars as they stand now: a strip's avatar carries
 *  `data-bot-hold-anchor`, its row `data-bot-strip-row`. */
function findBotHoldAnchor(handle: string): { avatar: DOMRect; strip: DOMRect } | null {
  // A handle is lowercase ASCII letters, digits, and hyphens (bots.md D2): safe in the selector as is.
  const avatar = [...document.querySelectorAll<HTMLElement>(`[data-bot-hold-anchor="${handle}"]`)]
    .find((element) => element.getClientRects().length > 0);
  const strip = avatar?.closest('[data-bot-strip-row]');
  return avatar && strip ? { avatar: avatar.getBoundingClientRect(), strip: strip.getBoundingClientRect() } : null;
}

export function BotHoldActiveLayer({
  hold,
  bot,
  handle,
  pointer,
  editInputRef,
}: {
  hold: HoldView;
  bot: { name: string; avatar: BotAvatarSpec | null };
  handle: string;
  pointer: HoldPointer;
  editInputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const { t } = useTranslation();
  const desktop = useIsDesktop();
  const editSurfaceRef = useRef<HTMLDivElement | null>(null);
  useIosKeyboardInset(editSurfaceRef);
  const { phase } = hold;
  if (phase === 'idle' || phase === 'pressing') return null;

  const anchor = findBotHoldAnchor(handle);
  if (phase === 'editing' || (phase === 'settling' && (hold.settleFor === 'edit' || hold.settleFor === 'edit-send'))) {
    const sending = phase === 'settling' && hold.settleFor === 'edit-send';
    const settling = phase === 'settling' && hold.settleFor === 'edit';
    if (desktop) {
      return (
        <>
          <div className="fixed inset-0 z-40 touch-none" aria-hidden="true" />
          <div
            style={{ top: Math.max(16, (anchor?.avatar.top ?? 96) - 8) }}
            className="fixed left-[calc(var(--app-sidebar-w)+1rem)] z-50 w-full max-w-md"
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
        </>
      );
    }
    return (
      <>
        <div className="fixed inset-0 z-40 touch-none" aria-hidden="true" />
        <div ref={editSurfaceRef} className="pointer-events-none fixed inset-0 z-50 flex flex-col justify-end">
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
      </>
    );
  }

  const root = viewportArcRoot();
  const geo = hold.geo
    ?? (anchor ? measureVoiceArc(anchor.avatar, root, { wide: desktop }) : null)
    ?? fallbackVoiceArc('avatar', root);
  const over: HoldOver = hold.over ?? (phase === 'armed' ? (pointer === 'mouse' ? 'away' : 'cancel') : 'home');
  const heard = Boolean(`${hold.text}${hold.stash}`.trim());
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
      weakConnection={hold.weakConnection}
      captureState={hold.captureState}
      starting={hold.micStarting}
      onCancel={hold.cancelSettling}
      streamTidy={hold.streamingTidy}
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

  const sendMode = phase === 'locked' || (phase === 'interrupted' && Boolean(hold.text.trim()));
  return (
    <>
      <VoiceArcOverlay
        geo={geo}
        phase={phase}
        over={over}
        pointer={pointer}
        seconds={hold.seconds}
        heard={heard}
        interruptReason={hold.interruptReason}
        starting={hold.micStarting}
        awaitingLive={hold.awaitingLive}
        card={card}
        onSend={hold.sendLocked ?? hold.sendInterrupted}
        onCancel={hold.cancelLocked ?? hold.discard}
        onEdit={hold.editLocked}
        dialogLabel={t('voice.to', { name: bot.name })}
      />
      {sendMode && (
        <button
          type="button"
          onClick={() => hold.sendLocked?.()}
          aria-label={t('voice.send')}
          style={{
            left: anchor ? anchor.avatar.left + anchor.avatar.width / 2 : geo.rootLeft + geo.px,
            top: anchor ? anchor.avatar.top + anchor.avatar.height / 2 : geo.rootBottom - geo.pb,
          }}
          className={clsx(
            'fixed z-50 flex -translate-x-1/2 -translate-y-1/2 items-center justify-center rounded-full bg-surface transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            phase === 'locked'
              ? 'voice-avatar-breathe scale-[1.08] shadow-glow-md-mint ring-[3px] ring-mint'
              : 'scale-[1.08] shadow-glow-md-gold ring-[3px] ring-gold',
          )}
        >
          <BotFace avatar={bot.avatar} name={bot.name} size={anchor ? Math.max(36, Math.round(anchor.avatar.width - 4)) : 40} />
          <span className="absolute -bottom-1.5 -right-1.5 grid size-[22px] place-items-center rounded-full bg-mint text-primary-foreground shadow-sm">
            <Send className="size-3" />
          </span>
        </button>
      )}
    </>
  );
}
