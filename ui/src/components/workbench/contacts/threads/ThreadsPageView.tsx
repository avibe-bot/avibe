// Mail as a mailbox (props only; ui/design: abilities/mail-threads): one row is one matter, with the letters of both sides.
// In the window the list stands left at one width and the open thread right, from the first moment on; on a phone
// the thread takes the list's place and Back lands where the reader left it.
// The row is the two-line row of the Inbox and the topic list (`ConversationRowBody`), and the tabs are the Inbox's.
import type { KeyboardEvent, ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { ChevronLeft, Filter, Mail, Paperclip, QuestionMark, UserX, X } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import { CONVERSATION_ROW_SURFACE_CLASS } from '@/lib/conversationRowSummary';

import { ConversationRowBody } from '../../ConversationRowContent';
import { ContactsListSkeleton } from '../contactsPrimitives';
import { monogramInitial, sanitizeStrangerName, senderReasonKey } from '../friendsModel';
import { EXCHANGED_STATE_KEYS, LETTERS_TAB_KEYS, NOT_DELIVERED, ON_ITS_WAY } from '../lettersListModel';
import {
  CAME_BACK,
  NOT_GONE,
  SEND_STATE_KEYS,
  nameList,
  partyName,
  rowTime,
  threadHead,
  type MailBox,
  type MailParty,
  type MailThreadRow,
} from './threadsModel';

export interface ThreadsPageViewProps {
  tab: MailBox;
  /** `strangers: false`: this Avibe takes no strangers' letters, and the tab does not stand. */
  tabs: { strangers: boolean };
  onTab: (tab: MailBox) => void;
  /** Only one person's letters, or one partner's. */
  narrowed: { kind: 'person' | 'partner'; name: string } | null;
  onClearNarrowed?: () => void;
  threads: readonly MailThreadRow[];
  hasMore: boolean;
  loadingMore?: boolean;
  onMore?: () => void;
  loading: boolean;
  error: string | null;
  onRetry?: () => void;
  now: number;
  onOpen: (thread: MailThreadRow) => void;
  selectedId?: string | null;
  /** The open thread. */
  detail?: ReactNode | null;
  /** By what he opened it. It stays while the list finds another row for it, or none: what he reads does not begin anew. */
  detailId?: string | null;
  backTo?: string | null;
  /** Back by the history, to exactly where he came from. Instead of `backTo`. */
  onBack?: () => void;
  backLabel?: string | null;
  search?: string;
  onSearch?: (value: string) => void;
}

const BOXES: readonly MailBox[] = ['all', 'strangers', 'junk'];

/** The face of the other side: a friend's partner has its own; an address, its initial; one that uses a name he
 *  knows without proof, a question mark in gold; a mail without a sender, nobody's. */
export function PartyFace({ who, size = 24, inList = false }: { who: MailParty; size?: number; inList?: boolean }) {
  if (who.nobody) {
    return (
      <span aria-hidden="true" data-party-face="nobody" style={{ width: size, height: size }} className="grid shrink-0 place-items-center rounded-full bg-field text-muted">
        <UserX className={size > 28 ? 'size-4' : 'size-3'} />
      </span>
    );
  }
  if (who.known && !who.proven) {
    return (
      <span
        aria-hidden="true"
        data-party-face="unproven"
        style={{ width: size, height: size }}
        className="grid shrink-0 place-items-center rounded-full bg-gold/15 text-gold-ink"
      >
        <QuestionMark className={size > 28 ? 'size-4' : 'size-3'} strokeWidth={2.5} />
      </span>
    );
  }
  if (who.avatar) return <BotAvatar avatar={who.avatar} name={partyName(who)} size={size} inList={inList} />;
  return (
    <span
      aria-hidden="true"
      data-party-face=""
      style={{ width: size, height: size }}
      className={clsx('grid shrink-0 place-items-center rounded-full bg-field font-semibold text-muted', size > 28 ? 'text-base' : 'text-scope-badge')}
    >
      {monogramInitial(partyName(who))}
    </span>
  );
}

function ThreadRowItem({
  thread,
  tab,
  narrowed,
  strange,
  selected,
  now,
  onOpen,
}: {
  thread: MailThreadRow;
  tab: MailBox;
  narrowed: ThreadsPageViewProps['narrowed'];
  /** It lies in Strangers and the list holds others too: only there the word tells something. */
  strange: boolean;
  selected: boolean;
  now: number;
  onOpen: (thread: MailThreadRow) => void;
}) {
  const { t, i18n } = useTranslation();
  const language = i18n.resolvedLanguage ?? i18n.language;
  const people = thread.people;
  const first = people[0];
  // Why it lies where it lies is said of the one who wrote the newest letter that came.
  const about = thread.about ?? first;
  const last = thread.newest;
  const { head, rest } = threadHead(thread);
  // The one that uses a name he knows without proof stands in gold, in every list: there people are robbed.
  const posing = thread.reason === 'outside_posing' || thread.reason === 'outside_unchecked';
  // A letter of ours waits for him; else how far the newest of ours got, when it is not simply gone out.
  const state = thread.asks ? 'asks' : last.mine ? last.state ?? null : null;
  // To another Avibe: what a single letter says of it today, when it did not arrive or is not known yet.
  const delivery = state === null && last.mine ? last.delivery ?? null : null;
  const stateWords =
    state && state !== 'sent' && state !== 'sending'
      ? t(SEND_STATE_KEYS[state], { partner: thread.partner.name })
      : delivery !== null && (NOT_DELIVERED.has(delivery) || ON_ITS_WAY.has(delivery))
        ? t(EXCHANGED_STATE_KEYS[delivery]).replace(/[。.]\s*$/, '')
        : null;
  const failed = (state !== null && (NOT_GONE.has(state) || CAME_BACK.has(state))) || (delivery !== null && NOT_DELIVERED.has(delivery));
  const reasonWords =
    thread.reason && (posing || thread.reason === 'new_key' || tab === 'junk')
      ? t(senderReasonKey(thread.reason), {
          name: thread.reason === 'no_name' ? thread.partner.name.split('@')[0] : sanitizeStrangerName(about.known ?? about.address).trim(),
          domain: about.address.split('@').pop() ?? '',
        })
      : null;
  const names = people.map((who) => (who.nobody ? t('contacts.mail.thread.noSender') : who.known && !who.proven ? who.address : partyName(who)));
  // Where no name is known the address stands in its place, as an address.
  const bare = people.every((who) => !who.nobody && ((who.known && !who.proven) || partyName(who) === who.address));

  return (
    <button
      type="button"
      data-thread={thread.id}
      data-thread-unread={thread.unread ? '' : undefined}
      data-thread-posing={posing ? '' : undefined}
      aria-current={selected ? 'true' : undefined}
      onClick={() => onOpen(thread)}
      className={clsx(CONVERSATION_ROW_SURFACE_CLASS, 'w-full', selected && 'card-row-selected', posing && !selected && 'bg-gold/[0.07] hover:bg-gold/[0.11]')}
    >
      <ConversationRowBody
        face={<PartyFace who={first} inList />}
        title={
          <span className="flex min-w-0 flex-1 items-baseline gap-1.5 overflow-hidden text-scope-row leading-5">
            <bdi className={clsx('min-w-0 truncate text-foreground', thread.unread ? 'font-semibold' : 'font-medium', bare && 'font-mono text-scope-body')}>
              {nameList(names, language)}
            </bdi>
            {/* How many letters, right after who: the two are read as one. */}
            {thread.count > 1 ? (
              <span data-thread-count="" className="shrink-0 text-scope-meta font-normal tabular-nums text-muted">{thread.count}</span>
            ) : null}
            {narrowed?.kind === 'partner' ? null : (
              <bdi className="shrink-0 font-normal text-muted">{t('contacts.mail.ofPartner', { partner: thread.partner.name })}</bdi>
            )}
          </span>
        }
        line1End={
          <>
            {strange && !posing ? <span data-thread-strange="" className="shrink-0 text-scope-meta text-muted">{t(LETTERS_TAB_KEYS.strangers)}</span> : null}
            {thread.files ? <Paperclip aria-label={t('contacts.mail.hasFiles')} className="size-3.5 shrink-0 text-muted" /> : null}
            {thread.unread ? <span data-unread-dot="" aria-hidden="true" className="size-2 shrink-0 rounded-full bg-mint" /> : null}
          </>
        }
        summary={
          <>
            {stateWords ? (
              <span data-thread-state={state ?? delivery ?? undefined} className={clsx('font-medium', failed ? 'text-destructive-ink' : state === 'asks' ? 'text-mint-ink' : undefined)}>
                {stateWords}
                <span aria-hidden="true" className="mx-1.5 inline-block size-[2.5px] rounded-full bg-muted align-middle" />
              </span>
            ) : null}
            {reasonWords ? (
              <span data-thread-reason={thread.reason ?? undefined} className={posing || thread.reason === 'new_key' ? 'font-medium text-gold-ink' : undefined}>
                {reasonWords}
                <span aria-hidden="true" className="mx-1.5 inline-block size-[2.5px] rounded-full bg-muted align-middle" />
              </span>
            ) : null}
            <bdi className={clsx('text-foreground', thread.unread && 'font-medium')}>{head}</bdi>
            {rest ? (
              <bdi className="ml-2">
                {last.mine && thread.subject ? t('contacts.mail.says', { name: thread.partner.name }) : null}
                {rest}
              </bdi>
            ) : null}
          </>
        }
        time={<span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">{rowTime(last.at, now, t)}</span>}
      />
    </button>
  );
}

export function ThreadsPageView({
  tab,
  tabs,
  onTab,
  narrowed,
  onClearNarrowed,
  threads,
  hasMore,
  loadingMore = false,
  onMore,
  loading,
  error,
  onRetry,
  now,
  onOpen,
  selectedId = null,
  detail = null,
  detailId = null,
  backTo = '/contacts',
  onBack,
  backLabel = null,
  search = '',
  onSearch,
}: ThreadsPageViewProps) {
  const { t } = useTranslation();
  const detailOpen = Boolean(detail);
  const boxes = BOXES.filter((each) => each !== 'strangers' || tabs.strangers);
  // "Strangers" on a row tells something only among others: where every row would bear it, none does.
  const mixed = tab === 'all' && threads.some((each) => each.box === 'strangers') && threads.some((each) => each.box !== 'strangers');
  const onTabKey = (event: KeyboardEvent) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
    const next = event.key === 'Home' ? boxes[0] : event.key === 'End' ? boxes.at(-1) : step && boxes[(boxes.indexOf(tab) + step + boxes.length) % boxes.length];
    if (!next) return;
    event.preventDefault();
    onTab(next);
    requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-mail-tab="${next}"]`)?.focus());
  };

  return (
    <div data-mail-page="" className="mx-auto flex w-full max-w-6xl flex-col gap-4 py-2 md:h-full md:min-h-0 md:gap-5">
      <div className={clsx('flex flex-col gap-3', detailOpen && 'max-md:hidden')}>
        {onBack ? (
          <button
            type="button"
            onClick={onBack}
            className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
          >
            <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
            <span>{backLabel ?? t('contacts.title')}</span>
          </button>
        ) : backTo ? (
          <Link
            to={backTo}
            className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground"
          >
            <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
            <span>{backLabel ?? t('contacts.title')}</span>
          </Link>
        ) : null}
        <h1 className="text-2xl font-bold leading-tight text-foreground">{t('contacts.mail.title')}</h1>
      </div>

      {/* The window: two columns of one height, the list at one width whatever is open. */}
      <div className="flex min-h-0 flex-col gap-5 md:grid md:flex-1 md:grid-cols-[minmax(20rem,25rem)_minmax(0,1fr)] md:items-start md:gap-8">
        <div className={clsx('flex min-w-0 flex-col gap-3', detailOpen && 'max-md:hidden')}>
          {onSearch ? (
            <SearchBox
              value={search}
              onValueChange={onSearch}
              placeholder={t('harness.searchPlaceholder')}
              clearOnEscape
              className="h-10 rounded-lg border-transparent"
            />
          ) : null}
          <div className="flex h-8 items-center gap-2 px-1">
            {narrowed ? (
              <span className="inline-flex items-center gap-1.5 rounded-full border border-edge bg-field py-1 pl-2.5 pr-1.5 text-xs font-medium text-foreground">
                <Filter aria-hidden="true" className="size-3 shrink-0 text-muted" />
                <span className="max-w-[180px] truncate">{t('waits.ownerFilter.chip', { name: narrowed.name })}</span>
                {onClearNarrowed ? (
                  <button
                    type="button"
                    data-mail-narrowed=""
                    onClick={onClearNarrowed}
                    aria-label={t('waits.ownerFilter.clear')}
                    className="rounded-full p-0.5 text-muted transition-colors hover:bg-foreground/[0.06] hover:text-foreground"
                  >
                    <X className="size-3" />
                  </button>
                ) : null}
              </span>
            ) : (
              <div role="tablist" aria-label={t('contacts.mail.title')} className="flex shrink-0 items-center gap-5">
                {boxes.map((each) => {
                  const active = tab === each;
                  return (
                    <button
                      key={each}
                      type="button"
                      role="tab"
                      data-mail-tab={each}
                      aria-selected={active}
                      tabIndex={active ? 0 : -1}
                      onClick={() => onTab(each)}
                      onKeyDown={onTabKey}
                      className={clsx(
                        'press inline-flex h-8 items-center whitespace-nowrap rounded-md text-scope-lead focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                        active ? 'font-semibold text-foreground' : 'font-medium text-muted hover:text-foreground',
                      )}
                    >
                      {t(LETTERS_TAB_KEYS[each])}
                    </button>
                  );
                })}
              </div>
            )}
          </div>

          {error ? (
            <div role="alert" className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink">
              <span>{error}</span>
              {onRetry ? (
                <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
                  {t('contacts.mailFriends.quiet.retry')}
                </Button>
              ) : null}
            </div>
          ) : null}

          {loading && threads.length === 0 ? (
            <ContactsListSkeleton label={t('common.loading')} />
          ) : threads.length > 0 || hasMore ? (
            // Also when this page of the list is empty and more follows: then the way on stands there, not "no letters".
            <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
              <div className="flex flex-col gap-0.5 px-2 py-2">
                {threads.map((thread) => (
                  <ThreadRowItem
                    key={thread.id}
                    thread={thread}
                    tab={tab}
                    narrowed={narrowed}
                    strange={mixed && thread.box === 'strangers'}
                    selected={selectedId === thread.id}
                    now={now}
                    onOpen={onOpen}
                  />
                ))}
                {hasMore ? (
                  <button
                    type="button"
                    data-mail-more=""
                    disabled={loadingMore}
                    onClick={onMore}
                    className="press press-surface mt-0.5 rounded-lg px-3 py-2 text-left text-xs font-medium text-muted transition-colors hover:bg-wash hover:text-foreground disabled:opacity-60"
                  >
                    {loadingMore ? t('common.loading') : t('contacts.mail.more')}
                  </button>
                ) : null}
              </div>
            </div>
          ) : error ? null : (
            <p data-mail-empty="" className="px-4 py-12 text-center text-scope-lead text-muted">
              {t(search.trim() ? 'contacts.mail.searchEmpty' : 'contacts.mailFriends.strangers.empty')}
            </p>
          )}
        </div>

        {detail ? (
          <aside
            key={detailId ?? selectedId ?? undefined}
            data-mail-thread-pane=""
            // In the window it stays in sight however far down the list was scrolled, and a long thread scrolls by
            // itself. The room around it is for its shadow and focus rings, which a scrolling box would cut off.
            className="min-w-0 md:sticky md:top-0 md:-mx-2 md:-mt-2 md:max-h-dvh md:overflow-y-auto md:px-2 md:pb-4 md:pt-2"
          >
            {detail}
          </aside>
        ) : (
          // Nothing is open: the right column says so, quietly, and the list does not move when something opens.
          <div data-mail-nothing-open="" className="hidden min-h-64 flex-col items-center justify-center gap-3 self-stretch text-muted md:flex">
            <Mail aria-hidden="true" className="size-7 opacity-50" strokeWidth={1.5} />
            <p className="text-sm">{t('contacts.mail.nothingOpen')}</p>
          </div>
        )}
      </div>
    </div>
  );
}
