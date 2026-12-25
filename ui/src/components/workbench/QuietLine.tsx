import { useTranslation } from 'react-i18next';

import { formatLocalClockTime } from '../../lib/relativeTime';

const ENDINGS = {
  turn_stopped: 'chat.endings.stopped',
  turn_failed_at_rest: 'chat.endings.failedAtRest',
  unanswered: 'chat.endings.unanswered',
} as const;

/** How a piece of work ended, where it ended: one quiet centred line with its time, the same for every
 *  ending (ui/design: chat/endings). It offers nothing to do, and it is nobody's message. */
export function QuietLine({ ending, at }: { ending: string; at?: string | null }) {
  const { t } = useTranslation();
  if (!(ending in ENDINGS)) return null;
  return (
    <span role="status" className="mx-auto my-1 inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
      <span className="break-words">{t(ENDINGS[ending as keyof typeof ENDINGS])}</span>
      {at && <time dateTime={at} className="shrink-0 tabular-nums">{formatLocalClockTime(at)}</time>}
    </span>
  );
}
