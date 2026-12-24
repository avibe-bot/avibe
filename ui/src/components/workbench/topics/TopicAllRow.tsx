import clsx from 'clsx';
import { ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';

import { TopicCount } from './TopicCount';

/** The row that opens all topics of a place (root or Project) on a phone.
 *  Any unread messages behind the shown rows stand in the rows' own right column. */
export function TopicAllRow({
  to,
  total,
  unread,
  flipId,
  onOpen,
}: {
  to: string;
  total: number;
  unread: number;
  flipId?: string;
  onOpen?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <Link
      to={to}
      data-topics-all=""
      data-flip-id={flipId}
      onClick={onOpen}
      className={clsx(
        'relative flex items-center justify-center gap-1 rounded-lg px-3 py-2.5 text-scope-body font-medium text-cyan-ink transition-colors hover:bg-cyan/5',
      )}
    >
      <span className="pointer-events-none">{t('topics.all', { count: total })}</span>
      <ChevronRight className="pointer-events-none size-3.5 shrink-0" aria-hidden="true" />
      <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center">
        <TopicCount count={unread} />
      </span>
    </Link>
  );
}
