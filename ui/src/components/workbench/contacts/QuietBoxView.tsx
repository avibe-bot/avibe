// 「垃圾箱」 and 「陌生人的来信」, one list for both: who, to whom, why it lies here, and the one way out
// (`kit/outside-mail.tsx` OutsideSenderList; `spec-contacts.md`: quiet-box 1-4).
// Progressive 「加载更多」 slicing (never numbered pages, preserved across letter round-trips),
// truthful unread/unavailable/stale states (never draws unknown or unavailable as empty),
// failed retries retain loaded rows with a stale-list notice, and inline 「取消拉黑」 per sender.
import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, ChevronLeft, ChevronRight } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { LettersUnavailableReason } from '@/components/workbench/letters/lettersWire';
import type { QuietBoxKind, QuietSender } from '@/components/workbench/letters/quietMailApi';
import type { FriendsRefusal } from '@/components/workbench/letters/friendsApi';
import type { FriendsActionResult } from '@/components/workbench/letters/useFriends';
import type { QuietActionResult } from '@/components/workbench/letters/useQuietMail';
import { cn } from '@/lib/utils';

import { formatRelativeTimestamp } from './contactsModel';
import { ContactsGroup, ContactsListSkeleton } from './contactsPrimitives';
import {
  formatFriendsRefusal,
  isJudgedJunk,
  resolvePartnerDisplayName,
  sanitizeStrangerName,
  senderReasonKey,
} from './friendsModel';

const QUIET_BOX_PAGE_SIZE = 20;

export interface QuietBoxViewProps {
  box?: QuietBoxKind;
  senders: readonly QuietSender[];
  /** Optional blocked-friend entry ID filter (when opened from a blocked friend's card). */
  filterSenderId?: string | null;
  /** Controlled visible row count (preserved across letter round-trips on phone system Back). */
  shownLimit?: number;
  onShowMore?: () => void;
  /** When `available: false` with a known non-transient reason, explain why instead of saying empty. */
  unavailableReason?: Exclude<LettersUnavailableReason, 'later'> | null;
  loaded?: boolean;
  loading?: boolean;
  error?: string | null;
  /** True when a refresh failed after an earlier snapshot loaded (the shown list is stale). */
  refreshError?: boolean;
  now: number;
  resolveBotName: (handle: string) => string;
  isUnblocking?: (senderId: string) => boolean;
  onSelectLetter: (sender: QuietSender) => void;
  onUnblockSender?: (senderId: string) => Promise<FriendsActionResult<void>>;
  onAddFriend?: (address: string) => void;
  /** An ordinary address goes into Contacts at once: nobody is asked. */
  onAddPerson?: (address: string) => Promise<FriendsActionResult<unknown>>;
  onNotJunk?: (sender: QuietSender) => Promise<QuietActionResult<void>>;
  onClearFilter?: () => void;
  onRetry?: () => void;
  onBack?: () => void;
}

export function QuietBoxView({
  box = 'quiet',
  senders,
  filterSenderId = null,
  shownLimit: controlledShownLimit,
  onShowMore,
  unavailableReason = null,
  loaded = true,
  loading = false,
  error = null,
  refreshError = false,
  now,
  resolveBotName,
  isUnblocking,
  onSelectLetter,
  onUnblockSender,
  onAddFriend,
  onAddPerson,
  onNotJunk,
  onClearFilter,
  onRetry,
  onBack,
}: QuietBoxViewProps) {
  const { t } = useTranslation();
  const [localShownLimit, setLocalShownLimit] = useState(QUIET_BOX_PAGE_SIZE);
  const shownLimit = controlledShownLimit ?? localShownLimit;
  const [unblockingId, setUnblockingId] = useState<string | null>(null);
  const [senderError, setSenderError] = useState<Record<string, string | null>>({});
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const handleLoadMore = () => {
    if (onShowMore) {
      onShowMore();
    } else {
      setLocalShownLimit((prev) => prev + QUIET_BOX_PAGE_SIZE);
    }
  };

  const filteredSenders = filterSenderId
    ? senders.filter((sender) => sender.id === filterSenderId)
    : senders;
  const visibleSenders = filteredSenders.slice(0, shownLimit);
  const hasMore = filteredSenders.length > visibleSenders.length;
  const unreadFailure = !loaded && Boolean(error);
  const unavailableMessage =
    unavailableReason === 'not_paired'
      ? t('letters.mailbox.open.unpaired')
      : unavailableReason === 'pair_again'
        ? t('letters.mailbox.open.pairAgain')
        : unavailableReason === 'not_offered'
          ? t('letters.mailbox.open.notOffered')
          : null;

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

  const act = async (sender: QuietSender, what: 'add' | 'notJunk') => {
    if (unblockingId) return;
    setSenderError((prev) => ({ ...prev, [sender.id]: null }));
    setUnblockingId(sender.id);
    try {
      const res = what === 'add' ? await onAddPerson!(sender.address) : await onNotJunk!(sender);
      if (!mountedRef.current || res.ok) return;
      setSenderError((prev) => ({
        ...prev,
        [sender.id]:
          what === 'add'
            ? formatFriendsRefusal(res.refusal as FriendsRefusal, t, { context: 'add', timedOut: res.timedOut })
            : res.refusal.error === 'no_partner'
              ? t('contacts.mailFriends.quiet.letter.noPartner', { partner: partnersOf(sender) })
              : t('contacts.mailFriends.quiet.letter.handOverFailed', { partner: partnersOf(sender) }),
      }));
    } finally {
      if (mountedRef.current) setUnblockingId((cur) => (cur === sender.id ? null : cur));
    }
  };

  const partnersOf = (sender: QuietSender) =>
    sender.to
      .map((ref) =>
        ref.bot
          ? resolvePartnerDisplayName(ref.bot, ref.name, resolveBotName)
          : t('contacts.mailFriends.quiet.nobody', { address: ref.name }),
      )
      .filter(Boolean)
      .reduce<string>(
        (acc, name) => (acc ? t('contacts.mailFriends.quiet.partnerJoin', { first: acc, second: name }) : name),
        '',
      );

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
          <h2
            data-quiet-title=""
            tabIndex={-1}
            className="rounded text-xl font-bold leading-tight text-foreground outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            {t(box === 'quiet' ? 'contacts.mailFriends.quiet.title' : 'contacts.mailFriends.strangers.title')}
          </h2>
          {filterSenderId && onClearFilter ? (
            <Button type="button" variant="ghost" size="xs" onClick={onClearFilter}>
              {t('contacts.mailFriends.quiet.showAll')}
            </Button>
          ) : null}
        </div>
        <p className="text-xs leading-relaxed text-muted">
          {t(box === 'quiet' ? 'contacts.mailFriends.quiet.subtitle' : 'contacts.mailFriends.strangers.subtitle')}
        </p>
      </div>

      {loaded && refreshError ? (
        <div
          role="status"
          className="flex items-center justify-between gap-2 rounded-lg border border-edge bg-field px-3 py-2 text-xs text-muted"
        >
          <span>{t('waits.loadError')}</span>
          {onRetry ? (
            <Button type="button" variant="ghost" size="xs" onClick={onRetry}>
              {t('contacts.mailFriends.quiet.retry')}
            </Button>
          ) : null}
        </div>
      ) : null}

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
      ) : unavailableMessage ? (
        <div
          role="status"
          className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted"
        >
          {unavailableMessage}
        </div>
      ) : visibleSenders.length === 0 ? (
        <div className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
          <span>
            {filterSenderId
              ? t('contacts.mailFriends.quiet.filteredEmpty')
              : t(box === 'quiet' ? 'contacts.mailFriends.quiet.empty' : 'contacts.mailFriends.strangers.empty')}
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
            const joinedPartners = partnersOf(sender);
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
                    className="grid size-10 shrink-0 place-items-center rounded-full bg-field text-base font-semibold text-muted"
                  >
                    {sender.reason === 'blocked' ? (
                      <Ban className="size-5 text-muted/60" />
                    ) : (
                      title.slice(0, 1).toUpperCase()
                    )}
                  </span>
                  <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                    <span className="flex min-w-0 items-center gap-1.5">
                      <span
                        className={cn(
                          'min-w-0 shrink truncate font-semibold text-foreground',
                          mono ? 'font-mono text-sm' : 'text-base',
                        )}
                      >
                        {title}
                      </span>
                      {cleanName ? (
                        <span
                          className={cn(
                            'ml-0.5 truncate text-xs text-muted',
                            sender.outside ? 'min-w-0 flex-1' : 'max-w-[45%] shrink',
                          )}
                        >
                          {sender.outside ? sender.address : sender.avibe}
                        </span>
                      ) : null}
                    </span>
                    <span className="truncate text-xs text-muted">{line}</span>
                  </span>
                  <ChevronRight aria-hidden="true" className="size-4 shrink-0 text-muted/70" />
                </button>

                <div className="flex min-h-8 items-center gap-2 pl-13">
                  <span
                    className={cn(
                      'min-w-0 flex-1 text-xs leading-relaxed',
                      sender.reason === 'new_key' || sender.reason === 'outside_posing' ? 'text-gold-ink' : 'text-muted',
                    )}
                  >
                    {t(senderReasonKey(sender.reason, sender.outside), {
                      name: sender.reason === 'no_name' ? sender.to[0]?.name.split('@')[0] ?? '' : title,
                      domain: sender.avibe,
                    })}
                  </span>
                  {sender.outside && !sender.outside.known && box === 'strangers' && onAddPerson ? (
                    <Button
                      type="button"
                      variant="secondary"
                      size="xs"
                      className="shrink-0"
                      disabled={busy}
                      onClick={() => void act(sender, 'add')}
                    >
                      {t(busy ? 'contacts.mailFriends.strangers.addingOutside' : 'contacts.mailFriends.strangers.addOutside')}
                    </Button>
                  ) : null}
                  {isJudgedJunk(sender.reason) && onNotJunk ? (
                    <Button
                      type="button"
                      variant="secondary"
                      size="xs"
                      className="shrink-0"
                      disabled={busy}
                      onClick={() => void act(sender, 'notJunk')}
                    >
                      {t(busy ? 'contacts.mailFriends.quiet.notJunkDoing' : 'contacts.mailFriends.quiet.notJunk')}
                    </Button>
                  ) : null}
                  {box === 'strangers' && !sender.outside && onAddFriend ? (
                    <Button
                      type="button"
                      variant="secondary"
                      size="xs"
                      className="shrink-0"
                      onClick={() => onAddFriend(sender.address)}
                    >
                      {t('contacts.mailFriends.strangers.add')}
                    </Button>
                  ) : null}
                  {sender.reason === 'blocked' && onUnblockSender ? (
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
              onClick={handleLoadMore}
              className="flex min-h-11 w-full items-center justify-center px-3.5 py-2.5 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
            >
              {t('contacts.mailFriends.quiet.loadMore')}
            </button>
          ) : null}
        </ContactsGroup>
      )}
    </div>
  );
}
