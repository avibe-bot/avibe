// 「邮件」, the second page of 通讯录 (props only): every letter in one list, newest first, received and sent
// together; strangers' letters and junk as tabs above it; opened from a card, the same list narrowed to that
// friend or partner. On the desktop the list stands left and the open letter right; on a phone the letter takes
// the list's place and Back lands where the reader left it (the list stays mounted behind it).
// The row is the two-line row of the Inbox and the topic list (`ConversationRowBody`).
// ui/design: abilities/mail/*
import type { KeyboardEvent, ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router-dom';
import { ArrowRight, ChevronLeft, Filter, Paperclip, X } from 'lucide-react';
import clsx from 'clsx';

import { Badge } from '@/components/ui/badge';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { SearchBox } from '@/components/ui/search-box';
import type { ExchangedLetterState } from '@/components/workbench/letters/friendsApi';
import type { QuietSenderReason } from '@/components/workbench/letters/quietMailApi';
import type { BotAvatar as BotAvatarSpec } from '@/lib/bots';
import { CONVERSATION_ROW_SURFACE_CLASS } from '@/lib/conversationRowSummary';
import { formatRelativeTime } from '@/lib/relativeTime';

import { ConversationRowBody } from '../ConversationRowContent';
import { ContactsListSkeleton } from './contactsPrimitives';
import { monogramInitial, sanitizeStrangerName, senderReasonKey } from './friendsModel';
import { EXCHANGED_STATE_KEYS, LETTERS_TAB_KEYS, NOT_DELIVERED, ON_ITS_WAY, letterHead } from './lettersListModel';

/** One letter in a list. `title`, `first`, and for a stranger or a bare address also `who.name`, are what the
 *  letter itself claims: the row shows them as the letter's words, never as ours. */
export type LetterRow = {
  id: string;
  /** When it was written; the list is newest first. */
  at: string;
  /** A partner here wrote it. */
  mine: boolean;
  who: {
    /** A friend's Avibe, an ordinary address in 通讯录, a strange Avibe, a strange ordinary address. */
    kind: 'friend' | 'person' | 'stranger' | 'address';
    /** Its card, for a friend and a person. */
    id: string | null;
    name: string | null;
    address: string;
    /** For a letter that uses the address of somebody he knows without proof: that one's name, to say whose. */
    known?: string | null;
    /** A partner on another Avibe of his. `name` is what it is called there. */
    own?: true;
  };
  partner: { bot: string | null; name: string; avatar?: BotAvatarSpec | null };
  /** Empty when the letter has none, as most letters between Avibes. */
  title: string;
  /** The first words of the text, one line. */
  first: string;
  files: number;
  /** The PARTNER has read it. Whether the reader of this page has is not known, and nothing here says so. */
  read: boolean;
  /** Only for `mine`: how far it got. */
  state: ExchangedLetterState | null;
  /** Only strangers and junk: why it lies there. */
  reason: QuietSenderReason | null;
};

export type LettersTab = 'all' | 'strangers' | 'junk';

export interface LettersListViewProps {
  tab: LettersTab;
  /** `strangers: null`: this Avibe takes no strangers' letters, and the tab does not stand. The numbers
   *  themselves are not shown. */
  counts: { strangers: number | null; junk: number } | null;
  onTab: (tab: LettersTab) => void;
  /** Opened from a card: only that one's letters. */
  narrowed: { kind: 'friend' | 'partner' | 'blocked'; name: string } | null;
  onClearNarrowed?: () => void;
  rows: readonly LetterRow[];
  hasMore: boolean;
  loadingMore: boolean;
  onMore: () => void;
  /** The first answer is not in yet. */
  loading: boolean;
  /** Nothing could be read at all. */
  error: string | null;
  /** The rows shown are from before; the newer read failed. */
  refreshError?: string | null;
  onRetry?: () => void;
  now: number;
  onOpen: (row: LetterRow) => void;
  /** The letter that is open, and its view. */
  selectedId?: string | null;
  detail?: ReactNode | null;
  /** The way back to the page above: 通讯录, or the card this list was opened from, named by `backLabel`. */
  backTo?: string | null;
  backLabel?: string | null;
  onBack?: () => void;
  /** What he looks for, over title, words, name and address. The field stands only when `onSearch` is given.
   *  Whoever gives it keeps `loading` true from a keystroke until the answer for these words is in (the rows
   *  read for the words before may stay meanwhile): the empty line is drawn only when nothing loads, and goes
   *  by `search` alone, so it cannot know which words `rows` were read for. */
  search?: string;
  onSearch?: (value: string) => void;
}

const TABS: readonly LettersTab[] = ['all', 'strangers', 'junk'];

/** Who a row names on each side: the writer always, the reader only where the place does not already say it. */
function sidesOf(row: LetterRow, narrowed: LettersListViewProps['narrowed']) {
  const other = (row.who.name && sanitizeStrangerName(row.who.name).trim()) || row.who.address;
  const partner = row.partner.name;
  // A name a stranger gave itself is its own claim: its address stands beside it.
  // So is what a partner on another Avibe of his is called there: he never agreed to that name, and two may have the same.
  const claimed = row.who.kind === 'stranger' || row.who.kind === 'address' || row.who.own === true;
  const address = claimed && other !== row.who.address ? row.who.address : null;
  if (row.mine) {
    const toHere = narrowed !== null && narrowed.kind !== 'partner';
    return { writer: partner, writerAddress: null, reader: toHere ? null : other, readerAddress: toHere ? null : address };
  }
  const toHere = narrowed?.kind === 'partner';
  return { writer: other, writerAddress: address, reader: toHere ? null : partner, readerAddress: null };
}

function LetterRowItem({
  row,
  tab,
  narrowed,
  selected,
  now,
  onOpen,
}: {
  row: LetterRow;
  tab: LettersTab;
  narrowed: LettersListViewProps['narrowed'];
  selected: boolean;
  now: number;
  onOpen: (row: LetterRow) => void;
}) {
  const { t } = useTranslation();
  const { writer, writerAddress, reader, readerAddress } = sidesOf(row, narrowed);
  const { head, rest } = letterHead(row);
  const state = row.mine ? row.state : null;
  const failed = state !== null && NOT_DELIVERED.has(state);
  const pending = state !== null && ON_ITS_WAY.has(state);
  // Today's words for how far it got, without their full stop: here they stand before the letter's own words.
  const stateWords = state !== null && (failed || pending) ? t(EXCHANGED_STATE_KEYS[state]).replace(/[。.]\s*$/, '') : null;
  const strange = tab === 'all' && !row.mine && (row.who.kind === 'stranger' || row.who.kind === 'address');
  // Why it lies where it lies, in today's words. A warning (the address of somebody he knows, unproven or
  // not checkable; a key that changed) stands in every list, in gold; in 垃圾箱 every row says why it is there.
  const warns = !row.mine && (row.reason === 'outside_posing' || row.reason === 'outside_unchecked' || row.reason === 'new_key');
  const reasonWords =
    !row.mine && row.reason && (warns || tab === 'junk')
      ? t(senderReasonKey(row.reason), {
          name: row.reason === 'no_name' ? row.partner.name.split('@')[0] : sanitizeStrangerName(row.who.known ?? row.who.address).trim(),
          domain: row.who.address.split('@').pop() ?? '',
        })
      : null;
  // An address beside a name gives way first: who wrote and to whom stay on the line.
  const address = (text: string) => <bdi className="ml-1.5 min-w-0 shrink truncate font-mono text-scope-meta font-normal text-muted">{text}</bdi>;

  return (
    <button
      type="button"
      data-letter={row.id}
      data-letter-mine={row.mine ? '' : undefined}
      aria-current={selected ? 'true' : undefined}
      onClick={() => onOpen(row)}
      className={clsx(CONVERSATION_ROW_SURFACE_CLASS, 'w-full', selected && 'card-row-selected')}
    >
      <ConversationRowBody
        face={
          row.mine ? (
            // What a partner here wrote wears the partner's face; what somebody else wrote, the writer's initial.
            <BotAvatar avatar={row.partner.avatar ?? null} name={row.partner.name} size={24} inList />
          ) : (
            <span
              aria-hidden="true"
              className="grid size-6 shrink-0 place-items-center rounded-full bg-field text-scope-badge font-semibold text-muted"
            >
              {monogramInitial(writer)}
            </span>
          )
        }
        title={
          <span className="flex min-w-0 flex-1 items-baseline overflow-hidden text-scope-row font-medium leading-5 text-foreground">
            <bdi className="max-w-[60%] shrink-0 truncate">{writer}</bdi>
            {writerAddress ? address(writerAddress) : null}
            {reader ? (
              <>
                <ArrowRight aria-label={t('contacts.mail.to')} className="mx-1.5 size-3 shrink-0 self-center text-muted" />
                <bdi className={clsx('truncate font-normal text-muted', writerAddress ? 'shrink-0' : 'min-w-0')}>{reader}</bdi>
                {readerAddress ? address(readerAddress) : null}
              </>
            ) : null}
          </span>
        }
        line1End={
          <>
            {strange ? (
              <Badge variant="secondary" className="shrink-0 px-1.5 py-0">
                {t('contacts.mail.tabs.strangers')}
              </Badge>
            ) : null}
            {row.files > 0 ? (
              <Paperclip aria-label={t('contacts.mail.files', { count: row.files })} className="size-3.5 shrink-0 text-muted" />
            ) : null}
          </>
        }
        summary={
          <>
            {stateWords ? (
              <span data-letter-state="" className={failed ? 'text-destructive-ink' : undefined}>
                {stateWords}
                <span aria-hidden="true" className="mx-1.5 inline-block size-[2.5px] rounded-full bg-muted align-middle" />
              </span>
            ) : null}
            {reasonWords ? (
              <span data-letter-reason={row.reason ?? undefined} className={warns ? 'text-gold-ink' : undefined}>
                {reasonWords}
                <span aria-hidden="true" className="mx-1.5 inline-block size-[2.5px] rounded-full bg-muted align-middle" />
              </span>
            ) : null}
            <bdi className="text-foreground">{head}</bdi>
            {rest ? <bdi className="ml-2">{rest}</bdi> : null}
          </>
        }
        time={
          <span className="shrink-0 text-scope-meta leading-4 text-muted tabular-nums">
            {formatRelativeTime(row.at, t, now)}
          </span>
        }
      />
    </button>
  );
}

export function LettersListView({
  tab,
  counts,
  onTab,
  narrowed,
  onClearNarrowed,
  rows,
  hasMore,
  loadingMore,
  onMore,
  loading,
  error,
  refreshError = null,
  onRetry,
  now,
  onOpen,
  selectedId = null,
  detail = null,
  backTo = '/contacts',
  backLabel = null,
  onBack,
  search = '',
  onSearch,
}: LettersListViewProps) {
  const { t } = useTranslation();
  const detailOpen = Boolean(detail);
  const backWords = (
    <>
      <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
      <span>{backLabel ?? t('contacts.title')}</span>
    </>
  );
  const backClass =
    '-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground';
  const failure = error ?? refreshError;
  const tabs = TABS.filter((item) => item !== 'strangers' || !counts || counts.strangers !== null);
  const onTabKey = (event: KeyboardEvent) => {
    const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
    const next = event.key === 'Home' ? tabs[0] : event.key === 'End' ? tabs.at(-1) : step && tabs[(tabs.indexOf(tab) + step + tabs.length) % tabs.length];
    if (!next) return;
    event.preventDefault();
    onTab(next);
    // Another tab is another list, and its buttons are new ones.
    requestAnimationFrame(() => document.querySelector<HTMLElement>(`[data-letters-tab="${next}"]`)?.focus());
  };

  return (
    <div data-letters-page="" className="mx-auto flex w-full max-w-6xl flex-col gap-5 py-2 md:max-w-5xl md:gap-6">
      <div className={clsx('flex flex-col gap-4', detailOpen && 'max-md:hidden')}>
        {onBack ? (
          <button type="button" onClick={onBack} className={backClass}>
            {backWords}
          </button>
        ) : backTo ? (
          <Link to={backTo} className={backClass}>
            {backWords}
          </Link>
        ) : null}
        <h1 className="text-2xl font-bold leading-tight text-foreground">{t('contacts.mail.title')}</h1>
      </div>

      <div className={clsx('flex flex-col gap-5', detailOpen && 'md:grid md:grid-cols-2 md:items-start md:gap-10')}>
        <div className={clsx('flex min-w-0 flex-col gap-4', detailOpen && 'max-md:hidden')}>
          {onSearch ? (
            <SearchBox
              value={search}
              onValueChange={onSearch}
              placeholder={t('harness.searchPlaceholder')}
              clearOnEscape
              className="h-10 rounded-lg border-transparent"
            />
          ) : null}
          <div className="flex flex-wrap items-center gap-2">
            {/* Opened from a card, the tabs of everybody's letters say nothing about this one: only the chip
                stands, and its × brings the tabs back. A tab shows no number: it would read as new letters. */}
            {narrowed ? null : (
            <div
              role="tablist"
              aria-label={t('contacts.mail.title')}
              className="flex max-w-full gap-1 self-start overflow-x-auto rounded-lg border border-edge bg-surface p-1 shadow-elevation-0"
            >
              {tabs.map((item) => {
                const active = tab === item;
                return (
                  <button
                    key={item}
                    type="button"
                    role="tab"
                    data-letters-tab={item}
                    aria-selected={active}
                    tabIndex={active ? 0 : -1}
                    onClick={() => onTab(item)}
                    onKeyDown={onTabKey}
                    className={clsx(
                      'shrink-0 whitespace-nowrap rounded-md px-2.5 py-1 text-xs font-medium transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                      active ? 'bg-mint-soft text-mint-ink' : 'text-muted hover:text-foreground',
                    )}
                  >
                    {t(LETTERS_TAB_KEYS[item])}
                  </button>
                );
              })}
            </div>
            )}
            {narrowed ? (
              <span className="inline-flex items-center gap-1.5 rounded-full border border-edge bg-field py-1 pl-2.5 pr-1.5 text-xs font-medium text-foreground">
                <Filter aria-hidden="true" className="size-3 shrink-0 text-muted" />
                <span className="max-w-[180px] truncate">{t('waits.ownerFilter.chip', { name: narrowed.name })}</span>
                {onClearNarrowed ? (
                  <button
                    type="button"
                    data-letters-narrowed=""
                    onClick={onClearNarrowed}
                    aria-label={t('waits.ownerFilter.clear')}
                    title={t('waits.ownerFilter.clear')}
                    className="rounded-full p-0.5 text-muted transition-colors hover:bg-foreground/[0.06] hover:text-foreground"
                  >
                    <X className="size-3" />
                  </button>
                ) : null}
              </span>
            ) : null}
          </div>

          {failure ? (
            <div
              role="alert"
              className="flex items-center justify-between gap-2 rounded-lg border border-destructive/40 bg-destructive/[0.06] px-3 py-2 text-xs text-destructive-ink"
            >
              <span>{failure}</span>
              {onRetry ? (
                <Button type="button" variant="ghost" size="xs" onClick={onRetry} className="h-6 px-2 text-xs">
                  {t('contacts.mailFriends.quiet.retry')}
                </Button>
              ) : null}
            </div>
          ) : null}

          {loading && rows.length === 0 ? (
            <ContactsListSkeleton label={t('common.loading')} />
          ) : rows.length > 0 ? (
            <div className="overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
              <div className="flex flex-col gap-0.5 px-2 py-2">
                {rows.map((row) => (
                  <LetterRowItem
                    key={row.id}
                    row={row}
                    tab={tab}
                    narrowed={narrowed}
                    selected={selectedId === row.id}
                    now={now}
                    onOpen={onOpen}
                  />
                ))}
                {hasMore ? (
                  <button
                    type="button"
                    data-letters-more=""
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
            <div className="rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
              {t(search.trim() ? 'contacts.mail.searchEmpty' : 'contacts.mailFriends.strangers.empty')}
            </div>
          )}
        </div>

        {detail ? (
          // In the window it stays in sight however far down the list was scrolled, and a long letter scrolls by
          // itself, going out softly at the window's top. The room around it is for that, and for shadows and focus
          // rings, which a scrolling box would cut off.
          <aside
            key={selectedId ?? undefined}
            className="min-w-0 md:sticky md:top-0 md:-mx-2 md:-mt-4 md:max-h-dvh md:overflow-y-auto md:px-2 md:pb-4 md:pt-4 md:[mask-image:linear-gradient(to_bottom,transparent,black_1rem)]"
          >
            {detail}
          </aside>
        ) : null}
      </div>
    </div>
  );
}
