// On the corner of a message that is being read aloud, in the pill where its emojis stand (ui/design: chat/read-aloud/*):
// four small dots until the first sound, then the moving bars, and a tap stops it. Where it could not be read, one line
// says why and goes by itself.
import { useTranslation } from 'react-i18next';

import { appLanguageFor } from '../../i18n/options';
import { stopAloud, type AloudPhase, type AloudTrouble } from '../../lib/readAloud';
import { cn } from '../../lib/utils';
import './bots/voiceSheet.css';

/** `2027-01-01` as a day of the year: the month begins anew on it. */
function dayOf(date: string, language: string): string {
  const [year, month, day] = date.split('-').map(Number);
  if (!year || !month || !day) return '';
  if (appLanguageFor(language) === 'zh') return `${month} 月 ${day} 日`;
  return new Intl.DateTimeFormat('en-US', { month: 'long', day: 'numeric', timeZone: 'UTC' }).format(Date.UTC(year, month - 1, day));
}

const LINES = {
  notAllowed: 'chat.aloud.notAllowed',
  recording: 'chat.aloud.recording',
  nothing: 'chat.aloud.nothing',
  failed: 'chat.aloud.failed',
} as const;

export function AloudSign({ phase, trouble }: { phase: AloudPhase | null; trouble: AloudTrouble | null }) {
  const { t, i18n } = useTranslation();
  return (
    <>
      {phase && (
        <button
          type="button"
          data-aloud={phase}
          aria-label={t('chat.aloud.stop')}
          title={t('chat.aloud.stop')}
          onClick={stopAloud}
          className="relative flex h-5 items-center rounded-full px-1 text-mint-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <span className={cn('voice-bars h-3', phase === 'waiting' && 'voice-bars-waiting')}>
            <i />
            <i />
            <i />
            <i />
          </span>
        </button>
      )}
      {phase && <span className="sr-only" role="status">{t(phase === 'waiting' ? 'chat.aloud.waiting' : 'chat.aloud.speaking')}</span>}
      {trouble && (
        <span data-aloud-line={trouble.why} role="status" className="relative whitespace-nowrap px-1 text-[11px] leading-none text-gold-ink">
          {trouble.why === 'usedUp' ? t('chat.aloud.usedUp', { date: dayOf(trouble.again, i18n.resolvedLanguage ?? i18n.language) })
            : t(LINES[trouble.why])}
        </span>
      )}
    </>
  );
}
