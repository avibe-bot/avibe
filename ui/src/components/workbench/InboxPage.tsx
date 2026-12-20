import { memo, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';
import { CheckCheck, ChevronDown, Filter, Inbox, RefreshCw, Search } from 'lucide-react';
import clsx from 'clsx';

import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { useNotificationPreferences } from '../../context/NotificationPreferencesContext';
import { useBotRoster } from '../../context/BotRosterContext';
import { inboxCategory, isCategoryLoud, type InboxCategory } from '../../lib/notificationPreferences';
import type { InboxSession } from '../../context/ApiContext';
import type { Bot } from '../../lib/bots';
import { useLatestRef } from '../../lib/useLatestRef';
import { InboxCard } from './InboxCard';
import { LiveBoardMount } from '../board/LivePage';
import { usePendingVaultRequestsList } from '../../context/PendingVaultRequestsContext';
import { livePendingDeviceRequests, usePendingDeviceRequestsList } from '../../context/PendingDeviceRequestsContext';
import { liveVaultRequests } from '../../lib/vaultPendingRequests';
import { VaultPendingRequests } from '../ui/vault-pending-requests';
import { useMinute } from '../../lib/useMinute';
import { UnsavedChangesContext } from '../../context/unsavedChangesContext';
import { Button } from '../ui/button';
import { NotificationMenu } from './NotificationMenu';
import { useNotificationMode } from './useNotificationMode';
import { InboxSectionHeader } from './InboxSectionHeader';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { useInboxScrollRestoration } from './useInboxScrollRestoration';
import { useChatPrefetch } from './useChatPrefetch';
import { TextLine } from './listSkeletons';
import { Skeleton, SkeletonShimmer } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FlipList } from '../ui/flip-list';
import { Presence } from '../ui/presence';
import { SegmentedRadio } from '../ui/segmented';
import {
  readInboxFilter,
  writeInboxFilter,
  resolveInboxFilter,
  INBOX_REVERT_AFTER_MS,
  type InboxFilter as FilterMode,
} from '../../lib/inboxFilterMemory';

const EMPTY_VAULT_REQUESTS: ReturnType<typeof liveVaultRequests> = [];
const EMPTY_DEVICE_REQUESTS: ReturnType<typeof livePendingDeviceRequests> = [];
const EMPTY_STRING_LIST: readonly string[] = [];

const MemoVaultPendingRequests = memo(VaultPendingRequests);

/** Notifications mode popover isolated from the Inbox list so opening or closing
 *  the menu never re-renders visible InboxCard rows. */
const InboxNotificationPopover = memo(function InboxNotificationPopover() {
  const { t } = useTranslation();
  const { mode: notification, icon: NotificationIcon } = useNotificationMode();
  const [open, setOpen] = useState(false);
  const onNavigate = useCallback(() => setOpen(false), []);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          className="flex min-w-0 items-center gap-1.5 rounded-md border border-edge px-2.5 py-1.5 text-[12px] font-semibold text-foreground transition bg-field hover:bg-field-hover sm:shrink-0 sm:px-3"
        >
          <NotificationIcon className={clsx('size-3.5 shrink-0', notification === 'off' && 'text-muted')} />
          <span className="truncate">
            {t('workbench.notifications.button', { mode: t(`workbench.notifications.mode.${notification}`) })}
          </span>
          <ChevronDown className="size-3 shrink-0 text-muted" />
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-[320px] p-3">
        <NotificationMenu onNavigate={onNavigate} />
      </PopoverContent>
    </Popover>
  );
});

interface InboxFeedSectionProps {
  category?: InboxCategory;
  rows: InboxSession[];
  unreadBySession: Record<string, number>;
  sectionUnread: number;
  sectionUnreadIds: readonly string[];
  quiet: boolean;
  canChat: boolean;
  minute: number;
  t: TFunction;
  botForSession: (sessionId: string) => Bot | undefined;
  botName: (bot: Bot) => string;
  onOpen: (session: InboxSession) => void;
  onMarkRead: (sessionId: string) => Promise<boolean>;
  onMarkSectionRead: (ids: readonly string[]) => void;
}

const InboxFeedSection = memo(function InboxFeedSection({
  category,
  rows,
  unreadBySession,
  sectionUnread,
  sectionUnreadIds,
  quiet,
  canChat,
  minute,
  t,
  botForSession,
  botName,
  onOpen,
  onMarkRead,
  onMarkSectionRead,
}: InboxFeedSectionProps) {
  const handleMarkSectionRead = useCallback(() => {
    onMarkSectionRead(sectionUnreadIds);
  }, [onMarkSectionRead, sectionUnreadIds]);

  const inBotSection = category === 'bot';
  return (
    <section className="flex flex-col gap-3">
      {category && (
        <InboxSectionHeader
          category={category}
          unread={sectionUnread}
          quiet={quiet}
          className="px-1 pt-1"
          flipId={`section:${category}`}
          action={
            category === 'session' && canChat ? (
              <Presence show={sectionUnreadIds.length > 0} kind="fade">
                {() => (
                  <button
                    type="button"
                    onClick={handleMarkSectionRead}
                    className="inline-flex items-center gap-1 rounded-md border border-edge px-2 py-0.5 text-[11px] font-medium text-foreground transition bg-field hover:bg-field-hover"
                  >
                    <CheckCheck className="size-3" />
                    {t('workbench.inbox.sections.markRead')}
                  </button>
                )}
              </Presence>
            ) : null
          }
        />
      )}
      {rows.map((s) => {
        const bot = botForSession(s.session_id);
        return (
          <InboxCard
            key={s.session_id}
            session={s}
            unread={unreadBySession[s.session_id] ?? 0}
            quiet={quiet}
            inBotSection={inBotSection}
            bot={bot}
            botLabel={bot ? botName(bot) : ''}
            canChat={canChat}
            minute={minute}
            t={t}
            onOpen={onOpen}
            onMarkRead={onMarkRead}
          />
        );
      })}
    </section>
  );
});

/** One Inbox card (`InboxCard`), drawn at the most common real card: an unread one (its
 *  「Mark read」 row), whose preview runs two lines on a phone and one on a wider screen.
 *  A Bot's card leads with its 24px avatar, a Session's with its project tag. */
const InboxCardSkeleton = memo(function InboxCardSkeleton({ kind, index }: { kind: 'bot' | 'session'; index: number }) {
  return (
  <SkeletonShimmer className="flex flex-col gap-3 rounded-xl border border-edge bg-surface p-4 shadow-elevation-0">
    <div className={clsx('flex items-center gap-2 text-[11px]', kind === 'bot' && 'h-6')}>
      {kind === 'bot' ? (
        <Skeleton className="size-6 rounded-full" />
      ) : (
        <Skeleton className="border border-transparent px-2 py-0.5">
          <span className="block h-[1lh] w-12" />
        </Skeleton>
      )}
      <TextLine textClass="flex-1 text-[13px]" barClass="h-2.5" titleIndex={index} />
      <TextLine textClass="font-mono" barClass="h-2 w-10" />
    </div>
    <div className="flex flex-col gap-1">
      <TextLine textClass="text-[10px]" barClass="h-1.5 w-10" />
      <div className="flex flex-col text-[13px] leading-relaxed">
        <TextLine textClass="" barClass={clsx('h-2', index % 2 ? 'w-full md:w-[46%]' : 'w-full md:w-[78%]')} />
        <TextLine textClass="md:hidden" barClass={clsx('h-2', index % 2 ? 'w-[46%]' : 'w-[70%]')} />
      </div>
    </div>
    {/* An unread card's 「Mark read」 row: the card itself opens the conversation. */}
    <div className="flex items-center gap-2">
      <Skeleton className="border border-transparent px-3 py-1.5 text-[11px]">
        <span className="block h-[1lh] w-14" />
      </Skeleton>
    </div>
  </SkeletonShimmer>
  );
});

/** Conversation cards on the Inbox page before the first page arrives. With Bots the
 *  page files them in two sections, Bots first, so the skeleton does too: their heads
 *  are known and drawn as themselves (the Sessions head with the room its "mark this
 *  group read" takes), one Bot card and two Session cards under them. */
const InboxCardsSkeleton = memo(function InboxCardsSkeleton({ rows, sections = false }: { rows: number; sections?: boolean }) {
  const { t } = useTranslation();
  return (
    <div role="status" aria-busy="true" className="flex flex-col gap-3">
      <span className="sr-only">{t('common.loading')}</span>
      {sections ? (
        <>
          <section className="flex flex-col gap-3">
            <InboxSectionHeader category="bot" unread={0} quiet={false} className="px-1 pt-1" />
            <InboxCardSkeleton kind="bot" index={0} />
          </section>
          <section className="flex flex-col gap-3">
            <InboxSectionHeader
              category="session"
              unread={0}
              quiet={false}
              className="px-1 pt-1"
              action={
                <Skeleton className="border border-transparent px-2 py-0.5 text-[11px]">
                  <span className="block h-[1lh] w-16" />
                </Skeleton>
              }
            />
            {Array.from({ length: Math.max(1, rows - 1) }, (_, index) => (
              <InboxCardSkeleton key={index} kind="session" index={index + 1} />
            ))}
          </section>
        </>
      ) : (
        Array.from({ length: rows }, (_, index) => <InboxCardSkeleton key={index} kind="session" index={index} />)
      )}
    </div>
  );
});

export const InboxPage: React.FC<{ onOpenSearch: () => void }> = ({ onOpenSearch }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const listRef = useRef<HTMLDivElement>(null);
  const { enabled: hasBots, botForSession, displayName: botName } = useBots();
  const { preferences } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const {
    capabilities,
    sessionWhiteboard,
  } = useInstanceAuthorization();
  const [boardOpen, setBoardOpen] = useState(false);
  const activeBoardOpen = Boolean(sessionWhiteboard && boardOpen);
  const {
    inboxSessions,
    unreadBySession,
    totalUnread,
    unreadSessions,
    unreadByCategory,
    nextCursor,
    loading,
    loadingMore,
    feedStatus,
    refresh,
    loadMore,
    markRead,
  } = useWorkbenchInbox();
  // Refresh spins only for the refresh the reader asked for: the first load and the
  // feed's own revalidations are not an action they are waiting on.
  const [refreshing, setRefreshing] = useState(false);
  const onRefresh = useCallback(() => {
    setRefreshing(true);
    void refresh().finally(() => setRefreshing(false));
  }, [refresh]);
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, !loading);
  // Remember the tab across visits instead of always snapping back to Unread.
  // On (re)entry resume the last tab, unless the user has been away long enough
  // that defaulting to Unread is more useful (see resolveInboxFilter).
  const [filter, setFilterState] = useState<FilterMode>(() => resolveInboxFilter(readInboxFilter(), Date.now()));

  const setFilter = useCallback((next: FilterMode) => {
    setFilterState(next);
    // Persist the choice immediately; keep leftAt (it's stamped on leave below).
    writeInboxFilter(next, readInboxFilter().leftAt);
  }, []);

  // Entering /inbox while this page is already mounted — the user is on the inbox
  // and something navigates to it again — keeps the same element, so the resolve
  // in the initializer above never runs a second time and the tab would simply
  // not move. Re-entry has to mean what entry means, so redo exactly what mount
  // does: resolve from the store, and align the store with what is now shown.
  // Keyed on location.key, which changes once per navigation and not on renders.
  const entryKeyRef = useRef(location.key);
  useEffect(() => {
    if (entryKeyRef.current === location.key) return;
    entryKeyRef.current = location.key;
    const resumed = resolveInboxFilter(readInboxFilter(), Date.now());
    setFilterState(resumed);
    writeInboxFilter(resumed, 0);
  }, [location.key]);

  // Stamp when the user leaves the inbox (route change → unmount, app/tab
  // backgrounded, reload/close) so the next entry can measure the absence. If
  // they background the page itself for a long time, revert to Unread on return.
  useEffect(() => {
    // On entry, align storage with the tab actually shown (persists a
    // revert-to-Unread) and clear leftAt — the user is present, not away, so a
    // brief background-and-return isn't measured against a stale pre-entry stamp.
    writeInboxFilter(filter, 0);
    const markLeft = () => writeInboxFilter(readInboxFilter().tab, Date.now());
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        markLeft();
      } else if (document.visibilityState === 'visible') {
        const { tab, leftAt } = readInboxFilter();
        if (leftAt === 0) return; // already marked present
        if (Date.now() - leftAt > INBOX_REVERT_AFTER_MS) {
          setFilterState('unread');
          writeInboxFilter('unread', 0);
        } else {
          // Returned within the window → present again; clear the stale stamp so a
          // later kill-without-pagehide can't measure against this old background time.
          writeInboxFilter(tab, 0);
        }
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pagehide', markLeft);
    return () => {
      markLeft();
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pagehide', markLeft);
    };
    // Mount/unmount only: listeners are stable and `filter` is read once on entry.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, []);

  // The unread map is the single source of truth (loaded pagination-independent
  // and kept in sync by realtime upserts + mark-read). A session drops out of
  // the map once its count hits zero, so a missing key means 0 — never fall
  // back to the card's own (now stale) unread_count, or a marked-read session
  // would stay badged / stuck in the Unread tab.
  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const visible = useMemo(() => {
    if (filter === 'all') return inboxSessions;
    return inboxSessions.filter((s) => unreadOf(s) > 0);
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [filter, inboxSessions, unreadBySession]);

  const capturePosition = useInboxScrollRestoration(listRef, location.key, filter, visible);

  const unsavedChanges = useContext(UnsavedChangesContext);
  const openSession = useCallback((s: InboxSession) => {
    // Unsaved changes elsewhere ask first; a canceled open reads nothing.
    const authorization = unsavedChanges ? unsavedChanges.authorizeRouteAction() : { runNavigation: (go: () => void) => go() };
    if (!authorization) return;
    capturePosition();
    // Do not mark read ahead of navigation: ChatPage captures the session's
    // unread boundary from /bootstrap first (for the visit's unread divider and
    // jump chip), then clears the server read state and badges once hydrated.
    authorization.runNavigation(() => navigate(`/chat/${encodeURIComponent(s.session_id)}`));
  }, [capturePosition, navigate, unsavedChanges]);

  const unreadBySessionRef = useLatestRef(unreadBySession);
  const onMarkAllRead = useCallback(async () => {
    const ids = Object.entries(unreadBySessionRef.current)
      .filter(([, n]) => (n || 0) > 0)
      .map(([id]) => id);
    await Promise.all(ids.map((id) => markRead(id)));
  }, [markRead, unreadBySessionRef]);

  const onMarkSectionRead = useCallback(
    (ids: readonly string[]) => {
      void Promise.all(ids.map((id) => markRead(id)));
    },
    [markRead],
  );

  // A card draws again only when what it shows changed (`InboxCard`); the minute is
  // what moves its "3 minutes ago" on, rather than any re-render of the page.
  const minute = useMinute();

  // The Vault requests waiting on the reader, above the conversations and outside the tabs: they are
  // answered here with the same rows and dialog as on Vaults (ui/design: inbox/approvals/desktop).
  // Entering the Inbox reads them again, so one that expired meanwhile leaves the list and the badge.
  const { requests: pendingRequests, refresh: refreshPendingRequests, forget: forgetPendingRequest } = usePendingVaultRequestsList();
  const {
    requests: pendingDeviceRequests,
    currentDeviceId: linkedDeviceId,
    refresh: refreshPendingDeviceRequests,
    forget: forgetPendingDeviceRequest,
  } = usePendingDeviceRequestsList();
  const waitingRequests = useMemo(
    () => (pendingRequests.length === 0 ? EMPTY_VAULT_REQUESTS : liveVaultRequests(pendingRequests, minute * 60_000)),
    [pendingRequests, minute],
  );
  const waitingDeviceRequests = useMemo(
    () => (pendingDeviceRequests.length === 0 ? EMPTY_DEVICE_REQUESTS : livePendingDeviceRequests(pendingDeviceRequests, minute * 60_000)),
    [pendingDeviceRequests, minute],
  );
  useEffect(() => {
    refreshPendingRequests();
    refreshPendingDeviceRequests();
  }, [location.key, refreshPendingRequests, refreshPendingDeviceRequests]);
  const onRequestSettled = useCallback((requestId: string) => {
    forgetPendingRequest(requestId);
    refreshPendingRequests();
  }, [forgetPendingRequest, refreshPendingRequests]);
  const onDeviceRequestNotPending = useCallback((requestId: string) => {
    forgetPendingDeviceRequest?.(requestId);
    refreshPendingDeviceRequests();
  }, [forgetPendingDeviceRequest, refreshPendingDeviceRequests]);

  // With Bots the feed splits into two sections, Bots first
  // (docs/plans/workbench-refinements.md §1); each keeps the feed's activity order.
  // A section with nothing to show is left out. Without Bots there is one list.
  const sections = useMemo<{ category?: InboxCategory; rows: InboxSession[] }[]>(() => {
    if (!hasBots) return [{ rows: visible }];
    const botRows: InboxSession[] = [];
    const sessionRows: InboxSession[] = [];
    for (const row of visible) {
      if (inboxCategory(row.session_id, roster.sessionIds) === 'bot') botRows.push(row);
      else sessionRows.push(row);
    }
    const grouped: { category?: InboxCategory; rows: InboxSession[] }[] = [];
    if (botRows.length > 0) grouped.push({ category: 'bot', rows: botRows });
    if (sessionRows.length > 0) grouped.push({ category: 'session', rows: sessionRows });
    return grouped;
  }, [hasBots, roster.sessionIds, visible]);

  const sectionUnreadIdsByCategory = useMemo(() => {
    const grouped: Record<InboxCategory, string[]> = { bot: [], session: [] };
    if (!hasBots) return grouped;
    for (const [id, count] of Object.entries(unreadBySession)) {
      if (count > 0) {
        grouped[inboxCategory(id, roster.sessionIds)].push(id);
      }
    }
    return grouped;
  }, [hasBots, roster.sessionIds, unreadBySession]);

  // "Load more" belongs to the view: it is offered only when a further page could
  // bring a row this tab shows. On All that is any row. The Unread tab shows only
  // unread conversations, and the unread map covers every page, so it has more only
  // while an unread conversation is not loaded yet. A click reads on until such a
  // row arrives (``loadMore``), so it never ends on nothing new.
  const loadedSessionIds = useMemo(() => {
    const ids = new Set<string>();
    for (const row of inboxSessions) ids.add(row.session_id);
    return ids;
  }, [inboxSessions]);
  const unreadNotLoaded = useMemo(() => {
    if (!nextCursor || filter === 'all') return false;
    for (const [id, n] of Object.entries(unreadBySession)) {
      if (n > 0 && !loadedSessionIds.has(id)) return true;
    }
    return false;
  }, [filter, loadedSessionIds, nextCursor, unreadBySession]);
  const hasMore = !!nextCursor && (filter === 'all' || unreadNotLoaded);
  const onLoadMore = useCallback(() => {
    void loadMore(filter === 'unread' ? 'unread' : 'any');
  }, [filter, loadMore]);
  const filterOptions = useMemo(
    () => [
      { id: 'unread' as const, label: t('workbench.inbox.filterUnread'), icon: Filter },
      { id: 'all' as const, label: t('workbench.inbox.filterAll'), icon: Filter },
    ],
    [t],
  );
  // What the list draws, in order, for its motion (M7): a row the order changes moves,
  // the rows around it glide. Another tab is another list.
  const flipIds = useMemo(() => [
    ...(visible.length === 0 ? ['beyond'] : []),
    ...sections.flatMap((section) => [
      ...(section.category ? [`section:${section.category}`] : []),
      ...section.rows.map((row) => row.session_id),
    ]),
    ...(hasMore ? ['more'] : []),
  ], [hasMore, sections, visible.length]);
  // Only declare "all clear" when nothing is visible AND nothing left to load
  // could match (``hasMore`` is already the view's). An unread conversation on a
  // later page keeps the list, its "further down" note and the button instead.
  // Nothing known yet: no rows (from the server or the local snapshot) and the
  // feed's first answer still owed. Skeleton cards, not an empty state that the
  // first page would then replace.
  const showSkeleton = inboxSessions.length === 0 && feedStatus === 'pending';
  // The read failed with nothing to show: say so and offer a retry, not a skeleton
  // that never ends or an "all caught up" that nobody said.
  const showFailed = inboxSessions.length === 0 && feedStatus === 'failed';
  const cardsHandover = useSkeletonHandover(showSkeleton);
  const showEmpty =
    !showSkeleton && !showFailed && visible.length === 0 && !hasMore;

  const inboxBody = (
    <>
      {/* Mobile search entry: the search bar a phone app keeps at the top of a list
          (iOS, WeChat, Telegram, Lark) -- a 36px rounded field one shade off the page,
          no border or shadow, that opens the full-screen search page (ui/design:
          inbox/inbox-page/phone). It scrolls away with the list: search is an
          occasional act, and the list keeps the screen. Desktop searches via the
          sidebar field and ⌘K (md:hidden). */}
      <Button
        type="button"
        variant="ghost"
        onClick={onOpenSearch}
        className="h-9 w-full justify-start gap-2 rounded-[10px] bg-foreground/[0.06] px-3 text-left font-normal hover:bg-foreground/[0.09] md:hidden"
      >
        <Search className="size-4 shrink-0 text-muted" />
        <span className="flex-1 truncate text-[14px] text-muted">
          {t('workbench.search.entryAll')}
        </span>
      </Button>

      <MemoVaultPendingRequests
        surface="inbox"
        requests={waitingRequests}
        deviceRequests={waitingDeviceRequests}
        currentDeviceId={linkedDeviceId}
        onSettled={onRequestSettled}
        onDeviceRequestOpened={refreshPendingDeviceRequests}
        onDeviceRequestNotPending={onDeviceRequestNotPending}
      />

      {/* Toolbar */}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:gap-2">
        <SegmentedRadio
          value={filter}
          onChange={setFilter}
          ariaLabel={t('workbench.inbox.filterLabel')}
          className="w-full sm:w-auto"
          options={filterOptions}
        />
        <div className="flex min-w-0 flex-nowrap items-center gap-1.5 sm:ml-auto sm:flex-wrap sm:justify-end sm:gap-2">
          <InboxNotificationPopover />
          {capabilities.can_chat && (
            <button
              type="button"
              onClick={onMarkAllRead}
              disabled={totalUnread === 0}
              className={clsx(
                'flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md border px-2.5 py-1.5 text-[12px] font-semibold transition sm:px-3',
                totalUnread === 0
                  ? 'cursor-not-allowed border-edge text-muted bg-field hover:bg-field-hover'
                  : 'border-mint/30 bg-mint/[0.06] text-mint-ink hover:bg-mint/[0.12]',
              )}
            >
              <CheckCheck className="size-3.5 shrink-0" />
              {t('workbench.inbox.markAllRead')}
            </button>
          )}
          {/* A phone's Refresh: the feed stays live on its own, so this is the quiet fallback. */}
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={onRefresh}
            disabled={loading}
            aria-label={t('workbench.inbox.refresh')}
            title={t('workbench.inbox.refresh')}
            className="ml-auto size-8 shrink-0 text-muted hover:text-foreground md:hidden"
          >
            <RefreshCw className={clsx('size-4', refreshing && 'animate-spin')} />
          </Button>
        </div>
      </div>

      {/* Empty state */}
      {showSkeleton ? (
        <InboxCardsSkeleton rows={3} sections={hasBots} />
      ) : showFailed ? (
        <div
          role="alert"
          className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:py-16"
        >
          <div className="text-[13px] text-muted">{t('workbench.inbox.loadError')}</div>
          <Button type="button" variant="outline" size="sm" onClick={onRefresh} disabled={loading}>
            <RefreshCw className={clsx('size-3.5', refreshing && 'animate-spin')} />
            {t('common.retry')}
          </Button>
        </div>
      ) : showEmpty ? (
        <div className="flex flex-col items-center gap-2.5 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:gap-3 sm:py-16">
          <CheckCheck className="size-8 text-mint-ink" />
          <div className="text-[15px] font-semibold text-foreground">
            {filter === 'unread' ? t('workbench.inbox.allClearTitle') : t('workbench.inbox.emptyTitle')}
          </div>
          <div className="max-w-md text-[12.5px] text-muted">
            {filter === 'unread' ? t('workbench.inbox.allClearBody') : t('workbench.inbox.emptyBody')}
          </div>
        </div>
      ) : (
        <FlipList ids={flipIds} group={filter} className={clsx('flex flex-col gap-3', cardsHandover)}>
          {/* Unread tab, current pages hold no unread but more exist further
              down — prompt to load instead of rendering nothing. */}
          {visible.length === 0 && (
            <div data-flip-id="beyond" className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-[12.5px] text-muted">
              {t('workbench.inbox.moreUnreadBeyond')}
            </div>
          )}
          {sections.map((section) => {
            const quiet = section.category ? !isCategoryLoud(preferences, section.category) : false;
            const sectionUnreadIds = section.category ? sectionUnreadIdsByCategory[section.category] : EMPTY_STRING_LIST;
            const sectionUnread = section.category ? unreadByCategory[section.category] : 0;
            return (
              <InboxFeedSection
                key={section.category ?? 'all'}
                category={section.category}
                rows={section.rows}
                unreadBySession={unreadBySession}
                sectionUnread={sectionUnread}
                sectionUnreadIds={sectionUnreadIds}
                quiet={quiet}
                canChat={capabilities.can_chat}
                minute={minute}
                t={t}
                botForSession={botForSession}
                botName={botName}
                onOpen={openSession}
                onMarkRead={markRead}
                onMarkSectionRead={onMarkSectionRead}
              />
            );
          })}

          {/* Load more walks the full feed by activity; the active tab then
              re-derives ``visible``. Only while this tab has more to show, and on
              the Unread tab it reads on until an unread conversation arrives. */}
          {hasMore && loadingMore && <div data-flip-id="more"><InboxCardsSkeleton rows={1} /></div>}
          {hasMore && !loadingMore && (
            <button
              type="button"
              data-flip-id="more"
              onClick={onLoadMore}
              className="flex items-center justify-center gap-1.5 self-center rounded-md border border-edge px-4 py-2 text-[12px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
            >
              {t('workbench.inbox.loadMore')}
            </button>
          )}
        </FlipList>
      )}
    </>
  );

  return (
    <div
      ref={listRef}
      data-live-inbox={sessionWhiteboard ? '' : undefined}
      className={clsx(
        'mx-auto flex w-full flex-col gap-4 sm:gap-6',
        !sessionWhiteboard && 'max-w-4xl pb-2 md:pt-2',
        sessionWhiteboard && (activeBoardOpen ? 'h-full' : 'pb-2 md:pt-2'),
      )}
    >
      {/* Header. A phone's tab page has none: the brand header and the tab bar say
          where you are, and Refresh rides at the end of the toolbar below. */}
      <div
        data-live-inbox-header={sessionWhiteboard ? '' : undefined}
        data-live-inbox-chrome={sessionWhiteboard ? '' : undefined}
        className={clsx(
          'hidden flex-wrap items-center gap-4',
          sessionWhiteboard && 'mx-auto w-full max-w-4xl',
          !activeBoardOpen && 'md:flex',
        )}
      >
        <div className="flex size-12 shrink-0 items-center justify-center rounded-2xl border border-mint/30 bg-mint/[0.08] text-mint-ink shadow-decor-md-mint">
          <Inbox className="size-5" />
        </div>
        {/* No eyebrow: it only repeated the title. */}
        <div className="flex flex-1 flex-col">
          <h1 className="text-2xl font-bold text-foreground">{t('workbench.inbox.title')}</h1>
          {/* Counts that are not known yet are not zero. */}
          {showSkeleton ? (
            <span className="flex h-[1lh] items-center text-[13px]">
              <Skeleton className="h-2 w-28" />
            </span>
          ) : showFailed ? (
            <span className="h-[1lh] text-[13px]" />
          ) : (
            <p className="text-[13px] text-muted">
              {t('workbench.inbox.headerCount', { unread: unreadSessions, total: inboxSessions.length })}
            </p>
          )}
        </div>
        <div className="flex w-full justify-end sm:w-auto">
          <button
            type="button"
            onClick={onRefresh}
            disabled={loading}
            className={clsx(
              'flex items-center gap-1.5 rounded-md border px-3 py-1.5 text-[12px] font-medium transition',
              refreshing
                ? 'cursor-wait border-edge text-muted bg-field hover:bg-field-hover'
                : 'border-edge text-foreground bg-field hover:bg-field-hover',
            )}
          >
            <RefreshCw className={clsx('size-3.5', refreshing && 'animate-spin')} />
            {t('workbench.inbox.refresh')}
          </button>
        </div>
      </div>

      {/* 现场 summary and expandable four-column board (behind session-whiteboard, default off):
          closed summary sits first under the desktop header and above mobile search; opened,
          takes over the desktop page (sidebar stays) or covers the full phone screen. */}
      <LiveBoardMount open={activeBoardOpen} onOpenChange={setBoardOpen} />

      {sessionWhiteboard ? (
        <div
          data-live-inbox-chrome=""
          aria-hidden={activeBoardOpen || undefined}
          inert={activeBoardOpen || undefined}
          className={clsx(
            'mx-auto flex w-full max-w-4xl flex-col gap-4 sm:gap-6',
            activeBoardOpen && 'md:hidden',
          )}
        >
          {inboxBody}
        </div>
      ) : (
        inboxBody
      )}
    </div>
  );
};
