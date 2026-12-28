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
  type MouseEvent as ReactMouseEvent,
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
import { InboxRow } from './InboxRow';
import { TopicRowsSkeleton } from './topics/TopicRowsSkeleton';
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
import { TodoTab, TodoWaitingList } from './todo/TodoTab';
import { useTodos } from './todo/TodosContext';
import { listedTodoCount, waitingTodos } from './todo/todoStore';
import { useChatPrefetch } from './useChatPrefetch';
import { Skeleton } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FlipList } from '../ui/flip-list';
import {
  readInboxFilter,
  writeInboxFilter,
  type InboxFilter as FilterMode,
} from '../../lib/inboxFilterMemory';

const EMPTY_VAULT_REQUESTS: ReturnType<typeof liveVaultRequests> = [];
const EMPTY_DEVICE_REQUESTS: ReturnType<typeof livePendingDeviceRequests> = [];
const PANEL_CLASS = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
const BASE_FILTER_TABS = ['unread', 'all'] as const;
const MANAGER_FILTER_TABS = ['unread', 'all', 'todo'] as const;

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
  todoCount,
  showTodoTab,
  totalUnread,
  canChat,
  onFilter,
  onMarkAllRead,
}: {
  filter: FilterMode;
  unreadSessions: number;
  todoCount: number | null;
  showTodoTab: boolean;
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
  const markAllProbeRef = useRef<HTMLSpanElement>(null);
  const tabRefs = useRef<Array<HTMLButtonElement | null>>([]);
  const [roomy, setRoomy] = useState(true);
  const [compactMarkAll, setCompactMarkAll] = useState(false);
  const unreadLabel = t('workbench.inbox.filterUnread');
  const allLabel = t('workbench.inbox.filterAll');
  const todoLabel = t('todo.tab');
  const markAllLabel = t('workbench.inbox.markAllRead');
  const showMarkAll = canChat && totalUnread > 0 && filter !== 'todo';
  const canCompactMarkAll = showMarkAll && showTodoTab;
  // Keep compact width while Presence fades the button out so it never widens mid-exit.
  const isCompactMarkAll = showTodoTab && compactMarkAll;
  const labels: Record<FilterMode, string> = { unread: unreadLabel, all: allLabel, todo: todoLabel };
  const tabs: readonly FilterMode[] = showTodoTab ? MANAGER_FILTER_TABS : BASE_FILTER_TABS;

  useLayoutEffect(() => {
    if (mode === 'all' && !canCompactMarkAll) return undefined;
    const whole = rowRef.current;
    const words = leftRef.current;
    const acts = rightRef.current;
    const bellWord = probeRef.current;
    const markAllProbe = markAllProbeRef.current;
    if (!whole || !words || !acts || !bellWord || !markAllProbe) return undefined;
    const measure = () => {
      const style = getComputedStyle(whole);
      const room = whole.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      if (room <= 0) return;
      const bellBare = 32;
      const rightGap = showMarkAll ? 6 : 0;
      const markAllFull = showMarkAll ? markAllProbe.offsetWidth : 0;
      const fitsMarkAllWord = !canCompactMarkAll
        || (words.offsetWidth + 12 + markAllFull + rightGap + bellBare <= room);
      if (showMarkAll) setCompactMarkAll(!fitsMarkAllWord);
      if (mode !== 'all') {
        const markAllWidth = showMarkAll ? (fitsMarkAllWord ? markAllFull : 32) : 0;
        setRoomy(words.offsetWidth + 20 + markAllWidth + rightGap + bellBare + bellWord.offsetWidth + 6 <= room);
      }
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(measure);
    for (const each of [whole, words, acts]) observer.observe(each);
    return () => observer.disconnect();
  }, [mode, showMarkAll, canCompactMarkAll, totalUnread, unreadSessions, todoCount, showTodoTab, unreadLabel, allLabel, todoLabel, markAllLabel]);

  const handleTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    let nextIndex: number | null = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
      nextIndex = (index + 1) % tabs.length;
    } else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') {
      nextIndex = (index - 1 + tabs.length) % tabs.length;
    } else if (event.key === 'Home') {
      nextIndex = 0;
    } else if (event.key === 'End') {
      nextIndex = tabs.length - 1;
    }
    if (nextIndex === null) return;
    event.preventDefault();
    const nextTab = tabs[nextIndex];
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
        {tabs.map((id, index) => {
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
              {id === 'todo' && todoCount !== null && todoCount > 0 ? (
                <span data-todo-count="" className="text-scope-body font-medium tabular-nums text-muted">
                  {formatInboxTabCount(todoCount)}
                </span>
              ) : null}
            </button>
          );
        })}
      </div>
      <span className="min-w-3 flex-1" />
      <div ref={rightRef} className="flex shrink-0 items-center gap-1.5">
        <Presence show={showMarkAll} kind="fade">
          {() => (
            <button
              type="button"
              data-inbox-control=""
              data-inbox-markall=""
              data-compact={isCompactMarkAll ? 'true' : undefined}
              aria-label={markAllLabel}
              title={isCompactMarkAll ? markAllLabel : undefined}
              onClick={onMarkAllRead}
              className={clsx(
                'press inline-flex h-8 shrink-0 items-center justify-center whitespace-nowrap rounded-md bg-field text-[12px] font-semibold text-foreground transition hover:bg-field-hover active:bg-field-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                isCompactMarkAll ? 'w-8' : 'gap-1.5 px-2.5',
              )}
            >
              <CheckCheck className="size-3.5 shrink-0" aria-hidden="true" />
              {isCompactMarkAll ? null : markAllLabel}
            </button>
          )}
        </Presence>
        <InboxBellPopover word={roomy} />
      </div>
      {/* Optional action labels, measured out of sight without moving the visible row. */}
      <span
        ref={probeRef}
        aria-hidden="true"
        className="pointer-events-none invisible absolute left-0 top-0 whitespace-nowrap text-[12px] font-medium"
      >
        {mode === 'all' ? '' : t(`workbench.notifications.mode.${mode}`)}
      </span>
      <span
        ref={markAllProbeRef}
        aria-hidden="true"
        className="pointer-events-none invisible absolute left-0 top-0 inline-flex h-8 items-center gap-1.5 whitespace-nowrap px-2.5 text-[12px] font-semibold"
      >
        <CheckCheck className="size-3.5 shrink-0" aria-hidden="true" />
        {markAllLabel}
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
    categoryBySession,
    markedUnread,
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
    markUnread,
    markAllRead,
  } = useWorkbenchInbox();
  const countsKnown = unreadLoaded ?? feedStatus === 'loaded';
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, !loading);

  // The tab changes when a person taps it, and never otherwise (owner, 2026-12-27): with nothing
  // unread, Unread stays open and says so.
  const [filter, setFilterState] = useState<FilterMode>(readInboxFilter);
  const [pinnedWaitingVisitKey, setPinnedWaitingVisitKey] = useState<string | null>(null);
  const focusUnreadAfterSwitchRef = useRef(false);
  const setFilter = useCallback((next: FilterMode) => {
    setFilterState(next);
    writeInboxFilter(next);
    // Tapping Unread while already on Unread with held new messages releases the pin to show them.
    if (next === 'unread') setPinnedWaitingVisitKey(null);
  }, []);

  // Coming to /inbox while it is already open reads the tab again: the sidebar's list asks for
  // Unread that way when a person presses its note about unread conversations further down.
  const entryKeyRef = useRef(location.key);
  useEffect(() => {
    if (entryKeyRef.current === location.key) return;
    entryKeyRef.current = location.key;
    setFilterState(readInboxFilter());
  }, [location.key]);

  const { todos, todosStatus, todosLoadedOnce, todosRefreshFailed } = useTodos();
  const showTodoTab = Boolean(capabilities.can_manage_instance) && todosStatus !== 'forbidden';
  const activeFilter: FilterMode = filter === 'todo' && !showTodoTab ? 'unread' : filter;
  // Tab count is shown only once the server has answered (never 0 while unknown).
  const todoCount = todosLoadedOnce ? listedTodoCount(todos) : null;
  const waitingRows = useMemo(() => waitingTodos(todos), [todos]);

  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const visible = useMemo(() => {
    if (activeFilter === 'all') return inboxSessions;
    return inboxSessions.filter((s) => (unreadBySession[s.session_id] ?? 0) > 0);
  }, [activeFilter, inboxSessions, unreadBySession]);

  const capturePosition = useInboxScrollRestoration(listRef, location.key, activeFilter, visible);

  const leavingRef = useRef<{ id: string; next: string[] } | null>(null);
  const onListClickCapture = (event: ReactMouseEvent<HTMLDivElement>) => {
    leavingRef.current = null;
    if (activeFilter !== 'unread' || event.detail !== 0) return;
    const row = (event.target as Element | null)?.closest('[data-inbox-mark]')?.closest<HTMLElement>('[data-flip-id]:not([data-flip-ghost])');
    const id = row?.dataset.flipId;
    if (!row || !id || !row.contains(document.activeElement)) return;
    const idx = visible.findIndex((s) => s.session_id === id);
    if (idx !== -1) {
      leavingRef.current = {
        id,
        next: [...visible.slice(idx + 1), ...visible.slice(0, idx).reverse()].map((s) => s.session_id),
      };
    }
  };
  useLayoutEffect(() => {
    const leaving = leavingRef.current;
    if (!leaving) return;
    if (activeFilter !== 'unread') { leavingRef.current = null; return; }
    if (visible.some((s) => s.session_id === leaving.id)) return;
    leavingRef.current = null;
    if (document.activeElement && document.activeElement !== document.body) return;
    const root = listRef.current;
    if (!root) return;
    const byId = new Map(
      Array.from(root.querySelectorAll<HTMLElement>('[data-inbox-session-id]:not([data-flip-ghost] *)'))
        .map((el) => [el.dataset.inboxSessionId, el]),
    );
    const nextId = leaving.next.find((id) => byId.has(id));
    const target = (nextId ? byId.get(nextId)?.querySelector<HTMLElement>('a[href]') : null)
      ?? root.querySelector<HTMLElement>('[data-inbox-filter="unread"]');
    target?.focus();
  }, [visible, activeFilter]);

  const unsavedChanges = useContext(UnsavedChangesContext);
  const openSession = useCallback((s: InboxSession) => {
    const authorization = unsavedChanges ? unsavedChanges.authorizeRouteAction() : { runNavigation: (go: () => void) => go() };
    if (!authorization) return;
    capturePosition();
    authorization.runNavigation(() => navigate(`/chat/${encodeURIComponent(s.session_id)}`));
  }, [capturePosition, navigate, unsavedChanges]);

  const onMarkAllRead = useCallback(() => {
    markAllRead();
  }, [markAllRead]);

  const onMarkSingleRead = useCallback((sessionId: string) => {
    void markRead(sessionId);
  }, [markRead]);

  const onMarkSingleUnread = useCallback((sessionId: string) => {
    void markUnread?.(sessionId);
  }, [markUnread]);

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
    if (!nextCursor || activeFilter === 'all') return false;
    for (const [id, n] of Object.entries(unreadBySession)) {
      if (n > 0 && !loadedSessionIds.has(id)) return true;
    }
    return false;
  }, [activeFilter, loadedSessionIds, nextCursor, unreadBySession]);
  const hasMore = !!nextCursor && (activeFilter === 'all' || unreadNotLoaded);
  const onLoadMore = useCallback(() => {
    void loadMore(activeFilter === 'unread' ? 'unread' : 'any');
  }, [activeFilter, loadMore]);

  const flipIds = useMemo(() => [
    ...visible.map((row) => row.session_id),
  ], [visible]);

  // Rows from the device's snapshot can stand here before the counts, and the counts before the
  // rows they count: "all caught up" is said only when both have answered and agree.
  const nothingKnown = inboxSessions.length === 0
    || (activeFilter === 'unread' && visible.length === 0 && (!countsKnown || unreadSessions > 0));
  const showSkeleton = nothingKnown && feedStatus === 'pending';
  const showFailed = nothingKnown && feedStatus === 'failed';
  const rowsHandover = useSkeletonHandover(showSkeleton);
  const showEmpty = !showSkeleton && !showFailed && visible.length === 0 && !hasMore;

  // When Unread is caught up and waiting to-dos exist, show them right here. Latch per
  // (location.key, activeFilter) so newly arriving unread messages NEVER push the waiting rows
  // down under the reader's finger: instead, swap the single header line in place to a clickable
  // "N new messages" button (same line height, 0px shift) while updating the tab badge.
  // Clicking that line or leaving the tab/page switches to the normal Unread card list.
  // Once the block stands on this visit, a later refresh failure keeps the existing rows visible.
  const canStartWaitingUnderUnread = showTodoTab
    && todosLoadedOnce
    && todosStatus === 'loaded'
    && !todosRefreshFailed
    && waitingRows.length > 0;
  const unreadVisitKey = `${location.key}:${activeFilter}`;
  const unreadCaughtUp = activeFilter === 'unread'
    && showEmpty
    && unreadSessions === 0
    && totalUnread === 0;
  if (
    (activeFilter !== 'unread' || (!unreadCaughtUp && waitingRows.length === 0))
    && pinnedWaitingVisitKey !== null
  ) {
    setPinnedWaitingVisitKey(null);
  } else if (unreadCaughtUp && canStartWaitingUnderUnread && pinnedWaitingVisitKey !== unreadVisitKey) {
    setPinnedWaitingVisitKey(unreadVisitKey);
  }
  const isPinnedWaiting = activeFilter === 'unread' && pinnedWaitingVisitKey === unreadVisitKey;
  const showWaitingUnderUnread = activeFilter === 'unread'
    && showTodoTab
    && waitingRows.length > 0
    && (isPinnedWaiting || (unreadCaughtUp && canStartWaitingUnderUnread));
  // Count actual unread messages (totalUnread), falling back to conversations/visible if marked unread.
  const heldUnreadCount = showWaitingUnderUnread ? Math.max(totalUnread, unreadSessions, visible.length) : 0;
  const onShowArrivedUnread = useCallback((event: ReactMouseEvent<HTMLButtonElement>) => {
    focusUnreadAfterSwitchRef.current = event.detail === 0;
    setPinnedWaitingVisitKey(null);
  }, []);

  useLayoutEffect(() => {
    if (!focusUnreadAfterSwitchRef.current || showWaitingUnderUnread) return;
    focusUnreadAfterSwitchRef.current = false;
    const root = listRef.current;
    if (!root) return;
    const firstRowLink = root.querySelector<HTMLElement>('[data-inbox-session-id]:not([data-flip-ghost] *) a[href]');
    const target = firstRowLink ?? root.querySelector<HTMLElement>('[data-inbox-filter="unread"]');
    target?.focus();
  }, [showWaitingUnderUnread, visible]);

  return (
    <div
      ref={listRef}
      onClickCapture={onListClickCapture}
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
          filter={activeFilter}
          unreadSessions={unreadSessions}
          todoCount={todoCount}
          showTodoTab={showTodoTab}
          totalUnread={showWaitingUnderUnread ? 0 : totalUnread}
          canChat={capabilities.can_chat}
          onFilter={setFilter}
          onMarkAllRead={onMarkAllRead}
        />

        {activeFilter === 'todo' ? (
          <TodoTab finePointer={finePointer} />
        ) : showWaitingUnderUnread ? (
          <section data-inbox-unread-waiting="" className="flex flex-col">
            <p data-inbox-empty="" className="px-4 pt-6 pb-3 text-center text-scope-lead leading-5 text-muted">
              {heldUnreadCount > 0 ? (
                <button
                  type="button"
                  data-inbox-unread-arrived=""
                  onClick={onShowArrivedUnread}
                  className="relative inline cursor-pointer rounded-sm border-0 bg-transparent p-0 align-baseline text-scope-lead leading-5 font-medium text-mint-ink tabular-nums underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring after:absolute after:-inset-x-4 after:-top-3 after:-bottom-2.5 after:content-['']"
                >
                  {t('todo.unreadNewArrived', { count: heldUnreadCount })}
                </button>
              ) : (
                t('todo.unreadWaiting')
              )}
            </p>
            <TodoWaitingList finePointer={finePointer} />
          </section>
        ) : showSkeleton ? (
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
            {activeFilter === 'unread' ? t('workbench.inbox.allClearTitle') : t('workbench.inbox.emptyTitle')}
          </p>
        ) : (
          <div className="flex flex-col gap-3">
            {visible.length === 0 ? (
              <div className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-[12.5px] text-muted">
                {t('workbench.inbox.moreUnreadBeyond')}
              </div>
            ) : (
              <div className={PANEL_CLASS}>
                <FlipList ids={flipIds} group={activeFilter} className={clsx('flex flex-col gap-0.5 px-2 py-2', rowsHandover)}>
                  {visible.map((session) => {
                    const bot = botForSession(session.session_id);
                    const category = session.category ?? inboxCategory(session.session_id, roster.sessionIds, categoryBySession);
                    return (
                      <InboxRow
                        key={session.session_id}
                        session={session}
                        unread={unreadOf(session)}
                        markedUnread={markedUnread?.has(session.session_id) ?? false}
                        quiet={hasBots && !isCategoryLoud(preferences, category)}
                        bot={bot}
                        botLabel={bot ? botName(bot) : ''}
                        canMark={capabilities.can_chat}
                        finePointer={finePointer}
                        minute={minute}
                        t={t}
                        onOpen={openSession}
                        onMarkRead={onMarkSingleRead}
                        onMarkUnread={markUnread ? onMarkSingleUnread : undefined}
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
