import { useRef, type RefObject } from 'react';
import { RotateCcw, Send } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { useIosKeyboardInset } from '@/lib/useIosKeyboardInset';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { Button } from '../ui/button';
import type { HoldView } from './MainBotVoice';
import type { HoldOver } from './useHoldToTalk';
import { fallbackVoiceArc, viewportArcRoot } from './voiceArc';
import { VoiceArcOverlay } from './VoiceArcOverlay';
import { VoiceCard, VoiceEditCard } from './VoiceCard';

type MainBot = { name: string; avatar: BotAvatarSpec | null };

/** The inline edit card's full-screen container, mounted only while editing so `useIosKeyboardInset`
 *  never attaches listeners or scrolls unrelated inputs while the overlay is closed. */
function MainBotEditSurface({
  hold,
  bot,
  settling,
  sending,
  editInputRef,
}: {
  hold: HoldView;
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

export function MainBotHoldActiveOverlay({
  hold,
  bot,
  editInputRef,
}: {
  hold: HoldView;
  bot: MainBot;
  editInputRef?: RefObject<HTMLTextAreaElement | null>;
}) {
  const { t } = useTranslation();
  const desktop = useIsDesktop();
  const { phase } = hold;
  if (phase === 'idle' || phase === 'pressing') return null;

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
      weakConnection={hold.weakConnection}
      captureState={hold.captureState}
      starting={hold.micStarting}
      onCancel={hold.cancelSettling}
      streamTidy={hold.streamingTidy}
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
      starting={hold.micStarting}
      awaitingLive={hold.awaitingLive}
      card={card}
      onSend={hold.sendLocked ?? hold.sendInterrupted}
      onCancel={hold.cancelLocked ?? hold.discard}
      onEdit={hold.editLocked}
      dialogLabel={t('voice.to', { name: bot.name })}
    />
  );
}
