import { isValidElement, memo, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Archive,
  ChevronDown,
  Ellipsis,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  MessageSquare,
  Pencil,
  Plus,
  RotateCw,
  Settings2,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import clsx from 'clsx';

import { useWorkbenchInbox } from '../../context/WorkbenchInboxContext';
import { useWorkbenchProjectsActions, useWorkbenchProjectsTree } from '../../context/WorkbenchProjectsContext';
import { UNSCOPED_SESSIONS_KEY } from '../../lib/unscopedSessionsKey';
import { DRAG_HANDLE_HOLD } from '../../lib/dragCursor';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import type { ProjectSessionsState } from '../../context/WorkbenchProjectsContext';
import type { WorkbenchProject, WorkbenchSession } from '../../context/ApiContext';
import { formatRelativeTime } from '../../lib/relativeTime';
import { useLatestRef } from '../../lib/useLatestRef';
import {
  appShellScrollElement,
  clearProjectVisibleCount,
  consumeInheritedProjectsListScroll,
  holdMobileProjectsListForChatReturn,
  inheritedProjectsListScroll,
  markMobileProjectsListRestored,
  readAppShellScrollTop,
  readMobileProjectsListSnapshot,
  rememberMobileProjectsListCounts,
  rememberMobileProjectsListOnPageLeave,
  rememberMobileProjectsListScroll,
  revealMoreVisibleCount,
  visibleSessionCountFor,
  writeAppShellScrollTop,
  type MobileProjectsVisibleCounts,
} from '../../lib/mobileProjectsListMemory';
import { canCreateLocalProject } from '../../lib/sessionInfo';
import { Badge } from '../ui/badge';
import { Button } from '../ui/button';
import { Input } from '../ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover';
import { BotStrip } from './bots/BotStrip';
import { PageSectionTitle } from './PageSectionTitle';
import { NewProjectDialog } from './NewProjectDialog';
import { ProjectAgentsMdDialog } from './ProjectAgentsMdDialog';
import { ProjectSettingsDialog } from './ProjectSettingsDialog';
import { mobileSessionActions } from './chatSessionActions';
import { SessionActionMenuContent, SessionActionsTrigger } from './sessionActions';
import { useSessionActions } from './useSessionActions';
import { SessionPinIndicator } from './SessionPinIndicator';
import { SESSION_STATUS_DOT_MOTION_CLASS } from './sessionRowLayout';
import { ArchivedChatsRow } from './ArchivedChatsRow';
import { SortableProjectList, type ProjectDragHandle } from './SortableProjectList';
import { MobileProjectCardsSkeleton, MobileSessionRowsSkeleton, SkeletonHandoverRows } from './listSkeletons';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FlipList } from '../ui/flip-list';
import { Presence } from '../ui/presence';
import { useTopicListEnabled } from '../../lib/topicList/useTopicListEnabled';
import { TopicsWorkbenchPage } from './topics/TopicsHome';
import { treeMotion } from './treeMotion';

const EMPTY_UNSCOPED_STATE: ProjectSessionsState = {
  sessions: null,
  loading: false,
  loadingMore: false,
  cursor: null,
  error: false,
};

const SessionCountBadge: React.FC<{ count: number; hasMore: boolean }> = ({ count, hasMore }) => (
  // No taller than the name's line, so the row keeps its height when the count arrives.
  <Badge variant="secondary" className="font-mono text-[10px] leading-[14px]">
    {count}
    {hasMore ? '+' : ''}
  </Badge>
);

// Same status → colour mapping the desktop sidebar draws, and the same pulse
// while the agent is running; the two surfaces share the motion class so a
// running session reads the same way on a phone as on a desktop.
const DOT: Record<string, string> = {
  running: `bg-mint shadow-glow-dot-mint ${SESSION_STATUS_DOT_MOTION_CLASS}`,
  failed: 'bg-destructive',
  idle: 'bg-muted',
};

// One row in a ⋯ popover menu, on the design-system Button idiom (plain button to
// match the desktop sidebar menus). `danger` tints destructive actions (archive).
const MenuItem: React.FC<{ icon: LucideIcon; onClick: () => void; danger?: boolean; children: React.ReactNode }> = ({
  icon: Icon,
  onClick,
  danger,
  children,
}) => (
  <Button
    type="button"
    variant="ghost"
    size="sm"
    onClick={onClick}
    className={clsx(
      'h-auto w-full justify-start gap-2 rounded px-2 py-2 text-left text-[13px] font-normal',
      danger ? 'text-pink-ink hover:bg-pink/[0.08] hover:text-pink-ink' : 'text-foreground hover:bg-wash',
    )}
  >
    <Icon className={clsx('size-3.5 shrink-0', danger ? '' : 'text-muted')} />
    {children}
  </Button>
);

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

interface MobileProjectRowProps {
  project: WorkbenchProject;
  open: boolean;
  state: ProjectSessionsState;
  onToggle: (projectId: string) => void;
  onLeaveToChat: () => void;
  dragHandle?: ProjectDragHandle;
}

function areMobileProjectRowPropsEqual(prev: MobileProjectRowProps, next: MobileProjectRowProps): boolean {
  return (
    prev.project === next.project &&
    prev.open === next.open &&
    prev.state === next.state &&
    prev.onToggle === next.onToggle &&
    prev.onLeaveToChat === next.onLeaveToChat &&
    shallowEqualDragHandle(prev.dragHandle, next.dragHandle)
  );
}

// Project header row: tap to expand, ⋯ for the actions the desktop sidebar
// exposes via right-click / hover (Rename / Edit AGENTS.md / Archive). Touch has
// no right-click, so the menu is an always-visible ⋯. Rename is INLINE (an
// in-flow Input) rather than a bottom-sheet dialog, so iOS scrolls it above the
// keyboard instead of stranding it behind. Actions reuse the shared provider.
const MobileProjectRow: React.FC<MobileProjectRowProps> = memo(({ project, open, state, onToggle, onLeaveToChat, dragHandle }) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { capabilities } = useInstanceAuthorization();
  const canManageProjects = capabilities.can_manage_projects;
  const canArchive = canManageProjects;
  const canEditAgentsMd = canManageProjects;
  const { renameProject, archiveProject, createSessionForProject } = useWorkbenchProjectsActions();
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuMounted, setMenuMounted] = useState(false);
  // Guards against a double-tap creating two sessions before navigation unmounts.
  const creatingSessionRef = useRef(false);
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(project.display_name);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsMounted, setSettingsMounted] = useState(false);
  const [agentsOpen, setAgentsOpen] = useState(false);
  const [agentsMounted, setAgentsMounted] = useState(false);
  if (menuOpen && !menuMounted) setMenuMounted(true);
  if (settingsOpen && !settingsMounted) setSettingsMounted(true);
  if (agentsOpen && !agentsMounted) setAgentsMounted(true);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const openAgents = useCallback(() => setAgentsOpen(true), []);
  const closeAgents = useCallback(() => setAgentsOpen(false), []);
  // Enter (or blur) commits, then the input unmounts and its blur fires again;
  // Escape cancels and must not let that trailing blur commit the stale draft.
  const handledRef = useRef(false);
  const canChat = capabilities.can_chat && project.capabilities.can_chat;
  // The row's ＋ and the ⋯ menu's New session both start one here.
  const startSession = async () => {
    if (creatingSessionRef.current) return;
    creatingSessionRef.current = true;
    try {
      const session = await createSessionForProject(project.id);
      if (session) {
        onLeaveToChat();
        navigate(`/chat/${encodeURIComponent(session.id)}`);
      }
    } finally {
      creatingSessionRef.current = false;
    }
  };

  useEffect(() => {
    if (renaming) inputRef.current?.focus();
  }, [renaming]);

  const commitRename = async () => {
    if (handledRef.current) return;
    handledRef.current = true;
    const trimmed = draft.trim();
    setRenaming(false);
    if (!trimmed || trimmed === project.display_name) {
      setDraft(project.display_name);
      return;
    }
    try {
      await renameProject(project.id, trimmed);
    } catch {
      // apiFetch already surfaced the error toast.
    }
  };
  const cancelRename = () => {
    handledRef.current = true;
    setRenaming(false);
    setDraft(project.display_name);
  };

  if (renaming) {
    return (
      <div className="flex items-center gap-2 px-4 py-3">
        <Folder className="size-4 shrink-0 text-muted" />
        <Input
          ref={inputRef}
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          onBlur={commitRename}
          onKeyDown={(e) => {
            if (e.key === 'Enter') commitRename();
            if (e.key === 'Escape') cancelRename();
          }}
          placeholder={t('workbench.projectRenamePlaceholder')}
          className="h-8 flex-1 text-sm font-medium"
        />
      </div>
    );
  }

  return (
    <>
      <div className="flex items-center pr-1.5">
        <button
          {...dragHandle}
          type="button"
          onClick={() => onToggle(project.id)}
          aria-expanded={open}
          className="project-drag-header flex min-w-0 flex-1 items-center gap-2.5 px-4 py-3.5 text-left"
        >
          {/* The whole row opens the project, and the folder opens with it: no chevron. */}
          {open
            ? <FolderOpen data-drag-handle={dragHandle?.['aria-describedby'] ? DRAG_HANDLE_HOLD : undefined} className="project-drag-icon size-4 shrink-0 text-cyan-ink" />
            : <Folder data-drag-handle={dragHandle?.['aria-describedby'] ? DRAG_HANDLE_HOLD : undefined} className="project-drag-icon size-4 shrink-0 text-muted" />}
          <span className="min-w-0 flex-1 truncate text-sm font-semibold">{project.display_name}</span>
          {state.sessions !== null && !state.error && (
            <SessionCountBadge count={state.sessions.length} hasMore={Boolean(state.cursor)} />
          )}
        </button>
        {(canChat || canManageProjects) && <Popover open={menuOpen} onOpenChange={setMenuOpen}>
          <PopoverTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t('workbench.projectActions')}
              className="size-8 shrink-0 text-muted"
            >
              <Ellipsis className="size-4" />
            </Button>
          </PopoverTrigger>
          {menuMounted && (
          <PopoverContent align="end" className="w-[200px] p-1">
            {/* New session — first item, as well as the row's ＋ beside this
                menu (ui/design: mobile/workbench-tab/team). Desktop surfaces it as
                the sidebar row's "+", so it stays out of the desktop project menu. */}
            {canChat && <MenuItem
              icon={Plus}
              onClick={() => {
                setMenuOpen(false);
                void startSession();
              }}
            >
              {t('newSession.title')}
            </MenuItem>}
            {canManageProjects && <>
            <MenuItem
              icon={Pencil}
              onClick={() => {
                setMenuOpen(false);
                setDraft(project.display_name);
                handledRef.current = false;
                setRenaming(true);
              }}
            >
              {t('workbench.projectRename')}
            </MenuItem>
            <MenuItem
              icon={Settings2}
              onClick={() => {
                setMenuOpen(false);
                setSettingsOpen(true);
              }}
            >
              {t('workbench.projectSettings')}
            </MenuItem>
            {project.folder_path && canEditAgentsMd && (
              <MenuItem
                icon={FileText}
                onClick={() => {
                  setMenuOpen(false);
                  setAgentsOpen(true);
                }}
              >
                {t('workbench.projectEditAgents')}
              </MenuItem>
            )}
            {canArchive && <MenuItem
              icon={Archive}
              danger
              onClick={async () => {
                setMenuOpen(false);
                if (window.confirm(t('workbench.projectArchiveConfirm', { name: project.display_name }))) {
                  await archiveProject(project.id);
                }
              }}
            >
              {t('workbench.projectArchive')}
            </MenuItem>}
            </>}
          </PopoverContent>
          )}
        </Popover>}
        {canChat && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={() => void startSession()}
            aria-label={t('projects.newSessionIn', { name: project.display_name })}
            className="size-8 shrink-0 text-muted hover:text-foreground"
          >
            <Plus className="size-4" />
          </Button>
        )}
      </div>
      {canManageProjects && settingsMounted && (
        <ProjectSettingsDialog project={project} open={settingsOpen} onClose={closeSettings} onEditAgentsMd={openAgents} />
      )}
      {canManageProjects && agentsMounted && (
        <ProjectAgentsMdDialog project={project} open={agentsOpen} onClose={closeAgents} />
      )}
    </>
  );
}, areMobileProjectRowPropsEqual);
MobileProjectRow.displayName = 'MobileProjectRow';

// Session row: tap to open the chat, ⋯ for the shared session action menu (the
// same items the desktop sidebar and the chat header show — see sessionActions.tsx).
// Rename is inline, keyboard-safe on iOS for the same reason as the project row.
const MobileSessionRow: React.FC<{
  projectId: string | null;
  session: WorkbenchSession;
  unread: number;
  canChat: boolean;
  canManageMetadata: boolean;
  onOpen: (sessionId: string) => void;
  onLeaveToChat: () => void;
}> = memo(({ projectId, session, unread, canChat, canManageMetadata, onOpen, onLeaveToChat }) => {
  const { t } = useTranslation();
  const { renameSession } = useWorkbenchProjectsActions();
  const navigate = useNavigate();
  const [menuOpen, setMenuOpen] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(session.title ?? '');
  const inputRef = useRef<HTMLInputElement | null>(null);
  const handledRef = useRef(false);
  const closeMenu = useCallback(() => setMenuOpen(false), []);

  const { actions, archiveDialog } = useSessionActions({
    session,
    writable: canManageMetadata,
    lifecycleWritable: canChat,
    projectId,
    onRenameStart: () => {
      setDraft(session.title ?? '');
      handledRef.current = false;
      setRenaming(true);
    },
    onOpenSession: (sessionId) => {
      onLeaveToChat();
      navigate(`/chat/${encodeURIComponent(sessionId)}`);
    },
  });
  const archiveDialogOpen = isValidElement<{ open?: boolean }>(archiveDialog) && Boolean(archiveDialog.props.open);
  const [menuMounted, setMenuMounted] = useState(false);
  const [archiveDialogMounted, setArchiveDialogMounted] = useState(false);
  if (menuOpen && !menuMounted) setMenuMounted(true);
  if (archiveDialogOpen && !archiveDialogMounted) setArchiveDialogMounted(true);

  useEffect(() => {
    if (renaming) inputRef.current?.focus();
  }, [renaming]);

  const commitRename = async () => {
    if (handledRef.current) return;
    handledRef.current = true;
    const trimmed = draft.trim();
    setRenaming(false);
    // No-op when unchanged; empty clears to "untitled" server-side (matches desktop).
    if (trimmed === (session.title ?? '').trim()) return;
    try {
      await renameSession(projectId, session.id, trimmed);
    } catch {
      // apiFetch already surfaced the error toast.
    }
  };
  const cancelRename = () => {
    handledRef.current = true;
    setRenaming(false);
  };

  if (renaming) {
    return (
      <div data-flip-id={session.id} className="flex items-center gap-2 px-3 py-2">
        <span className={clsx('size-1.5 shrink-0 rounded-full', DOT[session.agent_status] ?? DOT.idle)} />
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
          className="h-7 flex-1 text-[13px]"
        />
      </div>
    );
  }

  return (
    <div data-flip-id={session.id} className="group/sess flex items-center">
      <button
        type="button"
        onClick={() => onOpen(session.id)}
        className="press press-surface flex min-w-0 flex-1 items-center gap-2.5 rounded-lg px-3 py-2.5 text-left hover:bg-wash active:bg-wash-press"
      >
        <span className={clsx('size-1.5 shrink-0 rounded-full', DOT[session.agent_status] ?? DOT.idle)} />
        <span className="min-w-0 flex-1 truncate text-[13px] font-medium">
          {session.title || `#${session.id.slice(-6)}`}
        </span>
        {session.context_edited === true && (
          <span
            data-session-context-edited=""
            className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-gold-ink"
          >
            {t('chat.contextEditedShortBadge')}
          </span>
        )}
        <SessionPinIndicator pinned={session.pinned} label={t('workbench.sessionPinned')} />
        {/* Read: the count shrinks away as the time fades in (M7). */}
        <Presence show={unread > 0} value={unread}>
          {(count) => (
            <span className="shrink-0 rounded-full bg-mint px-1.5 py-0.5 font-mono text-[10px] font-bold text-primary-foreground">
              {count > 99 ? '99+' : count}
            </span>
          )}
        </Presence>
        <Presence show={unread === 0} kind="fade">
          {() => (
            <span className="shrink-0 text-[10.5px] text-muted">
              {formatRelativeTime(session.last_active_at ?? session.updated_at, t)}
            </span>
          )}
        </Presence>
      </button>
      {canManageMetadata && <Popover open={menuOpen} onOpenChange={setMenuOpen}>
        <PopoverTrigger asChild>
          <SessionActionsTrigger
            label={t('workbench.sessionActions')}
            open={menuOpen}
            variant="bar"
            className="size-8"
          />
        </PopoverTrigger>
        {menuMounted && (
          <SessionActionMenuContent
            actions={mobileSessionActions(actions)}
            label={t('workbench.sessionActions')}
            align="end"
            onClose={closeMenu}
          />
        )}
      </Popover>}
      {archiveDialogMounted && archiveDialog}
    </div>
  );
});
MobileSessionRow.displayName = 'MobileSessionRow';

// Mobile-only Workbench tab: the desktop sidebar on a page — the Owner's Bots strip
// first, then the projects tree flattened into a full-page accordion (ui/design:
// mobile/workbench-tab/team). Tap a project to expand its sessions, tap a session
// to open the chat, ＋ to start a Session there, ⋯ for the rename/archive/
// edit-AGENTS.md actions the desktop exposes via right-click + hover. Shares the
// same data provider (useWorkbenchProjectsTree) as the sidebar (ui/design: mobile/projects/expanded).
const LegacyProjectsPage: React.FC = () => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const {
    capabilities,
  } = useInstanceAuthorization();
  const canCreateProject = canCreateLocalProject(capabilities);
  // Per-session dots only; the feed list itself lives in the sidebar / Inbox.
  const { unreadBySession, unreadLoaded } = useWorkbenchInbox({ feed: false });
  const {
    projects,
    projectsLoaded,
    projectsError,
    refreshProjects,
    activateUnscoped,
    sessionsOf,
    isExpanded,
    toggleExpanded,
    loadMore,
    reloadSessions,
    reorderProjects,
    isReorderingProjects,
  } = useWorkbenchProjectsTree();
  const unscopedActive = capabilities.can_manage_instance;
  useEffect(() => {
    if (!unscopedActive || !activateUnscoped) return;
    return activateUnscoped();
  }, [unscopedActive, activateUnscoped]);
  const unscopedState = sessionsOf(UNSCOPED_SESSIONS_KEY) ?? EMPTY_UNSCOPED_STATE;
  const unscopedRows = unscopedState.sessions ?? null;
  const showUnscopedGroup = projects !== null && Array.isArray(unscopedRows) && unscopedRows.length > 0;
  const [showNewProject, setShowNewProject] = useState(false);
  const [visibleSessionCounts, setVisibleSessionCounts] = useState<MobileProjectsVisibleCounts>(
    () => readMobileProjectsListSnapshot().visibleCounts,
  );
  // Decided once, on the first render: the restore below can consume the
  // inherited place before the effect that reads this runs.
  const [inheritedOnMount] = useState(() => inheritedProjectsListScroll() !== null);
  useEffect(() => {
    // A list this document showed before (a conversation and back) is drawn at
    // once from the provider, so its place is put back now. One a previous
    // document left waits for its rows instead (below).
    const inherited = inheritedOnMount;
    const top = readMobileProjectsListSnapshot().scrollTop;
    const restore = () => writeAppShellScrollTop(appShellScrollElement(), top);
    if (!inherited) restore();
    const frame = inherited ? 0 : requestAnimationFrame(restore);
    markMobileProjectsListRestored();
    const scrollEl = appShellScrollElement();
    const onScroll = () => rememberMobileProjectsListScroll(readAppShellScrollTop(scrollEl));
    scrollEl?.addEventListener?.('scroll', onScroll, { passive: true });
    // The reader's own scrolling outranks a place still waiting to be restored.
    const giveUpRestore = () => consumeInheritedProjectsListScroll();
    const inputs = ['wheel', 'touchmove', 'keydown'] as const;
    if (inherited) for (const type of inputs) window.addEventListener(type, giveUpRestore, { capture: true, passive: true });
    return () => {
      cancelAnimationFrame(frame);
      scrollEl?.removeEventListener?.('scroll', onScroll);
      for (const type of inputs) window.removeEventListener(type, giveUpRestore, { capture: true });
    };
  }, [inheritedOnMount]);

  // The place a previous document left the list at, written once, before the
  // first frame that can hold it. The projects it left open are open from the
  // first render that has the list, but one whose rows were not stored draws a
  // shorter skeleton until they come, so a place near the end waits for them.
  // Once the list has settled (live, and no open project still waiting), the
  // place is written even if the list is shorter now: the nearest it has.
  const listShown = projects !== null;
  const listSettled = listShown && projectsLoaded && !(projects ?? []).some((project) => {
    if (!isExpanded(project.id)) return false;
    const state = sessionsOf(project.id);
    return state.loading && !state.sessions?.length;
  });
  useLayoutEffect(() => {
    if (!listShown) return;
    const top = inheritedProjectsListScroll();
    if (top === null) return;
    const scroller = appShellScrollElement();
    const room = (scroller?.scrollHeight ?? 0) - (scroller?.clientHeight ?? 0);
    if (room < top && !listSettled) return;
    consumeInheritedProjectsListScroll();
    writeAppShellScrollTop(scroller, top);
  });

  useEffect(() => {
    rememberMobileProjectsListCounts(visibleSessionCounts);
    return () => {
      rememberMobileProjectsListOnPageLeave({
        visibleCounts: visibleSessionCounts,
        scrollTop: readMobileProjectsListSnapshot().scrollTop,
      });
    };
  }, [visibleSessionCounts]);

  const visibleSessionCountsRef = useLatestRef(visibleSessionCounts);
  const captureListForChatReturn = useCallback(() => {
    holdMobileProjectsListForChatReturn({
      visibleCounts: visibleSessionCountsRef.current,
      scrollTop: readAppShellScrollTop(appShellScrollElement()),
    });
  }, [visibleSessionCountsRef]);

  const openSession = useCallback((sessionId: string) => {
    captureListForChatReturn();
    navigate(`/chat/${encodeURIComponent(sessionId)}`);
  }, [captureListForChatReturn, navigate]);

  const toggleProject = useCallback((projectId: string) => {
    const willCollapse = isExpanded(projectId);
    if (willCollapse) {
      setVisibleSessionCounts((prev) => clearProjectVisibleCount(prev, projectId));
    }
    toggleExpanded(projectId);
  }, [isExpanded, toggleExpanded]);
  const revealMoreSessions = (projectId: string, state: ProjectSessionsState, visibleCount: number, loadedCount: number) => {
    setVisibleSessionCounts((prev) => ({
      ...prev,
      [projectId]: revealMoreVisibleCount(visibleCount),
    }));
    if (loadedCount <= visibleCount && state.cursor) {
      loadMore(projectId);
    }
  };

  const list = projects ?? [];
  // The list's skeleton, and the fade its cards take where it was.
  const projectsSkeleton = projects === null && !projectsError;
  const projectsHandover = useSkeletonHandover(projectsSkeleton);
  // The tree as its motion follows it (M7; see `treeMotion`).
  const tree = treeMotion(projects, (projectId) => {
    const open = isExpanded(projectId);
    const state = sessionsOf(projectId);
    const all = state.sessions ?? [];
    const shown = visibleSessionCountFor(visibleSessionCounts, projectId);
    return {
      open,
      rows: state.loading && all.length === 0 ? null : all.slice(0, shown),
      more: (all.length > shown || !!state.cursor) && !state.loadingMore,
    };
  });
  // New project sits at the end of the Projects title's row, the same height as the title.
  const newProjectButton = canCreateProject ? (
    <Button
      type="button"
      variant="ghost"
      size="icon"
      onClick={() => setShowNewProject(true)}
      aria-label={t('projects.newProject')}
      title={t('projects.newProject')}
      className="size-8 text-muted hover:text-foreground"
    >
      <FolderPlus className="size-[18px]" />
    </Button>
  ) : null;

  return (
    <div className="mx-auto flex max-w-xl flex-col gap-6">
    {/* The strip draws nothing for a reader without Bots. Both sections are titled
        alike (PageSectionTitle). */}
    <BotStrip unreadBySession={unreadBySession} placement="page" />
    <div className="flex flex-col gap-2">
      <PageSectionTitle title={t('projects.title')} action={newProjectButton} />

      {/* The provider often has projects cached already (it's mounted app-wide),
          so this loading flash only shows on a genuine cold start. */}
      {projectsSkeleton && <MobileProjectCardsSkeleton rows={4} />}
      {/* Also over the last known list painted from the local snapshot: those
          rows are not a load, so a failed one still offers its retry. */}
      {projectsError && (list.length === 0 || !projectsLoaded) && (
        <button
          type="button"
          onClick={() => void refreshProjects()}
          className="flex items-center justify-center gap-2 rounded-xl border border-edge bg-surface px-4 py-10 text-sm text-muted transition hover:text-foreground shadow-elevation-0"
        >
          <RotateCw className="size-4" />
          {t('projects.loadFailed')}
        </button>
      )}
      {projects !== null && list.length === 0 && !showUnscopedGroup && !projectsError && (
        <div className="rounded-xl border border-edge bg-surface px-4 py-10 text-center text-sm text-muted shadow-elevation-0">
          {t('projects.empty')}
        </div>
      )}

      {list.length > 0 && <FlipList ids={tree.ids} group={tree.group} className="flex flex-col gap-2">
      <SortableProjectList projects={list} mobile
        disabled={!capabilities.can_manage_projects || isReorderingProjects}
        onReorder={reorderProjects}
      >
      {(project, dragHandle) => {
        const open = isExpanded(project.id);
        const state = sessionsOf(project.id);
        const allSessionRows = state.sessions ?? [];
        const visibleSessionCount = visibleSessionCountFor(visibleSessionCounts, project.id);
        const sessionRows = allSessionRows.slice(0, visibleSessionCount);
        const hasHiddenCachedSessions = allSessionRows.length > visibleSessionCount;
        const hasMoreSessions = hasHiddenCachedSessions || !!state.cursor;
        return (
          <div key={project.id} data-flip-id={`project:${project.id}`} className={clsx('overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', projectsHandover)}>
            <MobileProjectRow
              dragHandle={dragHandle}
              project={project}
              open={open}
              state={state}
              onToggle={toggleProject}
              onLeaveToChat={captureListForChatReturn}
            />

            {open && (
              <div className="flex flex-col gap-0.5 border-t border-border px-2 py-2">
                {state.loading && allSessionRows.length === 0 && <MobileSessionRowsSkeleton rows={3} />}
                {state.error && allSessionRows.length === 0 && (
                  <button
                    type="button"
                    onClick={() => reloadSessions(project.id)}
                    className="flex items-center justify-center gap-2 rounded-lg px-3 py-3 text-[13px] text-muted transition hover:text-foreground"
                  >
                    <RotateCw className="size-3.5" />
                    {t('projects.loadFailed')}
                  </button>
                )}
                {state.sessions !== null && allSessionRows.length === 0 && !state.loading && !state.error && (
                  <div className="px-3 py-3 text-center text-[13px] text-muted">{t('projects.noSessions')}</div>
                )}
                <SkeletonHandoverRows skeleton={state.loading && allSessionRows.length === 0} className="flex flex-col gap-0.5">
                  {sessionRows.map((session) => (
                    <MobileSessionRow
                      key={session.id}
                      projectId={project.id}
                      session={session}
                      unread={unreadBySession[session.id] ?? 0}
                      canChat={capabilities.can_chat && project.capabilities.can_chat}
                      canManageMetadata={capabilities.can_manage_projects || project.capabilities.can_chat}
                      onOpen={openSession}
                      onLeaveToChat={captureListForChatReturn}
                    />
                  ))}
                </SkeletonHandoverRows>
                {hasMoreSessions && state.loadingMore && <MobileSessionRowsSkeleton rows={2} />}
                {hasMoreSessions && !state.loadingMore && (
                  <button
                    type="button"
                    data-flip-id={`more:${project.id}`}
                    onClick={() => revealMoreSessions(project.id, state, visibleSessionCount, allSessionRows.length)}
                    className="flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06]"
                  >
                    <ChevronDown className="size-3.5" />
                    {t('projects.loadMore')}
                  </button>
                )}
              </div>
            )}
          </div>
        );
      }}
      </SortableProjectList>
      </FlipList>}

      {showUnscopedGroup && (() => {
        const open = isExpanded(UNSCOPED_SESSIONS_KEY);
        const allSessionRows = unscopedRows;
        const visibleSessionCount = visibleSessionCountFor(visibleSessionCounts, UNSCOPED_SESSIONS_KEY);
        const sessionRows = allSessionRows.slice(0, visibleSessionCount);
        const hasHiddenCachedSessions = allSessionRows.length > visibleSessionCount;
        const hasMoreSessions = hasHiddenCachedSessions || !!unscopedState.cursor;
        return (
          <div
            data-unscoped-sessions-group=""
            data-flip-id={`project:${UNSCOPED_SESSIONS_KEY}`}
            className={clsx('overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', projectsHandover)}
          >
            <div className="flex items-center pr-1.5">
              <button
                type="button"
                onClick={() => toggleProject(UNSCOPED_SESSIONS_KEY)}
                aria-expanded={open}
                className="flex min-w-0 flex-1 items-center gap-2.5 px-4 py-3.5 text-left"
              >
                {/* Matches Project rows (no chevron): a quiet MessageSquare sits in the folder slot so names align. */}
                <MessageSquare
                  className={clsx(
                    'size-4 shrink-0',
                    open ? 'text-cyan-ink' : 'text-muted',
                  )}
                />
                <span className="min-w-0 flex-1 truncate text-sm font-semibold">
                  {t('workbench.unscopedSessions.title')}
                </span>
                {!unscopedState.error && (
                  <SessionCountBadge count={allSessionRows.length} hasMore={Boolean(unscopedState.cursor)} />
                )}
              </button>
            </div>

            {open && (
              <div className="flex flex-col gap-0.5 border-t border-border px-2 py-2">
                <SkeletonHandoverRows skeleton={false} className="flex flex-col gap-0.5">
                  {sessionRows.map((session) => (
                    <MobileSessionRow
                      key={session.id}
                      projectId={null}
                      session={session}
                      unread={
                        unreadLoaded
                          ? (unreadBySession[session.id] ?? 0)
                          : (unreadBySession[session.id] ?? session.unread ?? 0)
                      }
                      canChat={capabilities.can_chat}
                      canManageMetadata={capabilities.can_manage_projects || capabilities.can_chat}
                      onOpen={openSession}
                      onLeaveToChat={captureListForChatReturn}
                    />
                  ))}
                </SkeletonHandoverRows>
                {hasMoreSessions && unscopedState.loadingMore && <MobileSessionRowsSkeleton rows={2} />}
                {hasMoreSessions && !unscopedState.loadingMore && (
                  <button
                    type="button"
                    data-flip-id={`more:${UNSCOPED_SESSIONS_KEY}`}
                    onClick={() => revealMoreSessions(UNSCOPED_SESSIONS_KEY, unscopedState, visibleSessionCount, allSessionRows.length)}
                    className="flex items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06]"
                  >
                    <ChevronDown className="size-3.5" />
                    {t('projects.loadMore')}
                  </button>
                )}
              </div>
            )}
          </div>
        );
      })()}

      <ArchivedChatsRow variant="phone" onOpen={captureListForChatReturn} />

      {showNewProject && canCreateProject && (
        <NewProjectDialog
          onClose={() => setShowNewProject(false)}
          onCreated={() => setShowNewProject(false)}
        />
      )}
    </div>
    </div>
  );
};

export const ProjectsPage: React.FC = () => {
  const topicListEnabled = useTopicListEnabled();
  if (topicListEnabled) {
    return <TopicsWorkbenchPage />;
  }
  return <LegacyProjectsPage />;
};
