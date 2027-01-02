import { Paperclip, RotateCcw } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import type { ComposerHoldView, HoldPointer } from './ComposerHold';
import { useHoldLive, type HoldOver } from './useHoldToTalk';
import { fallbackVoiceArc, viewportArcRoot } from './voiceArc';
import { VoiceArcOverlay } from './VoiceArcOverlay';
import { VoiceCard } from './VoiceCard';
import { VoiceHalo, type VoiceTarget } from './VoicePrimitives';

export function ComposerHoldActiveCard({
  hold,
  pointer,
  to,
  attachments,
  onEditFirst,
}: {
  hold: ComposerHoldView;
  pointer: HoldPointer;
  to: VoiceTarget;
  attachments: string[];
  onEditFirst: () => void;
}) {
  const { t, i18n } = useTranslation();
  const { phase } = hold;
  const fallbackOver: HoldOver = hold.over ?? (phase === 'armed' ? (pointer === 'mouse' ? 'away' : 'cancel') : 'home');
  const live = useHoldLive(hold.liveStore, {
    text: hold.text,
    stash: hold.stash,
    seconds: hold.seconds,
    over: fallbackOver,
  });
  const heard = Boolean(`${live.text}${live.stash}`.trim());
  const over: HoldOver = hold.liveStore
    ? (live.over === 'home' && phase === 'armed' ? (pointer === 'mouse' ? 'away' : 'cancel') : live.over)
    : fallbackOver;
  const label = to.title ?? t('voice.to', { name: to.name });
  const geo = hold.geo ?? fallbackVoiceArc('composer', viewportArcRoot());

  const cardNode = (
    <VoiceCard
      to={to}
      phase={phase as Exclude<ComposerHoldView['phase'], 'idle' | 'pressing' | 'editing'>}
      text={live.text}
      stash={live.stash}
      seconds={live.seconds}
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
      seconds={live.seconds}
      heard={heard}
      interruptReason={hold.interruptReason}
      starting={hold.micStarting}
      awaitingLive={hold.awaitingLive}
      card={cardNode}
      extraAboveArc={attachmentBadge}
      onSend={hold.sendLocked ?? hold.sendInterrupted}
      onCancel={hold.cancelLocked ?? hold.discard}
      onEdit={hold.editLocked ?? onEditFirst}
      dialogLabel={label}
    />
  );
}
