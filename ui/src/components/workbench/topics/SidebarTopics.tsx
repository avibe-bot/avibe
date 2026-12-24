import { memo, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { Link, useLocation, useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Archive,
  ChevronDown,
  ChevronRight,
  CodeXml,
  Ellipsis,
  FileText,
  Folder,
  FolderOpen,
  FolderPlus,
  Pencil,
  Plus,
  RotateCw,
  Search,
  Settings2,
} from 'lucide-react';
import clsx from 'clsx';

import { useAppLaunch } from '@/apps/useAppLaunch';
import { Button } from '@/components/ui/button';
import { FlipList } from '@/components/ui/flip-list';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { useSkeletonHandover } from '@/components/ui/skeleton-handover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useSidebarSectionOpen } from '@/lib/sidebarSectionsMemory';
import {
  TopicListHoldProvider,
  useCommitOwnTopicAction,
  useHeldTopicTree,
  useHoldTopicList,
  useTopicListHoldController,
} from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';
import { useTopicList } from '@/lib/topicList/useTopicList';
import { useTopicUnread } from '@/lib/topicList/useTopicUnread';
import { useLatestRef } from '@/lib/useLatestRef';

import { ArchivedChatsRow } from '../ArchivedChatsRow';
import { ProjectAgentsMdDialog } from '../ProjectAgentsMdDialog';
import { ProjectSettingsDialog } from '../ProjectSettingsDialog';
import { SortableProjectList, type ProjectDragHandle } from '../SortableProjectList';
import { SidebarProjectRowsSkeleton, SkeletonHandoverRows } from '../listSkeletons';
import { SidebarTopicRow, SidebarTopicRowsSkeleton } from './SidebarTopicRow';
import { TopicCount } from './TopicCount';
import { NewTopicPicker, type NewTopicPickerHandle } from './NewTopicPicker';
import { TopicPlusMenu } from './TopicPlusMenu';
import { TopicRowMenu } from './TopicRowMenu';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import type { TopicMenuHandler, TopicMenuMode } from './topicMenuTypes';
import { topicsTreeMotion } from './topicsTreeMotion';

const SIDEBAR_ROOT_PREVIEW_LIMIT = 5;
const SIDEBAR_PROJECT_PREVIEW_LIMIT = 8;

const SIDEBAR_ALL_ROW_CLASS =
  'flex items-center gap-1 rounded-md py-1.5 pr-2 text-scope-meta font-medium text-muted transition-colors hover:bg-wash hover:text-foreground';

const SidebarTopicGroup = memo(function SidebarTopicGroup({
  project,
  open,
  rows,
  total,
  loading,
  error,
  showAll,
  activeSessionId,
  canChat,
  canManageMetadata,
  canManageProjects,
  canOpenInEditor,
  onToggle,
  onReload,
  onNewTopic,
  newTopicOpen,
  onNavigate,
  onTopicMenu,
  activeMenuSessionId,
  renamingSessionId,
  onRenameDone,
  dragHandle,
  className,
}: {
  project: WorkbenchProject;
  open: boolean;
  rows: TopicRowData[] | null;
  total: number;
  loading: boolean;
  error: boolean;
  showAll: boolean;
  activeSessionId: string | null;
  canChat: boolean;
  canManageMetadata: boolean;
  canManageProjects: boolean;
  canOpenInEditor: boolean;
  onToggle: (projectId: string) => void;
  onReload: (projectId: string) => void;
  onNewTopic: (projectId: string, anchor: HTMLElement) => void;
  /** Its ＋ is open, so it stays in sight without the pointer. */
  newTopicOpen: boolean;
  onNavigate: (path: string) => void;
  onTopicMenu?: TopicMenuHandler;
  activeMenuSessionId?: string | null;
  renamingSessionId?: string | null;
  onRenameDone?: () => void;
  dragHandle?: ProjectDragHandle;
  className?: string;
}) {
  const { t } = useTranslation();
  const launchApp = useAppLaunch('file-browser');
  const { renameProject, archiveProject } = useWorkbenchProjectsActions();
  const commitOwnAction = useCommitOwnTopicAction();
  const unread = useTopicUnread();
  const surfaceActiveRef = useLatestRef(useRouteSurfaceActive());

  const [renaming, setRenaming] = useState(false);
  const [renameDraft, setRenameDraft] = useState(project.display_name);
  const [menuOpen, setMenuOpen] = useState(false);
  const [menuMounted, setMenuMounted] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsMounted, setSettingsMounted] = useState(false);
  const [agentsMdOpen, setAgentsMdOpen] = useState(false);
  const [agentsMdMounted, setAgentsMdMounted] = useState(false);
  if (menuOpen && !menuMounted) setMenuMounted(true);
  if (settingsOpen && !settingsMounted) setSettingsMounted(true);
  if (agentsMdOpen && !agentsMdMounted) setAgentsMdMounted(true);
  useHoldTopicList(menuOpen || renaming);

  const renameInputRef = useRef<HTMLInputElement | null>(null);
  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const openAgentsMd = useCallback(() => setAgentsMdOpen(true), []);
  const closeAgentsMd = useCallback(() => setAgentsMdOpen(false), []);

  useEffect(() => {
    if (renaming) renameInputRef.current?.focus();
  }, [renaming]);

  const commitRename = async () => {
    if (!surfaceActiveRef.current) return;
    const trimmed = renameDraft.trim();
    if (!trimmed || trimmed === project.display_name) {
      setRenaming(false);
      setRenameDraft(project.display_name);
      return;
    }
    await renameProject(project.id, trimmed);
    setRenaming(false);
  };

  const shownRows = open ? (rows ?? []).slice(0, SIDEBAR_PROJECT_PREVIEW_LIMIT) : [];
  const shownIds = shownRows.map((row) => row.id);
  // Keep total unread visible on the header whenever closed OR open without loaded rows (loading/error).
  const headerUnread = !open || rows === null || (error && shownRows.length === 0) ? unread.total(project.id) : 0;
  const beyondUnread = open && showAll ? unread.beyond(project.id, shownIds) : 0;
  const rowsLoading = (loading || rows === null) && shownRows.length === 0 && !error;

  return (
    <div data-topic-group={project.id} className={clsx('flex flex-col gap-0.5', className)}>
      <div
        data-settings-interaction-owner="true"
        data-flip-id={`project:${project.id}`}
        className="group flex items-center gap-1.5 rounded-md py-1.5 pl-[13px] pr-2 transition hover:bg-wash"
        title={project.folder_path}
        onContextMenu={(event) => {
          if (renaming || !canManageProjects) return;
          event.preventDefault();
          setMenuOpen(true);
        }}
      >
        {renaming ? (
          <div className="flex flex-1 items-center gap-1.5">
            {open ? (
              <FolderOpen className="size-3.5 shrink-0 text-cyan-ink" />
            ) : (
              <Folder className="size-3.5 shrink-0 text-muted" />
            )}
            <Input
              ref={renameInputRef}
              value={renameDraft}
              onChange={(e) => setRenameDraft(e.target.value)}
              onBlur={() => void commitRename()}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void commitRename();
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
            aria-expanded={open}
            className="project-drag-header flex min-w-0 flex-1 items-center gap-1.5 text-left"
          >
            {open ? (
              <FolderOpen className="project-drag-icon size-3.5 shrink-0 text-cyan-ink" />
            ) : (
              <Folder className="project-drag-icon size-3.5 shrink-0 text-muted" />
            )}
            <span className="pointer-events-none flex-1 truncate text-scope-body font-medium text-foreground">
              {project.display_name}
            </span>
          </button>
        )}

        {!renaming && (
          <>
            {canManageProjects && (
              <Popover open={menuOpen} onOpenChange={setMenuOpen}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    data-settings-interaction-owner="true"
                    aria-label={t('workbench.projectActions')}
                    className={clsx(
                      'flex size-5 shrink-0 items-center justify-center rounded-md text-muted transition',
                      'opacity-0 group-hover:opacity-100 hover:bg-wash hover:text-foreground',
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
                    {project.folder_path && (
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
                          void launchApp({
                            appId: 'editor',
                            title: project.display_name,
                            params: { rootDir: project.folder_path },
                          });
                        }}
                        className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-foreground transition hover:bg-wash"
                      >
                        <CodeXml className="size-3 text-muted" />
                        {t('workbench.projectOpenInEditor')}
                      </button>
                    )}
                    <button
                      type="button"
                      onClick={async () => {
                        setMenuOpen(false);
                        if (window.confirm(t('workbench.projectArchiveConfirm', { name: project.display_name }))) {
                          await archiveProject(project.id);
                          commitOwnAction({ project: project.id });
                        }
                      }}
                      className="flex w-full items-center gap-2 rounded px-2 py-1.5 text-left text-[12px] text-pink-ink transition hover:bg-pink/[0.08]"
                    >
                      <Archive className="size-3" />
                      {t('workbench.projectArchive')}
                    </button>
                  </PopoverContent>
                )}
              </Popover>
            )}
            {canChat && (
              <button
                type="button"
                data-settings-interaction-owner="true"
                aria-label={t('topics.new.inProject', { name: project.display_name })}
                aria-haspopup="dialog"
                aria-expanded={newTopicOpen}
                onClick={(event) => onNewTopic(project.id, event.currentTarget)}
                className={clsx(
                  'flex size-5 shrink-0 items-center justify-center rounded-md text-muted opacity-0 transition hover:bg-wash hover:text-foreground group-hover:opacity-100 focus-visible:opacity-100',
                  newTopicOpen && 'opacity-100',
                )}
              >
                <Plus className="size-3" />
              </button>
            )}
            {/* Closed (or loading/errored open) Project carries its total unread at the right edge. */}
            <TopicCount count={headerUnread} className="pointer-events-none" />
          </>
        )}
      </div>

      {/* Closed Project: NOTHING stands below it (unread rule 1). */}
      {open && (
        <div className="flex flex-col gap-0.5 pb-0.5">
          {rowsLoading && <SidebarTopicRowsSkeleton rows={3} />}
          {error && shownRows.length === 0 && !rowsLoading && (
            <button
              type="button"
              onClick={() => onReload(project.id)}
              className="flex items-center gap-1.5 rounded-md py-1.5 pl-[26px] pr-2.5 text-left text-[11px] text-muted transition hover:text-foreground"
            >
              <RotateCw className="size-3 shrink-0" />
              {t('projects.loadFailed')}
            </button>
          )}
          {rows !== null && shownRows.length === 0 && !loading && !error && (
            <div className="px-3 py-2 pl-[26px] text-[11px] italic text-muted">{t('workbench.sessionsEmpty')}</div>
          )}
          <SkeletonHandoverRows skeleton={rowsLoading} className="flex flex-col gap-0.5">
            {shownRows.map((topic) => (
              <SidebarTopicRow
                key={topic.id}
                topic={topic}
                inGroup
                active={activeSessionId === topic.id}
                unread={unread.of(topic.id)}
                canManageMetadata={canManageMetadata}
                menuOpen={activeMenuSessionId === topic.id}
                onNavigate={onNavigate}
                onMenu={onTopicMenu}
                renaming={renamingSessionId === topic.id}
                onRenameDone={onRenameDone}
              />
            ))}
          </SkeletonHandoverRows>
          {showAll && (
            <Link
              to={`/topics/${encodeURIComponent(project.id)}`}
              data-topics-all=""
              data-flip-id={`more:${project.id}`}
              className={clsx(SIDEBAR_ALL_ROW_CLASS, 'pl-[52px]')}
            >
              <span className="pointer-events-none">{t('topics.all', { count: Math.max(total, shownRows.length) })}</span>
              <ChevronRight className="pointer-events-none size-3 shrink-0" aria-hidden="true" />
              <span className="pointer-events-none ml-auto flex items-center">
                <TopicCount count={beyondUnread} />
              </span>
            </Link>
          )}
        </div>
      )}

      {canManageProjects && settingsMounted && (
        <ProjectSettingsDialog
          project={project}
          open={settingsOpen}
          onClose={closeSettings}
          onEditAgentsMd={openAgentsMd}
        />
      )}
      {canManageProjects && agentsMdMounted && (
        <ProjectAgentsMdDialog
          project={project}
          open={agentsMdOpen}
          onClose={closeAgentsMd}
        />
      )}
    </div>
  );
});

export interface SidebarTopicsProps {
  onOpenSearch?: () => void;
  /** The section's one plus (provided by C1's TopicPlusMenu; falls back to today's New Project button). */
  plus?: ReactNode;
  /** Opens a topic's action menu (popover on ⋯/right-click, sheet on touch/iPad long press). */
  onTopicMenu?: TopicMenuHandler;
  /** True while a row menu or move list is open so the list stays still underneath. */
  menuOpen?: boolean;
  /** Session id whose action popover is currently open (keeps its ⋯ visible). */
  activeMenuSessionId?: string | null;
  /** Session id currently in inline-rename mode. */
  renamingSessionId?: string | null;
  /** Called when inline rename finishes or cancels. */
  onRenameDone?: () => void;
  /** Override for a Project row's ＋ button (provided by C2). */
  onNewTopicInProject?: (projectId: string) => void;
}

/**
 * The 「话题」 section in the desktop sidebar (ui/design: topics/one-list/desktop-main).
 * Stands in place of 项目 only when `useTopicListEnabled()` is on.
 */
export function SidebarTopics({
  onOpenSearch,
  plus,
  onTopicMenu,
  menuOpen = false,
  activeMenuSessionId,
  renamingSessionId,
  onRenameDone,
  onNewTopicInProject,
}: SidebarTopicsProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const navigateRef = useLatestRef(navigate);
  const stableNavigate = useCallback((path: string) => navigateRef.current(path), [navigateRef]);
  const location = useLocation();
  const activeSessionId = location.pathname.startsWith('/chat/')
    ? decodeURIComponent(location.pathname.slice('/chat/'.length))
    : null;
  const surfaceActive = useRouteSurfaceActive();
  const { capabilities } = useInstanceAuthorization();
  const canChat = capabilities.can_chat;
  const canUseApps = capabilities.can_chat;
  const canManageProjects = capabilities.can_manage_projects;

  const topicList = useTopicList({ active: surfaceActive });
  const unread = useTopicUnread();
  const { reorderProjects, isReorderingProjects } = useWorkbenchProjectsActions();
  const [topicsOpen, setTopicsOpen] = useSidebarSectionOpen('projects');
  const [menuState, setMenuState] = useState<{
    topic: TopicRowData;
    anchorEl: HTMLElement | null;
    mode: TopicMenuMode;
  } | null>(null);
  const [localRenamingId, setLocalRenamingId] = useState<string | null>(null);
  const listRef = useRef<HTMLDivElement | null>(null);

  const hold = useTopicListHoldController({
    externalHold: menuOpen,
    scrollElementRef: listRef,
  });

  const effectiveOnTopicMenu = useCallback<TopicMenuHandler>(
    (topic, anchorEl, mode) => {
      if (onTopicMenu) {
        onTopicMenu(topic, anchorEl, mode);
        return;
      }
      if (!hasTopicRowMenuActions(topic)) return;
      setMenuState({ topic, anchorEl, mode: mode ?? 'popover' });
    },
    [onTopicMenu],
  );

  const effectiveActiveMenuSessionId = activeMenuSessionId ?? menuState?.topic.id ?? null;
  const effectiveRenamingId = renamingSessionId !== undefined ? renamingSessionId : localRenamingId;
  const effectiveOnRenameDone = useCallback(() => {
    if (onRenameDone) onRenameDone();
    else setLocalRenamingId(null);
  }, [onRenameDone]);

  const handleToggleProject = useCallback(
    (projectId: string) => {
      // Opening/closing a Project is adopted per-group by `useHeldTopicTree`
      // without disturbing waiting rows in the root or other Projects.
      topicList.toggle(projectId);
    },
    [topicList],
  );

  const handleReorderProjects = useCallback(
    async (order: string[], expectedOrder: string[]) => {
      const pending = reorderProjects(order, expectedOrder);
      // Provider applies the reordered Projects optimistically at once; commit immediately
      // so the drop does not snap back, then again on settle to cover a server refusal.
      hold.commitOwnAction({ projectOrder: true });
      await pending;
      hold.commitOwnAction({ projectOrder: true });
    },
    [hold, reorderProjects],
  );

  const pickerRef = useRef<NewTopicPickerHandle>(null);
  const [newTopicPlace, setNewTopicPlace] = useState<string | null | undefined>(undefined);
  const projectsRef = useLatestRef(topicList.projects);
  const handleNewTopicInProject = useCallback(
    (projectId: string, anchor: HTMLElement) => {
      if (onNewTopicInProject) {
        onNewTopicInProject(projectId);
        return;
      }
      const project = projectsRef.current?.find((entry) => entry.id === projectId);
      if (project) pickerRef.current?.open({ project, anchor });
    },
    [onNewTopicInProject, projectsRef],
  );

  const handleOpenSession = useCallback(
    (sessionId: string) => {
      stableNavigate(`/chat/${encodeURIComponent(sessionId)}`);
    },
    [stableNavigate],
  );

  const handleArchivedTopic = useCallback(
    (topic: TopicRowData) => {
      if (activeSessionId === topic.id) {
        stableNavigate('/inbox');
      }
    },
    [activeSessionId, stableNavigate],
  );

  const handleCreatedProject = useCallback(() => {
    setTopicsOpen(true);
  }, [setTopicsOpen]);

  const liveRoot = topicList.group(null);
  const liveRootShownCount = liveRoot.rows ? Math.min(liveRoot.rows.length, SIDEBAR_ROOT_PREVIEW_LIMIT) : 0;

  const held = useHeldTopicTree(hold, {
    root: {
      rows: liveRoot.rows,
      limit: SIDEBAR_ROOT_PREVIEW_LIMIT,
      total: liveRoot.total,
      hasMore: liveRoot.hasMore,
      showAll: liveRootShownCount > 0 && (liveRoot.total > liveRootShownCount || liveRoot.hasMore),
    },
    projects: topicList.projects
      ? topicList.projects.map((project) => {
          const open = topicList.isOpen(project.id);
          const group = topicList.group(project.id);
          const rows = open ? group.rows : [];
          const shownCount = rows ? Math.min(rows.length, SIDEBAR_PROJECT_PREVIEW_LIMIT) : 0;
          return {
            project,
            open,
            slice: {
              rows,
              limit: SIDEBAR_PROJECT_PREVIEW_LIMIT,
              total: group.total,
              hasMore: group.hasMore,
              showAll: open && shownCount > 0 && (group.total > shownCount || group.hasMore),
            },
          };
        })
      : null,
  });

  const heldProjects = useMemo(() => held.projects ?? [], [held.projects]);
  const rootRows = held.root.rows ?? [];
  const rootShownIds = rootRows.map((row) => row.id);
  const rootBeyondUnread = held.root.showAll ? unread.beyond(null, rootShownIds) : 0;
  // Folded section carries the total unread on its heading; unfolded carries none (unread rule 4).
  const foldedUnread = topicsOpen ? 0 : unread.all();

  const rootPending = liveRoot.rows === null && !liveRoot.error;
  const projectsSkeleton =
    (topicList.projects === null && !topicList.projectsError) ||
    (heldProjects.length === 0 && rootRows.length === 0 && rootPending && !topicList.projectsError);
  const projectsHandover = useSkeletonHandover(projectsSkeleton);

  const heldByProjectId = useMemo(
    () => new Map(heldProjects.map((entry) => [entry.project.id, entry])),
    [heldProjects],
  );

  const motion = useMemo(
    () =>
      topicsTreeMotion(
        rootRows,
        held.root.showAll,
        held.projects ? heldProjects.map((entry) => entry.project) : null,
        (projectId) => {
          const entry = heldByProjectId.get(projectId);
          const group = topicList.group(projectId);
          const open = entry?.open ?? false;
          const rows = entry?.slice.rows ?? null;
          return {
            open,
            rows: open && group.loading && !rows?.length ? null : rows,
            more: Boolean(entry?.slice.showAll),
          };
        },
      ),
    [held.projects, held.root.showAll, heldByProjectId, heldProjects, rootRows, topicList],
  );

  const defaultPlus = <TopicPlusMenu variant="sidebar" onProjectCreated={handleCreatedProject} />;

  const showEmpty =
    topicList.projects !== null &&
    heldProjects.length === 0 &&
    rootRows.length === 0 &&
    liveRoot.rows !== null &&
    !liveRoot.loading &&
    !topicList.projectsError &&
    !liveRoot.error;

  const hasVisibleList = rootRows.length > 0 || heldProjects.length > 0;
  const showProjectsError = Boolean(topicList.projectsError);
  const showRootError = liveRoot.error && rootRows.length === 0 && !topicList.projectsError;

  return (
    <TopicListHoldProvider controller={hold}>
      <div data-sidebar-topics="" className="flex min-h-0 flex-1 flex-col gap-1.5">
        <div data-topics-heading="" className="flex items-center px-1">
          <button
            type="button"
            className="flex h-7 min-w-0 flex-1 items-center gap-2 text-left font-mono text-[10px] font-bold uppercase tracking-[0.18em] text-muted transition-colors hover:text-foreground"
            aria-expanded={topicsOpen}
            aria-controls="workbench-topic-list"
            onClick={() => setTopicsOpen(!topicsOpen)}
          >
            <span className="pointer-events-none truncate">{t('topics.title')}</span>
            <TopicCount count={foldedUnread} className="pointer-events-none" />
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
            {plus ?? defaultPlus}
          </div>
          <button
            type="button"
            tabIndex={-1}
            aria-hidden="true"
            className="ml-0.5 flex h-7 w-3.5 shrink-0 items-center justify-center text-muted transition-colors hover:text-foreground"
            onClick={() => setTopicsOpen(!topicsOpen)}
          >
            <ChevronDown className={clsx('size-3.5 shrink-0 transition-transform', !topicsOpen && '-rotate-90')} />
          </button>
        </div>

        <div
          ref={listRef}
          id="workbench-topic-list"
          aria-hidden={!topicsOpen || undefined}
          className={clsx(
            'flex min-h-0 flex-1 flex-col gap-0.5 overflow-y-auto pr-0.5',
            !topicsOpen && 'hidden',
          )}
          {...hold.bind}
        >
          {topicsOpen && (
            <>
              {projectsSkeleton && <SidebarProjectRowsSkeleton rows={4} />}
              {/* Over a loaded list, render retry below the rows so a failed re-read never shifts rows under the pointer. */}
              {showProjectsError && !hasVisibleList && (
                <button
                  type="button"
                  onClick={() => topicList.reload(null)}
                  className="flex items-center gap-1.5 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-left text-[11px] text-destructive-ink transition hover:bg-destructive/[0.1]"
                >
                  <RotateCw className="size-3 shrink-0" />
                  {t('workbench.projectsLoadError')}
                </button>
              )}
              {showRootError && !hasVisibleList && (
                <button
                  type="button"
                  onClick={() => topicList.reload(null)}
                  className="flex items-center gap-1.5 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-left text-[11px] text-destructive-ink transition hover:bg-destructive/[0.1]"
                >
                  <RotateCw className="size-3 shrink-0" />
                  {t('projects.loadFailed')}
                </button>
              )}
              {showEmpty && (
                <div className="flex items-center gap-[7px] rounded-md px-1.5 py-[7px]">
                  <FolderPlus className="size-[14px] shrink-0 text-muted" />
                  <span className="min-w-0 truncate text-[11px] text-muted">{t('workbench.projectsEmpty')}</span>
                </div>
              )}

              {hasVisibleList && (
                <FlipList ids={motion.ids} group={motion.group} className="flex flex-col gap-0.5">
                  {rootRows.length > 0 && (
                    <div data-topic-root="" className="flex flex-col gap-0.5">
                      {rootRows.map((topic) => (
                        <SidebarTopicRow
                          key={topic.id}
                          topic={topic}
                          inGroup={false}
                          active={activeSessionId === topic.id}
                          unread={unread.of(topic.id)}
                          canManageMetadata={canManageProjects || topic.capabilities.can_edit || topic.capabilities.can_move}
                          menuOpen={effectiveActiveMenuSessionId === topic.id}
                          onNavigate={stableNavigate}
                          onMenu={effectiveOnTopicMenu}
                          renaming={effectiveRenamingId === topic.id}
                          onRenameDone={effectiveOnRenameDone}
                        />
                      ))}
                      {held.root.showAll && (
                        <Link
                          to="/topics/root"
                          data-topics-all=""
                          data-flip-id="more:root"
                          className={clsx(SIDEBAR_ALL_ROW_CLASS, 'pl-9')}
                        >
                          <span className="pointer-events-none">{t('topics.all', { count: Math.max(held.root.total, rootRows.length) })}</span>
                          <ChevronRight className="pointer-events-none size-3 shrink-0" aria-hidden="true" />
                          <span className="pointer-events-none ml-auto flex items-center">
                            <TopicCount count={rootBeyondUnread} />
                          </span>
                        </Link>
                      )}
                    </div>
                  )}

                  {heldProjects.length > 0 && (
                    <SortableProjectList
                      projects={heldProjects.map((entry) => entry.project)}
                      disabled={!canManageProjects || isReorderingProjects}
                      onReorder={handleReorderProjects}
                    >
                      {(project, dragHandle) => {
                        const entry = heldByProjectId.get(project.id);
                        const liveGroup = topicList.group(project.id);
                        return (
                          <SidebarTopicGroup
                            key={project.id}
                            className={projectsHandover}
                            dragHandle={dragHandle}
                            project={project}
                            open={entry?.open ?? false}
                            rows={entry?.slice.rows ?? null}
                            total={entry?.slice.total ?? liveGroup.total}
                            loading={liveGroup.loading}
                            error={liveGroup.error}
                            showAll={entry?.slice.showAll ?? false}
                            activeSessionId={activeSessionId}
                            canChat={canChat && project.capabilities.can_chat}
                            canManageMetadata={canManageProjects || project.capabilities.can_chat}
                            canManageProjects={canManageProjects}
                            canOpenInEditor={canUseApps}
                            onToggle={handleToggleProject}
                            onReload={topicList.reload}
                            onNewTopic={handleNewTopicInProject}
                            newTopicOpen={newTopicPlace === project.id}
                            onNavigate={stableNavigate}
                            onTopicMenu={effectiveOnTopicMenu}
                            activeMenuSessionId={effectiveActiveMenuSessionId}
                            renamingSessionId={effectiveRenamingId}
                            onRenameDone={effectiveOnRenameDone}
                          />
                        );
                      }}
                    </SortableProjectList>
                  )}
                </FlipList>
              )}

              {hasVisibleList && (showProjectsError || showRootError) && (
                <button
                  type="button"
                  onClick={() => topicList.reload(null)}
                  className="flex items-center gap-1.5 rounded-md border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-left text-[11px] text-destructive-ink transition hover:bg-destructive/[0.1]"
                >
                  <RotateCw className="size-3 shrink-0" />
                  {showProjectsError ? t('workbench.projectsLoadError') : t('projects.loadFailed')}
                </button>
              )}

              <ArchivedChatsRow variant="sidebar" />
            </>
          )}
        </div>

        <NewTopicPicker ref={pickerRef} presentation="popover" onOpenChange={setNewTopicPlace} />

        <TopicRowMenu
          topic={menuState?.topic ?? null}
          anchorEl={menuState?.anchorEl ?? null}
          mode={menuState?.mode ?? 'popover'}
          projects={topicList.projects ?? []}
          move={topicList.move}
          onClose={() => setMenuState(null)}
          onRenameStart={(topic) => setLocalRenamingId(topic.id)}
          onOpenSession={handleOpenSession}
          onArchived={handleArchivedTopic}
        />
      </div>
    </TopicListHoldProvider>
  );
}
