// 「邮件」 joined to its data: the list of `useLettersList`, the open letter in the view it always had, and the
// way back. `LettersListView` draws; everything here only decides what is shown and where a tap leads.
import { useEffect, useState } from 'react';
import { useTranslation } from 'react-i18next';

import type { Bot } from '@/lib/bots';

import type { UseFriendsState } from '../letters/useFriends';
import { useLettersList } from '../letters/useLettersList';
import type { UseQuietMailState } from '../letters/useQuietMail';
import { ExchangedLetterView } from './ExchangedLetterView';
import { ownPartnerAsFriend, resolvePartnerDisplayName, sanitizeStrangerName } from './friendsModel';
import { LettersListView, type LetterRow } from './LettersListView';
import type { ListedLetter } from '../letters/lettersListApi';
import { opened, type MailSelection, type OpenLetter } from './mailRoute';
import { QuietLetterView } from './QuietLetterView';

export interface ContactsMailProps {
  selection: MailSelection;
  /** Whose card Back leads to; `null`: the contacts. */
  home: 'card' | 'partner' | null;
  now: number;
  isDesktop: boolean;
  botsListed: boolean;
  botForHandle: (handle: string) => Bot | undefined | null;
  resolveBotName: (handle: string) => string;
  friends: UseFriendsState;
  junk: UseQuietMailState;
  strangers: UseQuietMailState;
  /** `replace`: the same step for Back. */
  onGo: (selection: MailSelection, options?: { replace?: boolean; from?: string }) => void;
  /** Leaves the open letter, back to the list. */
  onCloseLetter: () => void;
  /** Leaves the whole page, to where it was opened from. */
  onLeave: () => void;
  /** Of 「我的实例」 the address says which of its partners. */
  onOpenCard: (id: string, address?: string) => void;
  onOpenPartner: (handle: string) => void;
  onAddFriend: (address: string) => void;
  /** Hangs this letter above the box of that partner's chat, and goes there. */
  onTalk: (bot: string, letterId: string, row?: ListedLetter) => void;
}

/** No letters here at all: why, as everywhere in 通讯录. */
const UNAVAILABLE = {
  not_paired: 'letters.mailbox.open.unpaired',
  pair_again: 'letters.mailbox.open.pairAgain',
  not_offered: 'letters.mailbox.open.notOffered',
} as const;

/** Mount one per tab and narrowing (`key`). */
export function ContactsMail({
  selection,
  home,
  now,
  isDesktop,
  botsListed,
  botForHandle,
  resolveBotName,
  friends,
  junk,
  strangers,
  onGo,
  onCloseLetter,
  onLeave,
  onOpenCard,
  onOpenPartner,
  onAddFriend,
  onTalk,
}: ContactsMailProps) {
  const { t } = useTranslation();
  const { tab, card, name = null, bot, like = null, open } = selection;
  const [search, setSearch] = useState('');
  const list = useLettersList({ tab, card, name, bot, like, q: search });

  const own = card ? friends.own.find((item) => item.id === card) : undefined;
  const friend = own ? ownPartnerAsFriend(own, name) : card ? friends.friends.find((item) => item.id === card) : undefined;
  const blocked = card ? friends.blocked.find((item) => item.id === card) : undefined;
  const other = friend ?? blocked;
  const otherName = other ? (other.name && sanitizeStrangerName(other.name).trim()) || other.address : null;
  const partnerName = bot ? resolvePartnerDisplayName(bot, null, resolveBotName) : null;
  const narrowedName = [otherName, partnerName].filter(Boolean).join(' · ');
  const writer = like ? { kind: 'friend' as const, name: list.of ?? '…' } : null;

  // The card is gone, or this Avibe has no such box: the same list without it, never an empty page that says "no letters".
  // Of one address nothing is left there, or its letter is gone: the whole box, and the letter he reads stays open.
  // A search that finds nothing says so and stays where it is.
  const nothingLeft = list.of !== null && list.rows.length === 0 && !open && !list.searched;
  const elsewhere = like && (list.cardGone || nothingLeft)
    ? { ...selection, like: null }
    : list.cardGone
    ? { ...selection, card: null, name: null, bot: home === 'partner' ? bot : null, open: null }
    : tab === 'strangers' && list.reason === 'not_offered'
      ? { ...selection, tab: 'all' as const }
      : null;
  useEffect(() => {
    if (elsewhere) onGo(elsewhere, { replace: true });
  });

  const openOlder = (next: OpenLetter) => onGo({ ...selection, open: next }, { replace: true });
  const back = isDesktop ? undefined : onCloseLetter;
  // Only with a partner who is here. Of junk nobody is told: first it has to be 「不是垃圾」.
  const talk = (bot: string, id: string) => (botForHandle(bot) ? () => onTalk(bot, id, list.rows.find((item) => item.id === id)) : undefined);
  const boxState = open?.box === 'junk' ? junk : strangers;

  const detail = !open ? null : open.box === 'letters' ? (
    <ExchangedLetterView
      key={`${open.card}:${open.bot}:${open.id ?? ''}`}
      friendId={open.card}
      bot={open.bot}
      at={open.id}
      now={now}
      resolveBotName={resolveBotName}
      onOpenFriend={(address) => onOpenCard(open.card, address)}
      onOpenPartner={botForHandle(open.bot) ? () => onOpenPartner(open.bot) : undefined}
      resolveBotAvatar={(handle) => botForHandle(handle)?.avatar ?? null}
      backLabel={t('contacts.mail.title')}
      onOpenOlder={(older) => openOlder({ ...open, id: older })}
      onTalk={talk}
      onBack={back}
    />
  ) : (
    <QuietLetterView
      key={`${open.box}:${open.id}`}
      box={open.box === 'junk' ? 'quiet' : 'strangers'}
      letterId={open.id}
      backLabel={t('contacts.mail.title')}
      now={now}
      botsListed={botsListed}
      isPartnerActive={(handle) => Boolean(botForHandle(handle))}
      resolveBotName={resolveBotName}
      onLoadLetter={boxState.getLetter}
      onHandOver={open.box === 'junk' ? junk.handOver : undefined}
      onHandOverAll={open.box === 'junk' ? junk.handOverAll : undefined}
      onAddFriend={onAddFriend}
      onAddPerson={friends.addPerson && ((address) => friends.addPerson!({ address }))}
      onBlockStranger={friends.blockFriend}
      onOpenSame={like ? null : () => onGo({ tab: open.box, card: null, bot: null, like: open.id, open: null })}
      onOpenSender={(address) => {
        // The card its row names, before the address: another partner of the same Avibe writes from another one.
        const cards = [...friends.blocked, ...friends.friends];
        const id = list.rows.find((item) => item.id === open.id)?.who.id ?? card;
        const match = cards.find((item) => item.id === id) ?? cards.find((item) => item.address === address) ?? friends.own.find((item) => item.id === id);
        if (match) onOpenCard(match.id, address);
      }}
      onOpenQuietBox={onCloseLetter}
      onTalk={open.box === 'strangers' ? talk : undefined}
      onBack={back}
    />
  );

  const rows: readonly LetterRow[] = list.rows.map((row) => ({
    ...row,
    partner: {
      ...row.partner,
      // The name this reader knows the partner by. A name nobody here has stays as it was written.
      name: row.partner.bot ? resolvePartnerDisplayName(row.partner.bot, row.partner.name, resolveBotName) : row.partner.name,
      avatar: (row.partner.bot && botForHandle(row.partner.bot)?.avatar) || null,
    },
  }));

  return (
    <LettersListView
      tab={tab}
      counts={{ strangers: strangers.loaded && !strangers.available ? null : strangers.count, junk: junk.count }}
      onTab={(next) => onGo({ ...selection, tab: next, open: null }, { replace: true })}
      narrowed={writer ?? (narrowedName ? { kind: blocked ? 'blocked' : other ? 'friend' : 'partner', name: narrowedName } : null)}
      onClearNarrowed={() => onGo({ ...selection, card: null, name: null, bot: null, like: null, open: null }, { replace: true })}
      search={search}
      onSearch={setSearch}
      rows={rows}
      hasMore={list.hasMore}
      loadingMore={list.loadingMore}
      onMore={list.more}
      loading={list.loading}
      error={list.loadError ? t('waits.loadErrorInitial') : list.reason ? t(UNAVAILABLE[list.reason]) : null}
      refreshError={list.refreshError ? t('waits.loadError') : null}
      onRetry={list.reason ? undefined : () => void list.refresh()}
      now={now}
      onOpen={(row) => {
        const next = opened(list.rows.find((item) => item.id === row.id)!);
        if (next && row.id !== open?.id) onGo({ ...selection, open: next }, { from: `[data-letter="${row.id}"]` });
      }}
      selectedId={open?.id ?? null}
      detail={detail}
      onBack={onLeave}
      backLabel={home === 'card' ? otherName : home === 'partner' ? partnerName : null}
    />
  );
}
