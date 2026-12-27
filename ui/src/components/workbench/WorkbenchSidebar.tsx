import { useAppLaunch } from '../../apps/useAppLaunch';
import { isValidElement, memo, useCallback, useEffect, useMemo, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, NavLink, useLocation, useNavigate } from 'react-router-dom';
import {
  Archive,
  ChevronDown,
  CodeXml,
  Ellipsis,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  Inbox,
  Loader2,
  MessageSquare,
  Pencil,
  Plus,
  Search,
  Settings2,
} from 'lucide-react';
import clsx from 'clsx';
import type { LucideIcon } from 'lucide-react';

import { visibleAbilityEntries } from '../../lib/abilityEntries';
import { isSettingsEntryPath, useSettingsOverlayOrigin } from '../../lib/settingsOverlay';
import { useSidebarSectionOpen } from '../../lib/sidebarSectionsMemory';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';
import { useLatestRef } from '../../lib/useLatestRef';

import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { usePendingVaultRequestsList } from '../../context/PendingVaultRequestsContext';
import { usePendingDeviceRequestsList } from '../../context/PendingDeviceRequestsContext';
import { useWorkbenchProjectsActions, useWorkbenchProjectsTree, type ProjectSessionsState } from '../../context/WorkbenchProjectsContext';
import { UNSCOPED_SESSIONS_KEY } from '../../lib/unscopedSessionsKey';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { useUnsavedChangesActionGuard } from '../../context/useUnsavedChangesActionGuard';
import type { InboxSession, WorkbenchProject, WorkbenchSession } from '../../context/ApiContext';
import { SessionPinAction } from './SessionPinAction';
import {
  SESSION_ROW_INDENT_CLASS,
  SESSION_ROW_MENU_POSITION_CLASS,
  SESSION_STATUS_DOT_MOTION_CLASS,
} from './sessionRowLayout';
import { SessionActionMenuContent, SessionActionsTrigger } from './sessionActions';
import { isSessionReadOnly } from './sessionArchived';
import { useSessionActions } from './useSessionActions';
import { useIncrementalList } from './useIncrementalList';
import { canCreateLocalProject } from '../../lib/sessionInfo';
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '../ui/popover';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { lazyPage } from '../../lib/lazyPage';
import { LazyDialog } from '../ui/lazy-dialog';
import { LazyNewProjectDialog } from './LazyNewProjectDialog';

/** Start fetching the new-project dialog ahead of the press that opens it. */
const preloadNewProjectDialog = () => { void LazyNewProjectDialog.preload().catch(() => {}); };
import { ArchivedChatsRow } from './ArchivedChatsRow';
const LazyProjectSettingsDialog = lazyPage(() =>
  import('./ProjectSettingsDialog').then((module) => module.ProjectSettingsDialog),
);
const LazyProjectAgentsMdDialog = lazyPage(() =>
  import('./ProjectAgentsMdDialog').then((module) => module.ProjectAgentsMdDialog),
);
/** Start fetching the project dialogs ahead of the menu press that opens them. */
const preloadProjectDialogs = () => {
  void LazyProjectSettingsDialog.preload().catch(() => {});
  void LazyProjectAgentsMdDialog.preload().catch(() => {});
};
import { SortableProjectList, type ProjectDragHandle } from './SortableProjectList';
import { BotStrip } from './bots/BotStrip';
import { InboxHoverPopover } from './InboxHoverPopover';
import { useChatPrefetch } from './useChatPrefetch';
import { SidebarProjectRowsSkeleton, SidebarSessionRowsSkeleton } from './listSkeletons';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FlipList } from '../ui/flip-list';
import { Presence } from '../ui/presence';
import { useTopicListEnabled } from '../../lib/topicList/useTopicListEnabled';
import { SidebarTopics } from './topics/SidebarTopics';
import { treeMotion } from './treeMotion';
import logoImg from '../../assets/logo.png';

// One capability row, in the approved compact treatment: a 13px medium label
// behind a 16px icon on a rounded-lg row, with mint reserved for the selected
// state. The mint and foreground opacities are the approved reference's own and
// already follow the theme; they are not interchangeable with the nav tokens.
const SidebarNavRow: React.FC<{
  to: string;
  active: boolean;
  icon: LucideIcon;
  label: string;
}> = memo(({ to, active, icon: Icon, label }) => (
  <Link
    to={to}
    aria-current={active ? 'page' : undefined}
    className={clsx(
      'group flex items-center gap-2.5 rounded-lg border px-3 py-2 text-[13px] font-medium transition-colors',
      active
        ? 'border-(--nav-selected-border) bg-(--nav-selected-bg) text-foreground'
        : 'border-transparent text-muted hover:bg-wash hover:text-foreground',
    )}
  >
    <Icon
      className={clsx(
        'size-4 shrink-0',
        active ? 'text-mint-ink' : 'text-muted group-hover:text-foreground',
      )}
    />
    <span className="truncate">{label}</span>
  </Link>
));
SidebarNavRow.displayName = 'SidebarNavRow';

// Session status dot colours. Maps the agent-runtime status to the user's
// gray / green / red: idle → muted (gray), running → mint (green) + glow,
// failed → destructive (red) + glow. Tokens resolve from src/index.css.
// Running also pulses — keyed on nothing but the status, so selection, unread
// count, hover and focus cannot start or stop the motion.
const STATUS_DOT_CLASS: Record<string, string> = {
  running: `bg-mint shadow-glow-dot-mint ${SESSION_STATUS_DOT_MOTION_CLASS}`,
  failed: 'bg-destructive shadow-glow-dot-destructive',
  idle: 'bg-muted',
};

const EMPTY_UNREAD: Record<string, number> = {};
const EMPTY_UNSCOPED_STATE: ProjectSessionsState = {
  sessions: null,
  loading: false,
  loadingMore: false,
  cursor: null,
  error: false,
};
const PROJECT_SESSIONS_INITIAL = 30;
const PROJECT_SESSIONS_BATCH = 30;
const SIDEBAR_PROJECTS_INITIAL = 60;
const SIDEBAR_PROJECTS_BATCH = 60;

/**
 * Compare unread counts only for the sessions belonging to one project so an
 * unread tick in Project A never re-renders expanded Project B, C, ... rows.
 */
function haveSameSessionUnreads(
  sessions: WorkbenchSession[] | null,
  prevUnread: Record<string, number>,
  nextUnread: Record<string, number>,
): boolean {
  if (prevUnread === nextUnread) return true;
  if (!sessions || sessions.length === 0) return true;
  for (let i = 0; i < sessions.length; i += 1) {
    const id = sessions[i].id;
    if ((prevUnread[id] || 0) !== (nextUnread[id] || 0)) return false;
  }
  return true;
}

function shallowEqualDragHandle(a?: ProjectDragHandle, b?: ProjectDragHandle): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  const keysA = Object.keys(a) as Array<keyof ProjectDragHandle>;
  const keysB = Object.keys(b) as Array<keyof ProjectDragHandle>;
  if (keysA.length !== keysB.length) return false;
  for (const key of keysA) {
    if (!Object.is(a[key], b[key])) return false;
  }
  return true;
}

// Mounted only after a row's action menu is first opened so idle sidebar rows
// never subscribe to ComposerBridgeContext, ApiContext, ToastContext, or
// router blockers via useSessionActions.
const SessionRowActionsHost: React.FC<{
  projectId: string | null;
  session: WorkbenchSession;
  active: boolean;
  canChat: boolean;
  canManageMetadata: boolean;
  onRenameStart: () => void;
  onNavigate: (path: string) => void;
  onCloseMenu: () => void;
}> = memo(({
  projectId,
  session,
  active,
  canChat,
  canManageMetadata,
  onRenameStart,
  onNavigate,
  onCloseMenu,
}) => {
  const { t } = useTranslation();
  const handleOpenSession = useCallback(
    (sessionId: string) => onNavigate(`/chat/${encodeURIComponent(sessionId)}`),
    [onNavigate],
  );
  const handleArchived = useCallback(() => {
    if (active) onNavigate('/inbox');
  }, [active, onNavigate]);
  const { actions, archiveDialog } = useSessionActions({
    session,
    writable: canManageMetadata,
    lifecycleWritable: canChat,
    projectId,
    onRenameStart,
    // Forking navigates, and useSessionActions runs the unsaved-changes guard
    // itself — before the fork request, so a cancelled prompt writes nothing.
    onOpenSession: handleOpenSession,
    // Archiving the chat we are currently viewing leaves it directly — don't rely
    // solely on the replay-less SSE 'archived' event to navigate away.
    onArchived: handleArchived,
  });
  const archiveDialogOpen = isValidElement<{ open?: boolean }>(archiveDialog) && Boolean(archiveDialog.props.open);
  const [archiveDialogMounted, setArchiveDialogMounted] = useState(false);
  if (archiveDialogOpen && !archiveDialogMounted) setArchiveDialogMounted(true);

  return (
    <>
      <SessionActionMenuContent
        actions={actions}
        label={t('workbench.sessionActions')}
        align="start"
        onClose={onCloseMenu}
      />
      {archiveDialogMounted && archiveDialog}
    </>
  );
});
SessionRowActionsHost.displayName = 'SessionRowActionsHost';

interface SessionRowCoreProps {
  projectId: string | null;
  session: WorkbenchSession;
  active?: boolean;
  unread: number;
  canChat: boolean;
  canManageMetadata: boolean;
  onNavigate: (path: string) => void;
  onInteracting?: (sessionId: string) => void;
}

const SessionRowCore: React.FC<SessionRowCoreProps> = memo(({
  projectId,
  session,
  active = false,
  unread,
  canChat,
  canManageMetadata,
  onNavigate,
  onInteracting,
}) => {
  const { t } = useTranslation();
  const { renameSession, setSessionPinned } = useWorkbenchProjectsActions();
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuMounted, setMenuMounted] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(session.title ?? '');
  const [pinning, setPinning] = useState(false);
  const pinningRef = useRef(false);
  const surfaceActiveRef = useLatestRef(useRouteSurfaceActive());
  const inputRef = useRef<HTMLInputElement | null>(null);
  // Guards a double commit: Enter (or click-away) commits, then the input
  // unmounts and its onBlur would fire commitRename again; Escape cancels and
  // must NOT let that trailing blur commit the stale draft (Codex P2).
  const handledRef = useRef(false);

  if (menuOpen && !menuMounted) setMenuMounted(true);

  const closeMenu = useCallback(() => setMenuOpen(false), []);
  const handleRenameStart = useCallback(() => {
    setDraft(session.title ?? '');
    handledRef.current = false;
    setRenaming(true);
    onInteracting?.(session.id);
  }, [onInteracting, session.id, session.title]);

  const handleTogglePin = useCallback(() => {
    if (!canManageMetadata || isSessionReadOnly(session) || pinningRef.current || !setSessionPinned) return;
    pinningRef.current = true;
    setPinning(true);
    void Promise.resolve(setSessionPinned(projectId, session.id, !session.pinned))
      .catch(() => {
        // apiFetch already surfaced the error toast.
      })
      .finally(() => {
        pinningRef.current = false;
        setPinning(false);
      });
  }, [canManageMetadata, projectId, session, setSessionPinned]);

  const handleMenuOpenChange = useCallback(
    (open: boolean) => {
      if (!canManageMetadata) return;
      if (open) onInteracting?.(session.id);
      setMenuOpen(open);
    },
    [canManageMetadata, onInteracting, session.id],
  );

  useEffect(() => {
    if (renaming) inputRef.current?.focus();
  }, [renaming]);

  const commitRename = async () => {
    // Inerting the retained sidebar blurs its input; suspension is not a save.
    if (!surfaceActiveRef.current) return;
    if (handledRef.current) return;
    handledRef.current = true;
    const trimmed = draft.trim();
    setRenaming(false);
    // No-op when unchanged; an empty name clears to "untitled" like the header.
    if (trimmed === (session.title ?? '').trim()) return;
    try {
      await renameSession(projectId, session.id, trimmed);
    } catch {
      // The shared apiFetch layer already surfaced the error toast.
    }
  };

  const cancelRename = () => {
    handledRef.current = true; // suppress the input's trailing onBlur commit
    setRenaming(false);
  };

  if (renaming) {
    return (
      <div
        data-flip-id={session.id}
        className={clsx(
          'flex items-center gap-2 border-transparent py-1.5 pr-2.5',
          SESSION_ROW_INDENT_CLASS,
        )}
      >
        <span
          className={clsx(
            'size-[5px] shrink-0 rounded-full',
            STATUS_DOT_CLASS[session.agent_status] ?? STATUS_DOT_CLASS.idle,
          )}
        />
        <Input
          ref={inputRef}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commitRename}
          onKeyDown={(e) => {
            if (e.key === 'Enter') commitRename();
            if (e.key === 'Escape') cancelRename();
          }}
          placeholder={t('workbench.sessionRenamePlaceholder')}
          className="h-7 flex-1 px-1.5 text-[12px]"
        />
      </div>
    );
  }

  const displayName = session.title?.trim() || t('workbench.untitledSession');
  const showPinAction = canManageMetadata && !isSessionReadOnly(session);
  return (
    <Popover open={canManageMetadata && menuOpen} onOpenChange={handleMenuOpenChange}>
      <PopoverAnchor asChild>
        <div
          data-settings-interaction-owner="true"
          data-flip-id={session.id}
          onContextMenu={(e) => {
            if (!canManageMetadata) return;
            e.preventDefault();
            onInteracting?.(session.id);
            setMenuOpen(true);
          }}
          className={clsx(
            'group/sess relative flex items-center gap-2 rounded-md py-1.5 text-left transition-colors duration-150 ease-out motion-reduce:transition-none has-[:focus-visible]:outline-2 has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-ring',
            SESSION_ROW_INDENT_CLASS,
            canManageMetadata ? 'pr-11' : 'pr-2.5',
            // Selected rows wear the shared half-veil + hairline rim style; the
            // leading dot keeps its own state colour (idle grey, running mint, failed red).
            active
              ? 'session-row-selected font-semibold text-foreground'
              : 'hover:bg-wash',
          )}
        >
          <button
            type="button"
            data-settings-interaction-owner="true"
            onClick={() => onNavigate(`/chat/${encodeURIComponent(session.id)}`)}
            className="flex min-w-0 flex-1 items-center gap-2 text-left focus-visible:outline-none"
          >
            <span
              title={t(`workbench.sessionStatus.${session.agent_status}`)}
              className={clsx(
                'size-[5px] shrink-0 rounded-full',
                STATUS_DOT_CLASS[session.agent_status] ?? STATUS_DOT_CLASS.idle,
              )}
            />
            <span
              className={clsx(
                'flex-1 truncate text-[12px]',
                active ? 'font-semibold text-foreground' : 'font-medium text-foreground',
              )}
            >
              {displayName}
            </span>
            {session.context_edited === true && (
              <span
                data-session-context-edited=""
                className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1 py-px text-[9.5px] font-medium leading-tight text-gold-ink"
              >
                {t('chat.contextEditedShortBadge')}
              </span>
            )}
            <Presence show={unread > 0} value={unread}>
              {(count) => (
                <span className="inline-flex min-w-[1.1rem] items-center justify-center rounded-full bg-mint px-1.5 font-mono text-[9px] font-bold text-primary-foreground">
                  {count > 99 ? '99+' : count}
                </span>
              )}
            </Presence>
          </button>
          {canManageMetadata && (
            <>
              {showPinAction && (
                <SessionPinAction
                  pinned={session.pinned}
                  pending={pinning}
                  pinLabel={t('workbench.sessionPin')}
                  unpinLabel={t('workbench.sessionUnpin')}
                  onToggle={handleTogglePin}
                />
              )}
              <span className={clsx('absolute inset-y-0 flex items-center', SESSION_ROW_MENU_POSITION_CLASS)}>
                <PopoverTrigger asChild>
                  <SessionActionsTrigger label={t('workbench.sessionActions')} open={menuOpen} />
                </PopoverTrigger>
              </span>
            </>
          )}
        </div>
      </PopoverAnchor>
      {canManageMetadata && menuMounted && (
        <SessionRowActionsHost
          projectId={projectId}
          session={session}
          active={active}
          canChat={canChat}
          canManageMetadata={canManageMetadata}
          onRenameStart={handleRenameStart}
          onNavigate={onNavigate}
          onCloseMenu={closeMenu}
        />
      )}
    </Popover>
  );
});
SessionRowCore.displayName = 'SessionRowCore';

// One session row under a project. Left-click opens the chat; the hover-revealed
// ⋯ (and right-click anywhere on the row) opens the shared session action menu —
// see sessionActions.tsx, which owns the items and the writes for every surface.
// Rename is inline here: the commit calls the provider, whose session.activity
// 'updated' event patches the title in this list, so no manual local patch.
// Exported for the row-level test: the rail's controls only exist when the row's
// Popover can actually open, and that pairing is what a test has to hold onto.
export const SessionRow: React.FC<{
  projectId: string | null;
  session: WorkbenchSession;
  active?: boolean;
  unread: number;
  canChat: boolean;
  canManageMetadata: boolean;
}> = memo((props) => {
  const navigate = useNavigate();
  const navigateRef = useLatestRef(navigate);
  const stableNavigate = useCallback((path: string) => navigateRef.current(path), [navigateRef]);
  return <SessionRowCore {...props} onNavigate={stableNavigate} />;
});
SessionRow.displayName = 'SessionRow';

interface ProjectSessionListProps {
  projectId: string | null;
  /** Key used for incremental slicing, flip ids, and loadMore routing (defaults to ``projectId``). */
  groupKey?: string;
  sessions: WorkbenchSession[] | null;
  activeSessionId: string | null;
  loading: boolean;
  loadingMore: boolean;
  error?: boolean;
  hasMore: boolean;
  onLoadMore: (projectId: string) => void;
  onRetry?: (projectId: string) => void;
  unreadBySession: Record<string, number>;
  canChat: boolean;
  canManageMetadata: boolean;
  onNavigate: (path: string) => void;
  scrollRootRef: RefObject<HTMLDivElement | null>;
}

function areProjectSessionListPropsEqual(
  prev: ProjectSessionListProps,
  next: ProjectSessionListProps,
): boolean {
  return (
    prev.projectId === next.projectId &&
    prev.groupKey === next.groupKey &&
    prev.sessions === next.sessions &&
    prev.activeSessionId === next.activeSessionId &&
    prev.loading === next.loading &&
    prev.loadingMore === next.loadingMore &&
    prev.error === next.error &&
    prev.hasMore === next.hasMore &&
    prev.onLoadMore === next.onLoadMore &&
    prev.onRetry === next.onRetry &&
    prev.canChat === next.canChat &&
    prev.canManageMetadata === next.canManageMetadata &&
    prev.onNavigate === next.onNavigate &&
    prev.scrollRootRef === next.scrollRootRef &&
    haveSameSessionUnreads(next.sessions, prev.unreadBySession, next.unreadBySession)
  );
}

// The Sessions under an expanded project (ui/design: sidebar/workbench-sidebar/
// loading-sessions). Mounted per expansion, so a window that opens already loaded
// (or from its cache) appears at once, and only rows that follow a skeleton fade
// in where it was. Load more is replaced by two skeleton rows while it reads.
const ProjectSessionList: React.FC<ProjectSessionListProps> = memo(({
  projectId,
  groupKey,
  sessions,
  activeSessionId,
  loading,
  loadingMore,
  error = false,
  hasMore,
  onLoadMore,
  onRetry,
  unreadBySession,
  canChat,
  canManageMetadata,
  onNavigate,
  scrollRootRef,
}) => {
  const { t } = useTranslation();
  const showSkeleton = loading && sessions === null;
  const handover = useSkeletonHandover(showSkeleton);
  const [interactingSessionId, setInteractingSessionId] = useState<string | null>(null);
  const handleInteracting = useCallback((sessionId: string) => {
    setInteractingSessionId((prev) => (prev === sessionId ? prev : sessionId));
  }, []);

  const totalSessions = sessions?.length ?? 0;
  const minVisibleCount = useMemo(() => {
    if (!sessions || sessions.length === 0) return 0;
    let min = 0;
    if (activeSessionId) {
      const idx = sessions.findIndex((s) => s.id === activeSessionId);
      if (idx >= 0) min = Math.max(min, idx + 1);
    }
    if (interactingSessionId) {
      const idx = sessions.findIndex((s) => s.id === interactingSessionId);
      if (idx >= 0) min = Math.max(min, idx + 1);
    }
    return min;
  }, [activeSessionId, interactingSessionId, sessions]);

  const listKey = groupKey ?? projectId ?? UNSCOPED_SESSIONS_KEY;
  const {
    visibleCount,
    hasMore: hasLocalMore,
    loadMore: loadMoreLocal,
    sentinelRef,
  } = useIncrementalList(totalSessions, listKey, {
    initialCount: PROJECT_SESSIONS_INITIAL,
    batchSize: PROJECT_SESSIONS_BATCH,
    minVisibleCount,
    rootRef: scrollRootRef,
  });

  const visibleSessions = useMemo(
    () => (sessions ? (visibleCount < sessions.length ? sessions.slice(0, visibleCount) : sessions) : null),
    [sessions, visibleCount],
  );

  return (
    <div className="flex flex-col gap-0.5 pb-0.5">
      {showSkeleton && <SidebarSessionRowsSkeleton rows={3} />}
      {error && !loading && (!sessions || sessions.length === 0) && (
        <button
          type="button"
          role="alert"
          onClick={() => onRetry?.(listKey)}
          className="px-3 py-2 pl-[30px] text-left text-[11px] text-destructive-ink transition hover:underline"
        >
          {t('projects.loadFailed')}
        </button>
      )}
      {error && !loading && sessions !== null && sessions.length > 0 && (
        <div
          role="alert"
          className="flex items-center justify-between gap-2 px-3 py-1.5 pl-[30px] text-[10.5px] text-destructive-ink"
        >
          <span className="truncate">{t('waits.loadError')}</span>
          <button
            type="button"
            onClick={() => onRetry?.(listKey)}
            className="shrink-0 font-medium text-foreground underline underline-offset-2 hover:text-mint-ink"
          >
            {t('common.retry')}
          </button>
        </div>
      )}
      {sessions !== null && sessions.length === 0 && !loading && !error && (
        <div className="px-3 py-2 pl-[30px] text-[11px] italic text-muted">{t('workbench.sessionsEmpty')}</div>
      )}
      {visibleSessions !== null && visibleSessions.length > 0 && (
        <div className={clsx('flex flex-col gap-0.5', handover)}>
          {visibleSessions.map((session) => (
            <SessionRowCore
              key={session.id}
              projectId={projectId}
              session={session}
              active={activeSessionId === session.id}
              unread={unreadBySession[session.id] || 0}
              canChat={canChat}
              canManageMetadata={canManageMetadata}
              onNavigate={onNavigate}
              onInteracting={handleInteracting}
            />
          ))}
        </div>
      )}
      {hasLocalMore && <div ref={sentinelRef} aria-hidden="true" className="h-px shrink-0" />}
      {hasLocalMore && (
        <button
          type="button"
          data-flip-id={`more:${listKey}`}
          onClick={loadMoreLocal}
          className="flex items-center gap-1.5 rounded-md py-1.5 pl-[30px] pr-2.5 text-left text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
        >
          <ChevronDown className="size-3" />
          {t('workbench.sessionsLoadMore')}
        </button>
      )}
      {!hasLocalMore && hasMore && loadingMore && <SidebarSessionRowsSkeleton rows={2} />}
      {!hasLocalMore && hasMore && !loadingMore && (
        <button
          type="button"
          data-flip-id={`more:${listKey}`}
          onClick={() => onLoadMore(listKey)}
          className="flex items-center gap-1.5 rounded-md py-1.5 pl-[30px] pr-2.5 text-left text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
        >
          <ChevronDown className="size-3" />
          {t('workbench.sessionsLoadMore')}
        </button>
      )}
    </div>
  );
}, areProjectSessionListPropsEqual);
ProjectSessionList.displayName = 'ProjectSessionList';

interface ProjectRowProps {
  project: WorkbenchProject;
  expanded: boolean;
  sessions: WorkbenchSession[] | null;
  activeSessionId: string | null;
  loading: boolean;
  loadingMore: boolean;
  error?: boolean;
  hasMore: boolean;
  onLoadMore: (projectId: string) => void;
  onRetry?: (projectId: string) => void;
  onToggle: (projectId: string) => void;
  onCreateSession: (projectId: string) => Promise<void> | void;
  creatingSession: boolean;
  canChat: boolean;
  canManageMetadata: boolean;
  canManageProjects: boolean;
  /** Whether the current runtime policy admits Project archiving. */
  canArchive: boolean;
  /** Whether the current runtime policy admits opening the Project in Editor. */
  canOpenInEditor: boolean;
  /** Whether the current runtime policy admits saving a Project's AGENTS.md. */
  canEditAgentsMd: boolean;
  unreadBySession: Record<string, number>;
  onRename: (projectId: string, next: string) => Promise<void>;
  dragHandle?: ProjectDragHandle;
  onArchive: (projectId: string) => Promise<void>;
  onNavigate: (path: string) => void;
  scrollRootRef: RefObject<HTMLDivElement | null>;
  /** The fade a row takes when the list it is in follows a skeleton. */
  className?: string;
}

function areProjectRowPropsEqual(prev: ProjectRowProps, next: ProjectRowProps): boolean {
  return (
    prev.project === next.project &&
    prev.expanded === next.expanded &&
    prev.sessions === next.sessions &&
    prev.activeSessionId === next.activeSessionId &&
    prev.loading === next.loading &&
    prev.loadingMore === next.loadingMore &&
    prev.error === next.error &&
    prev.hasMore === next.hasMore &&
    prev.onLoadMore === next.onLoadMore &&
    prev.onRetry === next.onRetry &&
    prev.onToggle === next.onToggle &&
    prev.onCreateSession === next.onCreateSession &&
    prev.creatingSession === next.creatingSession &&
    prev.canChat === next.canChat &&
    prev.canManageMetadata === next.canManageMetadata &&
    prev.canManageProjects === next.canManageProjects &&
    prev.canArchive === next.canArchive &&
    prev.canOpenInEditor === next.canOpenInEditor &&
    prev.canEditAgentsMd === next.canEditAgentsMd &&
    prev.onRename === next.onRename &&
    prev.onArchive === next.onArchive &&
    prev.onNavigate === next.onNavigate &&
    prev.scrollRootRef === next.scrollRootRef &&
    prev.className === next.className &&
    (!next.expanded || haveSameSessionUnreads(next.sessions, prev.unreadBySession, next.unreadBySession)) &&
    shallowEqualDragHandle(prev.dragHandle, next.dragHandle)
  );
}

// One project row + (when expanded) the session list under it
// (ui/design: sidebar/workbench-sidebar/unread-expanded).
const ProjectRow: React.FC<ProjectRowProps> = memo(({
  project,
  expanded,
  sessions,
  activeSessionId,
  loading,
  loadingMore,
  error = false,
  hasMore,
  onLoadMore,
  onRetry,
  onToggle,
  onCreateSession,
  creatingSession,
  canChat,
  canManageMetadata,
  canManageProjects,
  canArchive,
  canOpenInEditor,
  canEditAgentsMd,
  unreadBySession,
  onRename,
  dragHandle,
  onArchive,
  onNavigate,
  scrollRootRef,
  className,
}) => {
  const { t } = useTranslation();
  const launchApp = useAppLaunch('file-browser');
  const [renaming, setRenaming] = useState(false);
  const [renameDraft, setRenameDraft] = useState(project.display_name);
  const surfaceActiveRef = useLatestRef(useRouteSurfaceActive());
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuMounted, setMenuMounted] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsMounted, setSettingsMounted] = useState(false);
  const [agentsMdOpen, setAgentsMdOpen] = useState(false);
  const [agentsMdMounted, setAgentsMdMounted] = useState(false);
  if (menuOpen && !menuMounted) setMenuMounted(true);
  if (settingsOpen && !settingsMounted) setSettingsMounted(true);
  if (agentsMdOpen && !agentsMdMounted) setAgentsMdMounted(true);
  const renameInputRef = useRef<HTMLInputElement | null>(null);
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const openAgentsMd = useCallback(() => setAgentsMdOpen(true), []);
  const closeAgentsMd = useCallback(() => setAgentsMdOpen(false), []);
  const handleSettingsLoadFailed = useCallback(() => {
    LazyProjectSettingsDialog.reset();
    setSettingsMounted(false);
    closeSettings();
  }, [closeSettings]);
  const handleAgentsMdLoadFailed = useCallback(() => {
    LazyProjectAgentsMdDialog.reset();
    setAgentsMdMounted(false);
    closeAgentsMd();
  }, [closeAgentsMd]);

  useEffect(() => {
    if (renaming) renameInputRef.current?.focus();
  }, [renaming]);

  const commitRename = async () => {
    // Inerting the retained sidebar blurs its input; suspension is not a save.
    if (!surfaceActiveRef.current) return;
    const trimmed = renameDraft.trim();
    if (!trimmed || trimmed === project.display_name) {
      setRenaming(false);
      setRenameDraft(project.display_name);
      return;
    }
    await onRename(project.id, trimmed);
    setRenaming(false);
  };

  return (
    <div className={clsx('flex flex-col gap-0.5', className)}>
      <div
        data-settings-interaction-owner="true"
        data-flip-id={`project:${project.id}`}
        // The folder sits in the sidebar's icon column (the capability rows' icons);
        // the sessions below line up under the project's name.
        className="group flex items-center gap-1.5 rounded-md py-1.5 pl-[13px] pr-2 transition hover:bg-wash"
        title={project.folder_path}
        onContextMenu={(e) => {
          // Right-click opens the same menu as the ⋯ button (anchored to it).
          if (renaming || !canManageProjects) return;
          e.preventDefault();
          setMenuOpen(true);
        }}
      >
        {renaming ? (
          <div className="flex flex-1 items-center gap-1.5">
            {expanded ? (
              <FolderOpen className="size-3.5 shrink-0 text-cyan-ink" />
            ) : (
              <Folder className="size-3.5 shrink-0 text-muted" />
            )}
            <Input
              ref={renameInputRef}
              value={renameDraft}
              onChange={(e) => setRenameDraft(e.target.value)}
              onBlur={commitRename}
              onKeyDown={(e) => {
                if (e.key === 'Enter') commitRename();
                if (e.key === 'Escape') {
                  setRenameDraft(project.display_name);
                  setRenaming(false);
                }
              }}
              placeholder={t('workbench.projectRenamePlaceholder')}
              className="h-7 flex-1 px-1.5 text-[12px] font-medium"
            />
          </div>
        ) : (
          <button
            {...dragHandle}
            type="button"
            onClick={() => onToggle(project.id)}
            aria-expanded={expanded}
            className="project-drag-header flex min-w-0 flex-1 items-center gap-1.5 text-left"
          >
            {/* The whole row opens the project, and the folder opens with it (tinted like
                the phone's): no chevron, the same row on both. */}
            {expanded ? (
              <FolderOpen className="project-drag-icon size-3.5 shrink-0 text-cyan-ink" />
            ) : (
              <Folder className="project-drag-icon size-3.5 shrink-0 text-muted" />
            )}
            <span className="flex-1 truncate text-[12px] font-medium text-foreground">
              {project.display_name}
            </span>
          </button>
        )}
        {!renaming && (
          <>
            {canManageProjects && <Popover open={menuOpen} onOpenChange={setMenuOpen}>
              <PopoverTrigger asChild>
                <button
                  type="button"
                  data-settings-interaction-owner="true"
                  aria-label={t('workbench.projectActions')}
                  onPointerEnter={preloadProjectDialogs}
                  onFocus={preloadProjectDialogs}
                  className={clsx(
                    'flex size-5 shrink-0 items-center justify-center rounded-md text-muted transition',
                    'opacity-0 group-hover:opacity-100 hover:text-foreground hover:bg-wash',
                    menuOpen && 'opacity-100',
                  )}
                >
                  <Ellipsis className="size-3" />
                </button>
              </PopoverTrigger>
              {menuMounted && (
              <PopoverContent
                align="end"
                data-settings-interaction-owner="true"
                className="w-[160px] p-1"
              >
                <button
                  type="button"
                  onClick={() => {
                    setMenuOpen(false);
                    setRenaming(true);
                    setRenameDraft(project.display_name);
                  }}
                  className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground transition hover:bg-wash"
                >
                  <Pencil className="size-3 text-muted" />
                  {t('workbench.projectRename')}
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setMenuOpen(false);
                    setSettingsOpen(true);
                  }}
                  className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground transition hover:bg-wash"
                >
                  <Settings2 className="size-3 text-muted" />
                  {t('workbench.projectSettings')}
                </button>
                {project.folder_path && canEditAgentsMd && (
                  <button
                    type="button"
                    onClick={() => {
                      setMenuOpen(false);
                      setAgentsMdOpen(true);
                    }}
                    className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground transition hover:bg-wash"
                  >
                    <FileText className="size-3 text-muted" />
                    {t('workbench.projectEditAgents')}
                  </button>
                )}
                {project.folder_path && canOpenInEditor && (
                  <button
                    type="button"
                    onClick={() => {
                      setMenuOpen(false);
                      // Open the Editor rooted at the project folder, no file tab open (rootDir sets
                      // the explorer root only). Desktop-only surface, so the floating window is right.
                      void launchApp({ appId: 'editor', title: project.display_name, params: { rootDir: project.folder_path } });
                    }}
                    className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground transition hover:bg-wash"
                  >
                    <CodeXml className="size-3 text-muted" />
                    {t('workbench.projectOpenInEditor')}
                  </button>
                )}
                {canArchive && (
                  <button
                    type="button"
                    onClick={async () => {
                      setMenuOpen(false);
                      const ok = window.confirm(
                        t('workbench.projectArchiveConfirm', { name: project.display_name }),
                      );
                      if (ok) await onArchive(project.id);
                    }}
                    className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-pink-ink transition hover:bg-pink/[0.08]"
                  >
                    <Archive className="size-3" />
                    {t('workbench.projectArchive')}
                  </button>
                )}
              </PopoverContent>
              )}
            </Popover>}
            {canChat && <button
              type="button"
              data-settings-interaction-owner="true"
              aria-label={t('workbench.addSession')}
              onClick={() => void onCreateSession(project.id)}
              disabled={creatingSession}
              className={clsx(
                'flex size-5 shrink-0 items-center justify-center rounded-md text-muted transition',
                'opacity-0 group-hover:opacity-100 hover:text-foreground hover:bg-wash',
                creatingSession && 'opacity-100',
              )}
            >
              {creatingSession ? <Loader2 className="size-3 animate-spin" /> : <Plus className="size-3" />}
            </button>}
          </>
        )}
      </div>

      {expanded && (
        <ProjectSessionList
          projectId={project.id}
          sessions={sessions}
          activeSessionId={activeSessionId}
          loading={loading}
          loadingMore={loadingMore}
          error={error}
          hasMore={hasMore}
          onLoadMore={onLoadMore}
          onRetry={onRetry}
          unreadBySession={unreadBySession}
          canChat={canChat}
          canManageMetadata={canManageMetadata}
          onNavigate={onNavigate}
          scrollRootRef={scrollRootRef}
        />
      )}

      {canManageProjects && settingsMounted && (
        <LazyDialog onFailed={handleSettingsLoadFailed}>
          <LazyProjectSettingsDialog
            project={project}
            open={settingsOpen}
            onClose={closeSettings}
            onEditAgentsMd={openAgentsMd}
          />
        </LazyDialog>
      )}
      {canManageProjects && agentsMdMounted && (
        <LazyDialog onFailed={handleAgentsMdLoadFailed}>
          <LazyProjectAgentsMdDialog
            project={project}
            open={agentsMdOpen}
            onClose={closeAgentsMd}
          />
        </LazyDialog>
      )}
    </div>
  );
}, areProjectRowPropsEqual);
ProjectRow.displayName = 'ProjectRow';

// Isolated Inbox trigger + hover popover so hovering the Inbox icon or receiving
// pending request updates never re-renders the project/session tree below it.
const SidebarInboxControl: React.FC<{
  canChat: boolean;
  surfaceActive: boolean;
}> = memo(({ canChat, surfaceActive }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const {
    totalUnread,
    badgeTotal,
    unreadSessions,
    inboxSessions,
    loading: inboxLoading,
    feedStatus: inboxFeedStatus,
    refresh: refreshInbox,
    markRead,
    markAllRead,
    unreadBySession,
  } = useWorkbenchInbox({
    feed: surfaceActive,
  });
  // Warm the conversations the reader is most likely to open next.
  useChatPrefetch(inboxSessions, surfaceActive && !inboxLoading);
  const [popoverOpen, setPopoverOpen] = useState(false);
  const closeTimer = useRef<number | null>(null);

  // Small open/close delays so the popover doesn't flicker as the cursor
  // brushes through the inbox row on its way somewhere else, and survives
  // the gap between the row and the popover body.
  const openPopover = () => {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
      closeTimer.current = null;
    }
    setPopoverOpen(true);
  };
  const queueClose = () => {
    if (closeTimer.current !== null) {
      window.clearTimeout(closeTimer.current);
    }
    closeTimer.current = window.setTimeout(() => {
      setPopoverOpen(false);
      closeTimer.current = null;
    }, 180);
  };
  useEffect(() => {
    return () => {
      if (closeTimer.current !== null) window.clearTimeout(closeTimer.current);
    };
  }, []);

  const onItemClick = (session: InboxSession) => {
    setPopoverOpen(false);
    navigate(`/chat/${encodeURIComponent(session.session_id)}`);
  };

  const onMarkAllRead = () => {
    markAllRead();
  };

  // The number counts only categories whose notifications are on; unread that
  // is all in muted categories shows as a grey dot instead, so it is there to
  // find but asks for nothing (docs/plans/workbench-refinements.md §1).
  // A Vault request waiting on the reader counts too, whatever the switches: it blocks an Agent until
  // answered (ui/design: inbox/approvals/desktop).
  const { requests: pendingVaultRequests } = usePendingVaultRequestsList();
  const { requests: pendingDeviceRequests } = usePendingDeviceRequestsList();
  const waitingRequests = pendingVaultRequests.length + pendingDeviceRequests.length;
  const badgeCount = badgeTotal + waitingRequests;
  const badge = useMemo(() => {
    if (badgeCount <= 0) return null;
    return badgeCount > 99 ? '99+' : String(badgeCount);
  }, [badgeCount]);
  const quietUnread = !badge && totalUnread > 0;

  return (
    <Popover open={popoverOpen} onOpenChange={(open) => { if (!open) setPopoverOpen(false); }}>
      <PopoverAnchor asChild>
        <div className="ml-auto shrink-0" onMouseEnter={openPopover} onMouseLeave={queueClose}>
          <NavLink
            to="/inbox"
            aria-label={
              waitingRequests > 0
                ? badgeTotal > 0
                  ? t('workbench.inbox.navUnreadAndRequests', {
                    count: badgeTotal,
                    requests: t('workbench.inbox.pendingRequestCount', { count: waitingRequests }),
                  })
                  : t('workbench.inbox.navRequests', { count: waitingRequests })
                : badge
                ? t('workbench.inbox.navUnread', { count: badgeTotal })
                : quietUnread
                  ? t('workbench.inbox.navQuiet')
                  : t('workbench.nav.inbox')
            }
            title={t('workbench.nav.inbox')}
            className={({ isActive }) =>
              clsx(
                'group relative grid size-8 place-items-center rounded-lg border transition-colors',
                // Cyan active state — mint is reserved
                // for sessions / projects so the two reads stay distinct.
                isActive
                  ? 'border-cyan/40 bg-cyan-soft'
                  : 'border-transparent hover:bg-wash',
              )
            }
          >
            {({ isActive }) => (
              <>
                {/* Cyan is what unread means here, so the counter colours the
                    icon on any route — not only while Inbox is the open one. With
                    nothing unread it rests in the capability rows' quiet icon colour,
                    and hovering brings it to the foreground as before; muted unread
                    keeps the foreground ink beside its grey dot. */}
                <Inbox className={clsx('size-[18px]', badge || isActive ? 'text-cyan-ink' : quietUnread ? 'text-foreground' : 'text-muted group-hover:text-foreground')} />
                {badge ? (
                  <span className="absolute -right-1 -top-1 inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-cyan px-1 font-mono text-[9px] font-bold text-accent-foreground">
                    {badge}
                  </span>
                ) : quietUnread ? (
                  <span
                    aria-hidden="true"
                    className="absolute right-0.5 top-0.5 size-[7px] rounded-full bg-muted ring-2 ring-[var(--sidebar-background)]"
                  />
                ) : null}
              </>
            )}
          </NavLink>
        </div>
      </PopoverAnchor>
      {popoverOpen && (
        <InboxHoverPopover
          sessions={inboxSessions}
          unreadBySession={unreadBySession}
          unreadSessions={unreadSessions}
          totalUnread={totalUnread}
          pendingRequests={waitingRequests}
          canMarkRead={canChat}
          feedStatus={inboxFeedStatus}
          onRetry={() => void refreshInbox()}
          onItemClick={onItemClick}
          onMarkRead={(id) => void markRead(id)}
          onMarkAllRead={onMarkAllRead}
          onMouseEnter={openPopover}
          onMouseLeave={queueClose}
          onClose={() => setPopoverOpen(false)}
        />
      )}
    </Popover>
  );
});
SidebarInboxControl.displayName = 'SidebarInboxControl';

export const WorkbenchSidebar: React.FC<{ onOpenSearch?: () => void }> = memo(({ onOpenSearch }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const navigateRef = useLatestRef(navigate);
  const stableNavigate = useCallback((path: string) => navigateRef.current(path), [navigateRef]);
  const location = useLocation();
  const activeSessionId = location.pathname.startsWith('/chat/')
    ? location.pathname.slice('/chat/'.length)
    : null;
  // Settings lies over the page it was opened from, whose entry stays lit.
  const settingsOverlayOrigin = useSettingsOverlayOrigin(location);
  const surfacePathname =
    isSettingsEntryPath(location.pathname) && settingsOverlayOrigin
      ? settingsOverlayOrigin.location.pathname
      : location.pathname;
  const surfaceActive = useRouteSurfaceActive();
  const authorizeRouteAction = useUnsavedChangesActionGuard();
  const {
    capabilities,
  } = useInstanceAuthorization();
  const canUseApps = capabilities.can_chat;
  const canManageProjects = capabilities.can_manage_projects;
  const canChat = capabilities.can_chat;
  const canCreateProject = canCreateLocalProject(capabilities);
  const capabilityNav = useMemo(
    () => visibleAbilityEntries(capabilities),
    [capabilities],
  );
  const { unreadBySession, unreadLoaded } = useWorkbenchInbox({
    feed: false,
  });
  const topicListEnabled = useTopicListEnabled();
  // Projects/sessions tree — shared with the mobile ProjectsPage via the provider
  // (one EventSource + one cache, not a per-component reimplementation). The
  // sidebar owns only its inbox popover + the New Project dialog trigger.
  const {
    projects,
    projectsError,
    refreshProjects,
    activateUnscoped,
    sessionsOf,
    isExpanded,
    toggleExpanded,
    loadMore,
    reloadSessions,
    creatingSession,
    createSessionForProject,
    renameProject,
    archiveProject,
    reorderProjects,
    isReorderingProjects,
  } = useWorkbenchProjectsTree({ active: surfaceActive && !topicListEnabled });
  const unscopedActive = surfaceActive && !topicListEnabled && capabilities.can_manage_instance;
  useEffect(() => {
    if (!unscopedActive || !activateUnscoped) return;
    return activateUnscoped();
  }, [unscopedActive, activateUnscoped]);
  const unscopedState = !topicListEnabled
    ? (sessionsOf(UNSCOPED_SESSIONS_KEY) ?? EMPTY_UNSCOPED_STATE)
    : EMPTY_UNSCOPED_STATE;
  const unscopedRows = unscopedState.sessions ?? null;
  const showUnscopedGroup = !topicListEnabled && projects !== null && Array.isArray(unscopedRows) && unscopedRows.length > 0;
  const unscopedExpanded = showUnscopedGroup && isExpanded(UNSCOPED_SESSIONS_KEY);
  const unscopedActiveSessionId =
    unscopedExpanded && activeSessionId && unscopedRows.some((s) => s.id === activeSessionId)
      ? activeSessionId
      : null;
  const unscopedUnreadBySession = useMemo(() => {
    if (!unscopedExpanded) return EMPTY_UNREAD;
    if (unreadLoaded || !unscopedRows?.length) return unreadBySession;
    const merged: Record<string, number> = { ...unreadBySession };
    for (const row of unscopedRows) {
      if (merged[row.id] === undefined && typeof row.unread === 'number' && row.unread > 0) {
        merged[row.id] = row.unread;
      }
    }
    return merged;
  }, [unreadBySession, unreadLoaded, unscopedExpanded, unscopedRows]);
  const projectListRef = useRef<HTMLDivElement | null>(null);
  const projectsRef = useLatestRef(projects);
  // Keep every expanded project (and any project holding the active session)
  // within the progressive slice so expanding/navigating never hides a row.
  const minVisibleProjects = useMemo(() => {
    if (!projects || projects.length === 0) return 0;
    for (let i = projects.length - 1; i >= 0; i -= 1) {
      const id = projects[i].id;
      if (isExpanded(id)) return i + 1;
      if (activeSessionId && sessionsOf(id).sessions?.some((s) => s.id === activeSessionId)) {
        return i + 1;
      }
    }
    return 0;
  }, [activeSessionId, isExpanded, projects, sessionsOf]);

  const {
    visibleCount: visibleProjectCount,
    hasMore: hasMoreProjects,
    loadMore: loadMoreProjects,
    sentinelRef: projectsSentinelRef,
  } = useIncrementalList(projects?.length ?? 0, 'sidebar-projects', {
    initialCount: SIDEBAR_PROJECTS_INITIAL,
    batchSize: SIDEBAR_PROJECTS_BATCH,
    minVisibleCount: minVisibleProjects,
    rootRef: projectListRef,
  });

  const visibleProjects = useMemo(
    () => (projects ? (visibleProjectCount < projects.length ? projects.slice(0, visibleProjectCount) : projects) : null),
    [projects, visibleProjectCount],
  );

  // Merge a drag-reorder of the visible prefix back with the untouched tail so
  // progressive project slicing never drops off-slice projects from the order.
  const handleReorderProjects = useCallback(
    async (order: string[], expectedOrder: string[]) => {
      const allIds = (projectsRef.current ?? []).map((p) => p.id);
      if (order.length >= allIds.length) {
        return reorderProjects(order, expectedOrder);
      }
      const visibleSet = new Set(expectedOrder);
      const tail = allIds.filter((id) => !visibleSet.has(id));
      return reorderProjects([...order, ...tail], [...expectedOrder, ...tail]);
    },
    [projectsRef, reorderProjects],
  );

  // The list's skeleton, and the fade its rows take where it was.
  const projectsSkeleton = projects === null && !projectsError;
  // The tree as its motion follows it (M7): projects and the sessions shown under
  // them. A session a turn moves to the top of its project moves; the rows around
  // it glide. Reordering or opening a project, or its first page of sessions
  // arriving, is a different tree: no motion (dragging animates itself).
  const tree = useMemo(
    () =>
      treeMotion(visibleProjects, (projectId) => {
        const open = isExpanded(projectId);
        const state = open ? sessionsOf(projectId) : null;
        return { open, rows: state?.sessions ?? null, more: !!state?.cursor && !state.loadingMore };
      }),
    [visibleProjects, isExpanded, sessionsOf],
  );
  const projectsHandover = useSkeletonHandover(projectsSkeleton);
  const [showNewProject, setShowNewProject] = useState(false);
  // Both groups remember, per browser, whether the user left them open.
  const [capabilitiesOpen, setCapabilitiesOpen] = useSidebarSectionOpen('capabilities');
  const [projectsOpen, setProjectsOpen] = useSidebarSectionOpen('projects');

  const handleCreateSession = useCallback(async (projectId: string) => {
    const authorization = authorizeRouteAction();
    if (!authorization) return;
    // The provider creates + caches; navigation stays here since
    // it's mounted above the router.
    const session = await createSessionForProject(projectId);
    if (session) {
      authorization.runNavigation(() => navigateRef.current(`/chat/${encodeURIComponent(session.id)}`));
    }
  }, [authorizeRouteAction, createSessionForProject, navigateRef]);

  const handleCloseNewProject = useCallback(() => setShowNewProject(false), []);
  const handleCreatedProject = useCallback(() => {
    setShowNewProject(false);
    // A project just created must be visible, even if the list was collapsed.
    setProjectsOpen(true);
  }, [setProjectsOpen]);

  // Fill the sidebar column and cap its height so the project list (and only the
  // project list) scrolls; the brand row, Inbox and Capabilities stay pinned. The
  // Inbox hover popover stays OUT of any overflow box below, so it is never clipped.
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-2.5">
      {/* Brand row — the whole brand opens the new-conversation home. The
          mark keeps the approved chip treatment (32px, mint hairline over a
          mint well, resting glow that strengthens on hover) inside this
          sidebar's own padding, so the adjustable width still governs the
          column. The Inbox is the icon at the row's right end (docs/plans/bots.md
          D5): hover opens the same floating popover, a click the full Inbox. At
          zero unread there is no badge node at all and the icon stays
          uncoloured; both reads come from the same real counter. */}
      <div className="flex shrink-0 items-center gap-2 pb-3">
        <Link
          to="/"
          className="group flex min-w-0 items-center gap-2.5 rounded-lg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {/* Decorative: the link's accessible name is the localized brand text
              beside it, so naming the image too would read the destination twice. */}
          <img
            src={logoImg}
            alt=""
            aria-hidden="true"
            className="size-8 shrink-0 rounded-lg border border-mint/35 bg-mint/[0.08] object-cover shadow-mark-sm-mint transition-shadow group-hover:shadow-mark-md-mint"
          />
          <div className="min-w-0 leading-tight">
            <div className="truncate text-[13px] font-semibold text-foreground">{t('appShell.title')}</div>
            <div className="truncate text-[11px] text-muted">{t('appShell.subtitle')}</div>
          </div>
        </Link>
        <SidebarInboxControl canChat={canChat} surfaceActive={surfaceActive} />
      </div>

      {/* Bots — the Owner's standing members take the Inbox row's old place
          (docs/plans/bots.md D5). Nobody else sees the strip. */}
      <BotStrip unreadBySession={unreadBySession} />

      {/* Capabilities — a collapsible group, so a long project list can
          reclaim the rows. The label leads and the chevron closes the row on the
          right, matching the Projects header below. Only the destinations the
          current authorization admits are rendered, and the header disappears
          with them. */}
      {capabilityNav.length > 0 && (
        <div className="flex shrink-0 flex-col gap-1.5">
          <button
            type="button"
            className="group flex items-center gap-1 px-1 font-mono text-[10px] font-bold uppercase tracking-[0.18em] text-muted transition-colors hover:text-foreground"
            aria-expanded={capabilitiesOpen}
            aria-controls="workbench-capability-nav"
            onClick={() => setCapabilitiesOpen(!capabilitiesOpen)}
          >
            <span className="flex-1 text-left">{t('nav.capabilities')}</span>
            <ChevronDown className={clsx('size-3.5 shrink-0 transition-transform', !capabilitiesOpen && '-rotate-90')} />
          </button>
          {capabilitiesOpen && (
            <nav id="workbench-capability-nav" className="flex flex-col gap-0.5">
              {capabilityNav.map((entry) => (
                <SidebarNavRow
                  key={entry.id}
                  to={entry.to}
                  active={entry.matchesPath(surfacePathname)}
                  icon={entry.icon}
                  label={t(entry.labelKey)}
                />
              ))}
            </nav>
          )}
        </div>
      )}

      {/* Projects section — collapses like Capabilities: the label and the
          chevron closing the row both toggle it, and the chevron sits in the same
          right-edge column as the Capabilities one. The borderless search + add
          icons stay between them, so they remain reachable while the list is
          hidden. Search sits immediately before add and stays reachable for
          everyone who could reach it before, including the people this instance
          does not let create a project; ⌘K still opens the same palette from
          anywhere. */}
      {topicListEnabled ? (
        <SidebarTopics onOpenSearch={onOpenSearch} />
      ) : (
      <div className="flex min-h-0 flex-1 flex-col gap-1.5">
        <div className="flex items-center px-1">
          <button
            type="button"
            className="flex h-7 min-w-0 flex-1 items-center text-left font-mono text-[10px] font-bold uppercase tracking-[0.18em] text-muted transition-colors hover:text-foreground"
            aria-expanded={projectsOpen}
            aria-controls="workbench-project-list"
            onClick={() => setProjectsOpen(!projectsOpen)}
          >
            <span className="truncate">{t('workbench.projectsLabel')}</span>
          </button>
          <div className="flex items-center gap-0.5">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7 shrink-0 text-muted hover:text-foreground"
              aria-label={t('workbench.search.entry')}
              onClick={onOpenSearch}
            >
              <Search className="size-4" />
            </Button>
            {canCreateProject && <Button
              type="button"
              variant="ghost"
              size="icon"
              className="size-7 shrink-0 text-muted hover:text-foreground"
              aria-label={t('workbench.addProject')}
              onPointerEnter={preloadNewProjectDialog}
              onFocus={preloadNewProjectDialog}
              onClick={() => setShowNewProject(true)}
            >
              <FolderPlus className="size-4" />
            </Button>}
          </div>
          {/* A second pointer target for the label's toggle, so it is hidden from
              assistive tech and the tab order: the label button is the control. */}
          <button
            type="button"
            tabIndex={-1}
            aria-hidden="true"
            className="ml-0.5 flex h-7 w-3.5 shrink-0 items-center justify-center text-muted transition-colors hover:text-foreground"
            onClick={() => setProjectsOpen(!projectsOpen)}
          >
            <ChevronDown className={clsx('size-3.5 shrink-0 transition-transform', !projectsOpen && '-rotate-90')} />
          </button>
        </div>

        {/* Keep the scroll root and incremental sentinel mounted across Projects
            collapse/expand toggles so useIncrementalList's IntersectionObserver
            stays attached and preserves the sticky high-water mark. */}
        <div
          ref={projectListRef}
          id="workbench-project-list"
          aria-hidden={!projectsOpen || undefined}
          className={clsx(
            'flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto pr-0.5',
            !projectsOpen && 'hidden',
          )}
        >
          {projectsOpen && (
            <>
              {projectsSkeleton && <SidebarProjectRowsSkeleton rows={4} />}
              {projectsError && (
                <div
                  role="alert"
                  className="flex items-center justify-between gap-2 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-[11px] text-destructive-ink"
                >
                  <span className="min-w-0 flex-1">{t('workbench.projectsLoadError')}</span>
                  <button
                    type="button"
                    onClick={() => void refreshProjects?.()}
                    className="shrink-0 font-medium text-foreground underline underline-offset-2 hover:text-mint-ink"
                  >
                    {t('common.retry')}
                  </button>
                </div>
              )}
              {/* True empty state — a real row, not a centered illustration. */}
              {projects !== null && projects.length === 0 && !showUnscopedGroup && (
                <div className="flex items-center gap-[7px] rounded-md px-1.5 py-[7px]">
                  <FolderPlus className="size-[14px] shrink-0 text-muted" />
                  <span className="min-w-0 truncate text-[11px] text-muted">{t('workbench.projectsEmpty')}</span>
                </div>
              )}
              {visibleProjects !== null && visibleProjects.length > 0 && <FlipList ids={tree.ids} group={tree.group} className="flex flex-col gap-0.5">
              <SortableProjectList
                projects={visibleProjects}
                disabled={!canManageProjects || isReorderingProjects}
                onReorder={handleReorderProjects}
              >
                {(project, dragHandle) => {
                  const expanded = isExpanded(project.id);
                  const state = sessionsOf(project.id);
                  const projectActiveSessionId =
                    expanded && activeSessionId && state.sessions?.some((s) => s.id === activeSessionId)
                      ? activeSessionId
                      : null;
                  return (
                    <ProjectRow
                      key={project.id}
                      className={projectsHandover}
                      dragHandle={dragHandle}
                      project={project}
                      expanded={expanded}
                      sessions={state.sessions}
                      activeSessionId={projectActiveSessionId}
                      loading={state.loading}
                      loadingMore={state.loadingMore}
                      error={state.error}
                      hasMore={!!state.cursor}
                      onLoadMore={loadMore}
                      onRetry={reloadSessions}
                      onToggle={toggleExpanded}
                      onCreateSession={handleCreateSession}
                      creatingSession={creatingSession(project.id)}
                      canChat={canChat && project.capabilities.can_chat}
                      canManageMetadata={canManageProjects || project.capabilities.can_chat}
                      canManageProjects={canManageProjects}
                      canArchive={canManageProjects}
                      canOpenInEditor={canUseApps}
                      canEditAgentsMd={canManageProjects}
                      unreadBySession={expanded ? unreadBySession : EMPTY_UNREAD}
                      onRename={renameProject}
                      onArchive={archiveProject}
                      onNavigate={stableNavigate}
                      scrollRootRef={projectListRef}
                    />
                  );
                }}
              </SortableProjectList>
              </FlipList>}
            </>
          )}
          {hasMoreProjects && <div ref={projectsSentinelRef} aria-hidden="true" className="h-px shrink-0" />}
          {projectsOpen && hasMoreProjects && (
            <button
              type="button"
              onClick={loadMoreProjects}
              className="flex items-center gap-1.5 rounded-md py-1.5 pl-[13px] pr-2.5 text-left text-[11px] font-medium text-muted transition hover:bg-wash hover:text-foreground"
            >
              <ChevronDown className="size-3" />
              {t('workbench.sessionsLoadMore')}
            </button>
          )}
          {projectsOpen && showUnscopedGroup && (
            <div data-unscoped-sessions-group="" className="flex flex-col gap-0.5">
              <div
                data-settings-interaction-owner="true"
                data-flip-id={`project:${UNSCOPED_SESSIONS_KEY}`}
                className="group flex items-center gap-1.5 rounded-md py-1.5 pl-[13px] pr-2 transition hover:bg-wash"
              >
                <button
                  type="button"
                  onClick={() => toggleExpanded(UNSCOPED_SESSIONS_KEY)}
                  aria-expanded={unscopedExpanded}
                  className="flex min-w-0 flex-1 items-center gap-1.5 text-left"
                >
                  {/* Matches Project rows (no chevron): a quiet MessageSquare sits in the folder slot so names align. */}
                  <MessageSquare
                    className={clsx(
                      'size-3.5 shrink-0',
                      unscopedExpanded ? 'text-cyan-ink' : 'text-muted',
                    )}
                  />
                  <span className="flex-1 truncate text-[12px] font-medium text-foreground">
                    {t('workbench.unscopedSessions.title')}
                  </span>
                </button>
              </div>
              {unscopedExpanded && (
                <ProjectSessionList
                  projectId={null}
                  groupKey={UNSCOPED_SESSIONS_KEY}
                  sessions={unscopedState.sessions}
                  activeSessionId={unscopedActiveSessionId}
                  loading={unscopedState.loading}
                  loadingMore={unscopedState.loadingMore}
                  error={unscopedState.error}
                  hasMore={!!unscopedState.cursor}
                  onLoadMore={loadMore}
                  onRetry={reloadSessions}
                  unreadBySession={unscopedUnreadBySession}
                  canChat={canChat}
                  canManageMetadata={canManageProjects || canChat}
                  onNavigate={stableNavigate}
                  scrollRootRef={projectListRef}
                />
              )}
            </div>
          )}
          {projectsOpen && <ArchivedChatsRow variant="sidebar" />}
        </div>
      </div>
      )}

      {!topicListEnabled && showNewProject && canCreateProject && (
        <LazyNewProjectDialog
          onClose={handleCloseNewProject}
          onCreated={handleCreatedProject}
        />
      )}
    </div>
  );
});
WorkbenchSidebar.displayName = 'WorkbenchSidebar';

// Re-export for tests / future inbox-specific UIs.
export { InboxHoverPopover };
