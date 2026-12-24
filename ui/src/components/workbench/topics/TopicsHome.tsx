import { useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react';
import { useNavigate } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { RotateCw } from 'lucide-react';

import { FlipList } from '@/components/ui/flip-list';
import { useSkeletonHandover } from '@/components/ui/skeleton-handover';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { useWorkbenchInbox } from '@/context/WorkbenchInboxContext';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import {
  appShellScrollElement,
  consumeInheritedProjectsListScroll,
  holdMobileProjectsListForChatReturn,
  inheritedProjectsListScroll,
  markMobileProjectsListRestored,
  readAppShellScrollTop,
  readMobileProjectsListSnapshot,
  rememberMobileProjectsListOnPageLeave,
  rememberMobileProjectsListScroll,
  writeAppShellScrollTop,
} from '@/lib/mobileProjectsListMemory';
import {
  TopicListHoldProvider,
  useHeldTopicTree,
  useTopicListHoldController,
} from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';
import { useTopicList } from '@/lib/topicList/useTopicList';
import { useTopicUnread } from '@/lib/topicList/useTopicUnread';
import { useLatestRef } from '@/lib/useLatestRef';

import { ArchivedChatsRow } from '../ArchivedChatsRow';
import { BotStrip } from '../bots/BotStrip';
import { PageSectionTitle } from '../PageSectionTitle';
import { SortableProjectList } from '../SortableProjectList';
import { MobileProjectCardsSkeleton } from '../listSkeletons';
import { NewTopicPicker, type NewTopicPickerHandle } from './NewTopicPicker';
import { TopicAllRow } from './TopicAllRow';
import { PHONE_PROJECT_PREVIEW_LIMIT, TopicGroup } from './TopicGroup';
import { TopicPlusMenu } from './TopicPlusMenu';
import { TopicRow } from './TopicRow';
import { TopicRowMenu } from './TopicRowMenu';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import type { TopicMenuHandler, TopicMenuMode } from './topicMenuTypes';
import { topicsTreeMotion } from './topicsTreeMotion';

/** How many root topics stand on the phone before 「全部 N 个 ›」. */
export const PHONE_ROOT_PREVIEW_LIMIT = 5;

export interface TopicsHomeProps {
  /** The section's one plus (provided by C1's PlusMenu; falls back to today's New Project button). */
  plus?: ReactNode;
  /** Opens a topic's action sheet on long press (provided by C1). */
  onTopicMenu?: TopicMenuHandler;
  /** True while a row menu or move sheet is open so the list stays still underneath. */
  menuOpen?: boolean;
  /** Session id currently in inline-rename mode. */
  renamingSessionId?: string | null;
  /** Called when inline rename finishes or cancels. */
  onRenameDone?: () => void;
  /** Override for a Project card's ＋ button (provided by C2). */
  onNewTopicInProject?: (projectId: string) => void;
}

/**
 * The 「话题」 section on the phone's Workbench tab (ui/design: topics/one-list/phone-project-open).
 * Stands in place of 项目 only when `useTopicListEnabled()` is on.
 */
export function TopicsHome({
  plus,
  onTopicMenu,
  menuOpen = false,
  renamingSessionId,
  onRenameDone,
  onNewTopicInProject,
}: TopicsHomeProps) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { capabilities } = useInstanceAuthorization();
  const topicList = useTopicList();
  const unread = useTopicUnread();
  const { reorderProjects, isReorderingProjects } = useWorkbenchProjectsActions();
  const [menuState, setMenuState] = useState<{
    topic: TopicRowData;
    anchorEl: HTMLElement | null;
    mode: TopicMenuMode;
  } | null>(null);
  const [localRenamingId, setLocalRenamingId] = useState<string | null>(null);

  const effectiveOnTopicMenu = useCallback<TopicMenuHandler>(
    (topic, anchorEl, mode) => {
      if (onTopicMenu) {
        onTopicMenu(topic, anchorEl, mode);
        return;
      }
      if (!hasTopicRowMenuActions(topic)) return;
      setMenuState({ topic, anchorEl, mode: mode ?? 'sheet' });
    },
    [onTopicMenu],
  );
  const effectiveRenamingId = renamingSessionId !== undefined ? renamingSessionId : localRenamingId;
  const effectiveOnRenameDone = useCallback(() => {
    if (onRenameDone) onRenameDone();
    else setLocalRenamingId(null);
  }, [onRenameDone]);

  const hold = useTopicListHoldController({
    externalHold: menuOpen || menuState !== null,
    getScrollElement: appShellScrollElement,
  });

  // Scroll restore: same contract as ProjectsPage so Back from a chat or 「全部」
  // returns to the exact scroll position and open Projects.
  const [inheritedOnMount] = useState(() => inheritedProjectsListScroll() !== null);
  useEffect(() => {
    const inherited = inheritedOnMount;
    const top = readMobileProjectsListSnapshot().scrollTop;
    const restore = () => writeAppShellScrollTop(appShellScrollElement(), top);
    if (!inherited) restore();
    const frame = inherited ? 0 : requestAnimationFrame(restore);
    markMobileProjectsListRestored();
    const scrollEl = appShellScrollElement();
    const onScroll = () => rememberMobileProjectsListScroll(readAppShellScrollTop(scrollEl));
    scrollEl?.addEventListener?.('scroll', onScroll, { passive: true });
    const giveUpRestore = () => consumeInheritedProjectsListScroll();
    const inputs = ['wheel', 'touchmove', 'keydown'] as const;
    if (inherited) {
      for (const type of inputs) window.addEventListener(type, giveUpRestore, { capture: true, passive: true });
    }
    return () => {
      cancelAnimationFrame(frame);
      scrollEl?.removeEventListener?.('scroll', onScroll);
      for (const type of inputs) window.removeEventListener(type, giveUpRestore, { capture: true });
    };
  }, [inheritedOnMount]);

  const listShown = topicList.projects !== null;
  const listSettled =
    listShown &&
    topicList.projectsLoaded &&
    !(topicList.projects ?? []).some((project) => {
      if (!topicList.isOpen(project.id)) return false;
      const state = topicList.group(project.id);
      return state.loading && !state.rows?.length;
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
    return () => {
      rememberMobileProjectsListOnPageLeave({
        visibleCounts: readMobileProjectsListSnapshot().visibleCounts,
        scrollTop: readMobileProjectsListSnapshot().scrollTop,
      });
    };
  }, []);

  const captureListForReturn = useCallback(() => {
    holdMobileProjectsListForChatReturn({
      visibleCounts: readMobileProjectsListSnapshot().visibleCounts,
      scrollTop: readAppShellScrollTop(appShellScrollElement()),
    });
  }, []);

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

  const liveRoot = topicList.group(null);
  const liveRootShownCount = liveRoot.rows ? Math.min(liveRoot.rows.length, PHONE_ROOT_PREVIEW_LIMIT) : 0;

  const held = useHeldTopicTree(hold, {
    root: {
      rows: liveRoot.rows,
      limit: PHONE_ROOT_PREVIEW_LIMIT,
      total: liveRoot.total,
      hasMore: liveRoot.hasMore,
      showAll: liveRootShownCount > 0 && (liveRoot.total > liveRootShownCount || liveRoot.hasMore),
    },
    projects: topicList.projects
      ? topicList.projects.map((project) => {
          const open = topicList.isOpen(project.id);
          const group = topicList.group(project.id);
          const rows = open ? group.rows : [];
          const shownCount = rows ? Math.min(rows.length, PHONE_PROJECT_PREVIEW_LIMIT) : 0;
          return {
            project,
            open,
            slice: {
              rows,
              limit: PHONE_PROJECT_PREVIEW_LIMIT,
              total: group.total,
              hasMore: group.hasMore,
              showAll: open && shownCount > 0 && (group.total > shownCount || group.hasMore),
            },
          };
        })
      : null,
  });

  const heldProjects = held.projects ?? [];
  const rootRows = held.root.rows ?? [];
  const rootShownIds = rootRows.map((row) => row.id);
  const rootBeyondUnread = held.root.showAll ? unread.beyond(null, rootShownIds) : 0;

  const rootPending = liveRoot.rows === null && !liveRoot.error;
  const projectsSkeleton =
    (topicList.projects === null && !topicList.projectsError) ||
    (heldProjects.length === 0 && rootRows.length === 0 && rootPending && !topicList.projectsError);
  const projectsHandover = useSkeletonHandover(projectsSkeleton);

  const heldByProjectId = new Map(heldProjects.map((entry) => [entry.project.id, entry]));
  const motion = topicsTreeMotion(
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
  );

  const defaultPlus = <TopicPlusMenu variant="phone" onLeave={captureListForReturn} />;

  const handleOpenSession = useCallback(
    (sessionId: string) => {
      captureListForReturn();
      navigate(`/chat/${encodeURIComponent(sessionId)}`);
    },
    [captureListForReturn, navigate],
  );
  const pickerRef = useRef<NewTopicPickerHandle>(null);
  const projectsRef = useLatestRef(topicList.projects);
  const effectiveOnNewTopicInProject = useCallback(
    (projectId: string) => {
      if (onNewTopicInProject) {
        onNewTopicInProject(projectId);
        return;
      }
      const project = projectsRef.current?.find((entry) => entry.id === projectId);
      if (project) pickerRef.current?.open({ project });
    },
    [onNewTopicInProject, projectsRef],
  );

  const showEmpty =
    topicList.projects !== null &&
    heldProjects.length === 0 &&
    rootRows.length === 0 &&
    liveRoot.rows !== null &&
    !liveRoot.loading &&
    !topicList.projectsError &&
    !liveRoot.error;

  const hasVisibleList = rootRows.length > 0 || heldProjects.length > 0;
  const showProjectsError = Boolean(topicList.projectsError) && (heldProjects.length === 0 || !topicList.projectsLoaded);
  const showRootError = liveRoot.error && rootRows.length === 0 && !topicList.projectsError;

  return (
    <TopicListHoldProvider controller={hold}>
      <div data-topics-home="" className="flex flex-col gap-2" {...hold.bind}>
        <PageSectionTitle title={t('topics.title')} action={plus ?? defaultPlus} />

        {projectsSkeleton && <MobileProjectCardsSkeleton rows={4} />}

        {/* Only show load-failed above when no list is drawn yet; over a cached list, place
            retry below the rows so a failed refresh never shifts rows under a resting finger. */}
        {showProjectsError && !hasVisibleList && (
          <button
            type="button"
            onClick={() => topicList.reload(null)}
            className="flex items-center justify-center gap-2 rounded-xl border border-edge bg-surface px-4 py-10 text-sm text-muted shadow-elevation-0 transition hover:text-foreground"
          >
            <RotateCw className="size-4" />
            {t('projects.loadFailed')}
          </button>
        )}

        {showRootError && !hasVisibleList && (
          <button
            type="button"
            onClick={() => topicList.reload(null)}
            className="flex items-center justify-center gap-2 rounded-xl border border-edge bg-surface px-4 py-4 text-[13px] text-muted shadow-elevation-0 transition hover:text-foreground"
          >
            <RotateCw className="size-3.5" />
            {t('projects.loadFailed')}
          </button>
        )}

        {showEmpty && (
          <div className="rounded-xl border border-edge bg-surface px-4 py-10 text-center text-sm text-muted shadow-elevation-0">
            {t('projects.empty')}
          </div>
        )}

        {hasVisibleList && (
          <FlipList ids={motion.ids} group={motion.group} className="flex flex-col gap-2">
            {/* Root topics (in no Project): nothing is drawn on first day when there are none. */}
            {rootRows.length > 0 && (
              <div
                data-topic-root=""
                className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0"
              >
                <div className="flex flex-col gap-0.5 px-2 py-2">
                  {rootRows.map((topic) => (
                    <TopicRow
                      key={topic.id}
                      topic={topic}
                      unread={unread.of(topic.id)}
                      onMenu={effectiveOnTopicMenu}
                      onOpen={captureListForReturn}
                      renaming={effectiveRenamingId === topic.id}
                      onRenameDone={effectiveOnRenameDone}
                    />
                  ))}
                  {held.root.showAll && (
                    <TopicAllRow
                      to="/topics/root"
                      flipId="more:root"
                      total={Math.max(held.root.total, rootRows.length)}
                      unread={rootBeyondUnread}
                      onOpen={captureListForReturn}
                    />
                  )}
                </div>
              </div>
            )}

            {heldProjects.length > 0 && (
              <SortableProjectList
                projects={heldProjects.map((entry) => entry.project)}
                mobile
                disabled={!capabilities.can_manage_projects || isReorderingProjects}
                onReorder={handleReorderProjects}
              >
                {(project, dragHandle) => {
                  const entry = heldByProjectId.get(project.id);
                  const liveGroup = topicList.group(project.id);
                  return (
                    <TopicGroup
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
                      onToggle={handleToggleProject}
                      onReload={topicList.reload}
                      onLeaveToChat={captureListForReturn}
                      onOpenAll={captureListForReturn}
                      onTopicMenu={effectiveOnTopicMenu}
                      renamingSessionId={effectiveRenamingId}
                      onRenameDone={effectiveOnRenameDone}
                      onNewTopicInProject={effectiveOnNewTopicInProject}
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
            className="flex items-center justify-center gap-2 rounded-xl border border-edge bg-surface px-4 py-4 text-[13px] text-muted shadow-elevation-0 transition hover:text-foreground"
          >
            <RotateCw className="size-3.5" />
            {t('projects.loadFailed')}
          </button>
        )}

        <ArchivedChatsRow variant="phone" onOpen={captureListForReturn} />

        <NewTopicPicker ref={pickerRef} presentation="sheet" onLeave={captureListForReturn} />

        <TopicRowMenu
          topic={menuState?.topic ?? null}
          anchorEl={menuState?.anchorEl ?? null}
          mode={menuState?.mode ?? 'sheet'}
          projects={topicList.projects ?? []}
          move={topicList.move}
          onClose={() => setMenuState(null)}
          onRenameStart={(topic) => setLocalRenamingId(topic.id)}
          onOpenSession={handleOpenSession}
        />
      </div>
    </TopicListHoldProvider>
  );
}

/** Full mobile Workbench tab body when the one-list switch is on: BotStrip + TopicsHome. */
export function TopicsWorkbenchPage(props: TopicsHomeProps) {
  const { unreadBySession } = useWorkbenchInbox({ feed: false });
  return (
    <div className="mx-auto flex max-w-xl flex-col gap-6">
      <BotStrip unreadBySession={unreadBySession} placement="page" />
      <TopicsHome {...props} />
    </div>
  );
}
