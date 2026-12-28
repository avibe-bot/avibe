import clsx from 'clsx';
import { ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Link, useLocation } from 'react-router-dom';

import { useArchivedChatsCount } from '../../lib/useArchivedChatsCount';

export interface ArchivedChatsRowProps {
  variant: 'phone' | 'sidebar';
  /** Optional explicit count (for views/tests); omits the live ``limit=0`` hook when provided. */
  count?: number | null;
  /** When inside a `FlipList`, keeps a zero-height anchor at this id while count is 0/unknown so
   *  the row glides with the list (including on its 0 -> 1 appearance) without flashing on load. */
  flipId?: string;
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

function ArchivedChatsSlot({
  variant,
  count,
  flipId,
  onOpen,
}: {
  variant: 'phone' | 'sidebar';
  count: number | null;
  flipId?: string;
  onOpen?: () => void;
}) {
  const shown = count !== null && count > 0;
  if (!flipId) {
    if (!shown) return null;
    return <ArchivedChatsRowLink variant={variant} count={count} onOpen={onOpen} />;
  }
  return (
    <div
      data-flip-id={flipId}
      aria-hidden={!shown || undefined}
      className={
        shown
          ? (variant === 'phone' ? 'mt-1' : undefined)
          : (variant === 'phone' ? '-mt-2 h-0' : '-mt-0.5 h-0')
      }
    >
      {shown ? <ArchivedChatsRowLink variant={variant} count={count} onOpen={onOpen} /> : null}
    </div>
  );
}

function LiveArchivedChatsRow({
  variant,
  flipId,
  onOpen,
}: {
  variant: 'phone' | 'sidebar';
  flipId?: string;
  onOpen?: () => void;
}) {
  const count = useArchivedChatsCount();
  return <ArchivedChatsSlot variant={variant} count={count} flipId={flipId} onOpen={onOpen} />;
}

/**
 * Quiet footer row "Archived · N" with a trailing chevron and no leading icon.
 * Hidden while count is unknown or 0. Placed at the end of both the phone list
 * and the desktop sidebar, whether the one-list switch is on or off.
 */
export function ArchivedChatsRow({ variant, count, flipId, onOpen }: ArchivedChatsRowProps) {
  if (count !== undefined) {
    return <ArchivedChatsSlot variant={variant} count={count} flipId={flipId} onOpen={onOpen} />;
  }
  return <LiveArchivedChatsRow variant={variant} flipId={flipId} onOpen={onOpen} />;
}
