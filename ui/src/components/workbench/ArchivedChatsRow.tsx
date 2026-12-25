import clsx from 'clsx';
import { ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, useLocation } from 'react-router-dom';

import { useArchivedChatsCount } from '../../lib/useArchivedChatsCount';
import { useArchiveRestoreUiEnabled } from './sessionArchived';

export interface ArchivedChatsRowProps {
  variant: 'phone' | 'sidebar';
  /** Optional explicit count (for views/tests); omits the live ``limit=0`` hook when provided. */
  count?: number | null;
  onOpen?: () => void;
}

function ArchivedChatsRowLink({
  variant,
  count,
  onOpen,
}: {
  variant: 'phone' | 'sidebar';
  count: number;
  onOpen?: () => void;
}) {
  const { t } = useTranslation();
  const location = useLocation();
  const active = location.pathname === '/archived';

  return (
    <Link
      to="/archived"
      data-archived-entry=""
      onClick={onOpen}
      aria-current={active ? 'page' : undefined}
      className={clsx(
        'flex items-center justify-between gap-2 text-left transition-colors',
        variant === 'phone'
          ? 'rounded-xl px-3 py-2.5 text-[13px] text-muted hover:bg-wash hover:text-foreground'
          : clsx(
              'rounded-md px-2 py-1.5 text-[12px]',
              active
                ? 'session-row-selected font-medium text-foreground'
                : 'text-muted hover:bg-wash hover:text-foreground',
            ),
      )}
    >
      <span className="min-w-0 truncate">{t('archived.entry', { count })}</span>
      <ChevronRight className="size-3.5 shrink-0 text-muted" aria-hidden="true" />
    </Link>
  );
}

function LiveArchivedChatsRow({
  variant,
  onOpen,
}: {
  variant: 'phone' | 'sidebar';
  onOpen?: () => void;
}) {
  const count = useArchivedChatsCount();
  if (count === null || count <= 0) return null;
  return <ArchivedChatsRowLink variant={variant} count={count} onOpen={onOpen} />;
}

/**
 * Quiet footer row "Archived · N" with a trailing chevron and no leading icon.
 * Hidden while count is unknown or 0. Placed at the end of both the phone list
 * and the desktop sidebar, whether the one-list switch is on or off.
 */
export function ArchivedChatsRow({ variant, count, onOpen }: ArchivedChatsRowProps) {
  const restoreUiEnabled = useArchiveRestoreUiEnabled();
  if (count !== undefined) {
    if (count === null || count <= 0) return null;
    return <ArchivedChatsRowLink variant={variant} count={count} onOpen={onOpen} />;
  }
  if (!restoreUiEnabled) return null;
  return <LiveArchivedChatsRow variant={variant} onOpen={onOpen} />;
}
