// SCRATCH (the mail-threads lab), never merged. One thread, open (props only): the subject on top, what can be done
// in ONE row under it, then the letters one below the other on hairlines, the older folded to a line and the newest
// open. A letter of ours that waits for his 发送 is the last of them and stands where it belongs.
// Every letter shows its own name and address. What a letter says is plain text, never Markdown, never a link.
import { useEffect, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, Check, ChevronLeft, Copy, FileX, Forward, MailCheck, TriangleAlert, UserPlus } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { InfoHint } from '@/components/ui/info-hint';
import { Switch } from '@/components/ui/switch';
import { Popover, PopoverAnchor, PopoverContent } from '@/components/ui/popover';
import { formatBytes } from '@/lib/formatBytes';

import { CARD_BUTTON } from '../contactsPrimitives';
import { sanitizeDisplayText, senderReasonKey } from '../friendsModel';
import { LetterFiles } from '../LetterFiles';
import { TalkButton } from '../TalkButton';
import { PartyFace } from './ThreadsPageView';
import {
  CAME_BACK,
  NOT_GONE,
  WORDS,
  dayOf,
  firstWords,
  letterTime,
  partyName,
  threadPeople,
  wholeText,
  type MailLetter,
  type MailParty,
  type MailThread,
} from './threadsModel';

export interface ThreadViewProps {
  thread: MailThread;
  now: number;
  /** A mouse: what a button does is said when the pointer rests on it. A finger gets one ⓘ at the row's end. */
  finePointer: boolean;
  /** The letters that stand open, besides the newest. */
  open: ReadonlySet<string>;
  onToggle: (letterId: string) => void;
  /** The folded middle of a long thread is shown. */
  unfolded: boolean;
  onUnfold: () => void;
  backLabel?: string;
  onBack?: () => void;
  /** 「和伙伴聊这封」: always one letter. */
  onTalk?: (letterId: string) => void;
  inContacts: (address: string) => boolean;
  onAddPerson?: (address: string) => void;
  onBlock?: () => void;
  onNotJunk?: () => void;
  /** A tap on a name: all letters of that one. */
  onOpenPerson?: (who: MailParty) => void;
  onDecide?: (letterId: string, answer: 'send' | 'decline') => void;
  /** The signature of a letter that waits: left in, or left out. */
  onSign?: (letterId: string, on: boolean) => void;
}

/** What a button does, said when the pointer rests on it. Nothing for a finger: it has the ⓘ. */
function Explained({ hint, on, children }: { hint: string; on: boolean; children: ReactElement }) {
  const [open, setOpen] = useState(false);
  const timer = useRef<number | null>(null);
  const clear = () => {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
  };
  useEffect(() => clear, []);
  if (!on) return children;
  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverAnchor asChild>
        <span
          className="inline-flex"
          onPointerEnter={(event) => {
            if (event.pointerType !== 'mouse') return;
            clear();
            timer.current = window.setTimeout(() => setOpen(true), 280);
          }}
          onPointerLeave={() => {
            clear();
            setOpen(false);
          }}
          onPointerDown={() => {
            clear();
            setOpen(false);
          }}
        >
          {children}
        </span>
      </PopoverAnchor>
      <PopoverContent
        data-explained=""
        side="bottom"
        align="start"
        sideOffset={6}
        onOpenAutoFocus={(event) => event.preventDefault()}
        className="pointer-events-none w-64 p-3 text-[12px] font-normal leading-relaxed text-muted"
      >
        {hint}
      </PopoverContent>
    </Popover>
  );
}

/** The address, whole, never cut; a tap copies it. */
function Address({ address }: { address: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      data-letter-address=""
      onClick={() => {
        void navigator.clipboard?.writeText(address).then(() => setCopied(true), () => undefined);
        window.setTimeout(() => setCopied(false), 1600);
      }}
      className="inline-flex max-w-full items-center gap-1.5 text-left text-xs text-muted transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
    >
      <bdi className="min-w-0 break-all font-mono">{address}</bdi>
      {copied ? <Check aria-hidden="true" className="size-3 shrink-0 text-mint-ink" /> : <Copy aria-hidden="true" className="size-3 shrink-0" />}
    </button>
  );
}

const stateTone = (letter: MailLetter) => {
  const state = letter.state ?? null;
  if (!state || state === 'sent' || state === 'sending' || state === 'asks') return null;
  if (state === 'complained' || state === 'uncertain') return 'text-gold-ink';
  return NOT_GONE.has(state) || CAME_BACK.has(state) ? 'text-destructive-ink' : 'text-muted';
};

/** Who wrote it, to whom, when: the head of one letter. */
function LetterHead({
  letter,
  thread,
  now,
  onOpenPerson,
  onFold,
}: {
  letter: MailLetter;
  thread: MailThread;
  now: number;
  onOpenPerson?: (who: MailParty) => void;
  onFold?: () => void;
}) {
  const name = letter.mine ? thread.partner.name : partyName(letter.who);
  const posing = !letter.mine && Boolean(letter.who.known) && !letter.who.proven;
  const domain = letter.who.address.split('@').pop() ?? '';
  return (
    <div className="flex items-start gap-3">
      {letter.mine ? <BotAvatar avatar={thread.partner.avatar ?? null} name={thread.partner.name} size={32} /> : <PartyFace who={letter.who} size={32} />}
      <div className="flex min-w-0 flex-1 flex-col gap-0.5">
        <div className="flex items-baseline gap-2">
          {!letter.mine && onOpenPerson && !posing ? (
            <button
              type="button"
              data-letter-name=""
              title={WORDS.allOf(name)}
              onClick={() => onOpenPerson(letter.who)}
              className="min-w-0 truncate text-left text-sm font-semibold text-foreground underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            >
              <bdi>{name}</bdi>
            </button>
          ) : (
            <bdi className={clsx('min-w-0 truncate text-sm font-semibold text-foreground', posing && 'font-mono')}>{posing ? letter.who.address : name}</bdi>
          )}
          {!letter.mine && !letter.who.proven ? (
            // The one thing that stays in sight: nobody proved who sent this. Whole on a tap.
            <InfoHint
              hover
              label={WORDS.unproven}
              content={WORDS.unprovenWhole(domain)}
              trigger={<span data-unproven="" className="text-xs font-medium text-gold-ink underline decoration-dotted underline-offset-2">{WORDS.unproven}</span>}
            />
          ) : null}
          <span className="ml-auto shrink-0 text-xs tabular-nums text-muted">{letterTime(letter.at, now)}</span>
          {onFold ? (
            <button type="button" data-letter-fold="" onClick={onFold} aria-label={name} className="sr-only focus-visible:not-sr-only">
              {name}
            </button>
          ) : null}
        </div>
        <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted">
          {letter.mine ? (
            <>
              <bdi className="break-all font-mono">{thread.partner.address}</bdi>
              {/* To whom, whole and never a name alone: while it waits, that is what he checks, so it is ink. */}
              <span className={clsx('inline-flex min-w-0 max-w-full items-center gap-1.5', letter.state === 'asks' && '[&_bdi]:text-foreground')}>
                <span className="shrink-0">{WORDS.to}</span>
                <Address address={letter.who.address} />
              </span>
            </>
          ) : (
            <>
              {posing ? null : <Address address={letter.who.address} />}
              <span>
                {WORDS.to}
                {thread.partner.name}
              </span>
            </>
          )}
        </div>
        {!letter.mine && letter.replyTo ? (
          <bdi data-letter-reply-to="" className="break-all text-xs text-muted">{WORDS.replyTo(letter.replyTo)}</bdi>
        ) : null}
      </div>
    </div>
  );
}

/** The words and the files of one letter. `clamp`: in a card, a long one says how much follows. */
function LetterBody({ letter, clamp = false, veiled = false }: { letter: MailLetter; clamp?: boolean; veiled?: boolean }) {
  const [whole, setWhole] = useState(!clamp);
  const text = sanitizeDisplayText(wholeText(letter));
  const lines = text.split('\n');
  const SHOWN = 10;
  const cut = !whole && lines.length > SHOWN + 2;
  return (
    <>
      <div data-letter-body="" className="whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
        <bdi>{cut ? lines.slice(0, SHOWN).join('\n') : text}</bdi>
      </div>
      {cut ? (
        <button
          type="button"
          data-letter-whole=""
          onClick={() => setWhole(true)}
          className="self-start text-xs font-medium text-mint-ink underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {WORDS.wholeText(lines.length - SHOWN)}
        </button>
      ) : null}
      <LetterFiles files={letter.files} veiled={veiled} />
      {/* What stayed behind stands with the files, in their form, and says so itself. */}
      {letter.left && letter.left.length > 0 ? (
        <div data-letter-left="" className={clsx('flex flex-col gap-1.5', letter.files.length === 0 && 'mt-1 border-t border-border pt-3')}>
          {letter.left.map((file) => (
            <div key={file.name} title={WORDS.leftWhy} className="my-1 flex min-w-0 items-center gap-3">
              <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-dashed border-border-strong text-muted">
                <FileX aria-hidden="true" className="size-5" />
              </span>
              <span className="flex min-w-0 flex-1 flex-col">
                <bdi className="truncate text-[13px] font-semibold text-muted">{sanitizeDisplayText(file.name)}</bdi>
                <span data-not-words="" className="font-mono text-[10px] text-muted">
                  {[/\.([a-z0-9]{1,8})$/i.exec(file.name)?.[1].toUpperCase(), file.size === null ? null : formatBytes(file.size)].filter(Boolean).join(' · ')}
                </span>
              </span>
              <span className="shrink-0 text-xs text-muted">{WORDS.left}</span>
            </div>
          ))}
        </div>
      ) : null}
    </>
  );
}

/** Why this letter asks him first, under the address it goes to: the most important lines on it. That it looks
 *  like somebody he knows is the one warning. */
function AsksWhy({ letter, partner, inContacts }: { letter: MailLetter; partner: string; inContacts: boolean }) {
  const why = letter.asksWhy ?? 'stranger';
  // True in every state that shows it: once he has added the address, the line about 通讯录 is gone.
  const words =
    why === 'stranger'
      ? inContacts ? null : letter.first ? WORDS.asksWhy.strangerFirst : WORDS.asksWhy.stranger
      : why === 'automatic' ? WORDS.asksWhy.automatic : WORDS.asksWhy.complained(partner);
  if (!words && !letter.lookalike) return null;
  return (
    <div data-asks-why={why} className="flex flex-col gap-1.5 text-xs leading-relaxed">
      {words ? <p className="text-foreground">{words}</p> : null}
      {letter.lookalike ? (
        <p data-send-warning="lookalike" className="flex items-start gap-2 font-medium text-gold-ink">
          <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
          <bdi className="break-all">{WORDS.lookalike(letter.lookalike.name, letter.lookalike.address)}</bdi>
        </p>
      ) : null}
    </div>
  );
}

/** What he can do about a letter of ours that waits, and how it ended. One tap decides one thing. */
export function SendDecision({
  letter,
  partner,
  inContacts,
  addsHere = true,
  onAddPerson,
  onDecide,
  onSign,
}: {
  letter: MailLetter;
  partner: string;
  inContacts: boolean;
  /** 加进通讯录 stands once: beside 发送 only where the thread's head does not offer it (the card in a chat, a thread we began). */
  addsHere?: boolean;
  onAddPerson?: (address: string) => void;
  onDecide?: (letterId: string, answer: 'send' | 'decline') => void;
  onSign?: (letterId: string, on: boolean) => void;
}) {
  const state = letter.state ?? 'asks';
  const warning = letter.lookalike ?? null;
  const stranger = addsHere && (letter.asksWhy ?? 'stranger') === 'stranger';
  if (state !== 'asks') {
    const tone = stateTone(letter);
    return (
      <p data-send-state={state} role="status" className={clsx('flex h-8 items-center gap-1.5 text-xs font-medium', tone ?? 'text-muted')}>
        {WORDS.state[state]}
        {letter.stateAt && state !== 'sending' ? <span className="font-normal tabular-nums text-muted">{letterTime(letter.stateAt, Date.now())}</span> : null}
      </p>
    );
  }
  return (
    <div data-send-decision="" className="flex flex-col gap-2.5">
      {letter.signature && onSign ? (
        // The signature is part of the text above; here he leaves it in or out.
        <label data-send-signature="" className="flex min-w-0 items-center gap-2.5 text-xs text-muted">
          <Switch size="sm" checked={letter.signed !== false} onCheckedChange={(on) => onSign(letter.id, on)} label={WORDS.signature} />
          <span className="shrink-0 font-medium text-foreground">{WORDS.signature}</span>
        </label>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {/* A page that warns pushes no answer: under a warning both answers are plain. */}
        <Button type="button" variant={warning ? 'secondary' : 'default'} size="sm" className={CARD_BUTTON} data-send="send" onClick={() => onDecide?.(letter.id, 'send')}>
          {WORDS.send}
        </Button>
        <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} data-send="decline" onClick={() => onDecide?.(letter.id, 'decline')}>
          {WORDS.dontSend}
        </Button>
        {stranger ? <span aria-hidden="true" className="mx-1 h-5 w-px bg-border" /> : null}
        {!stranger ? null : inContacts ? (
          <span data-send-added="" className="inline-flex h-8 items-center gap-1.5 px-1 text-xs font-medium text-muted">
            <Check aria-hidden="true" className="size-3.5 text-mint-ink" />
            {WORDS.inContacts}
          </span>
        ) : (
          <Button type="button" variant="ghost" size="sm" className={clsx('text-muted', CARD_BUTTON)} data-send="add" title={WORDS.addPersonHint} onClick={() => onAddPerson?.(letter.who.address)}>
            <UserPlus aria-hidden="true" />
            {WORDS.addPerson}
          </Button>
        )}
      </div>
      <p className="text-xs leading-relaxed text-muted">{WORDS.cannotEdit(partner)}</p>
    </div>
  );
}

function OpenLetter({
  letter,
  thread,
  now,
  finePointer,
  inContacts,
  addsHere,
  onTalk,
  onOpenPerson,
  onFold,
  onAddPerson,
  onDecide,
  onSign,
}: {
  letter: MailLetter;
  thread: MailThread;
  now: number;
  finePointer: boolean;
  inContacts: boolean;
  addsHere: boolean;
  onTalk?: (letterId: string) => void;
  onOpenPerson?: (who: MailParty) => void;
  onFold?: () => void;
  onAddPerson?: (address: string) => void;
  onDecide?: (letterId: string, answer: 'send' | 'decline') => void;
  onSign?: (letterId: string, on: boolean) => void;
}) {
  const state = letter.mine ? letter.state ?? null : null;
  const waits = state === 'asks' || state === 'sending';
  const tone = stateTone(letter);
  return (
    <li
      data-letter={letter.id}
      data-letter-open=""
      data-letter-waits={waits ? '' : undefined}
      // What has not gone out yet stands on a soft tint, so nobody takes it for a letter that was sent.
      className={clsx('flex flex-col gap-3 px-4 py-4 md:px-5', waits && 'bg-mint-soft/40')}
    >
      {waits ? <p data-letter-asks="" className="text-xs font-semibold text-mint-ink">{WORDS.asks}</p> : null}
      {/* A tap on an open letter's head folds it again; a tap on something in the head does that thing. */}
      <div
        onClick={(event) => {
          if (!onFold || (event.target as HTMLElement).closest('button, a')) return;
          onFold();
        }}
        className={onFold ? 'cursor-pointer' : undefined}
      >
        <LetterHead letter={letter} thread={thread} now={now} onOpenPerson={onOpenPerson} onFold={onFold} />
      </div>
      {state === 'asks' ? <AsksWhy letter={letter} partner={thread.partner.name} inContacts={inContacts} /> : null}
      {state && !waits && state !== 'sent' ? (
        <p data-letter-state={state} role="status" className={clsx('text-xs font-medium', tone)}>
          {WORDS.state[state]}
        </p>
      ) : null}
      <LetterBody letter={letter} veiled={thread.box === 'junk' || (Boolean(letter.who.known) && !letter.who.proven)} />
      {waits ? <SendDecision letter={letter} partner={thread.partner.name} inContacts={inContacts} addsHere={addsHere} onAddPerson={onAddPerson} onDecide={onDecide} onSign={onSign} /> : null}
      {/* What one does after reading a letter stands under it, and is about this one. */}
      {!letter.mine && onTalk ? (
        <div data-letter-talk="" className="flex">
          <Explained on={finePointer} hint={WORDS.talkHint(thread.partner.name)}>
            <TalkButton partner={thread.partner.name} onTalk={() => onTalk(letter.id)} />
          </Explained>
        </div>
      ) : null}
    </li>
  );
}

function FoldedLetter({ letter, thread, now, onOpen }: { letter: MailLetter; thread: MailThread; now: number; onOpen: () => void }) {
  const name = letter.mine ? thread.partner.name : partyName(letter.who);
  return (
    <li data-letter={letter.id}>
      <button
        type="button"
        data-letter-folded=""
        onClick={onOpen}
        className="press-surface flex h-11 w-full items-center gap-2.5 px-4 text-left transition-colors hover:bg-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring md:px-5"
      >
        {letter.mine ? <BotAvatar avatar={thread.partner.avatar ?? null} name={thread.partner.name} size={20} inList /> : <PartyFace who={letter.who} size={20} inList />}
        <bdi className="shrink-0 text-scope-body font-medium text-foreground">{name}</bdi>
        <bdi className="min-w-0 flex-1 truncate text-scope-body text-muted">{firstWords(letter)}</bdi>
        <span className="shrink-0 text-scope-meta tabular-nums text-muted">{letterTime(letter.at, now)}</span>
      </button>
    </li>
  );
}

export function ThreadView({
  thread,
  now,
  finePointer,
  open,
  onToggle,
  unfolded,
  onUnfold,
  backLabel,
  onBack,
  onTalk,
  inContacts,
  onAddPerson,
  onBlock,
  onNotJunk,
  onOpenPerson,
  onDecide,
  onSign,
}: ThreadViewProps) {
  const { t } = useTranslation();
  const people = threadPeople(thread);
  const first = people[0];
  const partner = thread.partner.name;
  const subject = sanitizeDisplayText(thread.subject).trim();
  const strange = thread.box === 'strangers';
  const junk = thread.box === 'junk';
  const posing = thread.reason === 'outside_posing' || thread.reason === 'outside_unchecked';
  const outside = first.kind === 'address' || first.kind === 'person';
  const last = thread.letters.length - 1;
  // Of a long thread the middle is one line: the first, that line, the two before the newest, the newest.
  const KEEP = 4;
  const folded = !unfolded && thread.letters.length > KEEP + 2 ? thread.letters.length - 1 - 3 : 0;

  // Once our partner has written in it, the thread is his business: nobody can say the partner was not woken,
  // and it is not deleted by itself any more.
  const oursIn = thread.letters.some((letter) => letter.mine);
  // He added the person from this head: the button says so in its place, and nothing moves under the finger.
  const [addedHere, setAddedHere] = useState<string | null>(null);
  const headAdds = strange && !posing && Boolean(onAddPerson);
  const headAdded = addedHere === thread.id;

  const status: string[] = [];
  if (strange && !posing) status.push(oursIn ? WORDS.notInContacts : WORDS.notWoken(partner));
  if (junk && thread.reason) status.push(t(senderReasonKey(thread.reason), { name: first.address, domain: first.address.split('@').pop() ?? '' }));
  if (thread.deleteOn && !(strange && oursIn)) status.push(WORDS.deletedOn(dayOf(thread.deleteOn, now)));
  const talk = junk ? undefined : onTalk;

  const addHint = t(outside ? 'contacts.mailFriends.strangers.addOutsideHint' : 'contacts.mailFriends.strangers.addHint', { partner });
  const blockHint = t('contacts.mailFriends.strangers.blockHint');
  const hints: string[] = [];
  const acts: ReactNode[] = [];
  if (headAdds && onAddPerson) {
    hints.push(addHint);
    acts.push(
      <Explained key="add" on={finePointer} hint={addHint}>
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className={CARD_BUTTON}
          data-thread-act="add"
          onClick={() => {
            setAddedHere(thread.id);
            onAddPerson(first.address);
          }}
        >
          <UserPlus aria-hidden="true" />
          {t(outside ? 'contacts.mailFriends.strangers.addOutside' : 'contacts.mailFriends.strangers.add')}
        </Button>
      </Explained>,
    );
  } else if (headAdded) {
    acts.push(
      <span key="added" data-thread-added="" role="status" className="inline-flex h-9 items-center gap-1.5 text-xs font-medium text-muted md:h-8">
        <Check aria-hidden="true" className="size-3.5 text-mint-ink" />
        {WORDS.inContacts}
      </span>,
    );
  }
  if (strange && onBlock) {
    hints.push(blockHint);
    // Alone in the row it has no ground of its own: its sign stands on the sheet's left edge, not a padding inside it.
    const alone = acts.length === 0;
    acts.push(
      <Explained key="block" on={finePointer} hint={blockHint}>
        <Button type="button" variant="ghost" size="sm" className={clsx('text-muted', CARD_BUTTON, alone && '-ml-4 md:-ml-3')} data-thread-act="block" onClick={onBlock}>
          <Ban aria-hidden="true" />
          {t('contacts.mailFriends.strangers.block')}
        </Button>
      </Explained>,
    );
  }
  if (junk && onNotJunk) {
    acts.push(
      <Button key="notjunk" type="button" variant="secondary" size="sm" className={CARD_BUTTON} data-thread-act="notjunk" onClick={onNotJunk}>
        <Forward aria-hidden="true" />
        {t('contacts.mailFriends.quiet.letter.notJunkHandOver', { partner })}
      </Button>,
      <Button key="notjunkall" type="button" variant="ghost" size="sm" className={clsx('text-muted', CARD_BUTTON)} data-thread-act="notjunkall" onClick={onNotJunk}>
        <MailCheck aria-hidden="true" />
        {t('contacts.mail.notJunkAll')}
      </Button>,
    );
  }

  return (
    <div className="flex w-full flex-col gap-3">
      {onBack ? (
        <button
          type="button"
          data-thread-back=""
          onClick={onBack}
          className="-ml-1.5 inline-flex items-center gap-1 self-start rounded-lg px-1.5 py-1 text-sm font-medium text-muted transition-colors hover:bg-surface-wash hover:text-foreground md:hidden"
        >
          <ChevronLeft aria-hidden="true" className="size-4 shrink-0" />
          <span>{backLabel ?? t('common.back')}</span>
        </button>
      ) : null}
    {/* One sheet at every width: the head and the letters on hairlines, nothing boxed inside it. */}
    <div data-thread-open={thread.id} className="flex w-full flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <header className="flex flex-col gap-3 px-4 pb-4 pt-4 md:px-5 md:pt-5">
        <div className="flex flex-col gap-1">
          <h2 data-thread-subject="" className="break-words text-xl font-semibold leading-snug text-foreground">
            <bdi>{subject || `${people.map(partyName).join('、')} · ${partner}`}</bdi>
          </h2>
          {posing ? (
            <p data-thread-status="posing" className="flex items-start gap-2 text-xs leading-relaxed text-gold-ink">
              <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
              <span>
                {t(thread.reason === 'outside_unchecked' ? 'contacts.mailFriends.strangers.outside.facts.unchecked' : 'contacts.mailFriends.strangers.outside.facts.posing', {
                  name: first.known ?? '',
                  domain: first.address.split('@').pop() ?? '',
                  partner,
                })}
              </span>
            </p>
          ) : null}
          {status.length > 0 ? (
            <p data-thread-status="" className="text-xs leading-relaxed text-muted">
              {status.join(' · ')}
            </p>
          ) : headAdded ? (
            // The line above the button he has just tapped is no longer true; its room stays, so that the button's
            // answer stands exactly where the finger is.
            <p aria-hidden="true" className="text-xs leading-relaxed">
              {'\u00a0'}
            </p>
          ) : null}
        </div>
        {acts.length > 0 ? (
          <div data-thread-acts="" className="flex flex-wrap items-center gap-2">
            {acts}
            {/* A finger cannot rest on a button: one ⓘ at the row's end says what each of them does. */}
            {!finePointer && hints.length > 0 ? (
              <InfoHint
                label={WORDS.whatTheButtonsDo}
                align="end"
                collisionPadding={12}
                className="size-8"
                content={
                  <ul className="flex flex-col gap-2">
                    {hints.map((hint) => (
                      <li key={hint}>{hint}</li>
                    ))}
                  </ul>
                }
              />
            ) : null}
          </div>
        ) : null}
      </header>
      <ol className="flex flex-col divide-y divide-border border-t border-border">
        {thread.letters.map((letter, index) => {
          if (folded > 0 && index >= 1 && index < 1 + folded) {
            return index === 1 ? (
              <li key="earlier">
                <button
                  type="button"
                  data-thread-earlier=""
                  onClick={onUnfold}
                  className="press-surface flex h-10 w-full items-center gap-2.5 px-4 text-left text-xs font-medium text-muted transition-colors hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring md:px-5"
                >
                  <span aria-hidden="true" className="grid w-5 place-items-center tracking-widest">···</span>
                  {WORDS.earlier(folded)}
                </button>
              </li>
            ) : null;
          }
          const stands = index === last || open.has(letter.id);
          return stands ? (
            <OpenLetter
              key={letter.id}
              letter={letter}
              thread={thread}
              now={now}
              finePointer={finePointer}
              inContacts={inContacts(letter.who.address)}
              addsHere={!headAdds && !headAdded}
              onTalk={talk}
              onOpenPerson={onOpenPerson}
              onFold={index === last ? undefined : () => onToggle(letter.id)}
              onAddPerson={onAddPerson}
              onDecide={onDecide}
              onSign={onSign}
            />
          ) : (
            <FoldedLetter key={letter.id} letter={letter} thread={thread} now={now} onOpen={() => onToggle(letter.id)} />
          );
        })}
      </ol>
    </div>
    </div>
  );
}

/** The same letter as a card in the partner's chat, where approvals stand: there the thread is not around it, so
 *  the card names the subject and which letter it answers. */
export function SendLetterCard({
  thread,
  letter,
  now,
  inContacts,
  onAddPerson,
  onDecide,
  onSign,
  onOpenThread,
}: {
  thread: MailThread;
  letter: MailLetter;
  now: number;
  inContacts: boolean;
  onAddPerson?: (address: string) => void;
  onDecide?: (letterId: string, answer: 'send' | 'decline') => void;
  onSign?: (letterId: string, on: boolean) => void;
  onOpenThread?: () => void;
}) {
  const before = [...thread.letters].reverse().find((each) => !each.mine && Date.parse(each.at) < Date.parse(letter.at)) ?? null;
  const subject = sanitizeDisplayText(thread.subject).trim();
  return (
    <div data-send-card={letter.id} className="flex w-full max-w-xl flex-col gap-3 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      {(letter.state ?? 'asks') === 'asks' || letter.state === 'sending' ? <p data-letter-asks="" className="text-xs font-semibold text-mint-ink">{WORDS.asks}</p> : null}
      <LetterHead letter={letter} thread={thread} now={now} />
      {(letter.state ?? 'asks') === 'asks' ? <AsksWhy letter={letter} partner={thread.partner.name} inContacts={inContacts} /> : null}
      {subject ? (
        <h3 className="break-words text-base font-semibold leading-snug text-foreground">
          <bdi>{subject}</bdi>
        </h3>
      ) : null}
      <LetterBody letter={letter} clamp />
      {before && onOpenThread ? (
        <button
          type="button"
          data-send-answers=""
          onClick={onOpenThread}
          className="self-start text-xs text-muted underline-offset-4 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {WORDS.answersTo(partyName(before.who), dayOf(before.at, now))} ›
        </button>
      ) : null}
      <div className="border-t border-border pt-3">
        <SendDecision letter={letter} partner={thread.partner.name} inContacts={inContacts} onAddPerson={onAddPerson} onDecide={onDecide} onSign={onSign} />
      </div>
    </div>
  );
}
