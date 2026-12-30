// 「邮件」 joined to its data: the list of `useThreads`, the open thread of `useThread`, and the way back.
// `ThreadsPageView` and `ThreadView` draw; everything here only decides what is shown and where a tap leads.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { ChevronLeft } from 'lucide-react';

import { Button } from '@/components/ui/button';
import type { Bot } from '@/lib/bots';
import { useFinePointer } from '@/lib/useFinePointer';
import { useLatestRef } from '@/lib/useLatestRef';

import type { ListedLetter } from '../letters/lettersListApi';
import type { UseFriendsState } from '../letters/useFriends';
import type { UseQuietMailState } from '../letters/useQuietMail';
import { useSendDecision } from '../letters/useSendDecision';
import { useThread, useThreads } from '../letters/useThreads';
import { PartnerCardBodySkeleton } from './contactsPrimitives';
import { blocksWholeAvibe, formatFriendsRefusal, isJudgedJunk, ownPartnerAsFriend, ownPartnerLabel, resolvePartnerDisplayName, sanitizeStrangerName } from './friendsModel';
import type { MailSelection } from './mailRoute';
import { BlockLetterDialog, type BlockedWho } from './threads/BlockLetterDialog';
import { ThreadsPageView } from './threads/ThreadsPageView';
import { ThreadView } from './threads/ThreadView';
import type { MailParty, MailThread, MailThreadRow } from './threads/threadsModel';

export interface ContactsMailProps {
  selection: MailSelection;
  /** Whose card Back leads to; `null`: the contacts. */
  home: 'card' | 'partner' | null;
  /** Opened from the Inbox (or a stranger first-letter push): Back leads back to the Inbox. */
  fromInbox?: boolean;
  now: number;
  isDesktop: boolean;
  /** Current router entry key for restoring both columns' scroll positions on Back/Forward. */
  historyKey?: string;
  botForHandle: (handle: string) => Bot | undefined | null;
  /** Everybody who is here is in the list: whoever is not is gone. */
  botsListed: boolean;
  resolveBotName: (handle: string) => string;
  friends: UseFriendsState;
  junk: UseQuietMailState;
  /** `replace`: the same step for Back. */
  onGo: (selection: MailSelection, options?: { replace?: boolean; from?: string }) => void;
  /** Leaves the open thread, back to the list. */
  onCloseLetter: () => void;
  /** Leaves the whole page, to where it was opened from. */
  onLeave: () => void;
  /** Its key is another one than he knew: that needs his word, and the window for adding has the question. */
  /** `letter`: the one he adds the writer of. The question is about that letter, so it goes along. */
  onAskAgain: (address: string, letter?: string) => void;
  /** Hangs this letter above the box of that partner's chat, and goes there. */
  onTalk: (bot: string, letterId: string, row?: ListedLetter) => void;
  /** Opens a contact's card when tapping their face in a letter head. */
  onOpenCard?: (target: { kind: 'friend' | 'blocked'; id: string; name?: string | null }) => void;
  /** Opens our partner's card when tapping their face in a letter head. */
  onOpenPartner?: (handle: string) => void;
}

/** No letters here at all: why, as everywhere in 通讯录. */
const UNAVAILABLE = {
  not_paired: 'letters.mailbox.open.unpaired',
  pair_again: 'letters.mailbox.open.pairAgain',
  not_offered: 'letters.mailbox.open.notOffered',
} as const;

/** The partner as this reader knows him. A name nobody here has stays as it was written. */
function usePartner(botForHandle: ContactsMailProps['botForHandle'], resolveBotName: ContactsMailProps['resolveBotName']) {
  return useCallback(
    (partner: MailThread['partner']): MailThread['partner'] => ({
      ...partner,
      name: partner.bot ? resolvePartnerDisplayName(partner.bot, partner.name, resolveBotName) : partner.name,
      avatar: (partner.bot && botForHandle(partner.bot)?.avatar) || null,
    }),
    [botForHandle, resolveBotName],
  );
}

/** Mount one per tab and narrowing (`key`). */
export function ContactsMail(props: ContactsMailProps) {
  const { selection, home, fromInbox = false, now, isDesktop, historyKey, botForHandle, resolveBotName, friends, onGo, onLeave } = props;
  const { t } = useTranslation();
  const { tab, card, name = null, bot, like = null, open } = selection;
  const [search, setSearch] = useState('');
  const [openThread, setOpenThread] = useState<{ open: string; threadId: string } | null>(null);
  const list = useThreads({ tab, card, name, bot, like, q: search });
  const partner = usePartner(botForHandle, resolveBotName);
  const rememberThreadId = useCallback((forOpen: string, threadId: string) => {
    setOpenThread((was) => (was?.open === forOpen && was.threadId === threadId ? was : { open: forOpen, threadId }));
  }, []);

  const selectionRef = useLatestRef(selection);
  const onGoRef = useLatestRef(onGo);
  const handleOpenRow = useCallback(
    (row: MailThreadRow) => {
      const current = selectionRef.current;
      if (row.id !== current.open && row.newest.id !== current.open) {
        rememberThreadId(row.newest.id, row.id);
        onGoRef.current({ ...current, open: row.newest.id, from: null }, { from: `[data-thread="${row.id}"]` });
      }
    },
    [onGoRef, rememberThreadId, selectionRef],
  );

  const resolvedThreads = useMemo(
    () => list.threads.map((row) => ({ ...row, partner: partner(row.partner) })),
    [list.threads, partner],
  );

  const own = card ? friends.own.find((item) => item.id === card) : undefined;
  const friend = own ? ownPartnerAsFriend(own, name) : card ? friends.friends.find((item) => item.id === card) : undefined;
  const ownLabel = own ? ownPartnerLabel(own, own.names.find((item) => item.name === name) ?? own.names[0]) : null;
  const other = friend ?? (card ? friends.blocked.find((item) => item.id === card) : undefined);
  const otherName = other ? (own ? ownLabel : other.name && sanitizeStrangerName(other.name).trim()) || other.address : null;
  const partnerName = bot ? resolvePartnerDisplayName(bot, null, resolveBotName) : null;
  const narrowedName = like ? list.of ?? '…' : [otherName, partnerName].filter(Boolean).join(' · ');
  const narrowedKind: 'partner' | 'person' = bot && !other && !like ? 'partner' : 'person';
  const narrowed = useMemo(
    () => (narrowedName ? { kind: narrowedKind, name: narrowedName } : null),
    [narrowedKind, narrowedName],
  );

  const selectedId =
    list.threads.find((row) => open === row.id || open === row.newest.id)?.id
    ?? (open && openThread?.open === open ? openThread.threadId : null)
    ?? open;
  const listScopeKey = JSON.stringify([tab, card, name, bot, like, list.searched]);
  const detailAnchor = useMemo(() => (open ? { attr: 'data-letter', value: open } : null), [open]);
  const listAnchor = useMemo(() => (selectedId ? { attr: 'data-thread', value: selectedId } : null), [selectedId]);

  // The card is gone, or this Avibe has no such box: the same list without it, never an empty page that says "no letters".
  // Of one address nothing is left there, or its letter is gone: the whole box, and what he reads stays open.
  // A search that finds nothing says so and stays where it is.
  const nothingLeft = list.of !== null && list.threads.length === 0 && !open && !list.searched;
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

  return (
    <ThreadsPageView
      tab={tab}
      tabs={{ strangers: list.strangers }}
      onTab={(next) => onGo({ ...selection, tab: next, like: null, open: null, from: null }, { replace: true })}
      narrowed={narrowed}
      onClearNarrowed={() => onGo({ ...selection, card: null, name: null, bot: null, like: null, open: null, from: null }, { replace: true })}
      search={search}
      onSearch={setSearch}
      threads={resolvedThreads}
      hasMore={list.hasMore}
      loadingMore={list.loadingMore}
      onMore={list.more}
      loading={list.loading}
      error={list.loadError ? t('waits.loadErrorInitial') : list.reason ? t(UNAVAILABLE[list.reason]) : list.refreshError ? t('waits.loadError') : null}
      onRetry={list.reason ? undefined : () => void list.refresh()}
      now={now}
      onOpen={handleOpenRow}
      selectedId={selectedId}
      detailId={open}
      detail={open ? <OpenThread key={open} {...props} letterId={open} onThreadId={rememberThreadId} /> : null}
      onBack={onLeave}
      backLabel={fromInbox ? t('workbench.inbox.title') : (isDesktop || !open ? (home === 'card' ? otherName : home === 'partner' ? partnerName : null) : null)}
      isDesktop={isDesktop}
      historyKey={historyKey}
      listScopeKey={listScopeKey}
      detailAnchor={detailAnchor}
      listAnchor={listAnchor}
    />
  );
}

function OpenThread({ letterId, onThreadId, selection, fromInbox = false, now, isDesktop, botForHandle, botsListed, resolveBotName, friends, junk, onGo, onCloseLetter, onAskAgain, onTalk, onOpenCard, onOpenPartner }:
  ContactsMailProps & { letterId: string; onThreadId: (forOpen: string, threadId: string) => void }) {
  const { t } = useTranslation();
  const finePointer = useFinePointer();
  const { thread: read, gone, loadError, refreshError, reason, loadingEarlier, earlier, look, refresh } = useThread(letterId);
  useEffect(() => {
    if (read?.id) onThreadId(letterId, read.id);
  }, [letterId, onThreadId, read?.id]);
  const send = useSendDecision(refresh);
  const partner = usePartner(botForHandle, resolveBotName);
  const [overrides, setOverrides] = useState<ReadonlyMap<string, boolean>>(new Map());
  const [unfolded, setUnfolded] = useState(false);
  const [failed, setFailed] = useState<{ message: string; box: MailThread['box'] } | null>(null);
  const [blocking, setBlocking] = useState<{ n: number; open: boolean; letter: string; address: string; who: BlockedWho } | null>(null);
  const busy = useRef(false);
  const onBack = isDesktop ? undefined : onCloseLetter;
  const title = fromInbox ? t('workbench.inbox.title') : t('contacts.mail.title');

  if (!read) {
    return (
      <div className="flex w-full flex-col gap-4">
        {onBack ? (
          <button type="button" onClick={onBack} className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground">
            <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
            <span>{title}</span>
          </button>
        ) : null}
        {gone || loadError || reason ? (
          <div className="flex flex-col gap-3 rounded-xl border border-dashed border-border-strong px-4 py-5 text-sm leading-relaxed text-muted">
            <span>{t(reason ? UNAVAILABLE[reason] : gone ? 'contacts.mailFriends.quiet.letter.notFound' : 'contacts.mailFriends.quiet.letter.loadFailed')}</span>
            {gone || reason ? null : (
              <Button type="button" variant="secondary" size="xs" className="self-start" onClick={() => void refresh()}>
                {t('contacts.mailFriends.quiet.retry')}
              </Button>
            )}
          </div>
        ) : (
          <PartnerCardBodySkeleton label={t('common.loading')} />
        )}
      </div>
    );
  }

  const thread: MailThread = { ...read, partner: partner(read.partner) };
  const { bot } = thread.partner;
  const last = thread.last;
  // The letter he came for stands open. Where it lies in the folded middle, the middle is shown.
  const place = thread.letters.findIndex((letter) => letter.id === letterId);
  const named = place > 0 && place < thread.letters.length - 3;
  const partnerGone = botsListed && bot !== '' && !botForHandle(bot);
  /** One at a time. What went wrong stands above the thread, and it is read again: where the answer was lost, what is
   *  read then shows that it was done after all, and nothing went wrong. */
  const act = async (task: () => Promise<{ ok: true } | { ok: false; message: string }>): Promise<boolean> => {
    if (busy.current) return false;
    busy.current = true;
    setFailed(null);
    const result = await task().finally(() => { busy.current = false; });
    if (!result.ok) setFailed({ message: result.message, box: thread.box });
    void refresh();
    return result.ok;
  };
  const notJunk = (id: string, more: 'thread' | 'all') => void act(async () => {
    const done = await junk.handOver(id, more);
    if (done.ok) return { ok: true };
    const why = done.refusal.error === 'no_partner' ? 'noPartner' : done.timedOut ? 'handOverUncertain' : 'handOverFailed';
    return { ok: false, message: t(`contacts.mailFriends.quiet.letter.${why}`, { partner: thread.partner.name }) };
  });
  const openPerson = (who: MailParty) => {
    // His card, where he has one. A stranger is known by one of his letters. On a phone the list takes the thread's place.
    const stays = isDesktop ? letterId : null;
    const his = thread.letters.find((letter) => !letter.mine && letter.who.address === who.address);
    if (who.id && who.kind !== 'stranger') {
      onGo({ ...selection, card: who.id, name: who.own ? who.address.split('@')[0] : null, bot: null, like: null, tab: thread.box === 'junk' ? 'junk' : 'all', open: stays, from: null });
    } else if (his && thread.box !== 'all') {
      onGo({ ...selection, card: null, name: null, bot: null, like: his.id, tab: thread.box, open: stays, from: null });
    }
  };
  const openCard = onOpenCard
    ? (who: MailParty) => {
        if (!who.id || who.kind === 'stranger') return;
        const blocked = friends.blocked.some((entry) => entry.id === who.id);
        onOpenCard(blocked ? { kind: 'blocked', id: who.id } : { kind: 'friend', id: who.id, name: who.own ? who.address.split('@')[0] : null });
      }
    : undefined;
  const openPartner = onOpenPartner && bot && !partnerGone ? () => onOpenPartner(bot) : undefined;
  const newestId = thread.letters[thread.letters.length - 1]?.id;
  const open = new Set(
    thread.letters
      .filter((item) => overrides.get(item.id) ?? (item.id === letterId || item.id === newestId))
      .map((item) => item.id),
  );
  const talk = (id: string) => {
    const letter = thread.letters.find((item) => item.id === id);
    if (!letter) return;
    onTalk(bot, id, {
      id, at: letter.at, mine: letter.mine, box: thread.box === 'strangers' && !letter.mine ? 'strangers' : 'letters',
      who: { kind: letter.who.kind, id: letter.who.id ?? null, name: letter.who.name, address: letter.who.address, known: letter.who.known ?? null },
      partner: { bot, name: thread.partner.name }, title: thread.subject, first: letter.text.replace(/\s+/g, ' ').trim().slice(0, 140),
      files: letter.files.length, read: true, state: letter.delivery ?? null, reason: letter.mine ? null : thread.reason ?? null,
    });
  };

  return (
    <>
      {failed && failed.box === thread.box ? <p role="alert" data-thread-failed="" className="mb-3 text-xs leading-relaxed text-destructive-ink">{failed.message}</p> : null}
      {thread.letters.some((letter) => letter.id === send.failedLetterId && letter.state === 'asks') ? <p role="alert" className="mb-3 text-xs leading-relaxed text-destructive-ink">{send.failedFrom ? t('contacts.mail.send.fromGone', { address: send.failedFrom }) : t(refreshError ? 'contacts.mailFriends.refusal.timedOut' : 'contacts.mail.send.failed')}</p> : null}
      <ThreadView
        thread={thread}
        now={now}
        finePointer={finePointer}
        open={open}
        onToggle={(id) => setOverrides((was) => {
          const next = new Map(was);
          next.set(id, !open.has(id));
          return next;
        })}
        unfolded={unfolded || named}
        onUnfold={() => setUnfolded(true)}
        backLabel={title}
        onBack={onBack}
        onEarlier={earlier}
        loadingEarlier={loadingEarlier}
        onFilesChanged={look}
        onOpenCard={openCard}
        onOpenPartner={openPartner}
        onOpenPerson={openPerson}
        // Only with a partner who is here. Of junk nobody is told: first it has to be 「不是垃圾」.
        onTalk={bot && botForHandle(bot) ? talk : undefined}
        onAddPerson={async (address) => {
          let asks = false;
          const wrote = thread.letters.filter((letter) => !letter.mine && letter.who.kind === 'stranger' && letter.who.address === address).pop()?.id; // By now somebody else may have that name.
          const done = await act(async () => {
            const res = await friends.addFriend({ address, ...(wrote ? { letter: wrote } : {}) });
            asks = !res.ok && res.refusal.error === 'confirm';
            return res.ok || asks ? { ok: true } : { ok: false, message: formatFriendsRefusal(res.refusal, t, { context: 'add', timedOut: res.timedOut }) };
          });
          if (asks) onAskAgain(address, wrote);
          return done && !asks;
        }}
        inContacts={(address) => friends.friends.some((item) => item.address.toLowerCase() === address.toLowerCase())}
        onDecide={(id, answer, from) => void send.decide(thread.letters.find((letter) => letter.id === id), answer, from)}
        deciding={send.deciding}
        changedLetterId={send.changedLetterId}
        // Of a stranger at another Avibe the question says how much is blocked, and that depends on who stands in Contacts: not before they are read.
        onBlock={last && thread.blockable && (friends.loaded || thread.about?.kind !== 'stranger') ? ({ kind, address }) => {
          const avibe = address.split('@').pop() ?? '';
          setFailed(null);
          setBlocking((was) => ({
            n: (was?.n ?? 0) + 1, open: true, letter: last, address,
            who: kind === 'stranger' && blocksWholeAvibe({ address, avibe }, friends.friends) ? { avibe } : { address },
          }));
        } : undefined}
        // To a partner who was removed nothing can be handed over; others of the same sender may be for somebody who is here.
        partnerGone={partnerGone}
        onNotJunk={last && thread.box === 'junk' && bot && botForHandle(bot) ? () => notJunk(last, 'thread') : undefined}
        // Only against a judgement that can be wrong. Not of whom he has blocked himself, nor of a virus.
        onNotJunkAll={last && thread.box === 'junk' && bot && thread.reason && isJudgedJunk(thread.reason) ? () => notJunk(last, 'all') : undefined}
      />
      {blocking ? (
        <BlockLetterDialog
          key={blocking.n}
          open={blocking.open}
          who={blocking.who}
          // The one he was asked about: by now somebody else may have written the newest letter.
          blocked={thread.box === 'junk' && thread.reason === 'blocked' && thread.about?.address === blocking.address}
          onBlock={async () => {
            const done = await friends.blockFriend(blocking.letter);
            if (!done.ok) void refresh(); // Where the answer was lost, what is read now shows whether it was done.
            return done;
          }}
          onReport={() => friends.reportLetter(blocking.letter)}
          onClose={(blocked) => {
            // It lies in 垃圾箱 now, with all of his.
            if (blocked && !fromInbox) onCloseLetter();
            else setBlocking({ ...blocking, open: false });
          }}
        />
      ) : null}
    </>
  );
}
