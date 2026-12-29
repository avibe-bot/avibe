import { memo, useCallback, useEffect, useRef, useState, type MouseEvent, type PointerEvent } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { Input } from '@/components/ui/input';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { useHoldTopicList } from '@/lib/topicList/heldOrder';
import { useSeenChat } from '@/lib/seenChats';
import type { TopicRowData } from '@/lib/topicList/types';
import { useLatestRef } from '@/lib/useLatestRef';

import { TextLine } from '../mobileProjectCardsSkeleton';
import { SessionActionsTrigger } from '../sessionActions';
import { SessionPinIndicator } from '../SessionPinIndicator';
import { SESSION_ROW_INDENT_CLASS } from '../sessionRowLayout';
import { closeActiveSwipe, wasSwipeDismissedPointer } from '../useCardSwipe';
import { topicRowLeaveAction } from '../useEndTopic';
import { RowSign } from './RowSign';
import { TopicFace } from './TopicFace';
import { SIDEBAR_TOPIC_ROW_SWIPE_WIDTH, TopicSwipeAction } from './TopicSwipeAction';
import { swallowClickAfterLongPress } from './longPressGuard';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import { TOPIC_LONG_PRESS_MS, type TopicMenuHandler } from './topicMenuTypes';
import type { TopicMark } from './useMarkTopic';
import { useTopicRowSwipe } from './useTopicRowSwipe';

const LONG_PRESS_MOVE_TOLERANCE_PX = 8;
const TITLE_WIDTHS = ['w-[72%]', 'w-[52%]', 'w-[64%]', 'w-[44%]', 'w-[58%]'];

function isCoarseTouchDevice(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return Boolean(
    window.matchMedia('(pointer: coarse)')?.matches ||
    window.matchMedia('(hover: none)')?.matches,
  );
}

function SidebarTopicRenameEditor({
  topic,
  inGroup,
  onDone,
}: {
  topic: TopicRowData;
  inGroup: boolean;
  onDone?: () => void;
}) {
  const { t } = useTranslation();
  const { renameSession } = useWorkbenchProjectsActions();
  useHoldTopicList(true);
  const surfaceActiveRef = useLatestRef(useRouteSurfaceActive());
  const [draft, setDraft] = useState(topic.title ?? '');
  const inputRef = useRef<HTMLInputElement | null>(null);
  const handledRef = useRef(false);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  const commit = async () => {
    if (!surfaceActiveRef.current) return;
    if (handledRef.current) return;
    handledRef.current = true;
    const trimmed = draft.trim();
    onDone?.();
    if (trimmed === (topic.title ?? '').trim()) return;
    try {
      await renameSession(topic.project_id, topic.id, trimmed);
    } catch {
      // apiFetch already surfaced the error toast.
    }
  };

  const cancel = () => {
    handledRef.current = true;
    onDone?.();
  };

  return (
    <div
      data-flip-id={topic.id}
      data-topic={topic.id}
      className={clsx(
        'flex items-center gap-2 border-transparent py-1.5 pr-2',
        inGroup ? SESSION_ROW_INDENT_CLASS : 'pl-2.5',
      )}
    >
      <TopicFace topic={topic} size={18} dotWell="bg-[var(--sidebar-background)]" />
      <Input
        ref={inputRef}
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => void commit()}
        onKeyDown={(e) => {
          if (e.key === 'Enter') void commit();
          if (e.key === 'Escape') cancel();
        }}
        placeholder={t('workbench.sessionRenamePlaceholder')}
        className="h-7 flex-1 px-1.5 text-[12px]"
      />
    </div>
  );
}

/**
 * A topic row in the desktop sidebar (ui/design: topics/one-list/desktop-main):
 * one line (18px face with running/failed dot, title, passive pin mark, unread count —
 * no time, no sentence). All numbers share one 8px right column (`pr-2`) with closed
 * Projects. On fine-pointer hover, keyboard focus, or open menu,
 * `⋯` (20×20, 6px from right edge) replaces the right-edge marks in place without
 * shifting layout or hiding the count from screen readers; coarse-pointer/no-hover
 * devices (iPad) omit `⋯` and open the sheet via long press.
 */
export const SidebarTopicRow = memo(function SidebarTopicRow({
  topic,
  inGroup,
  active = false,
  unread,
  canManageMetadata,
  menuOpen = false,
  onNavigate,
  onMenu,
  onLeave,
  onMark,
  renaming = false,
  onRenameDone,
}: {
  topic: TopicRowData;
  inGroup: boolean;
  active?: boolean;
  unread: number;
  canManageMetadata: boolean;
  menuOpen?: boolean;
  onNavigate: (path: string) => void;
  onMenu?: TopicMenuHandler;
  onLeave?: (topic: TopicRowData) => void;
  onMark?: (topic: TopicRowData, mark: TopicMark) => void;
  renaming?: boolean;
  onRenameDone?: () => void;
}) {
  const { t } = useTranslation();
  const seen = useSeenChat(topic.id);

  const openRef = useRef<HTMLButtonElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startRef = useRef<{ x: number; y: number } | null>(null);
  const longPressFiredRef = useRef(false);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const clickSwallowCleanupRef = useRef<(() => void) | null>(null);

  const leaveAction = !renaming && onLeave ? topicRowLeaveAction(topic, { canManageMetadata }) : null;
  const { swipe, start, end, trigger: handleSwipeAction, focusRow } = useTopicRowSwipe({
    topic,
    unread,
    width: SIDEBAR_TOPIC_ROW_SWIPE_WIDTH,
    leaveAction,
    onLeave,
    onMark: renaming ? undefined : onMark,
    rowRef: openRef,
  });
  const {
    sliderRef,
    actionRef,
    openSide: swipeSide,
    open: swipeOpen,
    dragging: swipeDragging,
    cancel: cancelSwipe,
    isOpenNow: isSwipeOpenNow,
    row: swipeRow,
  } = swipe;

  const cancelLongPress = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    startRef.current = null;
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;
  }, []);

  useEffect(() => {
    if (swipeDragging || swipeOpen) {
      cancelLongPress();
    }
  }, [cancelLongPress, swipeDragging, swipeOpen]);

  useEffect(
    () => () => {
      cancelLongPress();
      clickSwallowCleanupRef.current?.();
      clickSwallowCleanupRef.current = null;
    },
    [cancelLongPress],
  );

  if (renaming) {
    return <SidebarTopicRenameEditor topic={topic} inGroup={inGroup} onDone={onRenameDone} />;
  }

  const displayName = topic.title?.trim() || t('workbench.untitledSession');
  const showMenuControls = canManageMetadata && Boolean(onMenu) && hasTopicRowMenuActions(topic);
  const coarseDevice = isCoarseTouchDevice();
  const showEllipsis = showMenuControls && !coarseDevice;
  const statusLabel =
    topic.agent_status === 'running' || topic.agent_status === 'failed'
      ? t(`workbench.sessionStatus.${topic.agent_status}`)
      : null;

  const handlePointerDown = (event: PointerEvent<HTMLButtonElement>) => {
    // Always clear a prior touch long-press mark on any new pointer press (including mouse),
    // so a subsequent mouse click or right click never gets blocked by an earlier touch hold.
    longPressFiredRef.current = false;
    if (!onMenu || !canManageMetadata) return;
    if (isSwipeOpenNow() || wasSwipeDismissedPointer(event.pointerId)) return;
    const isTouch =
      event.pointerType === 'touch' ||
      (event.pointerType !== 'mouse' && coarseDevice);
    if (!isTouch) return;
    cancelLongPress();
    startRef.current = { x: event.clientX, y: event.clientY };
    selectNothingWhileHeld(event);

    const onAnyScroll = () => cancelLongPress();
    window.addEventListener('scroll', onAnyScroll, { capture: true, passive: true });
    scrollCleanupRef.current = () => {
      window.removeEventListener('scroll', onAnyScroll, { capture: true });
    };

    timerRef.current = setTimeout(() => {
      timerRef.current = null;
      startRef.current = null;
      scrollCleanupRef.current?.();
      scrollCleanupRef.current = null;
      longPressFiredRef.current = true;
      cancelSwipe();
      clickSwallowCleanupRef.current?.();
      clickSwallowCleanupRef.current = swallowClickAfterLongPress();
      try {
        window.getSelection?.()?.removeAllRanges?.();
      } catch {
        // Ignore selection clearing errors.
      }
      onMenu(topic, sliderRef.current, 'sheet');
    }, TOPIC_LONG_PRESS_MS);
  };

  const handlePointerMove = (event: PointerEvent<HTMLButtonElement>) => {
    const start = startRef.current;
    if (!start) return;
    if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > LONG_PRESS_MOVE_TOLERANCE_PX) {
      cancelLongPress();
    }
  };

  const handleOpenClick = (event: MouseEvent<HTMLButtonElement>) => {
    if (longPressFiredRef.current) {
      longPressFiredRef.current = false;
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    onNavigate(`/chat/${encodeURIComponent(topic.id)}`);
  };

  const hasMark = topic.pinned || unread > 0 || seen;
  const contextEditedSolo = topic.context_edited === true && !hasMark;
  const hasRestEndSlot = hasMark || contextEditedSolo;
  const fadeTitleUnderEllipsis = showEllipsis && !hasRestEndSlot;

  const contextEditedBadge = topic.context_edited === true ? (
    <span
      data-session-context-edited=""
      className="pointer-events-none shrink-0 rounded border border-gold/35 bg-gold/10 px-1 py-px text-[9.5px] font-medium leading-tight text-gold-ink"
    >
      {t('chat.contextEditedShortBadge')}
    </span>
  ) : null;

  return (
    <div
      data-flip-id={topic.id}
      {...swipeRow}
      className={clsx('relative', (start || end) && 'touch-pan-y touch-pinch-zoom')}
    >
      {(start || end) && (
        <TopicSwipeAction
          ref={actionRef}
          variant="sidebar"
          start={start}
          end={end}
          openSide={swipeSide}
          onTrigger={handleSwipeAction}
          onCoveredFocus={focusRow}
        />
      )}
      <div
        ref={sliderRef}
        data-swipe-slider=""
        data-settings-interaction-owner="true"
        data-topic={topic.id}
        onContextMenu={(event) => {
          if (!showMenuControls || !onMenu) return;
          event.preventDefault();
          // A touch long press that also synthesizes `contextmenu` already opens the sheet;
          // do not open a second popover on top of it.
          if (longPressFiredRef.current || timerRef.current !== null) return;
          closeActiveSwipe();
          onMenu(topic, triggerRef.current ?? sliderRef.current, 'popover');
        }}
        className={clsx(
          'group/sess relative flex items-center gap-2 rounded-md py-1.5 pr-2 text-left transition-colors duration-150 ease-out motion-reduce:transition-none has-[:focus-visible]:outline-2 has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-ring',
          inGroup ? SESSION_ROW_INDENT_CLASS : 'pl-2.5',
          active ? 'session-row-selected font-semibold text-foreground' : 'hover:bg-wash',
        )}
      >
        <button
          ref={openRef}
          type="button"
          data-settings-interaction-owner="true"
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={cancelLongPress}
          onPointerCancel={cancelLongPress}
          onClick={handleOpenClick}
          className="flex min-w-0 flex-1 select-none items-center gap-2 text-left [-webkit-touch-callout:none] focus-visible:outline-none"
        >
          <TopicFace topic={topic} size={18} dotWell="bg-[var(--sidebar-background)]" className="pointer-events-none" />
          <span
            data-menu-open={fadeTitleUnderEllipsis && menuOpen ? 'true' : undefined}
            className={clsx(
              'pointer-events-none min-w-0 flex-1 truncate text-scope-body',
              active ? 'font-semibold text-foreground' : 'font-medium text-foreground',
              fadeTitleUnderEllipsis && 'topic-row-title-hover-fade',
            )}
          >
            {displayName}
          </span>
          {statusLabel && <span className="sr-only">{statusLabel}</span>}
          {!contextEditedSolo && contextEditedBadge}
          {hasRestEndSlot && (
            <span
              data-topic-rest-end=""
              className={clsx(
                'pointer-events-none flex shrink-0 items-center gap-1.5 transition-opacity duration-150',
                // Keep layout width fixed and keep text in the accessibility tree while ⋯ overlays
                // the same slot on fine-pointer hover, keyboard focus, or an open menu.
                showEllipsis && 'group-hover/sess:opacity-0 group-focus-within/sess:opacity-0 pointer-coarse:group-hover/sess:opacity-100 pointer-coarse:group-focus-within/sess:opacity-100',
                showEllipsis && menuOpen && 'opacity-0 pointer-coarse:opacity-100',
              )}
            >
              {contextEditedSolo && contextEditedBadge}
              <SessionPinIndicator pinned={topic.pinned} label={t('workbench.sessionPinned')} />
              <RowSign count={unread} seen={seen} size={14} />
            </span>
          )}
        </button>

        {showEllipsis && onMenu && (
          <span
            data-topic-ellipsis-slot=""
            className={clsx(
              'pointer-coarse:hidden absolute right-1.5 top-1/2 flex -translate-y-1/2 items-center',
              !menuOpen && 'pointer-events-none group-hover/sess:pointer-events-auto group-focus-within/sess:pointer-events-auto',
            )}
          >
            <SessionActionsTrigger
              ref={triggerRef}
              label={t('workbench.sessionActions')}
              open={menuOpen}
              className="pointer-coarse:opacity-0"
              onClick={(event) => {
                event.stopPropagation();
                closeActiveSwipe();
                onMenu(topic, triggerRef.current ?? sliderRef.current, 'popover');
              }}
            />
          </span>
        )}
      </div>
    </div>
  );
});

/** Skeleton rows matching `SidebarTopicRow` (18px face + single-line title). */
export function SidebarTopicRowsSkeleton({ rows, inGroup = true }: { rows: number; inGroup?: boolean }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('workbench.sessionsLoading')} className="flex flex-col gap-0.5 rounded-md">
      {Array.from({ length: rows }, (_, index) => (
        <div
          key={index}
          className={clsx(
            'flex items-center gap-2 border-transparent py-1.5 pr-2',
            inGroup ? SESSION_ROW_INDENT_CLASS : 'pl-2.5',
          )}
        >
          <Skeleton className="size-[18px] shrink-0 rounded-full" />
          <TextLine textClass="flex-1 text-scope-body" barClass={clsx('h-2', TITLE_WIDTHS[index % TITLE_WIDTHS.length])} />
        </div>
      ))}
    </SkeletonShimmer>
  );
}
