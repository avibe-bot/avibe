import { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { useLocation, useNavigate } from 'react-router-dom';
import { ArrowLeft, ArrowRight, CheckCheck, Inbox, RefreshCw } from 'lucide-react';
import clsx from 'clsx';

import type { InboxFirstLetter, InboxSession } from '../../context/ApiContext';
import type { InboxFeedStatus } from '../../context/WorkbenchInboxContext';
import { useBots } from '../../context/BotsContext';
import { useNotificationPreferences } from '../../context/NotificationPreferencesContext';
import { useBotRoster } from '../../context/BotRosterContext';
import { firstLetterFlipId, firstLetterHref, mergeInboxByTime, type InboxUnreadItem } from '../../lib/inboxFirstLetter';
import { inboxCategory, isCategoryLoud, type InboxCategory } from '../../lib/notificationPreferences';
import { useMinute } from '../../lib/useMinute';
import { Badge } from '../ui/badge';
import { PopoverContent } from '../ui/popover';
import { Presence } from '../ui/presence';
import { FlipList } from '../ui/flip-list';
import { useSkeletonHandover } from '../ui/skeleton-handover';
import { FirstLetterRow } from './FirstLetterRow';
import { InboxRow } from './InboxRow';
import { NotificationMenu } from './NotificationMenu';
import { TopicRowsSkeleton } from './topics/TopicRowsSkeleton';
import { useNotificationMode } from './useNotificationMode';

// How many rows the peek holds, the newest first, as on the page.
const PEEK_ROWS = 5;

// 360px floating popover that opens when the user hovers the Inbox icon
// (ui/design: inbox/rows/two-peek, sidebar/inbox-popover/open): header, the newest
// five conversations rendered with the shared `InboxRow`, and an "open full inbox"
// link. The bell sits last in the header and swaps the body for the notification
// switches in place, so the hover popover never hosts a second floating layer.
const EMPTY_FIRST_LETTERS: InboxFirstLetter[] = [];

export const InboxHoverPopover: React.FC<{
  sessions: InboxSession[];
  firstLetters?: InboxFirstLetter[];
  unreadBySession: Record<string, number>;
  categoryBySession?: Record<string, InboxCategory>;
  markedUnread?: ReadonlySet<string>;
  unreadSessions: number;
  totalUnread: number;
  /** Vault requests waiting on the reader: the full Inbox lists them, so the peek points there. */
  pendingRequests?: number;
  /** Things that wait to be done while nothing is unread: the number the icon shows then, said in the head's line. */
  todoCount?: number;
  canMarkRead: boolean;
  /** The feed's first read: before it answers the peek draws skeleton rows, and a
   *  failed one says so with a retry, rather than "no conversations". */
  feedStatus?: InboxFeedStatus;
  onRetry?: () => void;
  onItemClick: (session: InboxSession) => void;
  onMarkRead?: (sessionId: string) => void;
  onMarkUnread?: (sessionId: string) => void;
  onMarkAllRead: () => void;
  onMouseEnter: () => void;
  onMouseLeave: () => void;
  /** Close the popover: leaving for Settings must not leave it floating over the page. */
  onClose?: () => void;
}> = ({
  sessions,
  firstLetters = EMPTY_FIRST_LETTERS,
  unreadBySession,
  categoryBySession,
  markedUnread,
  unreadSessions,
  totalUnread,
  pendingRequests = 0,
  todoCount = 0,
  canMarkRead,
  feedStatus = 'loaded',
  onRetry,
  onItemClick,
  onMarkRead,
  onMarkUnread,
  onMarkAllRead,
  onMouseEnter,
  onMouseLeave,
  onClose,
}) => {
  const { t } = useTranslation();
  const { pathname } = useLocation();
  const navigate = useNavigate();
  const fromInboxPage = pathname === '/inbox';
  const minute = useMinute();
  const { enabled: hasBots, botForSession, displayName: botName } = useBots();
  const { preferences } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const { mode, icon: BellIcon } = useNotificationMode();
  const [view, setView] = useState<'inbox' | 'notifications'>('inbox');
  const unreadOf = (s: InboxSession) => unreadBySession[s.session_id] ?? 0;

  const rows = mergeInboxByTime(sessions, firstLetters).slice(0, PEEK_ROWS);

  const openFullInbox = () => navigate('/inbox');

  const handleOpenLetter = useCallback((letter: InboxFirstLetter) => {
    onClose?.();
    navigate(firstLetterHref(letter.letter), fromInboxPage ? { state: { fromInboxRow: true } } : undefined);
  }, [fromInboxPage, navigate, onClose]);

  const handleMarkSingle = useCallback((sessionId: string) => {
    onMarkRead?.(sessionId);
  }, [onMarkRead]);

  const handleMarkSingleUnread = useCallback((sessionId: string) => {
    onMarkUnread?.(sessionId);
  }, [onMarkUnread]);

  const renderRow = (item: InboxUnreadItem) => {
    if (item.kind === 'letter') {
      return (
        <FirstLetterRow
          key={firstLetterFlipId(item.letter)}
          letter={item.letter}
          surface="peek"
          fromInboxRow={fromInboxPage}
          minute={minute}
          t={t}
          onOpen={handleOpenLetter}
        />
      );
    }
    const s = item.session;
    const bot = botForSession(s.session_id);
    const category = s.category ?? inboxCategory(s.session_id, roster.sessionIds, categoryBySession);
    return (
      <InboxRow
        key={s.session_id}
        session={s}
        unread={unreadOf(s)}
        markedUnread={markedUnread?.has(s.session_id) ?? false}
        quiet={hasBots && !isCategoryLoud(preferences, category)}
        bot={bot}
        botLabel={bot ? botName(bot) : ''}
        canMark={canMarkRead}
        finePointer
        surface="peek"
        minute={minute}
        t={t}
        onOpen={onItemClick}
        onMarkRead={onMarkRead ? handleMarkSingle : undefined}
        onMarkUnread={onMarkUnread ? handleMarkSingleUnread : undefined}
      />
    );
  };

  const anyRows = rows.length > 0;
  const unreadShown = rows.filter((item) => item.kind === 'letter' || unreadOf(item.session) > 0).length;
  const unreadBeyondPeek = unreadShown < PEEK_ROWS && unreadSessions > unreadShown;
  const showSkeleton = !anyRows && feedStatus === 'pending';
  const showFailed = !anyRows && feedStatus === 'failed';
  const rowsHandover = useSkeletonHandover(showSkeleton);
  const flipIds = [
    ...rows.map((item) => (item.kind === 'letter' ? firstLetterFlipId(item.letter) : item.session.session_id)),
    'beyond',
  ];
  const bellHasWord = mode !== 'all';

  return (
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
      className="flex w-[360px] flex-col gap-2 rounded-2xl p-3.5"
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
          <div className="flex items-start gap-1.5">
            <div className="flex flex-1 flex-col">
              <div className="text-[13px] font-bold text-foreground">{t('workbench.inbox.title')}</div>
              {!showSkeleton && !showFailed && (
                <div className="text-[10px] text-muted">
                  {todoCount > 0
                    ? t('workbench.inbox.headerCountTodos', { unread: unreadSessions, total: sessions.length, count: todoCount })
                    : t('workbench.inbox.headerCount', { unread: unreadSessions, total: sessions.length })}
                </div>
              )}
            </div>
            <Presence show={canMarkRead && totalUnread > 0} kind="fade">
              {() => (
                <button
                  type="button"
                  data-inbox-control=""
                  data-inbox-markall=""
                  onClick={onMarkAllRead}
                  className="press inline-flex h-[22px] shrink-0 items-center gap-1 whitespace-nowrap rounded-md bg-field px-2 text-[10px] font-semibold text-foreground transition hover:bg-field-hover active:bg-field-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <CheckCheck className="size-3 shrink-0" />
                  {t('workbench.inbox.markAllRead')}
                </button>
              )}
            </Presence>
            <button
              type="button"
              data-inbox-control=""
              data-inbox-bell={mode}
              onClick={() => setView('notifications')}
              aria-label={t('workbench.notifications.open')}
              title={t('workbench.notifications.open')}
              className={clsx(
                'press inline-flex h-[22px] shrink-0 items-center justify-center gap-1 rounded-md text-[10px] font-medium text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                bellHasWord ? 'px-1.5' : 'w-[22px]',
              )}
            >
              <BellIcon className={clsx('size-3.5 shrink-0', mode === 'off' && 'text-muted')} />
              {bellHasWord ? <span className="whitespace-nowrap">{t(`workbench.notifications.mode.${mode}`)}</span> : null}
            </button>
          </div>

          {pendingRequests > 0 && (
            <button
              type="button"
              onClick={openFullInbox}
              className="flex items-center gap-2 rounded-lg border border-gold/40 bg-gold/[0.06] px-3 py-2 text-left transition hover:bg-gold/[0.1]"
            >
              <Inbox className="size-3.5 shrink-0 text-gold-ink" />
              <span className="text-[12px] font-semibold text-foreground">{t('vaults.requests.title')}</span>
              <Badge variant="warning">{pendingRequests}</Badge>
              <ArrowRight className="ml-auto size-3 text-muted" />
            </button>
          )}

          {showSkeleton ? (
            <div className="-mx-1.5">
              <TopicRowsSkeleton rows={3} />
            </div>
          ) : showFailed ? (
            <div role="alert" className="flex flex-col items-center gap-2 rounded-lg border border-dashed border-border px-3 py-6 text-center text-[12px] text-muted">
              {t('workbench.inbox.loadError')}
              {onRetry && (
                <button
                  type="button"
                  onClick={onRetry}
                  className="inline-flex items-center gap-1 rounded-md border border-edge bg-field px-2 py-1 text-[10px] font-medium text-foreground transition hover:bg-field-hover active:bg-field-hover"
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
            <FlipList ids={flipIds} className={clsx('-mx-1.5 flex flex-col gap-0.5', rowsHandover)}>
              {rows.map(renderRow)}
              {unreadBeyondPeek && (
                <button
                  type="button"
                  data-flip-id="beyond"
                  onClick={openFullInbox}
                  className="mx-1.5 mt-1 rounded-lg border border-dashed border-border px-3 py-2 text-left text-[11px] leading-relaxed text-muted transition hover:bg-wash hover:text-foreground"
                >
                  {t('workbench.inbox.moreUnreadInFull')}
                </button>
              )}
            </FlipList>
          )}

          <button
            type="button"
            onClick={openFullInbox}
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
