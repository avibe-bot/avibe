// Blocked entry card (`spec-contacts.md` scene 拉黑 #1–4):
// - Blocked stranger (`was !== "friend"`): displays verified address (`deals@bulk`), never self-claimed name,
//   the row of its letters in 「垃圾箱」 where there are any, and no reply note.
// - Blocked friend (`was === "friend"`): displays its name/address, optional row 「它的信，在垃圾箱里 · N」
//   when quiet letters are kept, reply-also-quiet sentence, and 「取消拉黑」 (restoring friend + kept letters).
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, Check, ChevronLeft, Copy, Undo2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { LetterBlockedEntry } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { useCopyAddressFeedback } from '@/components/workbench/letters/usePartnerMailbox';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { cn } from '@/lib/utils';

import { CARD_BUTTON, ContactsGroup, ContactsValueRow, PartnerCardBodySkeleton } from './contactsPrimitives';
import { formatFriendsRefusal, formatShortLocalDate, sanitizeStrangerName } from './friendsModel';
import { OwnAccountWarning } from './OwnAccountWarning';

export interface BlockedCardViewProps {
  entry: LetterBlockedEntry | null;
  /** Live quiet letter count for this blocked friend (overrides stale `entry.quiet` when available). */
  quietCount?: number;
  pending?: boolean;
  /** True while a blocked friend is being restored and waiting for the refreshed list. */
  restoring?: boolean;
  /** True when the follow-up friends refresh failed while restoring a blocked friend. */
  refreshError?: boolean;
  /** True while the first friends read is still in flight. */
  loading?: boolean;
  /** True when the friends list has never loaded and failed to read (never claim "not found"). */
  unreadError?: boolean;
  now: number;
  onOpenQuietBox?: (senderId: string) => void;
  /** An Avibe in his account of which he said 「不是我的」 (`was: "own"`): the card says what followed, what it
   *  may mean, and has one way back. */
  wasOwn?: boolean;
  /** 「弄错了，是我的」. */
  onMine?: (id: string) => Promise<FriendsActionResult<void>>;
  /** Where he sees the Avibes of his account, outside this page. */
  accountHref?: string | null;
  onUnblock?: (id: string) => Promise<FriendsActionResult<void>>;
  onRetryRefresh?: () => void;
  onBack?: () => void;
  backLabel?: string;
}

export function BlockedCardView({
  entry,
  quietCount,
  pending = false,
  restoring = false,
  refreshError = false,
  loading = false,
  unreadError = false,
  now,
  onOpenQuietBox,
  wasOwn = false,
  onMine,
  accountHref = null,
  onUnblock,
  onRetryRefresh,
  onBack,
  backLabel,
}: BlockedCardViewProps) {
  const { t, i18n } = useTranslation();
  const isOwner = useInstanceAuthorization().capabilities.is_instance_owner;
  const copyFeedback = useCopyAddressFeedback();
  const addressRef = useRef<HTMLSpanElement | null>(null);
  const [actionErrorState, setActionErrorState] = useState<{ id: string; message: string } | null>(null);
  const [unblockingId, setUnblockingId] = useState<string | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  if (!entry) {
    return (
      <div className="flex w-full flex-col gap-5">
        {onBack ? <BackButton onBack={onBack} label={backLabel} /> : null}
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

  const isBlockedFriend = entry.was === 'friend';
  const friendName = isBlockedFriend && entry.name ? sanitizeStrangerName(entry.name).trim() : '';
  const headingTitle = wasOwn ? entry.avibe : friendName || entry.address;
  const monoHeading = wasOwn || !friendName;
  const effectiveQuietCount = quietCount ?? entry.quiet ?? 0;

  const date = formatShortLocalDate(entry.at, i18n.language, now);
  const subtitle = wasOwn
    ? t(isOwner ? 'contacts.own.gone.subtitle' : 'contacts.own.gone.subtitleManager')
    : date
      ? t('contacts.mailFriends.blocked.subtitle', { date })
      : t('contacts.mailFriends.blocked.subtitlePlain');

  const actionError = actionErrorState?.id === entry.id ? actionErrorState.message : null;
  const isUnblocking = unblockingId === entry.id || restoring;
  const busy = pending || isUnblocking;

  // 「弄错了，是我的」 takes the same road as 「取消拉黑」: one act, the card waits for the list that follows it.
  // Only the Owner can undo a repudiated own Avibe.
  const undo = wasOwn ? (isOwner ? onMine : undefined) : onUnblock;
  const handleUnblock = async () => {
    if (!undo || busy) return;
    const targetId = entry.id;
    setActionErrorState(null);
    setUnblockingId(targetId);
    try {
      const res = await undo(targetId);
      if (!mountedRef.current) return;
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
      if (mountedRef.current) setUnblockingId((cur) => (cur === targetId ? null : cur));
    }
  };

  return (
    <div className="flex w-full flex-col gap-5">
      {onBack ? <BackButton onBack={onBack} label={backLabel} /> : null}

      <div className="flex items-center gap-3.5 md:gap-3">
        <span
          aria-hidden="true"
          className="grid size-14 shrink-0 place-items-center rounded-full bg-field text-muted/60 md:size-10"
        >
          <Ban className="size-6 md:size-5" />
        </span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex min-w-0 items-baseline gap-2">
            <h2
              className={cn(
                'min-w-0 shrink truncate font-bold leading-tight text-muted md:font-semibold',
                monoHeading ? 'font-mono text-lg md:text-sm' : 'text-xl md:text-base',
              )}
            >
              {headingTitle}
            </h2>
            {friendName && !wasOwn ? (
              <span className="max-w-[45%] shrink truncate text-xs text-muted">{entry.avibe}</span>
            ) : null}
          </div>
          <span className="truncate text-sm text-muted md:text-xs">{subtitle}</span>
        </div>
      </div>

      {wasOwn ? (
        // What followed, and the one thing letters cannot do for him: an Avibe in his account that is not his
        // means somebody else may be signed in.
        <div className="flex flex-col items-start gap-3 rounded-xl border border-gold/40 bg-surface px-4 py-3.5 text-sm leading-relaxed text-foreground shadow-elevation-0">
          <p>{t(isOwner ? 'contacts.own.gone.what' : 'contacts.own.gone.whatManager')}</p>
          <OwnAccountWarning accountHref={accountHref} isOwner={isOwner} />
        </div>
      ) : (
        <ContactsGroup>
          <div className="flex items-center gap-3 px-3.5 py-2.5">
            <span className="w-20 shrink-0 text-xs text-muted">
              {t('contacts.mailFriends.card.addressLabel')}
            </span>
            <span
              ref={addressRef}
              className="min-w-0 flex-1 break-all font-mono text-sm leading-relaxed text-muted"
            >
              {entry.address}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className={cn('size-8 shrink-0 text-muted hover:text-foreground', copyFeedback.copiedKey === entry.id && 'text-mint-ink')}
              aria-label={
                copyFeedback.copiedKey === entry.id
                  ? t('letters.mailbox.card.copiedAddressAria', { address: entry.address })
                  : t('letters.mailbox.card.copyAddressAria', { address: entry.address })
              }
              onClick={() => void copyFeedback.copy(entry.address, entry.id, addressRef.current)}
            >
              {copyFeedback.copiedKey === entry.id ? <Check aria-hidden="true" className="size-4" /> : <Copy aria-hidden="true" className="size-4" />}
            </Button>
          </div>
        </ContactsGroup>
      )}
      {copyFeedback.selectFallback ? (
        <p role="status" className="px-1 text-xs text-muted">
          {t('letters.mailbox.card.selectToCopy')}
        </p>
      ) : null}

      {effectiveQuietCount > 0 && onOpenQuietBox ? (
        <ContactsGroup>
          <ContactsValueRow
            label={t('contacts.mailFriends.blocked.quietRow')}
            value={String(effectiveQuietCount)}
            onClick={() => onOpenQuietBox(entry.id)}
          />
        </ContactsGroup>
      ) : null}

      {wasOwn ? (
        <p className="px-1 text-xs leading-relaxed text-muted">
          {t(isOwner ? 'contacts.own.gone.fromNowOn' : 'contacts.own.gone.fromNowOnManager')}
        </p>
      ) : isBlockedFriend ? (
        <p className="px-1 text-xs leading-relaxed text-muted">
          {t('contacts.mailFriends.blocked.repliesQuiet')}
        </p>
      ) : entry.whole ? (
        <p className="px-1 text-xs leading-relaxed text-muted">{t('contacts.mailFriends.blocked.wholeToo', { avibe: entry.avibe })}</p>
      ) : null}

      {undo ? (
        <div className="flex flex-wrap gap-2">
          <Button
            type="button"
            variant="secondary"
            size="sm"
            className={CARD_BUTTON}
            disabled={busy}
            onClick={() => void handleUnblock()}
          >
            <Undo2 aria-hidden="true" />
            {wasOwn
              ? t('contacts.own.gone.mistake')
              : isUnblocking
                ? t('contacts.mailFriends.blocked.unblocking')
                : t(entry.whole ? 'contacts.mailFriends.blocked.unblockBoth' : 'contacts.mailFriends.blocked.unblock')}
          </Button>
        </div>
      ) : null}

      {restoring && refreshError ? (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-lg border border-edge bg-field px-3 py-2 text-xs text-muted"
        >
          <span>{t('waits.loadError')}</span>
          {onRetryRefresh ? (
            <Button type="button" variant="ghost" size="xs" onClick={onRetryRefresh}>
              {t('contacts.mailFriends.quiet.retry')}
            </Button>
          ) : null}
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

function BackButton({ onBack, label }: { onBack: () => void; label?: string }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-card-back=""
      onClick={onBack}
      className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
    >
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{label ?? t('contacts.title')}</span>
    </button>
  );
}
