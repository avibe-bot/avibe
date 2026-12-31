// The voice a partner speaks with, chosen from its settings (props only; `usePartnerVoice` holds the state).
// ui/design: agents/partner-voice/*
// The page's own sheet (`Dialog`: a bottom sheet on a phone, a dialog beside the list on a desktop). One row a
// voice: a tap speaks one sentence AND chooses it, the chosen one has the check mark, a tap on the one that
// speaks stops it. Nothing to save, nothing to set. The line at the foot says where one hears it.
import { Check, Play } from 'lucide-react';
import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import { Dialog, DialogContent, DialogHeader, DialogTitle } from '@/components/ui/dialog';

import './voiceSheet.css';

export interface VoiceOption {
  id: string;
  name: string;
  /** Two words about it: 「女声，温柔」. */
  words: string;
  /** The one a partner speaks with until another is chosen. */
  isDefault?: boolean;
}

export interface VoiceSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** Whose voice. */
  partner: string;
  voices: readonly VoiceOption[];
  /** The voice in force: the default's until he has chosen. */
  chosen: string;
  /** The one that speaks now. */
  playing: string | null;
  /** The one whose sentence could not be played at the last tap. It is chosen all the same. */
  failed: string | null;
  /** The one that could not be saved at the last tap: the mark is back on the one before, and its row says so. */
  unsaved?: string | null;
  /** Whether voice hardware is connected to this Avibe; without it the choice works and nothing is heard yet.
   *  `null` where the reader may not know, `undefined` until it has been read. */
  hardware?: boolean | null;
  onTap: (id: string) => void;
}

export function VoiceSheet({ open, onOpenChange, partner, voices, chosen, playing, failed, unsaved = null, hardware, onTap }: VoiceSheetProps) {
  const { t } = useTranslation();
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="sm:max-w-sm"
        closeLabel={t('common.close')}
        data-voice-sheet=""
        // The sheet itself takes the focus: no ring on the first voice for someone who has just tapped.
        onOpenAutoFocus={(event) => {
          event.preventDefault();
          (event.currentTarget as HTMLElement | null)?.focus();
        }}
      >
        <DialogHeader>
          <DialogTitle>{t('bots.voice.title', { partner })}</DialogTitle>
        </DialogHeader>

        {/* Rows on the sheet itself, no card inside it. */}
        <div role="radiogroup" aria-label={t('bots.voice.entry')} className="-mx-2 flex flex-col gap-0.5">
          {voices.map((voice) => {
            const isChosen = voice.id === chosen;
            const speaks = voice.id === playing;
            const notKept = voice.id === unsaved;
            const broke = voice.id === failed && !speaks && !notKept;
            return (
              <button
                key={voice.id}
                type="button"
                role="radio"
                aria-checked={isChosen}
                data-voice={voice.id}
                data-voice-state={speaks ? 'speaking' : broke ? 'failed' : 'rest'}
                data-voice-unsaved={notKept ? '' : undefined}
                onClick={() => onTap(voice.id)}
                className="press press-surface flex w-full items-center gap-3 rounded-lg px-2 py-2.5 text-left transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
              >
                {/* What a tap does, and its answer: at rest the sign to play, while it speaks the moving bars. */}
                <span
                  aria-hidden="true"
                  className={clsx(
                    'grid size-9 shrink-0 place-items-center rounded-full transition-colors',
                    speaks ? 'bg-mint-soft text-mint-ink' : 'bg-field text-muted',
                  )}
                >
                  {speaks ? (
                    <span className="voice-bars">
                      <i />
                      <i />
                      <i />
                      <i />
                    </span>
                  ) : (
                    <Play className="ml-0.5 size-3.5 fill-current" />
                  )}
                </span>
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="flex min-w-0 items-center gap-2">
                    <span className="min-w-0 truncate text-base font-semibold text-foreground md:text-sm">{voice.name}</span>
                    {voice.isDefault ? (
                      <span className="shrink-0 rounded bg-field px-1.5 py-0.5 text-[11px] leading-none text-muted">{t('bots.voice.default')}</span>
                    ) : null}
                  </span>
                  {notKept ? (
                    // The surface answers the tap: it could not be kept, the mark stands on the one before.
                    <span role="status" className="text-xs leading-relaxed text-gold-ink">{t('bots.voice.unsaved')}</span>
                  ) : broke ? (
                    // The surface answers the tap: it was chosen, only the sentence did not sound.
                    <span role="status" className="text-xs leading-relaxed text-gold-ink">{t('bots.voice.failed')}</span>
                  ) : (
                    <span className="truncate text-xs leading-relaxed text-muted">{voice.words}</span>
                  )}
                  {speaks ? <span className="sr-only" role="status">{t('bots.voice.speaking')}</span> : null}
                </span>
                {/* Its place is kept, so a name never moves when the mark does. */}
                <span aria-hidden="true" className="grid size-5 shrink-0 place-items-center text-mint-ink">
                  {isChosen ? <Check className="size-4" /> : null}
                </span>
              </button>
            );
          })}
        </div>

        {/* Its place is kept until it is known, so the line never changes under the eye. */}
        <p data-voice-where="" className="border-t border-border pt-3 text-xs leading-relaxed text-muted">
          <span className={hardware === undefined ? 'invisible' : undefined}>
            {t(hardware === false ? 'bots.voice.whereOff' : 'bots.voice.where')}
          </span>
        </p>
      </DialogContent>
    </Dialog>
  );
}
