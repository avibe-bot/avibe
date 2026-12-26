import { memo, useEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type PointerEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import clsx from 'clsx';

import { Input } from '@/components/ui/input';
import { Presence } from '@/components/ui/presence';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { useBots } from '@/context/BotsContext';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { agentDisplayLabel, backendDisplayLabel } from '@/lib/agentBackends';
import { formatRelativeTime } from '@/lib/relativeTime';
import { selectNothingWhileHeld } from '@/lib/fingerHold';
import { useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';

import { TextLine } from '../mobileProjectCardsSkeleton';
import { SessionActionsTrigger } from '../sessionActions';
import { SessionPinIndicator } from '../SessionPinIndicator';
import { TopicCount } from './TopicCount';
import { TopicFace } from './TopicFace';
import { swallowClickAfterLongPress } from './longPressGuard';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import { TOPIC_LONG_PRESS_MS, type TopicMenuHandler } from './topicMenuTypes';

export { TOPIC_LONG_PRESS_MS };
/** Pointer travel threshold (px) that cancels a pending long press (scroll/drag). */
const LONG_PRESS_MOVE_TOLERANCE_PX = 8;

const TITLE_WIDTHS = ['w-[72%]', 'w-[52%]', 'w-[64%]', 'w-[44%]', 'w-[58%]'];
const SENTENCE_WIDTHS = ['w-[84%]', 'w-[66%]', 'w-[78%]', 'w-[54%]', 'w-[70%]'];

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
 * A topic row on a phone (ui/design: topics/one-list/phone-project-open).
 * Fixed 2-line height (`min-h-[3.375rem]`) with or without a sentence; face 24px
 * carrying the running dot; its menu opens by ⋯ at the end and by a long press (`onMenu`).
 * For screen readers, the row is one link announcing title, responder, unread, and time, then the ⋯.
 */
export const TopicRow = memo(function TopicRow({
  topic,
  unread,
  onMenu,
  onOpen,
  renaming = false,
  onRenameDone,
}: {
  topic: TopicRowData;
  unread: number;
  onMenu?: TopicMenuHandler;
  onOpen?: (topic: TopicRowData) => void;
  renaming?: boolean;
  onRenameDone?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const responder = useResponderName(topic);
  const linkRef = useRef<HTMLAnchorElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startRef = useRef<{ x: number; y: number } | null>(null);
  const longPressFiredRef = useRef(false);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const clickSwallowCleanupRef = useRef<(() => void) | null>(null);

  const cancelLongPress = () => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    startRef.current = null;
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;
  };

  useEffect(
    () => () => {
      cancelLongPress();
      clickSwallowCleanupRef.current?.();
      clickSwallowCleanupRef.current = null;
    },
    [],
  );

  if (renaming) {
    return <TopicRowRenameEditor topic={topic} onDone={onRenameDone} />;
  }

  const displayTitle = topic.title?.trim() || t('workbench.untitledSession');
  const relativeTime = formatRelativeTime(topic.sorted_at, t);
  const sentence = topic.sentence?.text?.trim() || '';
  const statusLabel =
    topic.agent_status === 'running' || topic.agent_status === 'failed'
      ? t(`workbench.sessionStatus.${topic.agent_status}`)
      : null;

  const ariaParts = [
    displayTitle,
    responder,
    statusLabel,
    unread > 0 ? t('topics.unreadCount', { count: unread }) : null,
    relativeTime,
  ].filter((part): part is string => Boolean(part));
  const ariaLabel = new Intl.ListFormat(i18n?.resolvedLanguage ?? i18n?.language ?? 'en', {
    style: 'narrow',
    type: 'unit',
  }).format(ariaParts);

  const handlePointerDown = (event: PointerEvent<HTMLAnchorElement>) => {
    if (!onMenu) return;
    if (event.button !== 0 && event.button !== undefined) return;
    cancelLongPress();
    longPressFiredRef.current = false;
    startRef.current = { x: event.clientX, y: event.clientY };
    selectNothingWhileHeld(event.pointerType);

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
    onMenu(topic, linkRef.current, 'sheet');
  };

  const handleKeyDown = (event: KeyboardEvent<HTMLAnchorElement>) => {
    if (!onMenu) return;
    if (event.key === 'ContextMenu' || (event.key === 'F10' && event.shiftKey)) {
      event.preventDefault();
      onMenu(topic, linkRef.current, 'sheet');
    }
  };

  return (
    <div data-flip-id={topic.id} className="flex items-center">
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
        'press press-surface flex min-h-[3.375rem] min-w-0 flex-1 select-none items-center gap-2.5 rounded-lg px-3 py-2 text-left [-webkit-touch-callout:none] hover:bg-wash active:bg-wash-press',
      )}
    >
      <TopicFace topic={topic} size={24} className="pointer-events-none" />
      <span className="pointer-events-none flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex items-center gap-2">
          <span className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground">
            {displayTitle}
          </span>
          {topic.context_edited === true && (
            <span
              data-session-context-edited=""
              className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1.5 py-0.5 text-scope-badge font-medium leading-none text-gold-ink"
            >
              {t('chat.contextEditedShortBadge')}
            </span>
          )}
          <SessionPinIndicator pinned={topic.pinned} label={t('workbench.sessionPinned')} />
          <TopicCount count={unread} />
          <Presence show={unread === 0} kind="fade">
            {() => (
              <span className="shrink-0 text-scope-meta leading-4 text-muted">
                {relativeTime}
              </span>
            )}
          </Presence>
        </span>
        {sentence ? (
          <span className="truncate text-scope-body leading-4 text-muted">{sentence}</span>
        ) : null}
      </span>
    </Link>
    {onMenu && hasTopicRowMenuActions(topic) && (
      <SessionActionsTrigger
        label={t('workbench.sessionActions')}
        open={false}
        variant="bar"
        className="size-8"
        onClick={(event) => onMenu(topic, event.currentTarget, 'sheet')}
      />
    )}
    </div>
  );
});

/** Skeleton rows matching `TopicRow`'s exact 54px (`min-h-[3.375rem]`) height and 24px face. */
export function TopicRowsSkeleton({ rows }: { rows: number }) {
  const { t } = useTranslation();
  return (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col gap-0.5 rounded-lg">
      {Array.from({ length: rows }, (_, index) => (
        <div key={index} className="flex min-h-[3.375rem] items-center gap-2.5 px-3 py-2">
          <Skeleton className="size-6 shrink-0 rounded-full" />
          <div className="flex min-w-0 flex-1 flex-col gap-0.5">
            <div className="flex items-center gap-2">
              <TextLine
                textClass="flex-1 text-scope-row leading-5"
                barClass={clsx('h-2.5', TITLE_WIDTHS[index % TITLE_WIDTHS.length])}
              />
              <TextLine textClass="text-scope-meta leading-4" barClass="h-2 w-7" />
            </div>
            <TextLine
              textClass="text-scope-body leading-4"
              barClass={clsx('h-2', SENTENCE_WIDTHS[index % SENTENCE_WIDTHS.length])}
            />
          </div>
        </div>
      ))}
    </SkeletonShimmer>
  );
}
