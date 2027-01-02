import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import type { ArchiveUnavailableSummary } from '../../lib/apiClient/types';

/** One-sentence banner shown once at the top of a list when archived history cannot be read. */
export function ArchiveUnavailableNotice({
  summary,
  className,
}: {
  summary?: ArchiveUnavailableSummary | null;
  className?: string;
}) {
  const { t } = useTranslation();
  const count = summary?.affected_session_ids?.length ?? 0;
  if (count <= 0) return null;

  const text = count > 1
    ? t('errors.archive_unavailable_many', { count })
    : t('errors.archive_unavailable');

  return (
    <div
      role="status"
      data-archive-unavailable-notice=""
      data-archive-unavailable-count={count}
      className={clsx(
        'rounded-lg border border-edge bg-surface px-3 py-2 text-xs leading-5 text-muted',
        className,
      )}
    >
      {text}
    </div>
  );
}
