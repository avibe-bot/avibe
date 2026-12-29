import { memo, useCallback, useEffect, useRef, useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import {
  Archive,
  Ellipsis,
  FileText,
  Folder,
  FolderOpen,
  Pencil,
  Plus,
  RotateCw,
  Settings2,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import clsx from 'clsx';

import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import type { WorkbenchProject } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import { DRAG_HANDLE_HOLD } from '@/lib/dragCursor';
import type { TopicRowData } from '@/lib/topicList/types';
import { useTopicUnread } from '@/lib/topicList/useTopicUnread';

import { ProjectAgentsMdDialog } from '../ProjectAgentsMdDialog';
import { ProjectSettingsDialog } from '../ProjectSettingsDialog';
import type { ProjectDragHandle } from '../SortableProjectList';
import { SkeletonHandoverRows } from '../listSkeletons';
import { TopicCount } from './TopicCount';
import { TopicMoreRow } from './TopicMoreRow';
import { TopicRow } from './TopicRow';
import { TopicRowsSkeleton } from './TopicRowsSkeleton';
import type { TopicMenuHandler } from './topicMenuTypes';
import type { TopicMark } from './useMarkTopic';

const MenuItem: React.FC<{ icon: LucideIcon; onClick: () => void; danger?: boolean; children: ReactNode }> = ({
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

export interface TopicGroupProps {
  project: WorkbenchProject;
  open: boolean;
  /** Rows to render when open (already sliced / held by parent); null before first load. */
  rows: TopicRowData[] | null;
  loading: boolean;
  loadingMore: boolean;
  error: boolean;
  /** 「加载更多」 stands at the end. */
  showMore: boolean;
  onToggle: (projectId: string) => void;
  onReload: (projectId: string) => void;
  onLeaveToChat: () => void;
  onLoadMore: (projectId: string) => void;
  onTopicMenu?: TopicMenuHandler;
  onTopicLeave?: (topic: TopicRowData) => void;
  onTopicMark?: (topic: TopicRowData, mark: TopicMark) => void;
  renamingSessionId?: string | null;
  onRenameDone?: () => void;
  onNewTopicInProject?: (projectId: string) => void;
  dragHandle?: ProjectDragHandle;
  className?: string;
}

/**
 * A Project card on the phone's Workbench tab (ui/design: topics/one-list/phone-project-open).
 * Keeps today's folder, name, ⋯ menu, ＋ button, and drag-by-header.
 * Unread rule (through `useTopicUnread` only):
 * - Closed: header carries `unread.total(project.id)`; nothing stands below it.
 * - Open: no number on header; topics carry `unread.of(id)`.
 */
export const TopicGroup = memo(function TopicGroup({
  project,
  open,
  rows,
  loading,
  loadingMore,
  error,
  showMore,
  onToggle,
  onReload,
  onLeaveToChat,
  onLoadMore,
  onTopicMenu,
  onTopicLeave,
  onTopicMark,
  renamingSessionId,
  onRenameDone,
  onNewTopicInProject,
  dragHandle,
  className,
}: TopicGroupProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { capabilities } = useInstanceAuthorization();
  const unread = useTopicUnread();
  const commitOwnAction = useCommitOwnTopicAction();
  const { renameProject, archiveProject, createSessionForProject } = useWorkbenchProjectsActions();

  const canManageProjects = capabilities.can_manage_projects;
  const canChat = capabilities.can_chat && project.capabilities.can_chat;

  const [menuOpen, setMenuOpen] = useState(false);
  const [menuMounted, setMenuMounted] = useState(false);
  const [renaming, setRenaming] = useState(false);
  const [draft, setDraft] = useState(project.display_name);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [settingsMounted, setSettingsMounted] = useState(false);
  const [agentsOpen, setAgentsOpen] = useState(false);
  const [agentsMounted, setAgentsMounted] = useState(false);
  const creatingSessionRef = useRef(false);
  const inputRef = useRef<HTMLInputElement | null>(null);
  const handledRef = useRef(false);

  if (menuOpen && !menuMounted) setMenuMounted(true);
  if (settingsOpen && !settingsMounted) setSettingsMounted(true);
  if (agentsOpen && !agentsMounted) setAgentsMounted(true);
  useHoldTopicList(menuOpen || renaming);

  const closeSettings = useCallback(() => setSettingsOpen(false), []);
  const openAgents = useCallback(() => setAgentsOpen(true), []);
  const closeAgents = useCallback(() => setAgentsOpen(false), []);

  useEffect(() => {
    if (renaming) inputRef.current?.focus();
  }, [renaming]);

  const startSession = async () => {
    if (onNewTopicInProject) {
      onNewTopicInProject(project.id);
      return;
    }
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

  const shownRows = open ? (rows ?? []) : [];
  // Keep total unread visible on the header whenever the Project is closed OR open without loaded rows (loading/error).
  const headerUnread = !open || rows === null || (error && shownRows.length === 0) ? unread.total(project.id) : 0;
  const rowsLoading = (loading || rows === null) && shownRows.length === 0 && !error;

  return (
    <div
      data-flip-id={`project:${project.id}`}
      data-topic-group={project.id}
      className={clsx('overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', className)}
    >
      {renaming ? (
        <div className="flex items-center gap-2 px-4 py-3">
          <Folder className="size-4 shrink-0 text-muted" />
          <Input
            ref={inputRef}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onBlur={() => void commitRename()}
            onKeyDown={(e) => {
              if (e.key === 'Enter') void commitRename();
              if (e.key === 'Escape') cancelRename();
            }}
            placeholder={t('workbench.projectRenamePlaceholder')}
            className="h-8 flex-1 text-sm font-medium"
          />
        </div>
      ) : (
        <div className="flex items-center pr-1.5">
          <button
            {...dragHandle}
            type="button"
            onClick={() => onToggle(project.id)}
            aria-expanded={open}
            className="project-drag-header flex min-w-0 flex-1 items-center gap-2.5 px-4 py-3.5 text-left"
          >
            {open ? (
              <FolderOpen data-drag-handle={dragHandle?.['aria-describedby'] ? DRAG_HANDLE_HOLD : undefined} className="project-drag-icon size-4 shrink-0 text-cyan-ink" />
            ) : (
              <Folder data-drag-handle={dragHandle?.['aria-describedby'] ? DRAG_HANDLE_HOLD : undefined} className="project-drag-icon size-4 shrink-0 text-muted" />
            )}
            <span className="pointer-events-none min-w-0 flex-1 truncate text-sm font-semibold">{project.display_name}</span>
            <TopicCount count={headerUnread} className="pointer-events-none" />
          </button>
          {(canChat || canManageProjects) && (
            <Popover open={menuOpen} onOpenChange={setMenuOpen}>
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
                  {canChat && (
                    <MenuItem
                      icon={Plus}
                      onClick={() => {
                        setMenuOpen(false);
                        void startSession();
                      }}
                    >
                      {t('newSession.title')}
                    </MenuItem>
                  )}
                  {canManageProjects && (
                    <>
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
                      {project.folder_path && (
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
                      <MenuItem
                        icon={Archive}
                        danger
                        onClick={async () => {
                          setMenuOpen(false);
                          if (window.confirm(t('workbench.projectArchiveConfirm', { name: project.display_name }))) {
                            await archiveProject(project.id);
                            commitOwnAction({ project: project.id });
                          }
                        }}
                      >
                        {t('workbench.projectArchive')}
                      </MenuItem>
                    </>
                  )}
                </PopoverContent>
              )}
            </Popover>
          )}
          {canChat && (
            <Button
              type="button"
              variant="ghost"
              size="icon"
              onClick={() => void startSession()}
              aria-label={t('topics.new.inProject', { name: project.display_name })}
              className="size-8 shrink-0 text-muted hover:text-foreground"
            >
              <Plus className="size-4" />
            </Button>
          )}
        </div>
      )}

      {/* Closed Project: NOTHING stands below it (unread rule 1). */}
      {open && (
        <div className="flex flex-col gap-0.5 border-t border-border px-2 py-2">
          {rowsLoading && <TopicRowsSkeleton rows={3} />}
          {error && shownRows.length === 0 && !rowsLoading && (
            <button
              type="button"
              onClick={() => onReload(project.id)}
              className="flex items-center justify-center gap-2 rounded-lg px-3 py-3 text-[13px] text-muted transition hover:text-foreground"
            >
              <RotateCw className="size-3.5" />
              {t('projects.loadFailed')}
            </button>
          )}
          {rows !== null && shownRows.length === 0 && !loading && !error && (
            <div className="px-3 py-3 text-center text-[13px] text-muted">{t('projects.noSessions')}</div>
          )}
          <SkeletonHandoverRows skeleton={rowsLoading} className="flex flex-col gap-0.5">
            {shownRows.map((topic) => (
              <TopicRow
                key={topic.id}
                topic={topic}
                unread={unread.of(topic.id)}
                onMenu={onTopicMenu}
                onLeave={onTopicLeave}
                onMark={onTopicMark}
                onOpen={onLeaveToChat}
                renaming={renamingSessionId === topic.id}
                onRenameDone={onRenameDone}
              />
            ))}
          </SkeletonHandoverRows>
          {showMore && (loadingMore
            ? <TopicRowsSkeleton rows={2} />
            : <TopicMoreRow label={t('projects.loadMore')} flipId={`more:${project.id}`} onMore={() => onLoadMore(project.id)} />)}
        </div>
      )}

      {canManageProjects && settingsMounted && (
        <ProjectSettingsDialog project={project} open={settingsOpen} onClose={closeSettings} onEditAgentsMd={openAgents} />
      )}
      {canManageProjects && agentsMounted && (
        <ProjectAgentsMdDialog project={project} open={agentsOpen} onClose={closeAgents} />
      )}
    </div>
  );
});
