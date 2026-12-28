import { memo, useState, type Ref } from 'react';
import { Link } from 'react-router-dom';
import type { TFunction } from 'i18next';
import { CheckCheck, Mail } from 'lucide-react';
import clsx from 'clsx';

import type { InboxSession } from '../../context/ApiContext';
import type { Bot } from '../../lib/bots';
import { inboxRowStale } from '../../lib/inboxPreview';
import { formatRelativeTime } from '../../lib/relativeTime';
import { useSeenChat } from '../../lib/seenChats';
import { BotAvatar } from '../ui/bot-avatar';
import { Skeleton, SkeletonShimmer } from '../ui/skeleton';
import { CONVERSATION_ROW_SURFACE_CLASS, formatRowPlace, formatRowSummary, sameRowSummary } from '../../lib/conversationRowSummary';
import { ConversationRowBody } from './ConversationRowContent';
import { RowSign } from './topics/RowSign';
import { TopicFace } from './topics/TopicFace';
import { chatHref, useCardOpen } from './useCardOpen';
import { useCardSwipe } from './useCardSwipe';

export type InboxRowProps = {
  session: InboxSession;
  unread: number;
  /** True when the row carries an explicit manual mark-unread. */
  markedUnread?: boolean;
  /** In a muted category: still marked unread, using grey instead of mint on the count pill. */
  quiet: boolean;
  bot: Bot | undefined;
  botLabel: string;
  canMark: boolean;
  /** True on fine-pointer devices with hover (`(hover: hover) and (pointer: fine)`): hovering or
   *  focusing a row swaps the time for 「Mark read」 / 「Mark unread」 in place. False on touch devices:
   *  swipe marks read/unread, and an sr-only button keeps the action reachable for VoiceOver / keyboard. */
  finePointer: boolean;
  /** `'page'` sets `data-inbox-session-id` and enables touch swipe; `'peek'` sets `data-inbox-peek-id`. */
  surface?: 'page' | 'peek';
  /** The minute it is now: relative timestamps advance when this ticks. */
  minute: number;
  /** Shared translator from the list (one subscription instead of one per row). */
  t: TFunction;
  onOpen: (session: InboxSession) => void;
  onMarkRead?: (sessionId: string) => void;
  onMarkUnread?: (sessionId: string) => void;
};

/** Field-by-field row equality, comparing `summary` by content so live refreshes that rebuild
 *  unchanged row objects do not re-render unaffected rows. */
const sameInboxSession = (a: InboxSession, b: InboxSession): boolean => {
  if (a === b) return true;
  const keys = Object.keys(a) as (keyof InboxSession)[];
  if (keys.length !== Object.keys(b).length) return false;
  return keys.every((key) =>
    key === 'summary' ? sameRowSummary(a.summary, b.summary) : Object.is(a[key], b[key]),
  );
};

/** What a swipe uncovers beside an Inbox row on the Inbox page: soft-mint 「Read」 on unread rows,
 *  quiet neutral 「Mark unread」 on read rows. */
function SwipeSides({
  mode,
  label,
  ref,
}: {
  mode: 'read' | 'unread';
  label: string;
  ref: Ref<HTMLDivElement>;
}) {
  const Icon = mode === 'read' ? CheckCheck : Mail;
  const side = (at: 'start' | 'end') => (
    <div
      data-swipe-side={at}
      data-swipe-mode={mode}
      className={clsx(
        mode === 'read' ? 'swipe-action-face' : 'swipe-action-face-quiet',
        'absolute inset-y-0 flex w-full items-center rounded-lg',
        at === 'start' ? '-left-2 justify-end [transform:translateX(-100%)]' : '-right-2 justify-start [transform:translateX(100%)]',
      )}
    >
      <div
        className={clsx(
          'flex flex-col items-center gap-0.5 font-semibold whitespace-nowrap',
          mode === 'read'
            ? 'w-16 text-scope-meta'
            : label.length > 5
              ? 'w-18 text-2xs tracking-tight'
              : 'w-18 text-scope-meta',
        )}
      >
        <Icon className="size-4.5" />
        {label}
      </div>
    </div>
  );
  return (
    <div ref={ref} aria-hidden="true" className="swipe-action pointer-events-none absolute inset-0 overflow-hidden rounded-lg">
      {side('start')}
      {side('end')}
    </div>
  );
}

/**
 * One conversation row on the Inbox page and in the sidebar hover list
 * (ui/design: inbox/rows/two, two-desk, two-peek).
 * Shares the exact 54 px visual primitive (`ConversationRowBody`) with `TopicRow`:
 *   - Line 1: title (+ muted ` · <Project>` inside the same truncating link when not a partner's
 *     main chat), unread count pill (mint or muted grey).
 *   - Line 2: server-computed short summary (or 1-line skeleton when `inboxRowStale`), relative time.
 *   - Swipe marks read on touch (`surface === 'page'`); hover / focus-within replaces time with
 *     「Mark read」 on fine-pointer devices; touch screen readers get an sr-only button revealed on
 *     keyboard focus, matching `TopicRow`'s hidden action trigger.
 */
export const InboxRow = memo(function InboxRow({
  session: s,
  unread,
  markedUnread = false,
  quiet,
  bot,
  botLabel,
  canMark,
  finePointer,
  surface = 'page',
  onOpen,
  onMarkRead,
  onMarkUnread,
  t,
}: InboxRowProps) {
  const seen = useSeenChat(s.session_id);
  const title = bot ? botLabel : s.title?.trim() || t('workbench.untitledSession');
  // A partner's main chat reads as the partner alone (no Project). For other conversations,
  // Project follows the title inside the same truncating link so a long title pushes it out first.
  const place = !bot ? s.project_name || s.project_id : null;
  const href = chatHref(s.session_id);
  const opens = useCardOpen(href, () => onOpen(s));
  const canMarkRead = Boolean(canMark && unread > 0 && onMarkRead);
  const canMarkUnread = Boolean(canMark && unread === 0 && onMarkUnread);
  const markMode: 'read' | 'unread' | null = canMarkRead ? 'read' : canMarkUnread ? 'unread' : null;
  const swipeEnabled = surface === 'page' && markMode !== null;
  const [settlingMode, setSettlingMode] = useState<'read' | 'unread' | null>(null);
  const { row: swipeRow, sliderRef, actionRef, settling } = useCardSwipe(
    swipeEnabled,
    () => {
      if (markMode === 'read') {
        setSettlingMode('read');
        onMarkRead?.(s.session_id);
      } else if (markMode === 'unread') {
        setSettlingMode('unread');
        onMarkUnread?.(s.session_id);
      }
    },
  );
  const stale = inboxRowStale(s, unread, markedUnread);
  const summaryText = stale ? '' : formatRowSummary(s.summary, t);
  const relativeTime = formatRelativeTime(s.last_activity_at, t);
  const byMouse = markMode !== null && finePointer;
  const byTouchA11y = markMode !== null && !finePointer;
  const markLabel = markMode === 'unread' ? t('workbench.inbox.markUnread') : t('workbench.inbox.markRead');
  const handleMarkClick = () => {
    if (markMode === 'read') onMarkRead?.(s.session_id);
    else if (markMode === 'unread') onMarkUnread?.(s.session_id);
  };
  const swipeDisplayMode = settling ? (settlingMode ?? markMode ?? 'read') : (markMode ?? 'read');
  const swipeLabel =
    swipeDisplayMode === 'unread' ? t('workbench.inbox.markUnread') : t('workbench.inbox.swipeRead');

  const face = bot ? (
    <BotAvatar avatar={bot.avatar} name={botLabel} size={24} inList />
  ) : (
    <TopicFace topic={{ partner: s.partner ?? null, agent_backend: s.agent_backend ?? null }} size={24} />
  );

  const SurfaceTag = surface === 'page' ? 'article' : 'div';
  const rowSurface = (
    <SurfaceTag
      data-inbox-session-id={surface === 'page' ? s.session_id : undefined}
      data-inbox-peek-id={surface === 'peek' ? s.session_id : undefined}
      data-unread={unread > 0 ? '' : undefined}
      {...opens.card}
      className={clsx(
        'group/entry cursor-pointer',
        CONVERSATION_ROW_SURFACE_CLASS,
        '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
      )}
    >
      <ConversationRowBody
        face={face}
        title={(
          <Link
            to={href}
            {...opens.link}
            draggable={false}
            className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground focus-visible:outline-none"
          >
            {title}
            {place ? <span data-inbox-place="" className="font-normal text-muted">{formatRowPlace(place)}</span> : null}
          </Link>
        )}
        line1End={<RowSign count={unread} quiet={quiet} seen={seen} />}
        summary={
          stale ? (
            <SkeletonShimmer label={t('common.loading')} className="inline-flex w-full max-w-[10rem] align-middle">
              <Skeleton className="h-2.5 w-full rounded" />
            </SkeletonShimmer>
          ) : (
            summaryText
          )
        }
        time={(
          <span
            data-inbox-time=""
            className={clsx(
              'shrink-0 text-scope-meta leading-4 text-muted tabular-nums',
              byMouse && 'group-hover/entry:hidden group-focus-within/entry:hidden',
            )}
          >
            {relativeTime}
          </span>
        )}
        line2End={
          byMouse ? (
            <button
              type="button"
              data-inbox-mark=""
              onClick={handleMarkClick}
              className="sr-only pointer-events-none shrink-0 rounded text-scope-meta font-medium leading-4 text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring group-hover/entry:not-sr-only group-hover/entry:pointer-events-auto group-hover/entry:whitespace-nowrap group-focus-within/entry:not-sr-only group-focus-within/entry:pointer-events-auto group-focus-within/entry:whitespace-nowrap"
            >
              {markLabel}
            </button>
          ) : null
        }
      />
    </SurfaceTag>
  );

  const touchMarkButton = byTouchA11y ? (
    <button
      type="button"
      data-inbox-mark=""
      onClick={handleMarkClick}
      className="sr-only pointer-events-none focus-visible:not-sr-only focus-visible:pointer-events-auto focus-visible:absolute focus-visible:right-1.5 focus-visible:top-1/2 focus-visible:z-10 focus-visible:inline-flex focus-visible:h-7 focus-visible:-translate-y-1/2 focus-visible:items-center focus-visible:rounded-md focus-visible:bg-surface focus-visible:px-2 focus-visible:text-scope-meta focus-visible:font-medium focus-visible:text-foreground focus-visible:shadow-elevation-1 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      {markLabel}
    </button>
  ) : null;

  if (surface === 'peek') {
    return (
      <div data-flip-id={s.session_id} className="relative">
        {rowSurface}
        {touchMarkButton}
      </div>
    );
  }

  return (
    <div
      data-flip-id={s.session_id}
      {...swipeRow}
      className={clsx('relative', swipeEnabled && 'touch-pan-y touch-pinch-zoom')}
    >
      {(swipeEnabled || settling) && (
        <SwipeSides ref={actionRef} mode={swipeDisplayMode} label={swipeLabel} />
      )}
      <div ref={sliderRef} className="relative">
        {rowSurface}
        {touchMarkButton}
      </div>
    </div>
  );
}, (a, b) => {
  const keys = Object.keys(a) as (keyof InboxRowProps)[];
  return keys.every((key) => (key === 'session' ? sameInboxSession(a.session, b.session) : Object.is(a[key], b[key])));
});
