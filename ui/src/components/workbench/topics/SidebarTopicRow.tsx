import { memo, useCallback, useEffect, useRef, useState, type MouseEvent, type PointerEvent } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { Input } from '@/components/ui/input';
import { Skeleton, SkeletonShimmer } from '@/components/ui/skeleton';
import { useWorkbenchProjectsActions } from '@/context/WorkbenchProjectsContext';
import { useRouteSurfaceActive } from '@/lib/routeSurfaceActivity';
import { useCommitOwnTopicAction, useHoldTopicList } from '@/lib/topicList/heldOrder';
import type { TopicRowData } from '@/lib/topicList/types';
import { useLatestRef } from '@/lib/useLatestRef';

import { TextLine } from '../mobileProjectCardsSkeleton';
import { isSessionReadOnly } from '../sessionArchived';
import { SessionActionsTrigger } from '../sessionActions';
import { SessionPinAction } from '../SessionPinAction';
import {
  SESSION_ROW_INDENT_CLASS,
  SESSION_ROW_MENU_POSITION_CLASS,
} from '../sessionRowLayout';
import { TopicCount } from './TopicCount';
import { TopicFace } from './TopicFace';
import { swallowClickAfterLongPress } from './longPressGuard';
import { hasTopicRowMenuActions } from './topicMenuPolicy';
import { TOPIC_LONG_PRESS_MS, type TopicMenuHandler } from './topicMenuTypes';

const LONG_PRESS_MOVE_TOLERANCE_PX = 8;
const TITLE_WIDTHS = ['w-[72%]', 'w-[52%]', 'w-[64%]', 'w-[44%]', 'w-[58%]'];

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
        'flex items-center gap-2 border-transparent py-1.5 pr-2.5',
        inGroup ? SESSION_ROW_INDENT_CLASS : 'pl-2.5',
      )}
    >
      <TopicFace topic={topic} size={18} dotWell="bg-sidebar" />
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
 * one line (18px face with running dot, title, unread count — no time, no sentence);
 * hover ⋯ and pin under pointer, right-click for popover menu, long press on touch/no-hover
 * devices (iPad) for bottom sheet; selected row wears `session-row-selected`.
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
  renaming?: boolean;
  onRenameDone?: () => void;
}) {
  const { t } = useTranslation();
  const { setSessionPinned } = useWorkbenchProjectsActions();
  const commitOwnAction = useCommitOwnTopicAction();
  const [pinning, setPinning] = useState(false);

  const rowRef = useRef<HTMLDivElement | null>(null);
  const triggerRef = useRef<HTMLButtonElement | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const startRef = useRef<{ x: number; y: number } | null>(null);
  const longPressFiredRef = useRef(false);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const clickSwallowCleanupRef = useRef<(() => void) | null>(null);

  const cancelLongPress = useCallback(() => {
    if (timerRef.current !== null) {
      clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    startRef.current = null;
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;
  }, []);

  useEffect(
    () => () => {
      cancelLongPress();
      clickSwallowCleanupRef.current?.();
      clickSwallowCleanupRef.current = null;
    },
    [cancelLongPress],
  );

  const handleTogglePin = useCallback(async () => {
    if (pinning) return;
    setPinning(true);
    try {
      await setSessionPinned(topic.project_id, topic.id, !topic.pinned);
      commitOwnAction({ topic: topic.id });
    } catch {
      // apiFetch already surfaced the error toast.
    } finally {
      setPinning(false);
    }
  }, [commitOwnAction, pinning, setSessionPinned, topic.id, topic.pinned, topic.project_id]);

  if (renaming) {
    return <SidebarTopicRenameEditor topic={topic} inGroup={inGroup} onDone={onRenameDone} />;
  }

  const displayName = topic.title?.trim() || t('workbench.untitledSession');
  const editable = canManageMetadata && topic.capabilities.can_edit;
  const showPinAction = editable && !isSessionReadOnly(topic);
  const showMenuControls = canManageMetadata && Boolean(onMenu) && hasTopicRowMenuActions(topic);
  const statusLabel =
    topic.agent_status === 'running' || topic.agent_status === 'failed'
      ? t(`workbench.sessionStatus.${topic.agent_status}`)
      : null;

  const handlePointerDown = (event: PointerEvent<HTMLButtonElement>) => {
    // Always clear a prior touch long-press mark on any new pointer press (including mouse),
    // so a subsequent mouse click or right click never gets blocked by an earlier touch hold.
    longPressFiredRef.current = false;
    if (!onMenu || !canManageMetadata) return;
    const isTouch =
      event.pointerType === 'touch' ||
      (event.pointerType !== 'mouse' && typeof window !== 'undefined' && window.matchMedia?.('(hover: none)').matches);
    if (!isTouch) return;
    cancelLongPress();
    startRef.current = { x: event.clientX, y: event.clientY };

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
        // Ignore selection clearing errors.
      }
      onMenu(topic, rowRef.current, 'sheet');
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

  return (
    <div
      ref={rowRef}
      data-settings-interaction-owner="true"
      data-flip-id={topic.id}
      data-topic={topic.id}
      onContextMenu={(event) => {
        if (!showMenuControls || !onMenu) return;
        event.preventDefault();
        // A touch long press that also synthesizes `contextmenu` already opens the sheet;
        // do not open a second popover on top of it.
        if (longPressFiredRef.current || timerRef.current !== null) return;
        onMenu(topic, triggerRef.current ?? rowRef.current, 'popover');
      }}
      className={clsx(
        'group/sess relative flex items-center gap-2 rounded-md py-1.5 text-left transition-colors duration-150 ease-out motion-reduce:transition-none has-[:focus-visible]:outline-2 has-[:focus-visible]:-outline-offset-2 has-[:focus-visible]:outline-ring',
        inGroup ? SESSION_ROW_INDENT_CLASS : 'pl-2.5',
        showMenuControls ? 'pr-11' : showPinAction ? 'pr-7' : 'pr-2.5',
        active ? 'session-row-selected font-semibold text-foreground' : 'hover:bg-wash',
      )}
    >
      <button
        type="button"
        data-settings-interaction-owner="true"
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={cancelLongPress}
        onPointerCancel={cancelLongPress}
        onClick={handleOpenClick}
        className="flex min-w-0 flex-1 select-none items-center gap-2 text-left [-webkit-touch-callout:none] focus-visible:outline-none"
      >
        <TopicFace topic={topic} size={18} dotWell="bg-sidebar" />
        <span
          className={clsx(
            'min-w-0 flex-1 truncate text-scope-body',
            active ? 'font-semibold text-foreground' : 'font-medium text-foreground',
          )}
        >
          {displayName}
        </span>
        {statusLabel && <span className="sr-only">{statusLabel}</span>}
        {topic.context_edited === true && (
          <span
            data-session-context-edited=""
            className="shrink-0 rounded border border-gold/35 bg-gold/10 px-1 py-px text-[9.5px] font-medium leading-tight text-gold-ink"
          >
            {t('chat.contextEditedShortBadge')}
          </span>
        )}
        <TopicCount count={unread} />
      </button>

      {showPinAction && (
        <SessionPinAction
          pinned={topic.pinned}
          pending={pinning}
          pinLabel={t('workbench.sessionPin')}
          unpinLabel={t('workbench.sessionUnpin')}
          onToggle={() => void handleTogglePin()}
        />
      )}

      {showMenuControls && onMenu && (
        <span className={clsx('absolute inset-y-0 flex items-center', SESSION_ROW_MENU_POSITION_CLASS)}>
          <SessionActionsTrigger
            ref={triggerRef}
            label={t('workbench.sessionActions')}
            open={menuOpen}
            onClick={(event) => {
              event.stopPropagation();
              onMenu(topic, triggerRef.current ?? rowRef.current, 'popover');
            }}
          />
        </span>
      )}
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
            'flex items-center gap-2 border-transparent py-1.5 pr-2.5',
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
