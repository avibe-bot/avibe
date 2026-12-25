// 「不提醒的信」 (Quiet mail) sender list (`spec-contacts.md`: quiet-box 1-4; `kit/abilities.tsx` QuietBox).
// Progressive 「加载更多」 slicing (never numbered pages), truthful unread/error states (never draws
// unknown as empty), failed retries retain loaded rows, and inline 「取消拉黑」 per sender.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, ChevronLeft, ChevronRight } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { QuietSender } from '@/components/workbench/letters/quietMailApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import { cn } from '@/lib/utils';

import { formatRelativeTimestamp } from './contactsModel';
import { ContactsGroup, ContactsListSkeleton } from './contactsPrimitives';
import {
  formatFriendsRefusal,
  resolvePartnerDisplayName,
  sanitizeStrangerName,
} from './friendsModel';

const QUIET_BOX_PAGE_SIZE = 20;

export interface QuietBoxViewProps {
  senders: readonly QuietSender[];
  /** Optional blocked-friend entry ID filter (when opened from a blocked friend's card). */
  filterSenderId?: string | null;
  loaded?: boolean;
  loading?: boolean;
  error?: string | null;
  now: number;
  resolveBotName: (handle: string) => string;
  isUnblocking?: (senderId: string) => boolean;
  onSelectLetter: (sender: QuietSender) => void;
  onUnblockSender?: (senderId: string) => Promise<FriendsActionResult<void>>;
  onClearFilter?: () => void;
  onRetry?: () => void;
  onBack?: () => void;
}

export function QuietBoxView({
  senders,
  filterSenderId = null,
  loaded = true,
  loading = false,
  error = null,
  now,
  resolveBotName,
  isUnblocking,
  onSelectLetter,
  onUnblockSender,
  onClearFilter,
  onRetry,
  onBack,
}: QuietBoxViewProps) {
  const { t } = useTranslation();
  const [shownLimit, setShownLimit] = useState(QUIET_BOX_PAGE_SIZE);
  const [unblockingId, setUnblockingId] = useState<string | null>(null);
  const [senderError, setSenderError] = useState<Record<string, string | null>>({});
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const filteredSenders = filterSenderId
    ? senders.filter((sender) => sender.id === filterSenderId)
    : senders;
  const visibleSenders = filteredSenders.slice(0, shownLimit);
  const hasMore = filteredSenders.length > visibleSenders.length;
  const unreadFailure = !loaded && Boolean(error);

  const handleUnblock = async (senderId: string) => {
    if (!onUnblockSender || unblockingId === senderId || isUnblocking?.(senderId)) return;
    setSenderError((prev) => (prev[senderId] ? { ...prev, [senderId]: null } : prev));
    setUnblockingId(senderId);
    try {
      const res = await onUnblockSender(senderId);
      if (!mountedRef.current) return;
      if (!res.ok) {
        setSenderError((prev) => ({
          ...prev,
          [senderId]: formatFriendsRefusal(res.refusal, t, {
            context: 'unblock',
            timedOut: res.timedOut,
          }),
        }));
      }
    } finally {
      if (mountedRef.current) {
        setUnblockingId((cur) => (cur === senderId ? null : cur));
      }
    }
  };

  return (
    <div className="flex w-full flex-col gap-4">
      {onBack ? (
        <button
          type="button"
          onClick={onBack}
          className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
        >
          <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
          <span>{t('contacts.title')}</span>
        </button>
      ) : null}

      <div className="flex flex-col gap-1">
        <div className="flex items-center justify-between gap-2">
          <h2 className="text-xl font-bold leading-tight text-foreground">
            {t('contacts.mailFriends.quiet.title')}
          </h2>
          {filterSenderId && onClearFilter ? (
            <Button type="button" variant="ghost" size="xs" onClick={onClearFilter}>
              {t('contacts.mailFriends.quiet.showAll')}
            </Button>
          ) : null}
        </div>
        <p className="text-xs leading-relaxed text-muted">
          {t('contacts.mailFriends.quiet.subtitle')}
        </p>
      </div>

      {loading && !loaded ? (
        <ContactsListSkeleton rows={3} label={t('common.loading')} />
      ) : unreadFailure && error ? (
        <div
          role="status"
          className="flex items-center justify-between gap-3 rounded-xl border border-dashed border-border-strong px-4 py-4 text-sm leading-relaxed text-muted"
        >
          <span>{error}</span>
          {onRetry ? (
            <Button type="button" variant="secondary" size="xs" onClick={onRetry}>
              {t('contacts.mailFriends.quiet.retry')}
            </Button>
          ) : null}
        </div>
      ) : visibleSenders.length === 0 ? (
        <div className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
          <span>
            {filterSenderId
              ? t('contacts.mailFriends.quiet.filteredEmpty')
              : t('contacts.mailFriends.quiet.empty')}
          </span>
          {filterSenderId && onClearFilter ? (
            <Button type="button" variant="secondary" size="xs" className="self-start" onClick={onClearFilter}>
              {t('contacts.mailFriends.quiet.showAll')}
            </Button>
          ) : null}
        </div>
      ) : (
        <ContactsGroup>
          {visibleSenders.map((sender) => {
            const cleanName = sender.name ? sanitizeStrangerName(sender.name).trim() : '';
            const title = cleanName || sender.address;
            const mono = !cleanName;
            const partnerNames = sender.to
              .map((ref) => resolvePartnerDisplayName(ref.bot, ref.name, resolveBotName))
              .filter(Boolean);
            const joinedPartners = partnerNames.reduce<string>(
              (acc, name) =>
                acc ? t('contacts.mailFriends.quiet.partnerJoin', { first: acc, second: name }) : name,
              '',
            );
            const rel = formatRelativeTimestamp(sender.last, t, now);
            const line = rel
              ? t('contacts.mailFriends.quiet.senderLineWithTime', {
                  partners: joinedPartners,
                  count: sender.letters,
                  time: rel,
                })
              : t('contacts.mailFriends.quiet.senderLine', {
                  partners: joinedPartners,
                  count: sender.letters,
                });
            const busy = unblockingId === sender.id || Boolean(isUnblocking?.(sender.id));
            const rowError = senderError[sender.id];

            return (
              <div
                key={sender.id}
                data-quiet-sender-id={sender.id}
                className="flex flex-col gap-2.5 px-3.5 py-3"
              >
                <button
                  type="button"
                  data-quiet-open-sender={sender.id}
                  onClick={() => onSelectLetter(sender)}
                  className="-mx-1.5 -my-1 flex items-center gap-3 rounded-lg px-1.5 py-1 text-left transition-colors hover:bg-surface-wash active:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <span
                    aria-hidden="true"
                    className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-muted/60"
                  >
                    <Ban className="size-5" />
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span
                      className={cn(
                        'min-w-0 truncate font-semibold text-foreground',
                        mono ? 'font-mono text-sm' : 'text-base',
                      )}
                    >
                      {title}
                    </span>
                    <span className="truncate text-xs text-muted">{line}</span>
                  </span>
                  <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
                </button>

                <div className="flex min-h-8 items-center gap-2 pl-13">
                  <span className="min-w-0 flex-1 text-xs text-muted">
                    {t('contacts.mailFriends.quiet.reasonBlocked')}
                  </span>
                  {onUnblockSender ? (
                    <Button
                      type="button"
                      variant="secondary"
                      size="xs"
                      className="shrink-0"
                      disabled={busy}
                      onClick={() => void handleUnblock(sender.id)}
                    >
                      {busy
                        ? t('contacts.mailFriends.blocked.unblocking')
                        : t('contacts.mailFriends.blocked.unblock')}
                    </Button>
                  ) : null}
                </div>

                {rowError ? (
                  <p role="alert" className="pl-13 text-xs leading-relaxed text-destructive-ink">
                    {rowError}
                  </p>
                ) : null}
              </div>
            );
          })}

          {hasMore ? (
            <button
              type="button"
              onClick={() => setShownLimit((n) => n + QUIET_BOX_PAGE_SIZE)}
              className="flex min-h-11 w-full items-center justify-center px-3.5 py-2.5 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
            >
              {t('contacts.mailFriends.quiet.loadMore')}
            </button>
          ) : null}
        </ContactsGroup>
      )}

      {loaded && error ? (
        <div role="status" className="flex items-center justify-between gap-2 px-1 text-xs text-muted">
          <span>{error}</span>
          {onRetry ? (
            <Button type="button" variant="ghost" size="xs" onClick={onRetry}>
              {t('contacts.mailFriends.quiet.retry')}
            </Button>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
