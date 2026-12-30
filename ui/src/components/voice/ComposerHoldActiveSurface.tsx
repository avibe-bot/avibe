import { Mic, Send, X } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { UNSELECTABLE_CONTROLS } from '@/lib/fingerHold';
import type { VoiceLevelSource } from '@/lib/voiceLevel';
import { LOCKED_WARN_SECONDS, useHoldLive, type HoldLiveStore, type HoldOver } from './useHoldToTalk';
import type { ComposerHoldView } from './ComposerHold';
import { VoiceMeter } from './VoiceMeter';

const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;

export function ComposerHoldActiveSurface({
  phase,
  over: propOver = 'home',
  seconds: propSeconds = 0,
  level,
  liveStore,
  starting = false,
  canSend: propCanSend = true,
  onSendLocked,
}: {
  phase: Exclude<ComposerHoldView['phase'], 'idle' | 'editing' | 'pressing' | 'settling'>;
  over?: HoldOver;
  seconds?: number;
  level?: VoiceLevelSource | null;
  liveStore?: HoldLiveStore;
  starting?: boolean;
  canSend?: boolean;
  onSendLocked?: () => void;
}) {
  const { t } = useTranslation();
  const live = useHoldLive(liveStore, { text: '', stash: '', seconds: propSeconds, over: propOver });
  const over = liveStore ? live.over : propOver;
  const seconds = liveStore ? live.seconds : propSeconds;
  const canSend = liveStore ? Boolean(live.text.trim()) : propCanSend;
  if (phase === 'locked' || phase === 'interrupted') {
    const cut = phase === 'interrupted';
    const nearCap = phase === 'locked' && seconds >= LOCKED_WARN_SECONDS;
    return (
      <div
        className={clsx(
          'pointer-events-auto absolute -inset-px z-10 flex items-center gap-2.5 rounded-2xl border-2 bg-surface pl-3.5 pr-1.5 transition-colors',
          UNSELECTABLE_CONTROLS,
          cut
            ? 'border-gold text-gold-ink'
            : nearCap
              ? 'border-gold text-gold-ink shadow-glow-md-gold'
              : 'voice-box-breathe border-mint text-mint-ink shadow-glow-sm-mint',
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
          <VoiceMeter level={level} mode={cut ? 'still' : starting ? 'starting' : 'live'} fill className="h-5" />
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
          ? 'border-destructive/70 bg-[color-mix(in_srgb,var(--destructive)_10%,var(--surface))] text-destructive-ink shadow-[0_0_0_5px_color-mix(in_srgb,var(--destructive)_16%,transparent)]'
          : offHome
            ? 'border-border-strong bg-surface text-muted'
            : 'border-mint bg-[color-mix(in_srgb,var(--mint)_12%,var(--surface))] text-mint-ink shadow-[0_0_0_5px_color-mix(in_srgb,var(--mint)_18%,transparent),var(--shadow-glow-md-mint)]',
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
        <VoiceMeter level={level} mode={awayMouse ? 'armed' : offHome ? 'still' : phase === 'starting' ? 'starting' : 'live'} fill className="h-5" />
      </div>
      <span className="shrink-0 font-mono text-[13px] font-semibold">{clock(seconds)}</span>
    </div>
  );
}
