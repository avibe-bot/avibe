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
import { selectNothingWhileHeld } from '../../lib/fingerHold';
import { ArchiveUnavailableNotice } from './ArchiveUnavailableNotice';
import { inboxCategory, isCategoryLoud } from '../../lib/notificationPreferences';
import type { InboxFirstLetter, InboxSession } from '../../context/ApiContext';
import { formatInboxTabCount } from '../../lib/conversationRowSummary';
import { firstLetterFlipId, firstLetterHref, mergeInboxByTime } from '../../lib/inboxFirstLetter';
import { FirstLetterRow } from './FirstLetterRow';
import { InboxRow } from './InboxRow';
import { TopicRowsSkeleton } from './topics/TopicRowsSkeleton';
import { usePendingVaultRequestsList } from '../../context/PendingVaultRequestsContext';
import { livePendingDeviceRequests, usePendingDeviceRequestsList } from '../../context/PendingDeviceRequestsContext';
import { liveVaultRequests } from '../../lib/vaultPendingRequests';
import { VaultPendingRequests } from '../ui/vault-pending-requests';
import { useFinePointer } from '../../lib/useFinePointer';
import { useMinute } from '../../lib/useMinute';
import { useLatestRef } from '../../lib/useLatestRef';
import { UnsavedChangesContext } from '../../context/unsavedChangesContext';
import { Button } from '../ui/button';
import { NotificationMenu } from './NotificationMenu';
import { useNotificationMode } from './useNotificationMode';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { Presence } from '../ui/presence';
import { bringTodoIntoSight, useInboxScrollRestoration } from './useInboxScrollRestoration';
import { TodoTab, TodoWaitingList } from './todo/TodoTab';
import { useTodos } from './todo/TodosContext';
import { listedTodoCount, listedWaitingTodos } from './todo/todoStore';
import { useChatPrefetch } from './useChatPrefetch';
import { Skeleton } from '../ui/skeleton';
import { useSkeletonHandover } from '../ui/skeleton-handover';

const EMPTY_FIRST_LETTERS: InboxFirstLetter[] = [];
import { FlipList } from '../ui/flip-list';
import {
  inboxTabOf,
  keepInboxTab,
  todoShown,
  todoToShow,
  type InboxFilter as FilterMode,
} from '../../lib/inboxFilterMemory';

const EMPTY_VAULT_REQUESTS: ReturnType<typeof liveVaultRequests> = [];
const EMPTY_DEVICE_REQUESTS: ReturnType<typeof livePendingDeviceRequests> = [];
const PANEL_CLASS = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
const BASE_FILTER_TABS = ['unread', 'all'] as const;
const MANAGER_FILTER_TABS = ['unread', 'all', 'todo'] as const;
/** Grace window (ms) after lifting a finger/pointer for its click to land on the original row
 *  before swapping away when no click follows (for example a swipe commit or scroll). */
const POST_LIFT_CLICK_GRACE_MS = 180;
/** Window (ms) after a non-click deferred swap to swallow any late synthetic click from that
 *  same touch lift so it cannot activate a newly mounted unread row underneath. */
const STRAY_CLICK_GUARD_MS = 350;

/** Keeps the Unread-tab waiting to-do block mounted while a finger/pointer is pressing the
 *  screen or pulling a row, so arriving unread messages wait until release and the release
 *  always counts on the original row rather than clicking a newly mounted unread row. */
function useHoldWhilePointerActive(canShowWaiting: boolean, unreadCaughtUp: boolean): boolean {
  const [pointerHeld, setPointerHeld] = useState(false);
  const unreadCaughtUpRef = useLatestRef(unreadCaughtUp);
  const strayClickAbortRef = useRef<AbortController | null>(null);

  if (!canShowWaiting && pointerHeld) {
    setPointerHeld(false);
  }
  const showingWaiting = canShowWaiting && (unreadCaughtUp || pointerHeld);

  useEffect(() => () => {
    strayClickAbortRef.current?.abort();
    strayClickAbortRef.current = null;
  }, []);

  useEffect(() => {
    if (!showingWaiting) return;

    const activePointers = new Set<number>();
    let touchDown = false;
    let awaitingPostLiftClick = false;
    let releaseTimer: number | null = null;

    const clearReleaseTimer = () => {
      if (releaseTimer !== null) {
        window.clearTimeout(releaseTimer);
        releaseTimer = null;
      }
    };

    const armStrayClickGuard = () => {
      strayClickAbortRef.current?.abort();
      const guard = new AbortController();
      strayClickAbortRef.current = guard;
      const timer = window.setTimeout(() => {
        guard.abort();
        if (strayClickAbortRef.current === guard) strayClickAbortRef.current = null;
      }, STRAY_CLICK_GUARD_MS);
      guard.signal.addEventListener('abort', () => window.clearTimeout(timer), { once: true });
      window.addEventListener(
        'click',
        (event) => {
          if (event.detail === 0) return;
          event.preventDefault();
          event.stopImmediatePropagation();
          guard.abort();
          if (strayClickAbortRef.current === guard) strayClickAbortRef.current = null;
        },
        { capture: true, signal: guard.signal },
      );
      window.addEventListener(
        'pointerdown',
        () => {
          guard.abort();
          if (strayClickAbortRef.current === guard) strayClickAbortRef.current = null;
        },
        { capture: true, passive: true, signal: guard.signal },
      );
    };

    const finishRelease = (seenClick: boolean) => {
      clearReleaseTimer();
      awaitingPostLiftClick = false;
      if (!seenClick && !unreadCaughtUpRef.current) {
        armStrayClickGuard();
      }
      setPointerHeld(false);
    };

    const scheduleRelease = (delayMs: number) => {
      clearReleaseTimer();
      awaitingPostLiftClick = delayMs > 0;
      releaseTimer = window.setTimeout(() => finishRelease(false), delayMs);
    };

    const ac = new AbortController();
    const { signal } = ac;

    window.addEventListener(
      'pointerdown',
      (event) => {
        if (event.pointerType === 'mouse' && event.button !== 0) return;
        activePointers.add(event.pointerId);
        clearReleaseTimer();
        awaitingPostLiftClick = false;
        setPointerHeld(true);
      },
      { capture: true, passive: true, signal },
    );

    window.addEventListener(
      'touchstart',
      (event) => {
        touchDown = event.touches.length > 0;
        if (touchDown) {
          clearReleaseTimer();
          awaitingPostLiftClick = false;
          setPointerHeld(true);
        }
      },
      { capture: true, passive: true, signal },
    );

    window.addEventListener(
      'pointerup',
      (event) => {
        activePointers.delete(event.pointerId);
        // A swipe commit can unmount the touched row on pointerup before touchend fires;
        // the browser dispatches touchend to that detached row so it never reaches window.
        if (event.pointerType === 'touch' && activePointers.size === 0) {
          touchDown = false;
        }
        if (activePointers.size === 0 && !touchDown) {
          scheduleRelease(POST_LIFT_CLICK_GRACE_MS);
        }
      },
      { capture: true, passive: true, signal },
    );

    window.addEventListener(
      'pointercancel',
      (event) => {
        activePointers.delete(event.pointerId);
        if (activePointers.size === 0 && !touchDown) {
          scheduleRelease(0);
        }
      },
      { capture: true, passive: true, signal },
    );

    window.addEventListener(
      'touchend',
      (event) => {
        touchDown = event.touches.length > 0;
        if (activePointers.size === 0 && !touchDown) {
          scheduleRelease(POST_LIFT_CLICK_GRACE_MS);
        }
      },
      { capture: true, passive: true, signal },
    );

    window.addEventListener(
      'touchcancel',
      () => {
        touchDown = false;
        if (activePointers.size === 0) {
          scheduleRelease(0);
        }
      },
      { capture: true, passive: true, signal },
    );

    // Bubble phase on window runs after React's delegated onClick handlers, so the
    // original row's tap/action finishes before we release and swap to the Unread list.
    window.addEventListener(
      'click',
      () => {
        if (awaitingPostLiftClick) {
          finishRelease(true);
        }
      },
      { capture: false, signal },
    );

    window.addEventListener(
      'blur',
      (event) => {
        if (event.target !== event.currentTarget) return;
        activePointers.clear();
        touchDown = false;
        finishRelease(false);
      },
      { capture: true, passive: true, signal },
    );

    document.addEventListener(
      'visibilitychange',
      () => {
        if (document.visibilityState === 'visible') return;
        activePointers.clear();
        touchDown = false;
        finishRelease(false);
      },
      { signal },
    );

    return () => {
      ac.abort();
      clearReleaseTimer();
    };
  }, [showingWaiting, unreadCaughtUpRef]);

  return showingWaiting;
}

const MemoVaultPendingRequests = memo(VaultPendingRequests);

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
    firstLetters: rawFirstLetters,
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
    archiveUnavailable,
    refresh,
    loadMore,
    markRead,
    markUnread,
    markAllRead,
  } = useWorkbenchInbox();
  const firstLetters = rawFirstLetters ?? EMPTY_FIRST_LETTERS;
  const countsKnown = unreadLoaded ?? feedStatus === 'loaded';
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, !loading, unreadBySession);

  // The tab changes when a person taps it, and never otherwise (owner, 2026-12-27): with nothing
  // unread, Unread stays open and says so. A visit opens on Unread, also one that comes to /inbox
  // while it is open; going back to a visit finds its own tab (lib/inboxFilterMemory).
  const entryKey = location.key;
  const [chosen, setChosen] = useState(() => ({ entryKey, tab: inboxTabOf(entryKey, location.state) }));
  const filter = chosen.entryKey === entryKey ? chosen.tab : inboxTabOf(entryKey, location.state);
  const setFilter = useCallback((next: FilterMode) => {
    keepInboxTab(entryKey, next);
    setChosen({ entryKey, tab: next });
  }, [entryKey]);

  const { todos, todosStatus, todosLoadedOnce } = useTodos();
  const showTodoTab = Boolean(capabilities.can_manage_instance) && todosStatus !== 'forbidden';
  const activeFilter: FilterMode = filter === 'todo' && !showTodoTab ? 'unread' : filter;
  // Tab count is shown only once the server has answered (never 0 while unknown).
  const todoCount = todosLoadedOnce ? listedTodoCount(todos) : null;
  const waitingRows = useMemo(() => listedWaitingTodos(todos), [todos]);

  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const visible = useMemo(() => {
    if (activeFilter === 'all') return inboxSessions;
    return inboxSessions.filter((s) => (unreadBySession[s.session_id] ?? 0) > 0);
  }, [activeFilter, inboxSessions, unreadBySession]);

  // Stranger first letters stand in their time order under 「未读」 only, never under 「全部」.
  const visibleLetters = activeFilter === 'unread' ? firstLetters : EMPTY_FIRST_LETTERS;
  const visibleItems = useMemo(
    () => (activeFilter === 'unread' ? mergeInboxByTime(visible, visibleLetters) : visible.map((session) => ({ kind: 'session' as const, session }))),
    [activeFilter, visible, visibleLetters],
  );

  const drawnFrom = useMemo(() => ({ visible, visibleLetters, todos }), [visible, visibleLetters, todos]);
  const capturePosition = useInboxScrollRestoration(listRef, entryKey, activeFilter, drawnFrom);

  // After the shell has put a new page at its top, which it does in the same commit.
  const wanted = activeFilter === 'todo' ? todoToShow(location.state) : null;
  useEffect(() => {
    if (!wanted || !todosLoadedOnce) return undefined;
    const frame = requestAnimationFrame(() => {
      if (bringTodoIntoSight(listRef.current, wanted) || !todos.some((each) => each.id === wanted)) todoShown(location.state);
    });
    return () => cancelAnimationFrame(frame);
  }, [location.state, todos, todosLoadedOnce, wanted]);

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

  const openFirstLetter = useCallback((letter: InboxFirstLetter) => {
    const authorization = unsavedChanges ? unsavedChanges.authorizeRouteAction() : { runNavigation: (go: () => void) => go() };
    if (!authorization) return;
    capturePosition();
    authorization.runNavigation(() => navigate(firstLetterHref(letter.letter), { state: { fromInboxRow: true } }));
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

  const flipIds = useMemo(() => visibleItems.map((item) =>
    item.kind === 'letter' ? firstLetterFlipId(item.letter) : item.session.session_id,
  ), [visibleItems]);

  // Rows from the device's snapshot can stand here before the counts, and the counts before the
  // rows they count: "all caught up" is said only when both have answered and agree.
  // When an unread conversation lies beyond the currently loaded page (`hasMore` is true),
  // keep the list/Load-more view reachable even when `feedStatus` is `failed` (offline paging).
  const nothingKnown = (inboxSessions.length === 0 && firstLetters.length === 0)
    || (activeFilter === 'unread' && visibleItems.length === 0 && !hasMore && (!countsKnown || unreadSessions > 0));
  const showSkeleton = nothingKnown && feedStatus === 'pending';
  const showFailed = nothingKnown && feedStatus === 'failed';
  const rowsHandover = useSkeletonHandover(showSkeleton);
  const showEmpty = !showSkeleton && !showFailed && visibleItems.length === 0 && !hasMore;

  // When Unread is caught up and waiting to-dos exist, show them right here. As soon as new
  // unread arrives, switch back to the normal Unread list — deferring only while a finger/pointer
  // is actively pressing the screen or pulling a row so the release counts on that original row
  // and never clicks the newly mounted unread row.
  const canShowWaiting = activeFilter === 'unread'
    && showTodoTab
    && todosLoadedOnce
    && waitingRows.length > 0;
  const unreadCaughtUp = activeFilter === 'unread'
    && showEmpty
    && unreadSessions === 0
    && totalUnread === 0;
  const showWaitingUnderUnread = useHoldWhilePointerActive(canShowWaiting, unreadCaughtUp);
  const focusInsideWaitingRef = useRef(false);
  useLayoutEffect(() => {
    if (showWaitingUnderUnread || !focusInsideWaitingRef.current) return;
    focusInsideWaitingRef.current = false;
    if (document.activeElement && document.activeElement !== document.body) return;
    listRef.current?.querySelector<HTMLElement>('[data-inbox-filter="unread"]')?.focus();
  }, [showWaitingUnderUnread]);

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

      {/* A finger held anywhere on the lists selects nothing: iOS would take the text beside a row that is
          not selectable itself. Here for all of them, so no row has to remember it. */}
      <div className="flex flex-col gap-1.5" onPointerDown={selectNothingWhileHeld}>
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
          <TodoTab finePointer={finePointer} onLeave={capturePosition} />
        ) : showWaitingUnderUnread ? (
          <section
            data-inbox-unread-waiting=""
            className="flex flex-col"
            onFocus={() => { focusInsideWaitingRef.current = true; }}
            onBlur={(event) => {
              const next = event.relatedTarget as Node | null;
              if (next && !event.currentTarget.contains(next)) {
                focusInsideWaitingRef.current = false;
              }
            }}
          >
            <ArchiveUnavailableNotice summary={archiveUnavailable} className="mb-2" />
            <p data-inbox-empty="" className="px-4 pt-6 pb-3 text-center text-scope-lead leading-5 text-muted">
              {t('todo.unreadWaiting')}
            </p>
            <TodoWaitingList finePointer={finePointer} onLeave={capturePosition} />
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
          <div className="flex flex-col gap-3">
            <ArchiveUnavailableNotice summary={archiveUnavailable} />
            <p data-inbox-empty="" className="px-4 py-16 text-center text-scope-lead text-muted">
              {activeFilter === 'unread' ? t('workbench.inbox.allClearTitle') : t('workbench.inbox.emptyTitle')}
            </p>
          </div>
        ) : (
          <div className="flex flex-col gap-3">
            <ArchiveUnavailableNotice summary={archiveUnavailable} />
            {visibleItems.length === 0 ? (
              <div className="rounded-xl border border-dashed border-border bg-surface px-4 py-6 text-center text-[12.5px] text-muted">
                {t('workbench.inbox.moreUnreadBeyond')}
              </div>
            ) : (
              <div className={PANEL_CLASS}>
                <FlipList ids={flipIds} group={activeFilter} className={clsx('flex flex-col gap-0.5 px-2 py-2', rowsHandover)}>
                  {visibleItems.map((item) => {
                    if (item.kind === 'letter') {
                      return (
                        <FirstLetterRow
                          key={firstLetterFlipId(item.letter)}
                          letter={item.letter}
                          surface="page"
                          minute={minute}
                          t={t}
                          onOpen={openFirstLetter}
                        />
                      );
                    }
                    const session = item.session;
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
