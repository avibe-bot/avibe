import { useTranslation } from 'react-i18next';

import { formatLocalClockTime } from '../../lib/relativeTime';

/** Where an answer would have stood: the work on his message ended without one. The same quiet centred
 *  line as the other ways a piece of work ends (ui/design: chat/unanswered). It is no message. */
export function UnansweredLine({ at }: { at?: string | null }) {
  const { t } = useTranslation();
  const time = at ? formatLocalClockTime(at) : null;
  return (
    <div data-unanswered="" role="status" className="my-1 flex w-full justify-center">
      <span className="inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
        <span className="break-words">{t('bots.conversation.unanswered')}</span>
        {time && <time dateTime={at!} className="shrink-0 tabular-nums">{time}</time>}
      </span>
    </div>
  );
}
