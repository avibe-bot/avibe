import { useCallback, useEffect, useRef, useState } from 'react';
import { Navigate, useNavigate, useParams } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ChevronDown, ChevronLeft, RotateCw } from 'lucide-react';

import { FlipList } from '@/components/ui/flip-list';
import {
  appShellIntersectionRoot,
  appShellScrollElement,
  holdTopicsPlaceForChatReturn,
  markTopicsPlaceRestored,
  readAppShellScrollTop,
  readTopicsPlaceScroll,
  rememberTopicsPlaceScroll,
  writeAppShellScrollTop,
} from '@/lib/mobileProjectsListMemory';
import {
  TopicListHoldProvider,
  useHeldTopicRows,
  useTopicListHoldController,
} from '@/lib/topicList/heldOrder';
import type { TopicPlace, TopicRowData } from '@/lib/topicList/types';
import { useTopicList } from '@/lib/topicList/useTopicList';
import { useTopicListEnabled } from '@/lib/topicList/useTopicListEnabled';
import { useTopicUnread } from '@/lib/topicList/useTopicUnread';

import { SkeletonHandoverRows } from '../listSkeletons';
import { closeActiveSwipe } from '../useCardSwipe';
import { TopicCount } from './TopicCount';
import { TopicRow } from './TopicRow';
import { TopicRowLeaveHost } from './TopicRowLeaveHost';
import { TopicRowsSkeleton } from './TopicRowsSkeleton';
import { TopicRowMenu } from './TopicRowMenu';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import type { TopicMenuHandler, TopicMenuMode } from './topicMenuTypes';
import { useMarkTopic } from './useMarkTopic';

export interface TopicsPlacePageProps {
  onTopicMenu?: TopicMenuHandler;
  menuOpen?: boolean;
  renamingSessionId?: string | null;
  onRenameDone?: () => void;
}

function TopicsPlaceContent({
  place,
  onTopicMenu,
  menuOpen = false,
  renamingSessionId,
  onRenameDone,
}: TopicsPlacePageProps & { place: TopicPlace }) {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const topicList = useTopicList({ place });
  const unread = useTopicUnread();
  const markTopic = useMarkTopic();
  const sentinelRef = useRef<HTMLDivElement | null>(null);
  const [menuState, setMenuState] = useState<{
    topic: TopicRowData;
    anchorEl: HTMLElement | null;
    mode: TopicMenuMode;
  } | null>(null);
  const [leaveTopic, setLeaveTopic] = useState<TopicRowData | null>(null);
  const [localRenamingId, setLocalRenamingId] = useState<string | null>(null);

  const handleLeaveTopic = useCallback((topic: TopicRowData) => {
    setLeaveTopic(topic);
  }, []);
  const handleLeaveDone = useCallback((topicId: string) => {
    setLeaveTopic((current) => (current?.id === topicId ? null : current));
  }, []);

  const effectiveOnTopicMenu = useCallback<TopicMenuHandler>(
    (topic, anchorEl, mode) => {
      closeActiveSwipe();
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

  const placeKey = place ?? 'root';

  // Restore this place's scroll position when returning from a chat, and keep it
  // updated while the reader scrolls (separate from `/projects`'s own scroll memory).
  useEffect(() => {
    const top = readTopicsPlaceScroll(placeKey);
    const restore = () => writeAppShellScrollTop(appShellScrollElement(), top);
    restore();
    const frame = requestAnimationFrame(restore);
    markTopicsPlaceRestored();
    const scrollEl = appShellScrollElement();
    const onScroll = () => rememberTopicsPlaceScroll(placeKey, readAppShellScrollTop(scrollEl));
    scrollEl?.addEventListener?.('scroll', onScroll, { passive: true });
    return () => {
      cancelAnimationFrame(frame);
      scrollEl?.removeEventListener?.('scroll', onScroll);
    };
  }, [placeKey]);

  const capturePlaceForChatReturn = useCallback(() => {
    holdTopicsPlaceForChatReturn(placeKey, readAppShellScrollTop(appShellScrollElement()));
  }, [placeKey]);

  const liveGroup = topicList.group(place);
  const held = useHeldTopicRows(hold, place, {
    rows: liveGroup.rows,
    total: liveGroup.total,
    hasMore: liveGroup.hasMore,
    loadingMore: liveGroup.loadingMore,
    showAll: liveGroup.hasMore,
  });

  const project = place === null ? null : (topicList.projects ?? []).find((p) => p.id === place) ?? null;
  const projectMissing = place !== null && topicList.projectsLoaded && project === null;
  const treeError = place !== null && !project && Boolean(topicList.projectsError);
  const hasError = liveGroup.error || treeError;

  const autoPagingRef = useRef({ inFlight: false, rowCount: 0, paused: false });
  const prevLoadingMoreRef = useRef(liveGroup.loadingMore);

  // Declared before the IntersectionObserver effect below so a failed/empty
  // pagination transition (`loadingMore: true -> false` with no added rows)
  // pauses automatic retries before the observer re-subscribes.
  useEffect(() => {
    const wasLoadingMore = prevLoadingMoreRef.current;
    prevLoadingMoreRef.current = liveGroup.loadingMore;
    const count = liveGroup.rows?.length ?? 0;
    if (wasLoadingMore && !liveGroup.loadingMore && autoPagingRef.current.inFlight) {
      const failedOrEmpty = liveGroup.hasMore && count <= autoPagingRef.current.rowCount;
      autoPagingRef.current = { inFlight: false, rowCount: count, paused: failedOrEmpty };
    }
  }, [liveGroup.hasMore, liveGroup.loadingMore, liveGroup.rows]);

  const triggerLoadMore = useCallback(
    (source: 'auto' | 'manual') => {
      if (!liveGroup.hasMore || liveGroup.loadingMore) return;
      if (source === 'auto' && autoPagingRef.current.paused) return;
      autoPagingRef.current = {
        inFlight: source === 'auto',
        rowCount: liveGroup.rows?.length ?? 0,
        paused: false,
      };
      hold.commitLoadMore(place);
      topicList.loadMore(place);
    },
    [hold, liveGroup.hasMore, liveGroup.loadingMore, liveGroup.rows, place, topicList],
  );

  // Auto-page as the reader scrolls near the end of the list, unless paused by a failed read.
  useEffect(() => {
    const sentinel = sentinelRef.current;
    if (!sentinel || !liveGroup.hasMore || liveGroup.loadingMore) return;
    if (typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          triggerLoadMore('auto');
        }
      },
      { root: appShellIntersectionRoot(), rootMargin: '200px 0px' },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [liveGroup.hasMore, liveGroup.loadingMore, triggerLoadMore]);

  const handleBack = () => {
    const idx = (window.history.state as { idx?: number } | null)?.idx;
    if (typeof idx === 'number' && idx > 0) {
      navigate(-1);
    } else {
      navigate('/projects');
    }
  };

  const placeTitle = place === null ? t('topics.title') : (project?.display_name ?? place);
  const rows = held.rows ?? [];
  const shownIds = rows.map((row) => row.id);
  const moreUnread = liveGroup.hasMore ? unread.beyond(place, shownIds) : 0;
  const rowsLoading = !projectMissing && !hasError && (liveGroup.loading || held.rows === null) && rows.length === 0;
  const flipIds = rows.map((row) => row.id);
  const flipGroup = `${place ?? 'root'}:${rowsLoading ? 'loading' : 'ready'}`;

  return (
    <TopicListHoldProvider controller={hold}>
      <div data-topics-page="" className="mx-auto flex max-w-xl flex-col gap-2" {...hold.bind}>
        <div className="flex h-8 items-center gap-1">
          <button
            type="button"
            onClick={handleBack}
            aria-label={t('common.back')}
            className="-ml-1 grid size-8 place-items-center rounded-lg text-muted transition-colors hover:bg-wash hover:text-foreground"
          >
            <ChevronLeft className="size-[18px]" />
          </button>
          <h2 className="min-w-0 truncate text-sm font-semibold text-foreground">{placeTitle}</h2>
        </div>

        <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
          <div className="flex flex-col gap-0.5 px-2 py-2">
            {rowsLoading && <TopicRowsSkeleton rows={6} />}

            {hasError && rows.length === 0 && !rowsLoading && (
              <button
                type="button"
                onClick={() => topicList.reload(treeError ? null : place)}
                className="flex items-center justify-center gap-2 rounded-lg px-3 py-6 text-[13px] text-muted transition hover:text-foreground"
              >
                <RotateCw className="size-3.5" />
                {t('projects.loadFailed')}
              </button>
            )}

            {(held.rows !== null || projectMissing) && rows.length === 0 && !liveGroup.loading && !hasError && (
              <div className="px-3 py-6 text-center text-[13px] text-muted">{t('projects.noSessions')}</div>
            )}

            <FlipList ids={flipIds} group={flipGroup} className="flex flex-col gap-0.5">
              <SkeletonHandoverRows skeleton={rowsLoading} className="flex flex-col gap-0.5">
                {rows.map((topic) => (
                  <TopicRow
                    key={topic.id}
                    topic={topic}
                    unread={unread.of(topic.id)}
                    onMenu={effectiveOnTopicMenu}
                    onLeave={handleLeaveTopic}
                    onMark={markTopic}
                    onOpen={capturePlaceForChatReturn}
                    renaming={effectiveRenamingId === topic.id}
                    onRenameDone={effectiveOnRenameDone}
                  />
                ))}
              </SkeletonHandoverRows>
            </FlipList>

            {liveGroup.hasMore && liveGroup.loadingMore && <TopicRowsSkeleton rows={2} />}

            {liveGroup.hasMore && !liveGroup.loadingMore && (
              <div ref={sentinelRef}>
                <button
                  type="button"
                  onClick={() => triggerLoadMore('manual')}
                  className="relative flex w-full items-center justify-center gap-1.5 rounded-lg px-3 py-2.5 text-[12px] font-medium text-cyan-ink transition hover:bg-cyan/[0.06]"
                >
                  <ChevronDown className="pointer-events-none size-3.5" />
                  <span className="pointer-events-none">{t('projects.loadMore')}</span>
                  <span className="pointer-events-none absolute inset-y-0 right-3 flex items-center">
                    <TopicCount count={moreUnread} />
                  </span>
                </button>
              </div>
            )}
          </div>
        </div>
        <TopicRowMenu
          topic={menuState?.topic ?? null}
          anchorEl={menuState?.anchorEl ?? null}
          mode={menuState?.mode ?? 'sheet'}
          projects={topicList.projects ?? []}
          move={topicList.move}
          onClose={() => setMenuState(null)}
          onRenameStart={(topic) => setLocalRenamingId(topic.id)}
          onOpenSession={(sessionId) => navigate(`/chat/${encodeURIComponent(sessionId)}`)}
        />
        <TopicRowLeaveHost topic={leaveTopic} onDone={handleLeaveDone} />
      </div>
    </TopicListHoldProvider>
  );
}

/**
 * All topics of one place (`/topics/:place`: `root` or a Project id), a page of its own.
 * When the one-list switch is off, redirects cleanly to `/projects` without reading the topic list.
 */
export function TopicsPlacePage(props: TopicsPlacePageProps) {
  const enabled = useTopicListEnabled();
  const params = useParams<{ place: string }>();
  if (!enabled) {
    return <Navigate to="/projects" replace />;
  }
  const rawPlace = params.place ?? 'root';
  const place: TopicPlace = rawPlace === 'root' ? null : rawPlace;
  return <TopicsPlaceContent key={rawPlace} {...props} place={place} />;
}
