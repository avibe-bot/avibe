// PROPOSED, a prototype to hold in the hand (ui/design: inbox/rows/*): the whole Inbox, three ways to
// switch between on the shipped shell (AppShell with its header and tab bar, on Inbox fixtures):
//   today  the shipped page, untouched: three rows of controls, a card for each conversation;
//   one    Product's description: the row of the topic list (title alone, then the short summary and the
//          time), an unread one with a second line of summary; 「标记已读」 leaves the phone (the swipe stays,
//          a mouse gets it on hover); above the list only search and 未读/全部, the rest behind one ⋯;
//   two    the designer's: every row the same height, the very row of the topic list; the Project follows
//          the title where the title leaves room; 未读/全部 are two words over the list, not a boxed control;
//          an empty 未读 says one sentence, and arriving with nothing unread shows everything. The owner
//          (12-26 20:56): 通知 and 全部已读 are not hidden behind ⋯. They stand at the end of the same row:
//          「✓ 全部已读」 with its words while something is unread, and the bell, which says a muted kind.
//          A slip of the thumb on 全部已读 has a few seconds of 「撤销」. No Refresh: the list reads itself
//          again when the page comes back or the stream reconnects; a failed first read keeps 重试.
// What waits on the reader (Vault and device requests) stays on top as the shipped cards in all three.
// The room holds what a hand does: opening a conversation reads it (a stand-in page holds the last answer),
// a swipe or 「全部已读」 reads without opening, the notification switches mute a kind. Draft copy inline.
import { createContext, type CSSProperties, type ReactNode, type Ref, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { Link, useNavigate, useParams } from 'react-router-dom';
import clsx from 'clsx';
import { ArrowLeft, ArrowRight, CheckCheck, ChevronLeft, ChevronRight, Ellipsis, Inbox, RefreshCw, Search } from 'lucide-react';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { FlipList } from '@/components/ui/flip-list';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { Presence } from '@/components/ui/presence';
import { ResponsiveMenu } from '@/components/ui/responsive-menu';
import { SegmentedRadio } from '@/components/ui/segmented';
import { VaultPendingRequests } from '@/components/ui/vault-pending-requests';
import { InboxPage } from '@/components/workbench/InboxPage';
import { NotificationMenu } from '@/components/workbench/NotificationMenu';
import { InboxHoverPopover } from '@/components/workbench/WorkbenchSidebar';
import { AGENT_BUBBLE } from '@/components/workbench/chatBubble';
import { TopicFace } from '@/components/workbench/topics/TopicFace';
import { TopicRowsSkeleton } from '@/components/workbench/topics/TopicRow';
import { chatHref, useCardOpen } from '@/components/workbench/useCardOpen';
import { useCardSwipe } from '@/components/workbench/useCardSwipe';
import { useNotificationMode } from '@/components/workbench/useNotificationMode';
import type { InboxSession } from '@/context/ApiContext';
import { useBotRoster } from '@/context/BotRosterContext';
import { useBots } from '@/context/BotsContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { NotificationPreferencesContext, useNotificationPreferences } from '@/context/NotificationPreferencesContext';
import { useToast } from '@/context/ToastContext';
import { livePendingDeviceRequests, usePendingDeviceRequestsList } from '@/context/PendingDeviceRequestsContext';
import { usePendingVaultRequestsList } from '@/context/PendingVaultRequestsContext';
import { type InboxState, useWorkbenchInbox, WorkbenchInboxContext } from '@/context/WorkbenchInboxContext';
import { UnsavedChangesContext } from '@/context/unsavedChangesContext';
import type { Bot } from '@/lib/bots';
import { type InboxFilter, readInboxFilter, resolveInboxFilter, writeInboxFilter } from '@/lib/inboxFilterMemory';
import { DEFAULT_NOTIFICATION_PREFERENCES, inboxCategory, isCategoryLoud, type NotificationPreferences } from '@/lib/notificationPreferences';
import { formatRelativeTime } from '@/lib/relativeTime';
import { useIsMobile } from '@/lib/useIsMobile';
import { useMinute } from '@/lib/useMinute';
import { liveVaultRequests } from '@/lib/vaultPendingRequests';

import { summarize, SUMMARY_CAP, type SummaryLang } from './topic-summary';

export type InboxVariant = 'today' | 'one' | 'two';
export const INBOX_VARIANTS: InboxVariant[] = ['today', 'one', 'two'];
export const isInboxVariant = (value: unknown): value is InboxVariant => INBOX_VARIANTS.includes(value as InboxVariant);

/** How wide the two lines of an unread row's summary may be together, in Chinese characters (variant one). */
export const TWO_LINE_CAP = 30;

const NAMES: Record<InboxVariant, [string, string]> = { today: ['今天', 'Today'], one: ['1', '1'], two: ['2', '2'] };
const SAYS: Record<InboxVariant, [string, string]> = {
  today: ['现在的样子：三排控件，每个会话一张卡片。', 'As it is today: three rows of controls, a card for each conversation.'],
  one: ['话题列表的行；没读的多一行摘要；别的收进 ⋯。', 'The topic list’s row; an unread one shows a second line; the rest sits behind ⋯.'],
  two: ['每行一样高，就是话题列表的行；通知和全部已读就在上面。', 'Every row the same height, the topic list’s own row; notifications and “Mark all read” stand above it.'],
};

const Lab = createContext<{ variant: InboxVariant; restore: (ids: string[]) => void }>({ variant: 'today', restore: () => {} });
const useLang = (): SummaryLang => {
  const { i18n } = useTranslation();
  return (i18n.resolvedLanguage ?? i18n.language ?? 'zh').startsWith('en') ? 'en' : 'zh';
};

/** Whether this device has no mouse: by the pointer it has, not by the window's width. */
const useTouch = () => useMemo(() => !window.matchMedia('(hover: hover) and (pointer: fine)').matches, []);

// ----- One conversation's row -----

/** The unread count: mint, or grey for a kind whose notifications are off (as the shipped card has it). */
function Count({ count, quiet }: { count: number; quiet: boolean }) {
  return (
    <Presence show={count > 0} value={count}>
      {(value) => (
        <span
          data-unread-count=""
          className={clsx(
            'shrink-0 rounded-full px-1.5 py-0.5 font-mono text-scope-badge font-bold leading-none tracking-normal',
            quiet ? 'bg-foreground/[0.18] text-foreground' : 'bg-mint text-primary-foreground',
          )}
        >
          {value > 99 ? '99+' : value}
        </span>
      )}
    </Presence>
  );
}

/** What a swipe uncovers beside an unread row: the shipped card's 「已读」 sides, at the row's corners. */
function SwipeSides({ label, ref }: { label: string; ref: Ref<HTMLDivElement> }) {
  const side = (at: 'start' | 'end') => (
    <div
      data-swipe-side={at}
      className={clsx(
        'swipe-action-face absolute inset-y-0 flex w-full items-center rounded-lg',
        at === 'start' ? '-left-2 justify-end [transform:translateX(-100%)]' : '-right-2 justify-start [transform:translateX(100%)]',
      )}
    >
      <div className="flex w-16 flex-col items-center gap-0.5 text-scope-meta font-semibold">
        <CheckCheck className="size-4.5" />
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

interface RowProps {
  session: InboxSession;
  unread: number;
  quiet: boolean;
  bot: Bot | undefined;
  botLabel: string;
  variant: 'one' | 'two';
  lang: SummaryLang;
  canMark: boolean;
  /** No mouse here: the swipe alone marks read. With a mouse 「标记已读」 takes the time's place while the
   *  row is hovered (the swipe is a finger's in any case). */
  touch: boolean;
  t: TFunction;
  onOpen: (session: InboxSession) => void;
  onMarkRead: (sessionId: string) => void;
}

function Row({ session: s, unread, quiet, bot, botLabel, variant, lang, canMark, touch, t, onOpen, onMarkRead }: RowProps) {
  const title = bot ? botLabel : s.title?.trim() || t('workbench.untitledSession');
  // 2: where it is kept follows the title, and is the first thing a long title pushes out.
  const place = variant === 'two' && !bot ? s.project_name || s.project_id : null;
  const href = chatHref(s.session_id);
  const opens = useCardOpen(href, () => onOpen(s));
  const markable = canMark && unread > 0;
  const { row: swipeRow, sliderRef, actionRef, settling } = useCardSwipe(markable, () => onMarkRead(s.session_id));
  // 1: what he has not read shows a second line of summary.
  const twoLines = variant === 'one' && unread > 0;
  const said = s.preview_text ? (twoLines ? summarize(s.preview_text, lang, TWO_LINE_CAP, true) : summarize(s.preview_text, lang, SUMMARY_CAP)) : '';
  const byMouse = markable && !touch;
  return (
    <div data-flip-id={s.session_id} {...swipeRow} className={clsx('relative', markable && 'touch-pan-y touch-pinch-zoom')}>
      {markable || settling ? <SwipeSides ref={actionRef} label={t('workbench.inbox.swipeRead')} /> : null}
      <div ref={sliderRef} className="relative">
        <div
          data-inbox-entry={s.session_id}
          data-unread={unread > 0 ? '' : undefined}
          {...opens.card}
          className={clsx(
            'group/entry press press-surface flex min-h-[3.375rem] cursor-pointer items-center gap-2.5 rounded-lg px-3 py-2 text-left hover:bg-wash active:bg-wash-press',
            '[&:has(button:active)]:[--press-scale:1] has-[a:focus-visible]:ring-2 has-[a:focus-visible]:ring-ring',
          )}
        >
          {bot ? (
            <BotAvatar avatar={bot.avatar} name={botLabel} size={24} inList />
          ) : (
            <TopicFace topic={{ partner: s.partner ?? null, agent_backend: s.agent_backend ?? null }} size={24} />
          )}
          <span className="flex min-w-0 flex-1 flex-col gap-0.5">
            <span className="flex items-center gap-2">
              <Link to={href} {...opens.link} draggable={false} className="min-w-0 flex-1 truncate text-scope-row font-medium leading-5 text-foreground focus-visible:outline-none">
                {title}
                {place ? <span data-inbox-place="" className="font-normal text-muted">{` · ${place}`}</span> : null}
              </Link>
              <Count count={unread} quiet={quiet} />
            </span>
            <span className={clsx('flex gap-4', twoLines ? 'items-start' : 'items-baseline')}>
              <span data-inbox-said="" className={clsx('min-w-0 flex-1 text-scope-body leading-4 text-muted', twoLines ? 'line-clamp-2' : 'truncate')}>{said}</span>
              <span className={clsx('shrink-0 text-scope-meta leading-4 text-muted tabular-nums', byMouse && 'group-focus-within/entry:hidden group-hover/entry:hidden')}>
                {formatRelativeTime(s.last_activity_at, t)}
              </span>
              {byMouse ? (
                <button
                  type="button"
                  data-inbox-mark=""
                  onClick={() => onMarkRead(s.session_id)}
                  className="hidden shrink-0 rounded text-scope-meta font-medium leading-4 text-foreground underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring group-focus-within/entry:inline group-hover/entry:inline"
                >
                  {t('workbench.inbox.markRead')}
                </button>
              ) : null}
            </span>
          </span>
        </div>
      </div>
    </div>
  );
}

/** The rows of the list, as both the page and the hover list draw them. */
function useRows(variant: 'one' | 'two') {
  const { t } = useTranslation();
  const lang = useLang();
  const { enabled: hasBots, botForSession, displayName: botName } = useBots();
  const { preferences } = useNotificationPreferences();
  const { roster } = useBotRoster();
  const { capabilities } = useInstanceAuthorization();
  const { unreadBySession, markRead } = useWorkbenchInbox();
  const touch = useTouch();
  const navigate = useNavigate();
  const open = useCallback((s: InboxSession) => navigate(chatHref(s.session_id)), [navigate]);
  const mark = useCallback((id: string) => void markRead(id), [markRead]);
  return (s: InboxSession, byTouch = touch) => {
    const bot = botForSession(s.session_id);
    return (
      <Row
        key={s.session_id}
        session={s}
        unread={unreadBySession[s.session_id] ?? 0}
        quiet={hasBots && !isCategoryLoud(preferences, inboxCategory(s.session_id, roster.sessionIds))}
        bot={bot}
        botLabel={bot ? botName(bot) : ''}
        variant={variant}
        lang={lang}
        canMark={capabilities.can_chat}
        touch={byTouch}
        t={t}
        onOpen={open}
        onMarkRead={mark}
      />
    );
  };
}

// ----- What stood in three buttons, behind one ⋯ -----

function More() {
  const { t } = useTranslation();
  const en = useLang() === 'en';
  const mobile = useIsMobile();
  const { capabilities } = useInstanceAuthorization();
  const { unreadBySession, totalUnread, refresh, markRead } = useWorkbenchInbox();
  const { mode, icon: BellIcon } = useNotificationMode();
  const [open, setOpen] = useState(false);
  const [view, setView] = useState<'menu' | 'notifications'>('menu');
  const [refreshing, setRefreshing] = useState(false);
  const onOpenChange = (next: boolean) => {
    setOpen(next);
    if (!next) setView('menu');
  };
  const markAll = () => {
    for (const [id, count] of Object.entries(unreadBySession)) if (count > 0) void markRead(id);
    onOpenChange(false);
  };
  // The feed is live on its own; a refresh he asks for shows that it ran, then the menu closes.
  const again = () => {
    setRefreshing(true);
    void refresh().finally(() => {
      setRefreshing(false);
      onOpenChange(false);
    });
  };
  const item = clsx(
    mobile ? 'gap-3 rounded-lg px-3 py-3 text-sm' : 'gap-2 rounded px-2 py-1.5 text-scope-sentence',
    'flex w-full items-center text-left text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:text-muted disabled:hover:bg-transparent',
  );
  const icon = clsx(mobile ? 'size-4.5' : 'size-3.5', 'shrink-0 text-muted');
  const more = en ? 'More' : '更多';
  return (
    <ResponsiveMenu
      open={open}
      onOpenChange={onOpenChange}
      sheetTitle={t('workbench.inbox.title')}
      sheetTitleVisible={false}
      sheetCloseLabel={t('common.done')}
      className={view === 'notifications' ? 'w-72' : 'w-52'}
      trigger={(
        <Button type="button" variant="ghost" size="icon" data-inbox-control="" data-inbox-more="" aria-label={more} title={more} className="size-8 shrink-0 text-muted hover:text-foreground">
          <Ellipsis className="size-4" />
        </Button>
      )}
    >
      {view === 'notifications' ? (
        <div className={clsx('flex flex-col gap-2', mobile ? 'px-4 py-3' : 'p-1.5')}>
          <button type="button" onClick={() => setView('menu')} className="flex items-center gap-1.5 self-start rounded-md text-scope-meta font-medium text-muted hover:text-foreground">
            <ArrowLeft className="size-3.5" />
            {t('common.back')}
          </button>
          <NotificationMenu onNavigate={() => onOpenChange(false)} />
        </div>
      ) : (
        <div data-inbox-menu="" className={clsx('flex flex-col', mobile && 'px-2 py-2')}>
          <button type="button" className={item} onClick={() => setView('notifications')}>
            <BellIcon className={icon} />
            <span className="min-w-0 flex-1 truncate">{t('workbench.notifications.title')}</span>
            <span className="shrink-0 text-scope-body text-muted">{t(`workbench.notifications.mode.${mode}`)}</span>
            <ChevronRight className="size-3.5 shrink-0 text-muted" />
          </button>
          {capabilities.can_chat ? (
            <button type="button" className={item} disabled={totalUnread === 0} onClick={markAll}>
              <CheckCheck className={icon} />
              <span className="min-w-0 flex-1 truncate">{t('workbench.inbox.markAllRead')}</span>
            </button>
          ) : null}
          <button type="button" className={item} disabled={refreshing} onClick={again}>
            <RefreshCw className={clsx(icon, refreshing && 'animate-spin')} />
            <span className="min-w-0 flex-1 truncate">{t('workbench.inbox.refresh')}</span>
          </button>
        </div>
      )}
    </ResponsiveMenu>
  );
}

// ----- 2: 全部已读 and the bell, out in the open -----

/** Reads every unread conversation, and offers 「撤销」 for as long as the product's toast with an action
 *  stays (6 s). In the product the write would wait for those seconds, or the server would learn to take
 *  a read back: today it cannot. */
function useMarkAll() {
  const { t } = useTranslation();
  const en = useLang() === 'en';
  const { unreadBySession, markRead } = useWorkbenchInbox();
  const { restore } = useContext(Lab);
  const { showToast } = useToast();
  return () => {
    const ids = Object.entries(unreadBySession).filter(([, count]) => count > 0).map(([id]) => id);
    if (ids.length === 0) return;
    for (const id of ids) void markRead(id);
    showToast(
      en ? `${ids.length} conversation${ids.length === 1 ? '' : 's'} marked read` : `${ids.length} 个会话已标为已读`,
      'success',
      { label: t('common.undo'), onClick: () => restore(ids) },
    );
  };
}

/** The bell: the shipped switches open under it. Its shape says the mode (the product's own three
 *  bells); `word` adds the mode in words while a kind is muted. */
function BellEntry({ word, small = false }: { word: boolean; small?: boolean }) {
  const { t } = useTranslation();
  const { mode, icon: BellIcon } = useNotificationMode();
  const [open, setOpen] = useState(false);
  const says = word && mode !== 'all';
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-inbox-control=""
          data-inbox-bell={mode}
          aria-label={t('workbench.notifications.open')}
          title={t('workbench.notifications.open')}
          className={clsx(
            'press inline-flex shrink-0 items-center justify-center rounded-md text-foreground transition hover:bg-wash active:bg-wash-press focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            small ? 'h-[22px] gap-1 text-[10px] font-medium' : 'h-8 gap-1.5 text-[12px] font-medium',
            says ? (small ? 'px-1.5' : 'px-2') : small ? 'w-[22px]' : 'w-8',
          )}
        >
          <BellIcon className={clsx(small ? 'size-3.5' : 'size-4', 'shrink-0', mode === 'off' && 'text-muted')} />
          {says ? <span data-inbox-bell-word="" className="whitespace-nowrap">{t(`workbench.notifications.mode.${mode}`)}</span> : null}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-[320px] p-3">
        <NotificationMenu onNavigate={() => setOpen(false)} />
      </PopoverContent>
    </Popover>
  );
}

/** 「✓ 全部已读」 with its words. It stands only while something is unread, left of the bell, so that
 *  the bell never moves when it comes or goes. */
function MarkAll({ small = false }: { small?: boolean }) {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const { totalUnread } = useWorkbenchInbox();
  const markAll = useMarkAll();
  return (
    <Presence show={capabilities.can_chat && totalUnread > 0} kind="fade">
      {() => (
        <button
          type="button"
          data-inbox-control=""
          data-inbox-markall=""
          onClick={markAll}
          className={clsx(
            'press inline-flex shrink-0 items-center whitespace-nowrap rounded-md bg-field font-semibold text-foreground transition hover:bg-field-hover active:bg-field-hover focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            small ? 'h-[22px] gap-1 px-2 text-[10px]' : 'h-8 gap-1.5 px-2.5 text-[12px]',
          )}
        >
          <CheckCheck className={clsx(small ? 'size-3' : 'size-3.5', 'shrink-0')} />
          {t('workbench.inbox.markAllRead')}
        </button>
      )}
    </Presence>
  );
}

/** 2's one row over the list: 「未读 5  全部」 at the left, 「✓ 全部已读」 and the bell at the right.
 *  The bell says a muted kind in words whenever the row has room for them (Chinese always has; English
 *  on the narrowest phone with 99+ has not, and then the bell's shape alone says it). */
function ControlsRow({ filter, onFilter }: { filter: InboxFilter; onFilter: (next: InboxFilter) => void }) {
  const { t } = useTranslation();
  const { unreadSessions, totalUnread } = useWorkbenchInbox();
  const { mode } = useNotificationMode();
  const row = useRef<HTMLDivElement>(null);
  const left = useRef<HTMLDivElement>(null);
  const right = useRef<HTMLDivElement>(null);
  const probe = useRef<HTMLSpanElement>(null);
  const [roomy, setRoomy] = useState(true);
  const labels: Record<InboxFilter, string> = { unread: t('workbench.inbox.filterUnread'), all: t('workbench.inbox.filterAll') };
  useLayoutEffect(() => {
    const [whole, words, acts, word] = [row.current, left.current, right.current, probe.current];
    if (!whole || !words || !acts || !word) return undefined;
    const measure = () => {
      const shown = acts.querySelector<HTMLElement>('[data-inbox-bell-word]');
      // The acts without the bell's word; the word with its gap; and 20 px of air between the two sides.
      const bare = acts.offsetWidth - (shown ? shown.offsetWidth + 6 : 0);
      const style = getComputedStyle(whole);
      const room = whole.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight);
      setRoomy(words.offsetWidth + 20 + bare + word.offsetWidth + 6 <= room);
    };
    measure();
    const observer = new ResizeObserver(measure);
    for (const each of [whole, words, acts]) observer.observe(each);
    return () => observer.disconnect();
  }, [mode, totalUnread, unreadSessions, labels.unread]);
  return (
    <div ref={row} data-inbox-row="" className="relative flex h-8 items-center px-1">
      <div ref={left} role="tablist" aria-label={t('workbench.inbox.filterLabel')} className="flex shrink-0 items-center gap-5">
        {(['unread', 'all'] as const).map((id) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={filter === id}
            data-inbox-control=""
            data-inbox-filter={id}
            onClick={() => onFilter(id)}
            className={clsx(
              'press inline-flex h-8 items-center gap-1.5 whitespace-nowrap rounded-md text-scope-lead focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              filter === id ? 'font-semibold text-foreground' : 'font-medium text-muted hover:text-foreground',
            )}
          >
            {labels[id]}
            {id === 'unread' && unreadSessions > 0 ? <span className="text-scope-body font-medium tabular-nums text-muted">{unreadSessions > 99 ? '99+' : unreadSessions}</span> : null}
          </button>
        ))}
      </div>
      <span className="min-w-3 flex-1" />
      <div ref={right} className="flex shrink-0 items-center gap-1.5">
        <MarkAll />
        <BellEntry word={roomy} />
      </div>
      {/* The bell's word, measured out of sight. */}
      <span ref={probe} aria-hidden="true" className="pointer-events-none invisible absolute left-0 top-0 whitespace-nowrap text-[12px] font-medium">
        {mode === 'all' ? '' : t(`workbench.notifications.mode.${mode}`)}
      </span>
    </div>
  );
}

// ----- The page, in the two proposed ways -----

const PANEL = 'overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';

function ProposedInbox({ variant }: { variant: 'one' | 'two' }) {
  const { t } = useTranslation();
  const en = useLang() === 'en';
  const { inboxSessions, unreadBySession, unreadSessions, feedStatus, loading, refresh } = useWorkbenchInbox();
  const row = useRows(variant);
  const minute = useMinute();
  const [filter, setFilterState] = useState<InboxFilter>(() => {
    const resumed = resolveInboxFilter(readInboxFilter(), Date.now());
    // 2: arriving with nothing unread shows everything rather than an empty page (and remembers nothing).
    return variant === 'two' && resumed === 'unread' && unreadSessions === 0 && inboxSessions.length > 0 ? 'all' : resumed;
  });
  const setFilter = useCallback((next: InboxFilter) => {
    setFilterState(next);
    writeInboxFilter(next, 0);
  }, []);
  const visible = useMemo(
    () => (filter === 'all' ? inboxSessions : inboxSessions.filter((s) => (unreadBySession[s.session_id] ?? 0) > 0)),
    [filter, inboxSessions, unreadBySession],
  );

  // What waits on the reader, as the shipped page reads it.
  const { requests: pendingRequests, refresh: refreshPendingRequests, forget: forgetPendingRequest } = usePendingVaultRequestsList();
  const { requests: pendingDeviceRequests, currentDeviceId, refresh: refreshPendingDeviceRequests, forget: forgetPendingDeviceRequest } = usePendingDeviceRequestsList();
  const waiting = useMemo(() => liveVaultRequests(pendingRequests, minute * 60_000), [pendingRequests, minute]);
  const waitingDevices = useMemo(() => livePendingDeviceRequests(pendingDeviceRequests, minute * 60_000), [pendingDeviceRequests, minute]);

  const showSkeleton = inboxSessions.length === 0 && feedStatus === 'pending';
  const showFailed = inboxSessions.length === 0 && feedStatus === 'failed';
  const showEmpty = !showSkeleton && !showFailed && visible.length === 0;
  const labels: Record<InboxFilter, string> = { unread: t('workbench.inbox.filterUnread'), all: t('workbench.inbox.filterAll') };

  const controls = variant === 'one' ? (
    // 1: the boxed switch as shipped, without the two filter icons, and the ⋯ at its end.
    <div className="flex items-center gap-2">
      <span data-inbox-controls="" className="min-w-0 flex-1 md:w-56 md:flex-none">
        <SegmentedRadio
          value={filter}
          onChange={setFilter}
          ariaLabel={t('workbench.inbox.filterLabel')}
          className="w-full"
          options={[{ id: 'unread' as const, label: labels.unread }, { id: 'all' as const, label: labels.all }]}
        />
      </span>
      <span className="hidden flex-1 md:block" />
      <More />
    </div>
  ) : (
    // 2: one row over the list, as 「话题 ＋」 stands over its list; nothing of it is behind a ⋯.
    <ControlsRow filter={filter} onFilter={setFilter} />
  );

  const list = showSkeleton ? (
    <div className={PANEL}>
      <div className="px-2 py-2">
        <TopicRowsSkeleton rows={8} />
      </div>
    </div>
  ) : showFailed ? (
    <div role="alert" className="flex flex-col items-center gap-3 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:py-16">
      <div className="text-[13px] text-muted">{t('workbench.inbox.loadError')}</div>
      <Button type="button" variant="outline" size="sm" onClick={() => void refresh()} disabled={loading}>
        <RefreshCw className="size-3.5" />
        {t('common.retry')}
      </Button>
    </div>
  ) : showEmpty && variant === 'one' ? (
    // 1: the shipped empty card.
    <div data-inbox-empty="" className="flex flex-col items-center gap-2.5 rounded-2xl border border-dashed border-border bg-surface px-6 py-8 text-center sm:gap-3 sm:py-16">
      <CheckCheck className="size-8 text-mint-ink" />
      <div className="text-[15px] font-semibold text-foreground">{filter === 'unread' ? t('workbench.inbox.allClearTitle') : t('workbench.inbox.emptyTitle')}</div>
      <div className="max-w-md text-[12.5px] text-muted">{filter === 'unread' ? t('workbench.inbox.allClearBody') : t('workbench.inbox.emptyBody')}</div>
    </div>
  ) : showEmpty ? (
    // 2: one sentence where the list would stand; 全部 is one word above it.
    <p data-inbox-empty="" className="px-4 py-16 text-center text-scope-lead text-muted">
      {filter === 'unread' ? (en ? 'All caught up.' : '都看完了。') : t('workbench.inbox.emptyTitle')}
    </p>
  ) : (
    <div className={PANEL}>
      <FlipList ids={visible.map((s) => s.session_id)} group={filter} className="flex flex-col gap-0.5 px-2 py-2">
        {visible.map((s) => row(s))}
      </FlipList>
    </div>
  );

  return (
    // 2: on the desktop the column is as wide as a row reads well, so the count and the time stay near their title.
    <div data-inbox-page="proposed" className={clsx('mx-auto flex w-full flex-col gap-4 pb-2 sm:gap-6 md:pt-2', variant === 'two' ? 'max-w-2xl' : 'max-w-4xl')}>
      {/* The desktop's header as shipped, without its Refresh button (1: it is behind the ⋯; 2: the list
          reads itself again, and a failed read keeps 重试). */}
      <div className="hidden flex-wrap items-center gap-4 md:flex">
        <div className="flex size-12 shrink-0 items-center justify-center rounded-2xl border border-mint/30 bg-mint/[0.08] text-mint-ink shadow-decor-md-mint">
          <Inbox className="size-5" />
        </div>
        <div className="flex flex-1 flex-col">
          <h1 className="text-2xl font-bold text-foreground">{t('workbench.inbox.title')}</h1>
          <p className="text-[13px] text-muted">{t('workbench.inbox.headerCount', { unread: unreadSessions, total: inboxSessions.length })}</p>
        </div>
      </div>
      <Button
        type="button"
        variant="ghost"
        data-inbox-control=""
        className="h-9 w-full justify-start gap-2 rounded-[10px] bg-foreground/[0.06] px-3 text-left font-normal hover:bg-foreground/[0.09] md:hidden"
      >
        <Search className="size-4 shrink-0 text-muted" />
        <span className="flex-1 truncate text-[14px] text-muted">{t('workbench.search.entryAll')}</span>
      </Button>
      <div data-inbox-approvals="" className="contents">
        <VaultPendingRequests
          surface="inbox"
          requests={waiting}
          deviceRequests={waitingDevices}
          currentDeviceId={currentDeviceId}
          onSettled={(id) => {
            forgetPendingRequest(id);
            refreshPendingRequests();
          }}
          onDeviceRequestOpened={refreshPendingDeviceRequests}
          onDeviceRequestNotPending={(id) => {
            forgetPendingDeviceRequest?.(id);
            refreshPendingDeviceRequests();
          }}
        />
      </div>
      <div className={clsx('flex flex-col', variant === 'two' ? 'gap-1.5' : 'gap-4 sm:gap-6')}>
        {controls}
        {list}
      </div>
    </div>
  );
}

/** The page of `/inbox` in this room: the shipped one, or one of the two proposed. */
export function InboxLabPage() {
  const { variant } = useContext(Lab);
  const search = useCallback(() => {}, []);
  if (variant === 'today') {
    return (
      <div data-inbox-page="today">
        <InboxPage onOpenSearch={search} />
      </div>
    );
  }
  return <ProposedInbox key={variant} variant={variant} />;
}

// ----- The desktop's hover list -----

/** The Inbox's hover list beside the sidebar: the shipped one, or its shell around the proposed rows. */
export function InboxLabPeek() {
  const { variant } = useContext(Lab);
  const { t } = useTranslation();
  const { inboxSessions, unreadBySession, unreadSessions, totalUnread, markRead } = useWorkbenchInbox();
  const { mode, icon: BellIcon } = useNotificationMode();
  const row = useRows(variant === 'today' ? 'two' : variant);
  const markAll = () => {
    for (const [id, count] of Object.entries(unreadBySession)) if (count > 0) void markRead(id);
  };
  if (variant === 'today') {
    return (
      <InboxHoverPopover
        sessions={inboxSessions}
        unreadBySession={unreadBySession}
        unreadSessions={unreadSessions}
        totalUnread={totalUnread}
        canMarkRead
        onItemClick={() => {}}
        onMarkAllRead={markAll}
        onMouseEnter={() => {}}
        onMouseLeave={() => {}}
      />
    );
  }
  const small = 'rounded-md border border-edge px-2 py-1 text-[10px] font-medium text-foreground transition bg-field hover:bg-field-hover';
  const shown = inboxSessions.slice(0, 5);
  const unreadShown = shown.filter((s) => (unreadBySession[s.session_id] ?? 0) > 0).length;
  const beyond = unreadShown < shown.length && unreadSessions > unreadShown;
  return (
    <PopoverContent side="right" align="start" sideOffset={12} onOpenAutoFocus={(event) => event.preventDefault()} role="dialog" aria-label={t('workbench.inbox.title')} className="flex w-[360px] flex-col gap-2 rounded-2xl p-3.5">
      <div className="flex items-start gap-1.5">
        <div className="flex flex-1 flex-col">
          <div className="text-[13px] font-bold text-foreground">{t('workbench.inbox.title')}</div>
          <div className="text-[10px] text-muted">{t('workbench.inbox.headerCount', { unread: unreadSessions, total: inboxSessions.length })}</div>
        </div>
        {variant === 'two' ? (
          <>
            <MarkAll small />
            <BellEntry word small />
          </>
        ) : (
          <>
            <button type="button" aria-label={t('workbench.notifications.open')} className={clsx(small, 'inline-flex h-[22px] items-center gap-1 px-1.5 py-0')}>
              <BellIcon className={clsx('size-3.5', mode === 'off' && 'text-muted')} />
              {mode !== 'all' ? <span>{t(`workbench.notifications.mode.${mode}`)}</span> : null}
            </button>
            <button type="button" onClick={markAll} disabled={totalUnread === 0} className={clsx(small, totalUnread === 0 && 'cursor-not-allowed text-muted')}>
              {t('workbench.inbox.markAllRead')}
            </button>
          </>
        )}
      </div>
      <div className="-mx-1.5 flex flex-col gap-0.5">{shown.map((s) => row(s, false))}</div>
      {beyond ? (
        <button type="button" className="rounded-lg border border-dashed border-border px-3 py-2 text-left text-[11px] leading-relaxed text-muted transition hover:bg-wash hover:text-foreground">
          {t('workbench.inbox.moreUnreadInFull')}
        </button>
      ) : null}
      <button type="button" className="flex items-center justify-center gap-1.5 rounded-md pt-1 text-[11px] font-medium text-cyan-ink hover:underline">
        {t('workbench.inbox.viewAll')}
        <ArrowRight className="size-3" />
      </button>
    </PopoverContent>
  );
}

// ----- Counting what stands on the screen -----

export interface InboxCount {
  /** Conversations that stand whole above the tab bar of a 390 × 844 screen, the list at its top. */
  entries: number;
  /** Characters a person can read in those conversations. */
  characters: number;
  /** Controls that stand before the first conversation (what waits on the reader aside), and their rows. */
  controls: number;
  lines: number;
}

const SCREEN = 844;
const ENTRIES = '[data-inbox-entry], article[data-inbox-session-id]';

/** Characters a person can read in an element: what a cut line or a clamp hides is not counted. */
function shownCharacters(element: Element): number {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const range = document.createRange();
  let count = 0;
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    let clip: Element = element;
    for (let up = node.parentElement; up && up !== element; up = up.parentElement) {
      const style = getComputedStyle(up);
      if (style.overflowX !== 'visible' || style.overflowY !== 'visible') {
        clip = up;
        break;
      }
    }
    const box = clip.getBoundingClientRect();
    const text = node.textContent ?? '';
    for (let at = 0; at < text.length; at += 1) {
      if (/\s/.test(text[at])) continue;
      range.setStart(node, at);
      range.setEnd(node, at + 1);
      const glyph = range.getBoundingClientRect();
      if (glyph.width && glyph.right <= box.right + 0.5 && glyph.bottom <= box.bottom + 0.5) count += 1;
    }
  }
  return count;
}

const visibleBox = (element: Element) => {
  const box = element.getBoundingClientRect();
  return box.width > 0 && box.height > 0 ? box : null;
};

function countRoom(room: HTMLElement): InboxCount {
  const entries = [...room.querySelectorAll<HTMLElement>(ENTRIES)];
  const top = room.getBoundingClientRect().top;
  const bar = room.querySelector<HTMLElement>('[data-mobile-tab-bar]')?.getBoundingClientRect().height ?? 0;
  const scrolled = entries[0]?.closest<HTMLElement>('main')?.scrollTop ?? 0;
  const fold = SCREEN - bar;
  const whole = entries.filter((each) => each.getBoundingClientRect().bottom - top + scrolled <= fold);
  // The proposed pages mark their controls; the shipped page's are its search field, its toolbar and
  // (on the desktop) its header's button.
  const proposed = room.querySelector('[data-inbox-page="proposed"]');
  const shipped = room.querySelector('[data-inbox-page="today"] > div');
  const found: Element[] = proposed
    ? [...proposed.querySelectorAll('[data-inbox-control], [data-inbox-controls] [role="radio"]')]
    : shipped
      ? [...shipped.children].flatMap((child) => (
        child.tagName === 'BUTTON'
          ? [child]
          : child.querySelector('[role="radiogroup"], h1')
            ? [...child.querySelectorAll('button')]
            : []
      ))
      : [];
  const tops = found.map(visibleBox).filter((box): box is DOMRect => box !== null).map((box) => box.top + box.height / 2).sort((a, b) => a - b);
  let lines = 0;
  let last = -Infinity;
  for (const middle of tops) {
    if (middle - last > 20) lines += 1;
    last = middle;
  }
  return { entries: whole.length, characters: whole.reduce((sum, each) => sum + shownCharacters(each), 0), controls: tops.length, lines };
}

// ----- The room -----

function Strip({ variant, onVariant, count, changed, onAgain }: { variant: InboxVariant; onVariant: (next: InboxVariant) => void; count: InboxCount | null; changed: boolean; onAgain: () => void }) {
  const en = useLang() === 'en';
  const say = <T,>(pair: [T, T]) => pair[en ? 1 : 0];
  const asked = new URLSearchParams(window.location.search);
  const dark = asked.get('theme') === 'dark';
  const other = (key: string, value: string) => {
    const next = new URLSearchParams(asked);
    next.set(key, value);
    next.set('v', variant);
    return `?${next.toString()}`;
  };
  const quiet = 'rounded-md px-1.5 py-0.5 text-scope-meta font-medium text-muted no-underline';
  return (
    <div data-inbox-strip="" className="shrink-0 border-b border-border bg-background px-3 pb-1.5 pt-2">
      <div role="tablist" className="grid grid-cols-3 gap-1 rounded-xl bg-field p-1">
        {INBOX_VARIANTS.map((each) => (
          <button
            key={each}
            type="button"
            role="tab"
            aria-selected={each === variant}
            data-inbox-pick={each}
            onClick={() => onVariant(each)}
            className={clsx('h-9 rounded-lg text-sm font-semibold', each === variant ? 'bg-surface text-foreground shadow-elevation-0' : 'text-muted')}
          >
            {say(NAMES[each])}
          </button>
        ))}
      </div>
      {/* One line in Chinese, two in English, whichever is chosen: the page below never jumps. */}
      <p className={clsx('mt-1.5 overflow-hidden px-1 text-xs leading-5 text-foreground', en ? 'h-10' : 'h-5 truncate')}>{say(SAYS[variant])}</p>
      <div className="flex items-center gap-1 pl-1">
        <span data-inbox-count="" className="min-w-0 flex-1 truncate text-scope-meta leading-5 text-muted tabular-nums">
          {count
            ? say([
              `一屏 ${count.entries} 条 ${count.characters} 字 · 列表前 ${count.controls} 个控件 ${count.lines} 排`,
              `${count.entries} on a screen, ${count.characters} characters · ${count.controls} controls in ${count.lines} rows`,
            ])
            : ' '}
        </span>
        {changed ? (
          <button type="button" data-inbox-again="" onClick={onAgain} className={quiet}>
            {say(['重来', 'Again'])}
          </button>
        ) : null}
        <a href={other('theme', dark ? 'light' : 'dark')} className={quiet}>
          {dark ? say(['浅色', 'Light']) : say(['深色', 'Dark'])}
        </a>
        <a href={other('lang', en ? 'zh' : 'en')} className={quiet}>
          {en ? '中文' : 'EN'}
        </a>
      </div>
    </div>
  );
}

/** The shipped shell in a room of its own, under the strip that switches the page; without the strip it
 *  holds one of the three for a picture. `muted` turns a kind's notifications off from the start. */
export function InboxLab({
  variant: first = 'today',
  strip = true,
  muted,
  children,
}: {
  variant?: InboxVariant;
  strip?: boolean;
  muted?: Partial<NotificationPreferences>;
  children: ReactNode;
}) {
  const [variant, setVariant] = useState<InboxVariant>(first);
  const [read, setRead] = useState<ReadonlySet<string>>(new Set());
  const [switches, setSwitches] = useState<NotificationPreferences>({ ...DEFAULT_NOTIFICATION_PREFERENCES, ...muted });
  const [count, setCount] = useState<InboxCount | null>(null);
  const [tick, setTick] = useState(0);
  const room = useRef<HTMLDivElement>(null);
  const outer = useWorkbenchInbox();

  // What he read in this room is read, for every row, every count and the tab's badge.
  const inbox = useMemo<InboxState>(() => {
    const unreadBySession: Record<string, number> = {};
    for (const [id, each] of Object.entries(outer.unreadBySession)) if (each > 0 && !read.has(id)) unreadBySession[id] = each;
    const counts = Object.values(unreadBySession);
    const totalUnread = counts.reduce((sum, each) => sum + each, 0);
    return {
      inboxSessions: outer.inboxSessions,
      unreadBySession,
      unreadLoaded: outer.unreadLoaded,
      totalUnread,
      unreadSessions: counts.length,
      badgeTotal: totalUnread,
      nextCursor: null,
      feedStatus: outer.feedStatus,
      loading: outer.loading,
      loadingMore: false,
      refresh: () => new Promise<void>((done) => window.setTimeout(done, 700)),
      loadMore: async () => {},
      markRead: async (id: string) => {
        setRead((before) => (before.has(id) ? before : new Set([...before, id])));
        return true;
      },
      activateFeed: () => () => {},
    };
  }, [outer, read]);

  const preferences = useMemo(() => ({
    preferences: switches,
    loaded: true,
    update: async (patch: Partial<NotificationPreferences>) => {
      setSwitches((before) => ({ ...before, ...patch }));
      return true;
    },
  }), [switches]);

  // 撤销: exactly the conversations one 全部已读 read are unread again.
  const lab = useMemo(() => ({
    variant,
    restore: (ids: string[]) => setRead((before) => new Set([...before].filter((id) => !ids.includes(id)))),
  }), [variant]);

  // A press on a shipped card opens the conversation in this room, as it does in the product.
  const unsaved = useMemo(() => ({ setRegistration: () => {}, authorizeRouteAction: () => ({ runNavigation: (go: () => void) => go() }) }), []);

  // Counted from what stands on the screen, once it has settled; again after anything he does.
  useEffect(() => {
    const within = room.current;
    if (!within) return undefined;
    const again = () => setTick((before) => before + 1);
    const observer = new MutationObserver(again);
    observer.observe(within, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, []);
  useEffect(() => {
    const within = room.current;
    if (!within) return undefined;
    const timer = window.setTimeout(() => {
      if (!within.querySelector('[data-inbox-page]')) return setCount(null);
      const next = countRoom(within);
      setCount((before) => (before && before.entries === next.entries && before.characters === next.characters && before.controls === next.controls && before.lines === next.lines ? before : next));
    }, 420);
    return () => window.clearTimeout(timer);
  }, [variant, read, tick]);

  const pick = (next: InboxVariant) => {
    setVariant(next);
    const asked = new URLSearchParams(window.location.search);
    asked.set('v', next);
    window.history.replaceState(window.history.state, '', `?${asked.toString()}`);
  };
  const again = () => {
    setRead(new Set());
    setSwitches({ ...DEFAULT_NOTIFICATION_PREFERENCES, ...muted });
  };
  const changed = read.size > 0 || switches.enabled !== (muted?.enabled ?? true) || switches.bots !== (muted?.bots ?? true) || switches.sessions !== (muted?.sessions ?? true);

  return (
    <div className="fixed inset-0 flex flex-col bg-background text-foreground">
      {strip ? <Strip variant={variant} onVariant={pick} count={count} changed={changed} onAgain={again} /> : null}
      {/* What the page fixes to the window (its tab bar) is fixed to this room instead. */}
      <div
        ref={room}
        data-inbox-lab={variant}
        data-inbox-entries={count?.entries}
        data-inbox-characters={count?.characters}
        data-inbox-controls-count={count?.controls}
        data-inbox-lines={count?.lines}
        className="relative min-h-0 flex-1 overflow-hidden"
        style={{ contain: 'layout', '--app-shell-h': '100%' } as CSSProperties}
      >
        <UnsavedChangesContext.Provider value={unsaved as never}>
          <NotificationPreferencesContext.Provider value={preferences}>
            <WorkbenchInboxContext.Provider value={inbox}>
              <Lab.Provider value={lab}>{children}</Lab.Provider>
            </WorkbenchInboxContext.Provider>
          </NotificationPreferencesContext.Provider>
        </UnsavedChangesContext.Provider>
      </div>
    </div>
  );
}

// ----- A conversation opened: a stand-in that holds the last answer, and reads it -----

export function InboxLabReading() {
  const { sessionId = '' } = useParams();
  const { t } = useTranslation();
  const en = useLang() === 'en';
  const navigate = useNavigate();
  const { inboxSessions, markRead } = useWorkbenchInbox();
  const { botForSession, displayName } = useBots();
  const session = inboxSessions.find((each) => each.session_id === sessionId);
  const bot = botForSession(sessionId);
  useEffect(() => {
    if (sessionId) void markRead(sessionId);
    // Once, on arrival.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [sessionId]);
  const said = (session?.preview_text ?? '').replace(/!\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/(\*\*|`)/g, '');
  return (
    <div data-inbox-reading="" className="flex min-h-full flex-col gap-4 px-4 pb-6 pt-3">
      <div className="flex items-center gap-2">
        <button type="button" data-inbox-back="" onClick={() => navigate(-1)} aria-label={t('common.back')} className="grid size-9 shrink-0 place-items-center rounded-full bg-field text-foreground">
          <ChevronLeft className="size-5" />
        </button>
        <h1 className="min-w-0 flex-1 truncate text-base font-semibold text-foreground">{bot ? displayName(bot) : session?.title?.trim() || t('workbench.untitledSession')}</h1>
      </div>
      {said ? <div className={clsx(AGENT_BUBBLE, 'max-w-[88%] self-start whitespace-pre-wrap px-3.5 py-2.5 text-sm leading-relaxed text-foreground')}>{said}</div> : null}
      <p className="text-xs leading-relaxed text-muted">
        {en
          ? 'The prototype holds only the last answer. Go back: this conversation is read now.'
          : '原型里只放了最后一句回答。返回：这个会话现在是读过的。'}
      </p>
    </div>
  );
}
