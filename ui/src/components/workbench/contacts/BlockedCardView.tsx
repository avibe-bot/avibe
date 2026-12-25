// Blocked request entry card (`spec-contacts.md` scene 拉黑 #1 and #3 only;
// #2 and #4 do not exist in the first version because letters of a blocked stranger do not arrive).
// Always displays the verified address (`deals@bulk`), never a stranger's self-claimed name.
import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, ChevronLeft } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { LetterBlockedEntry } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';

import { ContactsGroup, PartnerCardBodySkeleton } from './contactsPrimitives';
import { formatFriendsRefusal, formatShortLocalDate } from './friendsModel';

export interface BlockedCardViewProps {
  entry: LetterBlockedEntry | null;
  pending?: boolean;
  /** True while the first friends read is still in flight. */
  loading?: boolean;
  /** True when the friends list has never loaded and failed to read (never claim "not found"). */
  unreadError?: boolean;
  now: number;
  onUnblock?: (id: string) => Promise<FriendsActionResult<void>>;
  onBack?: () => void;
}

export function BlockedCardView({
  entry,
  pending = false,
  loading = false,
  unreadError = false,
  now,
  onUnblock,
  onBack,
}: BlockedCardViewProps) {
  const { t, i18n } = useTranslation();
  const [actionErrorState, setActionErrorState] = useState<{ id: string; message: string } | null>(null);
  const [unblockingId, setUnblockingId] = useState<string | null>(null);

  if (!entry) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <BackButton onBack={onBack} /> : null}
        {loading ? (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        ) : (
          <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            {unreadError
              ? t('contacts.mailFriends.card.loadFailed')
              : t('contacts.mailFriends.blocked.notFound')}
          </div>
        )}
      </div>
    );
  }

  const date = formatShortLocalDate(entry.at, i18n.language, now);
  const subtitle = date
    ? t('contacts.mailFriends.blocked.subtitle', { date })
    : t('contacts.mailFriends.blocked.subtitlePlain');

  const actionError = actionErrorState?.id === entry.id ? actionErrorState.message : null;
  const isUnblocking = unblockingId === entry.id;
  const busy = pending || isUnblocking;

  const handleUnblock = async () => {
    if (!onUnblock || busy) return;
    const targetId = entry.id;
    setActionErrorState(null);
    setUnblockingId(targetId);
    try {
      const res = await onUnblock(targetId);
      if (!res.ok) {
        setActionErrorState({
          id: targetId,
          message: formatFriendsRefusal(res.refusal, t, {
            context: 'unblock',
            timedOut: res.timedOut,
          }),
        });
      }
    } finally {
      setUnblockingId((cur) => (cur === targetId ? null : cur));
    }
  };

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <BackButton onBack={onBack} /> : null}

      <div className="flex items-center gap-3.5">
        <span
          aria-hidden="true"
          className="grid size-14 shrink-0 place-items-center rounded-full bg-field text-muted/60"
        >
          <Ban className="size-6" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <h2 className="truncate font-mono text-lg font-bold leading-tight text-muted">
            {entry.address}
          </h2>
          <span className="truncate text-sm text-muted">{subtitle}</span>
        </div>
      </div>

      <ContactsGroup>
        <div className="flex items-center gap-3 px-3.5 py-2.5">
          <span className="w-20 shrink-0 text-xs text-muted">
            {t('contacts.mailFriends.card.addressLabel')}
          </span>
          <span className="min-w-0 flex-1 break-all font-mono text-sm leading-relaxed text-muted">
            {entry.address}
          </span>
        </div>
      </ContactsGroup>

      {onUnblock ? (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            disabled={busy}
            onClick={() => void handleUnblock()}
          >
            {isUnblocking
              ? t('contacts.mailFriends.blocked.unblocking')
              : t('contacts.mailFriends.blocked.unblock')}
          </Button>
        </div>
      ) : null}

      {actionError ? (
        <p role="alert" className="px-1 text-xs leading-relaxed text-destructive-ink">
          {actionError}
        </p>
      ) : null}
    </div>
  );
}

function BackButton({ onBack }: { onBack: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{t('contacts.title')}</span>
    </button>
  );
}
