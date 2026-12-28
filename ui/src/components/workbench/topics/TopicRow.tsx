import { memo, useCallback, useEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { Ellipsis } from 'lucide-react';
import clsx from 'clsx';

import { Input } from '@/components/ui/input';
import { useBots } from '@/context/BotsContext';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { agentDisplayLabel, backendDisplayLabel } from '@/lib/agentBackends';
import { formatRelativeTime } from '@/lib/relativeTime';
import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { useHoldTopicList } from '@/lib/topicList/heldOrder';
import { useSeenChat } from '@/lib/seenChats';
import type { TopicRowData } from '@/lib/topicList/types';

import { CONVERSATION_ROW_SURFACE_CLASS, formatRowSummary } from '../../../lib/conversationRowSummary';
import { ConversationRowBody } from '../ConversationRowContent';
import { SessionPinIndicator } from '../SessionPinIndicator';
import { closeActiveSwipe, wasSwipeDismissedPointer } from '../useCardSwipe';
import { topicRowLeaveAction } from '../useEndTopic';
import { RowSign } from './RowSign';
import { TopicFace } from './TopicFace';
import { TOPIC_ROW_SWIPE_WIDTH, TopicSwipeAction } from './TopicSwipeAction';
import { swallowClickAfterLongPress } from './longPressGuard';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import { TOPIC_LONG_PRESS_MS, type TopicMenuHandler } from './topicMenuTypes';
import type { TopicMark } from './useMarkTopic';
import { useTopicRowSwipe } from './useTopicRowSwipe';

export { TOPIC_LONG_PRESS_MS };
/** Pointer travel threshold (px) that cancels a pending long press (scroll/drag). */
const LONG_PRESS_MOVE_TOLERANCE_PX = 8;

function useResponderName(topic: TopicRowData): string {
  const { botForHandle, displayName } = useBots();
  if (topic.partner) {
    const partner = botForHandle(topic.partner);
    return partner ? displayName(partner) : topic.partner;
  }
  if (topic.agent_name || topic.agent_display_name) {
    return agentDisplayLabel({
      name: topic.agent_name ?? '',
      backend: topic.agent_backend,
      display_name: topic.agent_display_name,
    });
  }
  return backendDisplayLabel(topic.agent_backend || 'vibey');
}

function TopicRowRenameEditor({
  topic,
  onDone,
}: {
  topic: TopicRowData;
  onDone?: () => void;
}) {
  const { t } = useTranslation();
  const { renameSession } = useWorkbenchProjectsActions();
  useHoldTopicList(true);
  const [draft, setDraft] = useState(topic.title ?? '');
  const inputRef = useRef<HTMLInputElement | null>(null);
  const handledRef = useRef(false);

  useEffect(() => {
    inputRef.current?.focus();
  }, []);

  const commit = async () => {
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
    <div data-flip-id={topic.id} data-topic={topic.id} className="flex min-h-[3.375rem] items-center gap-2.5 px-3 py-2">
      <TopicFace topic={topic} size={24} />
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
        className="h-7 flex-1 text-[13px]"
      />
    </div>
  );
}

/**
 * A topic row on a phone (ui/design: topics/row-layouts/phone).
 * Fixed 2-line height (`min-h-[3.375rem]`) with or without a summary; face 24px
 * carrying the running dot; line 1 holds title, badges, pin and unread count;
 * line 2 holds the short summary on the left and the relative time on the right.
 * No visible ⋯: a long press, right click, ContextMenu or Shift+F10 opens the sheet,
 * and an sr-only button revealed on keyboard focus keeps the menu reachable for
 * VoiceOver and keyboard users without taking width or touch from the row.
 */
export const TopicRow = memo(function TopicRow({
  topic,
  unread,
  onMenu,
  onLeave,
  onMark,
  onOpen,
  renaming = false,
  onRenameDone,
}: {
  topic: TopicRowData;
  unread: number;
  onMenu?: TopicMenuHandler;
  onLeave?: (topic: TopicRowData) => void;
  onMark?: (topic: TopicRowData, mark: TopicMark) => void;
  onOpen?: (topic: TopicRowData) => void;
  renaming?: boolean;
  onRenameDone?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const responder = useResponderName(topic);
  const seen = useSeenChat(topic.id);
  const linkRef = useRef<HTMLAnchorElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startRef = useRef<{ x: number; y: number } | null>(null);
  const longPressFiredRef = useRef(false);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const clickSwallowCleanupRef = useRef<(() => void) | null>(null);

  const leaveAction = !renaming && onLeave ? topicRowLeaveAction(topic) : null;
  const { swipe, start, end, trigger: handleSwipeAction, focusRow } = useTopicRowSwipe({
    topic,
    unread,
    width: TOPIC_ROW_SWIPE_WIDTH,
    leaveAction,
    onLeave,
    onMark: renaming ? undefined : onMark,
    rowRef: linkRef,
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
    return <TopicRowRenameEditor topic={topic} onDone={onRenameDone} />;
  }

  const displayTitle = topic.title?.trim() || t('workbench.untitledSession');
  const relativeTime = formatRelativeTime(topic.sorted_at, t);
  const sentence = formatRowSummary(topic.sentence, t);
  const statusLabel =
    topic.agent_status === 'running' || topic.agent_status === 'failed'
      ? t(`workbench.sessionStatus.${topic.agent_status}`)
      : null;

  const ariaParts = [
    displayTitle,
    responder,
    statusLabel,
    unread > 0 ? t('topics.unreadCount', { count: unread }) : seen ? t('chat.seen') : null,
    relativeTime,
  ].filter((part): part is string => Boolean(part));
  const ariaLabel = new Intl.ListFormat(i18n?.resolvedLanguage ?? i18n?.language ?? 'en', {
    style: 'narrow',
    type: 'unit',
  }).format(ariaParts);

  const handlePointerDown = (event: PointerEvent<HTMLAnchorElement>) => {
    if (!onMenu) return;
    if (event.button !== 0 && event.button !== undefined) return;
    if (isSwipeOpenNow() || wasSwipeDismissedPointer(event.pointerId)) return;
    cancelLongPress();
    longPressFiredRef.current = false;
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
        // Ignore selection clearing errors in restricted environments.
      }
      onMenu(topic, linkRef.current, 'sheet');
    }, TOPIC_LONG_PRESS_MS);
  };

  const handlePointerMove = (event: PointerEvent<HTMLAnchorElement>) => {
    const start = startRef.current;
    if (!start) return;
    if (Math.hypot(event.clientX - start.x, event.clientY - start.y) > LONG_PRESS_MOVE_TOLERANCE_PX) {
      cancelLongPress();
    }
  };

  const handleClick = (event: MouseEvent<HTMLAnchorElement>) => {
    if (longPressFiredRef.current) {
      longPressFiredRef.current = false;
      event.preventDefault();
      event.stopPropagation();
      return;
    }
    onOpen?.(topic);
  };

  const handleContextMenu = (event: MouseEvent<HTMLAnchorElement>) => {
    if (!onMenu) return;
    event.preventDefault();
    // Touch long press already opened the sheet via our timer; allow mouse/keyboard context menu
    // without double-firing when the long press just fired.
    if (longPressFiredRef.current || timerRef.current !== null) return;
    closeActiveSwipe();
    onMenu(topic, linkRef.current, 'sheet');
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLAnchorElement>) => {
    if (!onMenu) return;
    if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) {
      event.preventDefault();
      closeActiveSwipe();
      onMenu(topic, linkRef.current, 'sheet');
    }
  };

  return (
    <div
      data-flip-id={topic.id}
      {...swipeRow}
      className={clsx('relative', (start || end) && 'touch-pan-y touch-pinch-zoom')}
    >
      {(start || end) && (
        <TopicSwipeAction
          ref={actionRef}
          variant="phone"
          start={start}
          end={end}
          openSide={swipeSide}
          onTrigger={handleSwipeAction}
          onCoveredFocus={focusRow}
        />
      )}
      <div ref={sliderRef} data-swipe-slider="" className="relative flex items-center">
        <Link
          ref={linkRef}
          to={`/chat/${encodeURIComponent(topic.id)}`}
          data-topic={topic.id}
          aria-label={ariaLabel}
          draggable={false}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={cancelLongPress}
          onPointerCancel={cancelLongPress}
          onClick={handleClick}
          onContextMenu={handleContextMenu}
          onKeyDown={handleKeyDown}
          className={clsx(
            CONVERSATION_ROW_SURFACE_CLASS,
            'select-none [-webkit-touch-callout:none] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
          )}
        >
          <ConversationRowBody
            pointerEventsNone
            face={<TopicFace topic={topic} size={24} className="pointer-events-none" />}
            title={(
              <span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">
                {displayTitle}
              </span>
            )}
            line1End={(
              <>
                {topic.context_edited === true && (
                  <span
                    data-session-context-edited=""
                    className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1.5 py-0.5 text-scope-badge font-medium leading-none text-gold-ink"
                  >
                    {t('chat.contextEditedShortBadge')}
                  </span>
                )}
                <SessionPinIndicator pinned={topic.pinned} label={t('workbench.sessionPinned')} />
                <RowSign count={unread} seen={seen} />
              </>
            )}
            summary={sentence}
            time={(
              <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">
                {relativeTime}
              </span>
            )}
          />
        </Link>
        {onMenu && hasTopicRowMenuActions(topic) && (
          <button
            type="button"
            data-settings-interaction-owner="true"
            aria-label={t('workbench.sessionActions')}
            title={t('workbench.sessionActions')}
            onClick={(event) => {
              closeActiveSwipe();
              onMenu(topic, event.currentTarget, 'sheet');
            }}
            className="sr-only pointer-events-none focus-visible:not-sr-only focus-visible:pointer-events-auto focus-visible:absolute focus-visible:right-1.5 focus-visible:top-1/2 focus-visible:z-10 focus-visible:inline-flex focus-visible:size-8 focus-visible:-translate-y-1/2 focus-visible:items-center focus-visible:justify-center focus-visible:rounded-md focus-visible:bg-surface focus-visible:text-muted focus-visible:shadow-elevation-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring hover:text-foreground"
          >
            <Ellipsis className="size-3.5" aria-hidden="true" />
          </button>
        )}
      </div>
    </div>
  );
});
