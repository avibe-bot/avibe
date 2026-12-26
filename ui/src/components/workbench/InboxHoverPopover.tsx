import { Suspense, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link, useNavigate } from 'react-router-dom';
import { ArrowLeft, ArrowRight, Inbox, RefreshCw } from 'lucide-react';
import clsx from 'clsx';

import type { InboxSession } from '../../context/ApiContext';
import type { InboxFeedStatus } from '../../context/WorkbenchInboxContext';
import type { Bot } from '../../lib/bots';
import { useBots } from '../../context/BotsContext';
import { useNotificationPreferences } from '../../context/NotificationPreferencesContext';
import { useBotRoster } from '../../context/BotRosterContext';
import { writeInboxFilter } from '../../lib/inboxFilterMemory';
import { inboxRowStale } from '../../lib/inboxPreview';
import { inboxCategory, isCategoryLoud } from '../../lib/notificationPreferences';
import { formatRelativeTime } from '../../lib/relativeTime';
import { Badge } from '../ui/badge';
import { BotAvatar } from '../ui/bot-avatar';
import { PopoverContent } from '../ui/popover';
import { Skeleton, SkeletonShimmer } from '../ui/skeleton';
import { NotificationMenu } from './NotificationMenu';
import { useNotificationMode } from './useNotificationMode';
import { TopicFace } from './topics/TopicFace';
import { chatHref, useCardOpen } from './useCardOpen';
import { InboxPopoverRowsSkeleton } from './listSkeletons';
import { FlipList } from '../ui/flip-list';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { DeferredInboxPreview } from './deferredInboxPreview';

export { DeferredInboxPreview };

// How many rows the peek holds, the newest first, as on the page.
const PEEK_ROWS = 5;

/**
 * One conversation in the peek, opened by a press on the row itself (`useCardOpen` has the rule): its
 * title is the link, and the rest of the row follows it. Unread stays marked in a muted category; only
 * the mint that asks for attention is withheld.
 */
function InboxPeekRow({
  session: s,
  unread,
  quiet,
  bot,
  botLabel,
  onOpen,
}: {
  session: InboxSession;
  unread: number;
  quiet: boolean;
  bot: Bot | undefined;
  botLabel: string;
  onOpen: (session: InboxSession) => void;
}) {
  const { t } = useTranslation();
  const href = chatHref(s.session_id);
  const opens = useCardOpen(href, () => onOpen(s));
  // A row read before its newest reply shows no older message in its place (``inboxRowStale``).
  const preview = inboxRowStale(s, unread) ? (
    <SkeletonShimmer label={t('common.loading')} className="flex flex-col gap-1 rounded-md">
      <Skeleton className="h-[1lh] w-11/12 text-[11.5px]" />
    </SkeletonShimmer>
  ) : s.preview_text ? (
    <Suspense fallback={null}>
      <DeferredInboxPreview
        text={s.preview_text}
        className={clsx('line-clamp-2 text-[11.5px] leading-relaxed', unread > 0 ? 'text-foreground' : 'text-muted')}
      />
    </Suspense>
  ) : null;
  // A surface under the pointer (M8): it sinks, and its fill steps to the one it hovers to.
  const shell = clsx(
    'press press-surface cursor-pointer rounded-lg px-3 py-2.5 text-left',
    'has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
    unread > 0
      ? quiet
        ? 'bg-foreground/[0.04] hover:bg-foreground/[0.07] active:bg-foreground/[0.07]'
        : 'bg-mint/[0.06] hover:bg-mint/[0.10] active:bg-mint/[0.10]'
      : 'hover:bg-wash active:bg-wash-press',
  );
  // A Bot's conversation reads as the Bot: its name instead of "project · title" (docs/plans/bots.md D5).
  // Every row leads with the face of who answers there.
  const projectLabel = bot ? null : s.project_name || s.project_id;
  const face = bot ? (
    <BotAvatar avatar={bot.avatar} name={botLabel} size={28} inList className="mt-0.5" />
  ) : s.partner || s.agent_backend ? (
    <TopicFace topic={{ partner: s.partner ?? null, agent_backend: s.agent_backend ?? null }} size={28} className="mt-0.5" />
  ) : null;
  return (
    <div data-flip-id={s.session_id} data-inbox-peek-id={s.session_id} {...opens.card} className={clsx('flex gap-2.5', shell)}>
      {face}
      <div className="flex min-w-0 flex-1 flex-col gap-1">
        <div className="flex items-center gap-1.5 text-[11px]">
          {projectLabel && (
            <span className="max-w-[40%] shrink-0 truncate font-semibold text-cyan-ink after:ml-1.5 after:font-normal after:text-muted after:content-['·']">
              {projectLabel}
            </span>
          )}
          <Link to={href} {...opens.link} className="min-w-0 flex-1 truncate font-bold text-foreground focus-visible:outline-none">
            {bot ? botLabel : s.title?.trim() || s.session_id}
          </Link>
          <span className="shrink-0 font-mono text-[10px] text-muted">{formatRelativeTime(s.last_activity_at, t)}</span>
        </div>
        {preview}
      </div>
    </div>
  );
}

// 360px floating popover that opens when the user hovers the Inbox icon
// (ui/design: sidebar/inbox-popover/open): header, a few conversation cards, an "open full inbox" link.
// The bell swaps the body for the
// notification switches in place, so the hover popover never has to host a second
// floating layer. Data comes from <WorkbenchInboxProvider>.
export const InboxHoverPopover: React.FC<{
  sessions: InboxSession[];
  unreadBySession: Record<string, number>;
  unreadSessions: number;
  totalUnread: number;
  /** Vault requests waiting on the reader: the full Inbox lists them, so the peek points there. */
  pendingRequests?: number;
  canMarkRead: boolean;
  /** The feed's first read: before it answers the peek draws skeleton rows, and a
   *  failed one says so with a retry, rather than "no conversations". */
  feedStatus?: InboxFeedStatus;
  onRetry?: () => void;
  onItemClick: (session: InboxSession) => void;
  onMarkAllRead: () => void;
  onMouseEnter: () => void;
  onMouseLeave: () => void;
  /** Close the popover: leaving for Settings must not leave it floating over the page. */
  onClose?: () => void;
}> = ({
  sessions,
  unreadBySession,
  unreadSessions,
  totalUnread,
  pendingRequests = 0,
  canMarkRead,
  feedStatus = 'loaded',
  onRetry,
  onItemClick,
  onMarkAllRead,
  onMouseEnter,
  onMouseLeave,
  onClose,
}) => {
  const { t } = useTranslation();
  const navigate = useNavigate();
  const { enabled: hasBots, botForSession, displayName: botName } = useBots();
  const { preferences } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const { mode, icon: BellIcon } = useNotificationMode();
  const [view, setView] = useState<'inbox' | 'notifications'>('inbox');
  // The unread map is authoritative; a session absent from it has 0 unread
  // (don't fall back to the card's stale unread_count — see InboxPage).
  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const rows = sessions.slice(0, PEEK_ROWS);

  const openFullInbox = (filter?: 'unread') => {
    // The Inbox page resolves its tab from this store on entry, so writing it
    // first is how a caller asks for a tab without a new route or prop.
    if (filter) writeInboxFilter(filter, 0);
    navigate('/inbox');
  };

  const renderRow = (s: InboxSession) => {
    const bot = botForSession(s.session_id);
    return (
      <InboxPeekRow
        key={s.session_id}
        session={s}
        unread={unreadOf(s)}
        // Muted in the notification switches, by its kind: marked unread all the same.
        quiet={hasBots && !isCategoryLoud(preferences, inboxCategory(s.session_id, roster.sessionIds))}
        bot={bot}
        botLabel={bot ? botName(bot) : ''}
        onOpen={onItemClick}
      />
    );
  };

  const anyRows = rows.length > 0;
  // `unreadSessions` counts the whole feed, the peek holds its newest five: say that more unread stands
  // further down rather than letting a header that reads "3 unread" sit above read rows. Five unread
  // rows hide nothing the header does not state.
  const unreadShown = rows.filter((s) => unreadOf(s) > 0).length;
  const unreadBeyondPeek = unreadShown < PEEK_ROWS && unreadSessions > unreadShown;
  // Nothing to show and the feed's first answer still owed, or failed (§6).
  const showSkeleton = !anyRows && feedStatus === 'pending';
  const showFailed = !anyRows && feedStatus === 'failed';
  const rowsHandover = useSkeletonHandover(showSkeleton);
  // What the peek draws, in order, for its motion (M7): a reply moves its row up.
  const flipIds = [...rows.map((row) => row.session_id), 'beyond'];

  return (
    // Portaled (PopoverContent) so it escapes the sidebar's stacking context and
    // floats above the chat panel — a plain `absolute z-50` div was painted under
    // the chat's own stacking context, so the two visually overlapped.
    <PopoverContent
      side="right"
      align="start"
      sideOffset={12}
      data-settings-interaction-owner="true"
      onOpenAutoFocus={(e) => e.preventDefault()}
      role="dialog"
      aria-label={t('workbench.inbox.title')}
      onMouseEnter={onMouseEnter}
      onMouseLeave={onMouseLeave}
      className="flex w-[360px] flex-col gap-2.5 rounded-2xl p-3.5"
    >
      {view === 'notifications' ? (
        <>
          <button
            type="button"
            onClick={() => setView('inbox')}
            className="flex items-center gap-1.5 self-start rounded-md text-[11px] font-medium text-muted hover:text-foreground"
          >
            <ArrowLeft className="size-3.5" />
            {t('workbench.notifications.back')}
          </button>
          <NotificationMenu onNavigate={onClose} />
        </>
      ) : (
        <>
          <div className="flex items-start gap-2">
            <div className="flex flex-1 flex-col">
              <div className="text-[13px] font-bold text-foreground">{t('workbench.inbox.title')}</div>
              <div className="text-[10px] text-muted">
                {t('workbench.inbox.headerCount', { unread: unreadSessions, total: sessions.length })}
              </div>
            </div>
            <button
              type="button"
              onClick={() => setView('notifications')}
              aria-label={t('workbench.notifications.open')}
              title={t('workbench.notifications.open')}
              className="inline-flex h-[22px] items-center gap-1 rounded-md border border-edge px-1.5 text-[10px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
            >
              <BellIcon className={clsx('size-3.5', mode === 'off' && 'text-muted')} />
              {mode !== 'all' && <span>{t(`workbench.notifications.mode.${mode}`)}</span>}
            </button>
            {canMarkRead && <button
              type="button"
              onClick={onMarkAllRead}
              disabled={totalUnread === 0}
              className={clsx(
                'rounded-md border px-2 py-1 text-[10px] font-medium transition',
                totalUnread === 0
                  ? 'cursor-not-allowed border-edge text-muted bg-field hover:bg-field-hover'
                  : 'border-edge text-foreground bg-field hover:bg-field-hover',
              )}
            >
              {t('workbench.inbox.markAllRead')}
            </button>}
          </div>

          {/* What waits on the reader comes first; it is answered on the full Inbox (ui/design:
              inbox/approvals/popover). */}
          {pendingRequests > 0 && (
            <button
              type="button"
              onClick={() => openFullInbox()}
              className="flex items-center gap-2 rounded-lg border border-gold/40 bg-gold/[0.06] px-3 py-2 text-left transition hover:bg-gold/[0.1]"
            >
              <Inbox className="size-3.5 shrink-0 text-gold-ink" />
              <span className="text-[12px] font-semibold text-foreground">{t('vaults.requests.title')}</span>
              <Badge variant="warning">{pendingRequests}</Badge>
              <ArrowRight className="ml-auto size-3 text-muted" />
            </button>
          )}

          {showSkeleton ? (
            <InboxPopoverRowsSkeleton rows={3} />
          ) : showFailed ? (
            <div role="alert" className="flex flex-col items-center gap-2 rounded-lg border border-dashed border-border px-3 py-6 text-center text-[12px] text-muted">
              {t('workbench.inbox.loadError')}
              {onRetry && (
                <button
                  type="button"
                  onClick={onRetry}
                  className="inline-flex items-center gap-1 rounded-md border border-edge px-2 py-1 text-[10px] font-medium text-foreground transition bg-field hover:bg-field-hover active:bg-field-hover"
                >
                  <RefreshCw className="size-3" />
                  {t('common.retry')}
                </button>
              )}
            </div>
          ) : !anyRows ? (
            <div className="rounded-lg border border-dashed border-border px-3 py-6 text-center text-[12px] text-muted">
              {t('workbench.inbox.empty')}
            </div>
          ) : (
            <FlipList ids={flipIds} className={clsx('flex flex-col gap-1', rowsHandover)}>
              {rows.map(renderRow)}
              {unreadBeyondPeek && (
                <button
                  type="button"
                  data-flip-id="beyond"
                  onClick={() => openFullInbox('unread')}
                  className="rounded-lg border border-dashed border-border px-3 py-2 text-left text-[11px] leading-relaxed text-muted transition hover:bg-wash hover:text-foreground"
                >
                  {t('workbench.inbox.moreUnreadInFull')}
                </button>
              )}
            </FlipList>
          )}

          <button
            type="button"
            onClick={() => openFullInbox()}
            className="flex items-center justify-center gap-1.5 rounded-md pt-1 text-[11px] font-medium text-cyan-ink hover:underline"
          >
            {t('workbench.inbox.viewAll')}
            <ArrowRight className="size-3" />
          </button>
        </>
      )}
    </PopoverContent>
  );
};
