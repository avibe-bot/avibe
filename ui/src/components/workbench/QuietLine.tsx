import { useTranslation } from 'react-i18next';

import { formatLocalClockTime } from '../../lib/relativeTime';

const LINES = {
  turn_stopped: 'chat.endings.stopped',
  turn_failed_at_rest: 'chat.endings.failedAtRest',
  unanswered: 'chat.endings.unanswered',
  failure_continuation: 'chat.source.turnCarry.goesOn',
} as const;

/** How a piece of work ended or went on, where it did: one quiet centred line with its time, the same
 *  for each (ui/design: chat/endings, chat/goes-on). It offers nothing to do, and it is nobody's message. */
export function QuietLine({ line, at }: { line: string; at?: string | null }) {
  const { t } = useTranslation();
  if (!(line in LINES)) return null;
  return (
    <span role="status" data-quiet-line={line} className="mx-auto my-1 inline-flex max-w-[min(92%,640px)] flex-wrap items-center justify-center gap-x-2 text-center text-[11px] text-muted">
      <span className="break-words">{t(LINES[line as keyof typeof LINES])}</span>
      {at && <time dateTime={at} className="shrink-0 tabular-nums">{formatLocalClockTime(at)}</time>}
    </span>
  );
}
