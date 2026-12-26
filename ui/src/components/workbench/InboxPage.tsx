import {
  memo,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
} from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';
import { CheckCheck, Inbox, RefreshCw, Search } from 'lucide-react';
import clsx from 'clsx';

import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useBots } from '../../context/BotsContext';
import { useNotificationPreferences } from '../../context/NotificationPreferencesContext';
import { useBotRoster } from '../../context/BotRosterContext';
import { inboxCategory, isCategoryLoud } from '../../lib/notificationPreferences';
import type { InboxSession } from '../../context/ApiContext';
import { formatInboxTabCount } from '../../lib/conversationRowSummary';
import { useLatestRef } from '../../lib/useLatestRef';
import { InboxRow } from './InboxRow';
import { TopicRowsSkeleton } from './topics/TopicRow';
import { usePendingVaultRequestsList } from '../../context/PendingVaultRequestsContext';
import { livePendingDeviceRequests, usePendingDeviceRequestsList } from '../../context/PendingDeviceRequestsContext';
import { liveVaultRequests } from '../../lib/vaultPendingRequests';
import { VaultPendingRequests } from '../ui/vault-pending-requests';
import { useMinute } from '../../lib/useMinute';
import { UnsavedChangesContext } from '../../context/unsavedChangesContext';
import { Button } from '../ui/button';
import { NotificationMenu } from './NotificationMenu';
import { useNotificationMode } from './useNotificationMode';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { Presence } from '../ui/presence';
import { useInboxScrollRestoration } from './useInboxScrollRestoration';
import { useChatPrefetch } from './useChatPrefetch';
import { Skeleton } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FlipList } from '../ui/flip-list';
import {
  readInboxFilter,
  writeInboxFilter,
  resolveInboxFilter,
  INBOX_REVERT_AFTER_MS,
  type InboxFilter as FilterMode,
} from '../../lib/inboxFilterMemory';

const EMPTY_VAULT_REQUESTS: ReturnType<typeof liveVaultRequests> = [];
const EMPTY_DEVICE_REQUESTS: ReturnType<typeof livePendingDeviceRequests> = [];
const PANEL_CLASS = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
const FILTER_TABS = ['unread', 'all'] as const;

const MemoVaultPendingRequests = memo(VaultPendingRequests);

/** Whether this device has a fine pointer with hover (mouse/trackpad), by pointer capability
 *  rather than viewport width. */
function useFinePointer(): boolean {
  return useMemo(
    () => typeof window !== 'undefined'
      && typeof window.matchMedia === 'function'
      && window.matchMedia('(hover: hover) and (pointer: fine)').matches,
    [],
  );
}

/** Notifications bell button + shipped NotificationMenu popover, isolated so opening or closing
 *  the menu never re-renders visible InboxRow items. */
const InboxBellPopover = memo(function InboxBellPopover({ word }: { word: boolean }) {
  const { t } = useTranslation();
  const { mode, icon: BellIcon } = useNotificationMode();
  const [open, setOpen] = useState(false);
  const onNavigate = useCallback(() => setOpen(false), []);
  const says = word && mode !== 'all';

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-inbox-control=""
          data-inbox-bell={mode}
          aria-label={t('workbench.notifications.open')}
          title={t('workbench.notifications.open')}
          className={clsx(
            'press inline-flex h-8 shrink-0 items-center justify-center gap-1.5 rounded-md text-[12px] font-medium text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            says ? 'px-2' : 'w-8',
          )}
        >
          <BellIcon className={clsx('size-4 shrink-0', mode === 'off' && 'text-muted')} />
          {says ? (
            <span data-inbox-bell-word="" className="whitespace-nowrap">
              {t(`workbench.notifications.mode.${mode}`)}
            </span>
          ) : null}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-[320px] p-3">
        <NotificationMenu onNavigate={onNavigate} />
      </PopoverContent>
    </Popover>
  );
});

/** One 32 px row over the Inbox panel (ui/design: inbox/rows/two):
 *  left: 「未读 N」 and 「全部」 as a keyboard-roving tablist;
 *  right: 「✓ 全部已读」 (only while unread > 0 and canChat) and the bell last so it never moves.
 *  When a kind is muted, the bell also names the mode whenever the row has room. */
const InboxControlsRow = memo(function InboxControlsRow({
  filter,
  unreadSessions,
  totalUnread,
  canChat,
  onFilter,
  onMarkAllRead,
}: {
  filter: FilterMode;
  unreadSessions: number;
  totalUnread: number;
  canChat: boolean;
  onFilter: (next: FilterMode) => void;
  onMarkAllRead: () => void;
}) {
  const { t } = useTranslation();
  const { mode } = useNotificationMode();
  const rowRef = useRef<HTMLDivElement>(null);
  const leftRef = useRef<HTMLDivElement>(null);
  const rightRef = useRef<HTMLDivElement>(null);
  const probeRef = useRef<HTMLSpanElement>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [roomy, setRoomy] = useState(true);
  const unreadLabel = t('workbench.inbox.filterUnread');
  const allLabel = t('workbench.inbox.filterAll');
  const labels: Record<FilterMode, string> = { unread: unreadLabel, all: allLabel };

  useLayoutEffect(() => {
    if (mode === 'all') return undefined;
    const whole = rowRef.current;
    const words = leftRef.current;
    const acts = rightRef.current;
    const word = probeRef.current;
    if (!whole || !words || !acts || !word) return undefined;
    const measure = () => {
      const style = getComputedStyle(whole);
      const room = whole.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      if (room <= 0) return;
      const shown = acts.querySelector<HTMLElement>('[data-inbox-bell-word]');
      // Acts without the bell's word; the word with its gap; and 20 px of air between both sides.
      const bare = acts.offsetWidth - (shown ? shown.offsetWidth + 6 : 0);
      setRoomy(words.offsetWidth + 20 + bare + word.offsetWidth + 6 <= room);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    for (const each of [whole, words, acts]) observer.observe(each);
    return () => observer.disconnect();
  }, [mode, totalUnread, unreadSessions, unreadLabel, allLabel]);

  const handleTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      nextIndex = (index + 1) % FILTER_TABS.length;
    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      nextIndex = (index - 1 + FILTER_TABS.length) % FILTER_TABS.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = FILTER_TABS.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    const nextTab = FILTER_TABS[nextIndex];
    onFilter(nextTab);
    tabRefs.current[nextIndex]?.focus();
  };

  return (
    <div ref={rowRef} data-inbox-row="" className="relative flex h-8 items-center px-1">
      <div
        ref={leftRef}
        role="tablist"
        aria-label={t('workbench.inbox.filterLabel')}
        className="flex shrink-0 items-center gap-5"
      >
        {FILTER_TABS.map((id, index) => {
          const active = filter === id;
          return (
            <button
              key={id}
              ref={(node) => { tabRefs.current[index] = node; }}
              type="button"
              role="tab"
              aria-selected={active}
              tabIndex={active ? 0 : -1}
              data-inbox-control=""
              data-inbox-filter={id}
              onClick={() => onFilter(id)}
              onKeyDown={(event) => handleTabKeyDown(event, index)}
              className={clsx(
                'press inline-flex h-8 items-center gap-1.5 whitespace-nowrap rounded-md text-scope-lead focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                active ? 'font-semibold text-foreground' : 'font-medium text-muted hover:text-foreground',
              )}
            >
              {labels[id]}
              {id === 'unread' && unreadSessions > 0 ? (
                <span className="text-scope-body font-medium tabular-nums text-muted">
                  {formatInboxTabCount(unreadSessions)}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>
      <span className="min-w-3 flex-1" />
      <div ref={rightRef} className="flex shrink-0 items-center gap-1.5">
        <Presence show={canChat && totalUnread > 0} kind="fade">
          {() => (
            <button
              type="button"
              data-inbox-control=""
              data-inbox-markall=""
              onClick={onMarkAllRead}
              className="press inline-flex h-8 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md bg-field px-2.5 text-[12px] font-semibold text-foreground transition hover:bg-field-hover active:bg-field-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <CheckCheck className="size-3.5 shrink-0" />
              {t('workbench.inbox.markAllRead')}
            </button>
          )}
        </Presence>
        <InboxBellPopover word={roomy} />
      </div>
      {/* Bell mode text, measured out of sight without moving the visible row. */}
      <span
        ref={probeRef}
        aria-hidden="true"
        className="pointer-events-none invisible absolute left-0 top-0 whitespace-nowrap text-[12px] font-medium"
      >
        {mode === 'all' ? '' : t(`workbench.notifications.mode.${mode}`)}
      </span>
    </div>
  );
});

export const InboxPage: React.FC<{ onOpenSearch: () => void }> = ({ onOpenSearch }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const location = useLocation();
  const listRef = useRef<HTMLDivElement>(null);
  const finePointer = useFinePointer();
  const { enabled: hasBots, botForSession, displayName: botName } = useBots();
  const { preferences } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const { capabilities } = useInstanceAuthorization();
  const {
    inboxSessions,
    unreadBySession,
    unreadLoaded,
    totalUnread,
    unreadSessions,
    nextCursor,
    loading,
    loadingMore,
    feedStatus,
    refresh,
    loadMore,
    markRead,
    markAllRead,
  } = useWorkbenchInbox();
  const countsKnown = unreadLoaded ?? feedStatus === 'loaded';
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, !loading);

  // Remember the tab across visits, reverting to Unread after an hour away.
  // Arriving with nothing unread opens on All and writes nothing to the remembered tab.
  // If we arrived before counts were known, decide once counts arrive — unless the user
  // already touched a tab, so we never jump under their hand.
  const [filterState, setFilterState] = useState<{
    tab: FilterMode;
    resumed: FilterMode;
    awaitingCounts: boolean;
  }>(() => {
    const resumed = resolveInboxFilter(readInboxFilter(), Date.now());
    const autoAll = countsKnown && resumed === 'unread' && unreadSessions === 0;
    return {
      tab: autoAll ? 'all' : resumed,
      resumed,
      awaitingCounts: !countsKnown && resumed === 'unread',
    };
  });

  if (countsKnown && filterState.awaitingCounts) {
    setFilterState((prev) => ({
      ...prev,
      tab: unreadSessions === 0 ? 'all' : prev.tab,
      awaitingCounts: false,
    }));
  }

  const filter = filterState.tab;

  const setFilter = useCallback((next: FilterMode) => {
    setFilterState((prev) => ({ ...prev, tab: next, awaitingCounts: false }));
    // Persist the user's explicit choice immediately; keep leftAt (stamped on leave).
    writeInboxFilter(next, readInboxFilter().leftAt);
  }, []);

  // Re-entering /inbox while already mounted: redo entry resolution without overwriting
  // the stored tab when auto-opening All on zero unread.
  const entryKeyRef = useRef(location.key);
  const latestCountsRef = useLatestRef({ countsKnown, unreadSessions });
  useEffect(() => {
    if (entryKeyRef.current === location.key) return;
    entryKeyRef.current = location.key;
    const resumed = resolveInboxFilter(readInboxFilter(), Date.now());
    const { countsKnown: known, unreadSessions: count } = latestCountsRef.current;
    const autoAll = known && resumed === 'unread' && count === 0;
    setFilterState({
      tab: autoAll ? 'all' : resumed,
      resumed,
      awaitingCounts: !known && resumed === 'unread',
    });
    if (readInboxFilter().tab !== resumed || readInboxFilter().leftAt !== 0) {
      writeInboxFilter(resumed, 0);
    }
  }, [location.key, latestCountsRef]);

  // Stamp leave time so the next entry can measure absence; revert after an hour away.
  const initialResumedRef = useRef(filterState.resumed);
  useEffect(() => {
    const resumed = initialResumedRef.current;
    // Align storage with the resolved tab (never writing an auto-opened 'all').
    if (readInboxFilter().tab !== resumed || readInboxFilter().leftAt !== 0) {
      writeInboxFilter(resumed, 0);
    }
    const markLeft = () => writeInboxFilter(readInboxFilter().tab, Date.now());
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') {
        markLeft();
      } else if (document.visibilityState === 'visible') {
        const { tab, leftAt } = readInboxFilter();
        if (leftAt === 0) return;
        if (Date.now() - leftAt > INBOX_REVERT_AFTER_MS) {
          const { countsKnown: known, unreadSessions: count } = latestCountsRef.current;
          setFilterState({
            tab: known && count === 0 ? 'all' : 'unread',
            resumed: 'unread',
            awaitingCounts: !known,
          });
          writeInboxFilter('unread', 0);
        } else {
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
  }, [latestCountsRef]);

  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const visible = useMemo(() => {
    if (filter === 'all') return inboxSessions;
    return inboxSessions.filter((s) => (unreadBySession[s.session_id] ?? 0) > 0);
  }, [filter, inboxSessions, unreadBySession]);

  const capturePosition = useInboxScrollRestoration(listRef, location.key, filter, visible);

  const unsavedChanges = useContext(UnsavedChangesContext);
  const openSession = useCallback((s: InboxSession) => {
    const authorization = unsavedChanges ? unsavedChanges.authorizeRouteAction() : { runNavigation: (go: () => void) => go() };
    if (!authorization) return;
    capturePosition();
    authorization.runNavigation(() => navigate(`/chat/${encodeURIComponent(s.session_id)}`));
  }, [capturePosition, navigate, unsavedChanges]);

  const unreadBySessionRef = useLatestRef(unreadBySession);
  const onMarkAllRead = useCallback(() => {
    if (markAllRead) {
      markAllRead();
      return;
    }
    // Fallback for test fixtures that provide WorkbenchInboxContext directly without WorkbenchInboxProvider.
    const ids = Object.entries(unreadBySessionRef.current)
      .filter(([, n]) => (n || 0) > 0)
      .map(([id]) => id);
    for (const id of ids) void markRead(id);
  }, [markAllRead, markRead, unreadBySessionRef]);

  const onMarkSingleRead = useCallback((sessionId: string) => {
    void markRead(sessionId);
  }, [markRead]);

  const onRetry = useCallback(() => {
    void refresh();
  }, [refresh]);

  const minute = useMinute();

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

  const flipIds = useMemo(() => [
    ...visible.map((row) => row.session_id),
  ], [visible]);

  const showSkeleton = inboxSessions.length === 0 && feedStatus === 'pending';
  const showFailed = inboxSessions.length === 0 && feedStatus === 'failed';
  const rowsHandover = useSkeletonHandover(showSkeleton);
  const showEmpty = !showSkeleton && !showFailed && visible.length === 0 && !hasMore;

  return (
    <div
      ref={listRef}
      className="mx-auto flex w-full max-w-2xl flex-col gap-4 pb-2 sm:gap-6 md:pt-2"
    >
      {/* Desktop header: title and counts, without Refresh (live feed + reconnect catch-up). */}
      <div className="hidden flex-wrap items-center gap-4 md:flex">
        <div className="flex size-12 shrink-0 items-center justify-center rounded-2xl border border-mint/30 bg-mint/[0.08] text-mint-ink shadow-decor-md-mint">
          <Inbox className="size-5" />
        </div>
        <div className="flex flex-1 flex-col">
          <h1 className="text-2xl font-bold text-foreground">{t('workbench.inbox.title')}</h1>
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
      </div>

      {/* Mobile search bar */}
      <Button
        type="button"
        variant="ghost"
        data-inbox-control=""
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

      <div className="flex flex-col gap-1.5">
        <InboxControlsRow
          filter={filter}
          unreadSessions={unreadSessions}
          totalUnread={totalUnread}
          canChat={capabilities.can_chat}
          onFilter={setFilter}
          onMarkAllRead={onMarkAllRead}
        />

        {showSkeleton ? (
          <div className={PANEL_CLASS}>
            <div className="px-2 py-2">
              <TopicRowsSkeleton rows={8} />
            </div>
          </div>
        ) : showFailed ? (
          <div
            role="alert"
            className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:py-16"
          >
            <div className="text-[13px] text-muted">{t('workbench.inbox.loadError')}</div>
            <Button type="button" variant="outline" size="sm" onClick={onRetry} disabled={loading}>
              <RefreshCw className="size-3.5" />
              {t('common.retry')}
            </Button>
          </div>
        ) : showEmpty ? (
          <p data-inbox-empty="" className="px-4 py-16 text-center text-scope-lead text-muted">
            {filter === 'unread' ? t('workbench.inbox.allClearTitle') : t('workbench.inbox.emptyTitle')}
          </p>
        ) : (
          <div className="flex flex-col gap-3">
            {visible.length === 0 ? (
              <div className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-[12.5px] text-muted">
                {t('workbench.inbox.moreUnreadBeyond')}
              </div>
            ) : (
              <div className={PANEL_CLASS}>
                <FlipList ids={flipIds} group={filter} className={clsx('flex flex-col gap-0.5 px-2 py-2', rowsHandover)}>
                  {visible.map((session) => {
                    const bot = botForSession(session.session_id);
                    return (
                      <InboxRow
                        key={session.session_id}
                        session={session}
                        unread={unreadOf(session)}
                        quiet={hasBots && !isCategoryLoud(preferences, inboxCategory(session.session_id, roster.sessionIds))}
                        bot={bot}
                        botLabel={bot ? botName(bot) : ''}
                        canMark={capabilities.can_chat}
                        finePointer={finePointer}
                        minute={minute}
                        t={t}
                        onOpen={openSession}
                        onMarkRead={onMarkSingleRead}
                      />
                    );
                  })}
                </FlipList>
              </div>
            )}

            {hasMore && loadingMore && (
              <div data-flip-id="more" className={PANEL_CLASS}>
                <div className="px-2 py-2">
                  <TopicRowsSkeleton rows={2} />
                </div>
              </div>
            )}
            {hasMore && !loadingMore && (
              <button
                type="button"
                onClick={onLoadMore}
                className="flex items-center justify-center gap-1.5 self-center rounded-md border border-edge bg-field px-4 py-2 text-[12px] font-medium text-foreground transition hover:bg-field-hover active:bg-field-hover"
              >
                {t('workbench.inbox.loadMore')}
              </button>
            )}
          </div>
        )}
      </div>
    </div>
  );
};
