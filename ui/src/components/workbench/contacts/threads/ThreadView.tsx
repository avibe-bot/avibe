// One thread, open (props only; ui/design: abilities/mail-threads): the subject on top, what can be done in ONE row under
// it, then the letters one below the other on hairlines, the older folded to a line and the newest open (and foldable too).
// A letter of ours that waits for his Send is the last of them and stands where it belongs; `SendLetterCard` is the same letter
// in the partner's chat. Every letter shows its own name and address. Letters between Avibes (theirs and ours) render safe
// Markdown (`Markdown` with `untrusted`); ordinary mail stays plain text both ways (`LetterText`).
import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactElement, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Ban, Check, ChevronDown, ChevronLeft, ChevronRight, Copy, Ellipsis, FileX, Forward, MailCheck, TriangleAlert, UserPlus } from 'lucide-react';
import clsx from 'clsx';

import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { ImageViewerProvider } from '@/components/ui/image-viewer';
import { InfoHint } from '@/components/ui/info-hint';
import { Markdown } from '@/components/ui/markdown';
import { Popover, PopoverAnchor, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { formatBytes } from '@/lib/formatBytes';
import { stripInvisibleSigns } from '@/lib/letterReading';
import { copyTextToClipboard } from '@/lib/utils';

import { CARD_BUTTON } from '../contactsPrimitives';
import { EXCHANGED_STATE_KEYS, NOT_DELIVERED } from '../lettersListModel';
import { sanitizeDisplayText, sanitizeStrangerName, senderReasonKey } from '../friendsModel';
import { drawnAtOnce } from '../drawnAtOnce';
import { LetterFiles } from '../LetterFiles';
import { LetterText } from '../LetterText';
import { TalkButton } from '../TalkButton';
import { SentFrom } from '../SentFrom';
import { plainMailHtml, readMailHtmlWithFiles } from './mailHtml';
import { PartyFace } from './PartyFace';
import {
  CAME_BACK,
  NOT_GONE,
  SEND_STATE_KEYS,
  dayOf,
  fileMeta,
  filesUpWords,
  firstLines,
  firstWords,
  hasCard,
  letterTime,
  nameList,
  partyName,
  threadPeople,
  type FilesUp,
  type MailBox,
  type MailLetter,
  type MailParty,
  type MailThread,
} from './threadsModel';

export interface ThreadViewProps {
  thread: MailThread;
  now: number;
  /** A mouse: what a button does is said when the pointer rests on it. A finger gets one ⓘ at the row's end. */
  finePointer: boolean;
  /** The letters that stand open (including the newest, which can be folded too). */
  open: ReadonlySet<string>;
  onToggle: (letterId: string) => void;
  /** The folded middle of a long thread is shown. */
  unfolded: boolean;
  onUnfold: () => void;
  backLabel?: string;
  onBack?: () => void;
  /** Talking to the partner about a letter: always one letter. */
  onTalk?: (letterId: string) => void;
  /** `false`: he is not in Contacts by this alone. */
  onAddPerson?: (address: string) => void | Promise<boolean>;
  /** `who`: the one who wrote the newest letter that came. */
  onBlock?: (who: MailParty) => void;
  onNotJunk?: () => void;
  /** Everything of this sender that lies there for the same reason. */
  onNotJunkAll?: () => void;
  /** A tap on the face of somebody with a card: open their contact card. */
  onOpenCard?: (who: MailParty) => void;
  /** A tap on our partner's face: open our partner's card. */
  onOpenPartner?: () => void;
  /** From the stranger popover among strangers and junk: all letters of that writer. */
  onOpenPerson?: (who: MailParty) => void;
  /** Older letters than the ones here exist: read them. */
  onEarlier?: () => void;
  loadingEarlier?: boolean;
  /** A large file was asked for: the thread is read again. */
  onFilesChanged?: () => void;
  /** Whether an address stands in Contacts now. */
  inContacts?: (address: string) => boolean;
  /** His answer to a letter of ours that waits. */
  onDecide?: SendAnswer;
  /** The partner this thread belongs to is no partner any more: nothing can be handed over to it. */
  partnerGone?: boolean;
  /** The answer that is on its way. */
  deciding?: { letterId: string; answer: 'send' | 'decline' } | null;
  /** The letter was not what stood there any more when he answered: nothing was sent, and it was read anew. */
  changedLetterId?: string | null;
}

/** `from`: he sends it from another address of the partner than the one on the letter. */
export type SendAnswer = (letterId: string, answer: 'send' | 'decline', from?: string) => void;
type Partner = MailThread['partner'];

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

/** Small window opened from the face of somebody without a card (stranger, ordinary address, posing sender):
 *  whole address + copy button, the unproven explanation when nobody proved the sender, and (among strangers/junk)
 *  a pressable line to see all letters of that writer. */
function SenderFacePopover({
  who,
  name,
  posing,
  box,
  face,
  onOpenPerson,
}: {
  who: MailParty;
  name: string;
  posing: boolean;
  box?: MailBox;
  face: ReactNode;
  onOpenPerson?: (who: MailParty) => void;
}) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const copyTimer = useRef<number | null>(null);
  useEffect(() => () => {
    if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
  }, []);
  const domain = who.address.split('@').pop() ?? '';
  const showName = !posing && name !== who.address;
  const showAll = !posing && box !== 'all' && Boolean(onOpenPerson);

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-letter-face="popover"
          aria-label={t('contacts.mail.thread.senderDetails', { name: posing ? who.address : name })}
          className="relative z-10 -m-1.5 grid size-11 shrink-0 place-items-center rounded-full transition-opacity hover:opacity-85 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {face}
        </button>
      </PopoverTrigger>
      <PopoverContent
        data-sender-popover=""
        side="bottom"
        align="start"
        sideOffset={6}
        collisionPadding={12}
        className="flex w-72 flex-col gap-2.5 p-3 text-xs"
      >
        {showName ? (
          <bdi className="truncate text-sm font-semibold text-foreground">{name}</bdi>
        ) : null}
        <div className="flex items-start gap-2">
          <bdi data-popover-address="" className="min-w-0 flex-1 break-all font-mono text-xs leading-relaxed text-foreground">
            {who.address}
          </bdi>
          <Button
            type="button"
            variant="ghost"
            size="icon"
            data-popover-copy=""
            aria-label={
              copied
                ? t('letters.mailbox.card.copiedAddressAria', { address: who.address })
                : t('letters.mailbox.card.copyAddressAria', { address: who.address })
            }
            onClick={() => {
              void copyTextToClipboard(who.address).then((done) => {
                if (!done) return;
                setCopied(true);
                if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
                copyTimer.current = window.setTimeout(() => {
                  copyTimer.current = null;
                  setCopied(false);
                }, 1600);
              });
            }}
            className={clsx('size-11 shrink-0 text-muted hover:text-foreground', copied && 'text-mint-ink')}
          >
            {copied ? <Check aria-hidden="true" className="size-3.5" /> : <Copy aria-hidden="true" className="size-3.5" />}
          </Button>
        </div>
        {!who.proven ? (
          <p data-popover-unproven="" className="text-xs leading-relaxed text-gold-ink">
            {t('contacts.mail.thread.unprovenWhole', { domain })}
          </p>
        ) : null}
        {showAll ? (
          <button
            type="button"
            data-popover-all=""
            onClick={() => {
              setOpen(false);
              onOpenPerson?.(who);
            }}
            className="flex w-full items-center justify-between gap-2 border-t border-border pt-2.5 text-left text-xs font-medium text-foreground transition-colors hover:text-mint-ink focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <span className="min-w-0 truncate">{t('contacts.mail.thread.allOf', { name })}</span>
            <ChevronRight aria-hidden="true" className="size-3.5 shrink-0 text-muted" />
          </button>
        ) : null}
      </PopoverContent>
    </Popover>
  );
}

const stateTone = (letter: MailLetter) => {
  const state = letter.state ?? null;
  if (!state || state === 'sent' || state === 'sending' || state === 'asks') return null;
  if (state === 'complained' || state === 'uncertain') return 'text-gold-ink';
  return NOT_GONE.has(state) || CAME_BACK.has(state) ? 'text-destructive-ink' : 'text-muted';
};

/** Copy button beside the recipient address in an open outgoing letter's head (sits above the fold overlay). */
function RecipientAddressCopy({ address }: { address: string }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  const timer = useRef<number | null>(null);
  useEffect(() => () => { if (timer.current !== null) window.clearTimeout(timer.current); }, []);
  return (
    <button
      type="button"
      data-letter-recipient-copy=""
      aria-label={
        copied
          ? t('letters.mailbox.card.copiedAddressAria', { address })
          : t('letters.mailbox.card.copyAddressAria', { address })
      }
      onClick={(event) => {
        event.stopPropagation();
        void copyTextToClipboard(address).then((done) => {
          if (!done) return;
          setCopied(true);
          if (timer.current !== null) window.clearTimeout(timer.current);
          timer.current = window.setTimeout(() => {
            timer.current = null;
            setCopied(false);
          }, 1600);
        });
      }}
      className={clsx(
        'pointer-events-auto relative z-10 inline-grid size-6 shrink-0 place-items-center rounded text-muted transition-colors after:absolute after:-inset-2.5 hover:bg-surface-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
        copied && 'text-mint-ink',
      )}
    >
      {copied ? <Check aria-hidden="true" className="size-3.5" /> : <Copy aria-hidden="true" className="size-3.5" />}
    </button>
  );
}

/** One head component for both folded and open letters (and `SendLetterCard` without folding):
 *  edge-to-edge fold/unfold `<button>` underneath (`absolute inset-0`) with `aria-expanded` & `aria-controls`,
 *  and one 44×44 face `<button>` laid above it (`relative z-10`) so there is never a button inside a button. */
function LetterHeadRow({
  letter,
  partner,
  box,
  now,
  expanded,
  bodyId,
  onToggle,
  onOpenCard,
  onOpenPartner,
  onOpenPerson,
  headRef,
  inCard = false,
  chosenFrom = null,
}: {
  letter: MailLetter;
  partner: Partner;
  /** The box its thread lies in. */
  box?: MailBox;
  now: number;
  /** `undefined` on `SendLetterCard` (always open, not foldable). */
  expanded?: boolean;
  bodyId?: string;
  onToggle?: () => void;
  onOpenCard?: (who: MailParty) => void;
  onOpenPartner?: () => void;
  onOpenPerson?: (who: MailParty) => void;
  headRef?: (el: HTMLDivElement | null) => void;
  inCard?: boolean;
  /** Sender address currently selected in `SentFrom` while a waiting letter asks. */
  chosenFrom?: string | null;
}) {
  const { t } = useTranslation();
  // A mail without a usable sender: there is no name and no address to show, the thread's head says why.
  const nobody = !letter.mine && letter.who.nobody === true;
  const name = letter.mine ? letter.fromName ?? partner.name : nobody ? t('contacts.mail.thread.noSender') : partyName(letter.who);
  const posing = !letter.mine && Boolean(letter.who.known) && !letter.who.proven;
  const face = letter.mine ? <BotAvatar avatar={partner.avatar ?? null} name={partner.name} size={32} /> : <PartyFace who={letter.who} size={32} />;
  const open = expanded !== false;
  const opensCard = !letter.mine && !nobody && !posing && hasCard(letter.who) && Boolean(onOpenCard);
  const opensPopover = !letter.mine && !nobody && !opensCard;

  let faceControl: ReactNode;
  if (opensCard) {
    faceControl = (
      <button
        type="button"
        data-letter-face="card"
        aria-label={t('contacts.mail.thread.openCard', { name })}
        onClick={() => onOpenCard?.(letter.who)}
        className="relative z-10 -m-1.5 grid size-11 shrink-0 place-items-center rounded-full transition-opacity hover:opacity-85 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {face}
      </button>
    );
  } else if (letter.mine && onOpenPartner) {
    faceControl = (
      <button
        type="button"
        data-letter-face="card"
        aria-label={t('contacts.mail.thread.openCard', { name })}
        onClick={onOpenPartner}
        className="relative z-10 -m-1.5 grid size-11 shrink-0 place-items-center rounded-full transition-opacity hover:opacity-85 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        {face}
      </button>
    );
  } else if (opensPopover) {
    faceControl = (
      <SenderFacePopover who={letter.who} name={name} posing={posing} box={box} face={face} onOpenPerson={onOpenPerson} />
    );
  } else {
    faceControl = <span className={clsx('shrink-0', onToggle && 'pointer-events-none')}>{face}</span>;
  }

  return (
    <div
      ref={headRef}
      data-letter-head={letter.id}
      className={clsx(
        'relative flex w-full min-w-0 items-start gap-3',
        !inCard && 'min-h-[52px] px-4 py-2.5 md:px-5',
        onToggle && 'transition-colors hover:bg-wash',
      )}
    >
      {onToggle ? (
        <button
          type="button"
          data-letter-toggle={letter.id}
          data-letter-folded={open ? undefined : ''}
          aria-expanded={open}
          aria-controls={bodyId}
          aria-label={t(open ? 'contacts.mail.thread.fold' : 'contacts.mail.thread.unfold', { name: posing ? letter.who.address : name })}
          onClick={onToggle}
          className="press-surface absolute inset-0 z-0 cursor-pointer focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        />
      ) : null}
      {faceControl}
      <div className={clsx('flex min-w-0 flex-1 flex-col gap-0.5', onToggle && 'pointer-events-none')}>
        <div className="flex min-w-0 items-center gap-2">
          {/* Name and address in the head are text; an address that stands in the name's place is whole, never cut. */}
          <bdi className={clsx('min-w-0 text-sm font-semibold leading-5 text-foreground', posing ? 'break-all font-mono' : 'truncate')}>
            {posing ? letter.who.address : name}
          </bdi>
          {!letter.mine && !letter.who.proven && !nobody ? (
            <span data-unproven="" className="shrink-0 text-xs font-medium text-gold-ink">
              {t('contacts.mail.thread.unproven')}
            </span>
          ) : null}
          <span className="ml-auto flex shrink-0 items-center gap-1.5">
            <span className="text-xs tabular-nums text-muted">{letterTime(letter.at, now, t)}</span>
            {onToggle ? (
              <ChevronDown
                aria-hidden="true"
                data-letter-chevron=""
                className={clsx('size-4 shrink-0 text-muted transition-transform duration-150', !open && '-rotate-90')}
              />
            ) : null}
          </span>
        </div>
        {!open ? (
          <p className="min-w-0 truncate text-xs leading-4 text-muted">
            {letter.mine && letter.state === 'asks' ? (
              <span className="mr-1.5 font-medium text-mint-ink">{t(SEND_STATE_KEYS.asks)}</span>
            ) : null}
            <bdi>{(isFormattedOrdinaryOutgoing(letter) ? plainMailHtml(letter.html!, letter.files) : null) ?? firstWords(letter)}</bdi>
          </p>
        ) : (
          <>
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-xs leading-4 text-muted">
              {letter.mine ? (
                <>
                  <bdi data-letter-from="" className="break-all font-mono">{chosenFrom ?? letter.from ?? partner.address}</bdi>
                  {/* To whom, whole and never cut, as text: while it waits, that is what he checks, so it is ink. */}
                  <span
                    data-letter-recipient=""
                    className={clsx('inline-flex min-w-0 max-w-full flex-wrap items-center gap-x-1.5', letter.state === 'asks' && '[&_bdi]:text-foreground')}
                  >
                    <span className="shrink-0">{t('contacts.mail.to')}</span>
                    <bdi className="min-w-0 break-all font-mono">{letter.who.address}</bdi>
                    <RecipientAddressCopy address={letter.who.address} />
                  </span>
                </>
              ) : (
                <>
                  {posing || nobody ? null : <bdi data-letter-address-text="" className="min-w-0 break-all font-mono">{letter.who.address}</bdi>}
                  <span>{t('contacts.mail.thread.toPartner', { partner: partner.name })}</span>
                </>
              )}
            </div>
            {!letter.mine && letter.replyTo ? (
              <bdi data-letter-reply-to="" className="break-all text-xs leading-4 text-muted">{t('contacts.mail.thread.replyTo', { address: letter.replyTo })}</bdi>
            ) : null}
          </>
        )}
      </div>
    </div>
  );
}

/** Formatted outgoing ordinary mail carries server-built E13 HTML; never re-parsed as Markdown. */
function isFormattedOrdinaryOutgoing(letter: MailLetter): boolean {
  return (
    letter.mine
    && (letter.who.kind === 'address' || letter.who.kind === 'person')
    && typeof letter.html === 'string'
    && letter.html.length > 0
  );
}

/** Letters between Avibes (`friend`, `stranger`, `own` — theirs and ours) render safe Markdown;
 *  ordinary mail without formatted HTML stays plain text both ways (`LetterText`). */
function usesMarkdownBody(letter: MailLetter): boolean {
  return letter.who.kind === 'friend' || letter.who.kind === 'stranger' || letter.who.own === true;
}

/** The words and the files of one letter. `clamp`: in a card, a long one says how much follows without breaking rich blocks. */
function LetterBody({ letter, clamp = false, veiled = false, onFilesChanged }: { letter: MailLetter; clamp?: boolean; veiled?: boolean; onFilesChanged?: () => void }) {
  const { t } = useTranslation();
  const [whole, setWhole] = useState(!clamp);
  const hasHtml = isFormattedOrdinaryOutgoing(letter);
  const markdown = !hasHtml && usesMarkdownBody(letter);
  // Markdown letters receive the raw text so `letterReading.ts` cleans unseen signs while keeping real joiners (e.g. 👩‍💻).
  const text = markdown ? letter.text : sanitizeDisplayText(letter.text);
  const visibleText = markdown ? stripInvisibleSigns(text) : text;
  // What is too much to draw at once is its name in the text, and a press away in the list below.
  const drawable = hasHtml ? drawnAtOnce(letter.files) : [];
  const htmlResult = hasHtml ? readMailHtmlWithFiles(letter.html!, letter.files.map((file) => (drawable.includes(file) ? file : { ...file, picture: null }))) : null;
  const htmlRefused = hasHtml && htmlResult === null;
  const inlineImages = htmlResult && htmlResult.inlineFiles.size > 0
    ? letter.files
        .filter((file, index) => htmlResult.inlineFiles.has(index + 1) && Boolean(file.id) && Boolean(file.picture))
        .map((file) => `/api/media/${file.id}`)
    : [];
  const rich = (hasHtml && !htmlRefused) || markdown;
  const lines = visibleText.split('\n');
  const SHOWN = 10;
  const cutByLines = !whole && !htmlRefused && lines.length > SHOWN + 2;
  const cutByChars = !whole && rich && !cutByLines && visibleText.length > 800;
  const cut = cutByLines || cutByChars;
  const left = letter.left ?? [];
  const moreLeft = letter.moreLeft ?? 0;
  const filesShown = letter.files.length > 0 || (letter.later?.length ?? 0) > 0;
  // Longer than what is taken in: said under the text, in the words a single letter has for it today.
  const unreadable = letter.cut === true && !visibleText.trim() && !filesShown && left.length === 0;
  const formattedBody = hasHtml && htmlResult ? (
    <div
      data-letter-body=""
      data-letter-html="ok"
      className={clsx(
        'min-w-0 max-w-full text-sm leading-relaxed text-foreground',
        cut ? 'relative max-h-[15rem] overflow-hidden' : 'overflow-x-auto',
      )}
    >
      <div data-untrusted-markdown="" className="vr-markdown vr-markdown--inherit-size min-w-0 max-w-full">
        {htmlResult.content}
      </div>
      {cut ? (
        <div
          aria-hidden="true"
          className="pointer-events-none absolute inset-x-0 bottom-0 h-10 bg-gradient-to-t from-surface to-transparent"
        />
      ) : null}
    </div>
  ) : null;
  return (
    <>
      {formattedBody ? (
        inlineImages.length > 0 ? <ImageViewerProvider images={inlineImages}>{formattedBody}</ImageViewerProvider> : formattedBody
      ) : htmlRefused ? (
        <div data-letter-body="" data-letter-html="refused" className="min-w-0 whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          {letter.html}
        </div>
      ) : markdown ? (
        <div
          data-letter-body=""
          data-letter-markdown=""
          className={clsx(
            'min-w-0 max-w-full text-sm leading-relaxed text-foreground',
            cut ? 'relative max-h-[15rem] overflow-hidden' : 'overflow-x-auto',
          )}
        >
          <Markdown content={text} untrusted className="vr-markdown--inherit-size" />
          {cut ? (
            <div
              aria-hidden="true"
              className="pointer-events-none absolute inset-x-0 bottom-0 h-10 bg-gradient-to-t from-surface to-transparent"
            />
          ) : null}
        </div>
      ) : (
        <div data-letter-body="" className="min-w-0 whitespace-pre-wrap break-words text-sm leading-relaxed text-foreground">
          <LetterText text={cutByLines ? firstLines(text, SHOWN) : text} marked={!letter.mine && (letter.who.kind === 'address' || letter.who.kind === 'person')} />
        </div>
      )}
      {letter.cut ? (
        <p data-letter-cut="" className="text-xs leading-relaxed text-muted">
          {t(unreadable ? 'contacts.mailFriends.paper.unreadable' : 'contacts.mailFriends.paper.cut')}
        </p>
      ) : null}
      {cut ? (
        <button
          type="button"
          data-letter-whole=""
          onClick={() => setWhole(true)}
          className="self-start text-xs font-medium text-mint-ink underline-offset-4 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {/* How many lines follow is known of bare text alone; rich bodies are clamped by height. */}
          {cutByLines && !rich ? t('contacts.mail.send.wholeText', { count: lines.length - SHOWN }) : t('contacts.mail.send.showAll')}
        </button>
      ) : null}
      <LetterFiles
        files={letter.files}
        veiled={veiled}
        inText={htmlResult?.inlineFiles}
        ours={letter.mine && usesMarkdownBody(letter)}
        listEveryFile={hasHtml && !htmlRefused}
        later={letter.later}
        until={letter.laterUntil}
        letterId={letter.id}
        onChanged={onFilesChanged}
      />
      {/* What stayed behind stands with the files, in their form, and says so itself. */}
      {left.length > 0 || moreLeft > 0 ? (
        <div data-letter-left="" className={clsx('flex flex-col gap-1.5', !filesShown && 'mt-1 border-t border-border pt-3')}>
          {left.map((file, index) => (
            // Two files of one name can stay behind.
            <div key={`${index}:${file.name}`} title={t('contacts.mail.thread.leftWhy')} className="my-1 flex min-w-0 items-center gap-3">
              <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-dashed border-border-strong text-muted">
                <FileX aria-hidden="true" className="size-5" />
              </span>
              <span className="flex min-w-0 flex-1 flex-col">
                <bdi className="truncate text-[13px] font-semibold text-muted">{sanitizeDisplayText(file.name)}</bdi>
                <span data-not-words="" className="font-mono text-[10px] text-muted">
                  {fileMeta(file)}
                </span>
              </span>
              <span className="shrink-0 text-xs text-muted">{t('contacts.mail.thread.left')}</span>
            </div>
          ))}
          {moreLeft > 0 ? <p className="text-xs text-muted">{t('contacts.mail.thread.moreLeft', { count: moreLeft })}</p> : null}
        </div>
      ) : null}
    </>
  );
}

/** Why this letter asks him first, under the address it goes to: the most important lines on it. That it looks
 *  like somebody he knows is the one warning. */
function AsksWhy({ letter, partner, inContacts }: { letter: MailLetter; partner: string; inContacts: boolean }) {
  const { t } = useTranslation();
  const why = letter.asksWhy ?? 'stranger';
  // True in every state that shows it: once he has added the address, the line about Contacts is gone.
  const words =
    why === 'stranger'
      ? inContacts ? null : t(letter.first ? 'contacts.mail.send.why.strangerFirst' : 'contacts.mail.send.why.stranger')
      : why === 'automatic' ? t('contacts.mail.send.why.automatic')
        : why === 'one_automatic' ? t('contacts.mail.send.why.oneAutomatic') : t('contacts.mail.send.why.complained', { partner });
  if (!words && !letter.lookalike) return null;
  return (
    <div data-asks-why={why} className="flex flex-col gap-1.5 text-xs leading-relaxed">
      {words ? <p className="text-foreground">{words}</p> : null}
      {letter.lookalike ? (
        <p data-send-warning="lookalike" className="flex items-start gap-2 font-medium text-gold-ink">
          <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
          <bdi className="break-all">{t('contacts.mail.send.lookalike', { name: letter.lookalike.name, address: letter.lookalike.address })}</bdi>
        </p>
      ) : null}
    </div>
  );
}

/** To another Avibe: how far it got, as a single letter says it today. */
function Delivery({ of }: { of: NonNullable<MailLetter['delivery']> }) {
  const { t } = useTranslation();
  return (
    <p data-letter-delivery={of} role="status" className={clsx('text-xs font-medium', NOT_DELIVERED.has(of) ? 'text-destructive-ink' : 'text-muted')}>
      {t(EXCHANGED_STATE_KEYS[of]).replace(/[。.]\s*$/, '')}
    </p>
  );
}

/** Its files go before it, all together: how far they are, or why they rest, and that the letter waits for them. */
function FilesOnTheirWay({ up, now }: { up: FilesUp; now: number }) {
  const { t } = useTranslation();
  const { tone, lines } = filesUpWords(up, now, t);
  return (
    // The hundredths are not read out one by one: only that it stopped, or ended, is.
    <div data-files-up={up.why ?? 'goes'} role={tone === 'goes' ? undefined : 'status'} className="flex flex-col gap-0.5 text-xs leading-relaxed">
      <p className={clsx('flex items-start gap-2 font-medium', tone === 'ended' ? 'text-destructive-ink' : tone === 'his' ? 'text-gold-ink' : 'text-foreground')}>
        {tone === 'his' ? <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" /> : null}
        <span className="min-w-0 [overflow-wrap:anywhere]">{lines[0]}</span>
      </p>
      {lines.slice(1).map((line) => (
        <p key={line} className={clsx('text-muted', tone === 'his' && 'pl-[22px]')}>{line}</p>
      ))}
    </div>
  );
}

/** Above this the files take long enough that he is told before he presses. */
const LARGE = 25_000_000;

/** What he can do about a letter of ours that waits, and how it ended. One tap decides one thing. */
function resolvedSendFrom(letter: MailLetter, chosen: string | null): string | undefined {
  const froms = letter.froms ?? [];
  return froms.find((item) => item === chosen) ?? froms[0];
}

function SendDecision({
  letter,
  partner,
  now,
  inContacts,
  addsHere,
  deciding,
  changed,
  from,
  onChooseFrom,
  onAddPerson,
  onDecide,
}: {
  letter: MailLetter;
  partner: string;
  now: number;
  inContacts: boolean;
  /** Adding to Contacts stands once: beside Send only where the thread's head does not offer it (the card in a
   *  chat, a thread we began). */
  addsHere: boolean;
  deciding: 'send' | 'decline' | null;
  changed: boolean;
  from?: string;
  onChooseFrom: (address: string) => void;
  onAddPerson?: (address: string) => void;
  onDecide?: SendAnswer;
}) {
  const { t } = useTranslation();
  const state = letter.state ?? 'asks';
  const froms = letter.froms ?? [];
  const warning = letter.lookalike ?? null;
  // Somebody at an Avibe becomes a friend by asking there, and the other side has to agree: a press here could not do that.
  const outside = letter.who.kind === 'address' || letter.who.kind === 'person';
  const stranger = addsHere && outside && (letter.asksWhy ?? 'stranger') === 'stranger';
  const together = letter.files.reduce((all, file) => all + file.size, 0);
  // He let it go to another Avibe: from then on it is on its way like every letter there.
  if (letter.up) return <FilesOnTheirWay up={letter.up} now={now} />;
  if (letter.delivery) return <Delivery of={letter.delivery} />;
  if (state !== 'asks') {
    const tone = stateTone(letter);
    return (
      <p data-send-state={state} role="status" className={clsx('flex h-8 items-center gap-1.5 text-xs font-medium', tone ?? 'text-muted')}>
        {t(SEND_STATE_KEYS[state], { partner })}
        {letter.stateAt && state !== 'sending' ? <span className="font-normal tabular-nums text-muted">{letterTime(letter.stateAt, now, t)}</span> : null}
      </p>
    );
  }
  return (
    <div data-send-decision="" className="flex flex-col gap-2.5">
      {changed ? (
        <p data-send-changed="" role="alert" className="flex items-start gap-2 text-xs font-medium leading-relaxed text-gold-ink">
          <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
          {t('contacts.mail.send.changed')}
        </p>
      ) : null}
      {/* With one address the letter's head says it. */}
      {from && froms.length > 1 ? (
        <SentFrom address={from} value={from} options={froms.map((item) => ({ value: item, label: item }))} disabled={deciding !== null} onChoose={onChooseFrom} />
      ) : null}
      {!outside && together > LARGE ? (
        <p data-send-files="" className="text-xs leading-relaxed text-foreground">{t('contacts.mail.files.before', { size: formatBytes(together) })}</p>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {/* A page that warns pushes no answer: under a warning both answers are plain. */}
        <Button
          type="button"
          variant={warning ? 'secondary' : 'default'}
          size="sm"
          className={CARD_BUTTON}
          data-send="send"
          disabled={deciding !== null}
          onClick={() => onDecide?.(letter.id, 'send', from !== froms[0] ? from : undefined)}
        >
          {t('contacts.mail.send.send')}
        </Button>
        <Button type="button" variant="secondary" size="sm" className={CARD_BUTTON} data-send="decline" disabled={deciding !== null} onClick={() => onDecide?.(letter.id, 'decline')}>
          {t('contacts.mail.send.dontSend')}
        </Button>
        {stranger ? <span aria-hidden="true" className="mx-1 h-5 w-px bg-border" /> : null}
        {!stranger ? null : inContacts ? (
          <span data-send-added="" className="inline-flex h-8 items-center gap-1.5 px-1 text-xs font-medium text-muted">
            <Check aria-hidden="true" className="size-3.5 text-mint-ink" />
            {t('contacts.mail.thread.added')}
          </span>
        ) : (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className={clsx('text-muted', CARD_BUTTON)}
            data-send="add"
            disabled={deciding !== null}
            title={t('contacts.mail.send.addHint')}
            onClick={() => onAddPerson?.(letter.who.address)}
          >
            <UserPlus aria-hidden="true" />
            {t('contacts.mailFriends.strangers.add')}
          </Button>
        )}
      </div>
      <p className="text-xs leading-relaxed text-muted">{t('contacts.mail.send.cannotEdit', { partner })}</p>
    </div>
  );
}

/** Nearest vertical scroll container holding `el` (an overflow pane in AppShell or the document itself). */
function findScrollContainer(el: HTMLElement): HTMLElement | null {
  let node = el.parentElement;
  while (node && node !== document.documentElement) {
    const overflowY = window.getComputedStyle(node).overflowY;
    if ((overflowY === 'auto' || overflowY === 'scroll' || overflowY === 'overlay') && node.scrollHeight > node.clientHeight) {
      return node;
    }
    node = node.parentElement;
  }
  return (document.scrollingElement as HTMLElement | null) ?? document.documentElement;
}

/** One letter in a thread, open or folded, keeping one mounted `<li>` and one `LetterHeadRow` across toggles
 *  so keyboard focus never drops and the chevron rotates cleanly. */
function ThreadLetter({
  letter,
  thread,
  now,
  expanded,
  finePointer,
  inContacts,
  addsHere,
  deciding,
  changed,
  onToggle,
  onTalk,
  onOpenCard,
  onOpenPartner,
  onOpenPerson,
  onFilesChanged,
  onAddPerson,
  onDecide,
  headRef,
}: {
  letter: MailLetter;
  thread: MailThread;
  now: number;
  expanded: boolean;
  finePointer: boolean;
  inContacts: boolean;
  addsHere: boolean;
  deciding: 'send' | 'decline' | null;
  changed: boolean;
  onToggle: () => void;
  onTalk?: (letterId: string) => void;
  onOpenCard?: (who: MailParty) => void;
  onOpenPartner?: () => void;
  onOpenPerson?: (who: MailParty) => void;
  onFilesChanged?: () => void;
  onAddPerson?: (address: string) => void;
  onDecide?: SendAnswer;
  headRef?: (el: HTMLDivElement | null) => void;
}) {
  const { t } = useTranslation();
  const bodyId = useId();
  const [chosenFrom, setChosenFrom] = useState<string | null>(null);
  // Once it is decided the letter says itself how it went, whoever decided it and wherever.
  const state = letter.mine ? letter.state ?? null : null;
  // Only a letter that asks waits for him. One that is being sent is a letter like the others, with its line.
  const waits = state === 'asks';
  const activeFrom = waits ? resolvedSendFrom(letter, chosenFrom) : undefined;
  const tone = stateTone(letter);
  return (
    <li
      data-letter={letter.id}
      data-letter-open={expanded ? '' : undefined}
      data-letter-waits={waits ? '' : undefined}
      // What has not gone out yet stands on a soft tint, so nobody takes it for a letter that was sent.
      className={clsx('flex min-w-0 flex-col', waits && 'bg-mint-soft/40')}
    >
      <LetterHeadRow
        letter={letter}
        partner={thread.partner}
        box={thread.box}
        now={now}
        expanded={expanded}
        bodyId={bodyId}
        chosenFrom={activeFrom}
        onToggle={onToggle}
        onOpenCard={onOpenCard}
        onOpenPartner={onOpenPartner}
        onOpenPerson={onOpenPerson}
        headRef={headRef}
      />
      {expanded ? (
        <div id={bodyId} className="flex min-w-0 flex-col gap-3 px-4 pb-4 pt-1 md:px-5">
          {waits ? <p data-letter-asks="" className="text-xs font-semibold text-mint-ink">{t(SEND_STATE_KEYS.asks)}</p> : null}
          {state === 'asks' ? <AsksWhy letter={letter} partner={thread.partner.name} inContacts={inContacts} /> : null}
          {letter.mine && letter.otherSubject && letter.subject ? (
            // The thread's subject stands on top. This one goes out under another, and that is part of what he says yes to.
            <h3 data-letter-subject="" className="break-words text-sm font-semibold leading-snug text-foreground">
              <bdi>{sanitizeDisplayText(letter.subject).trim()}</bdi>
            </h3>
          ) : null}
          {state && !waits && state !== 'sent' ? (
            <p data-letter-state={state} role="status" className={clsx('text-xs font-medium', tone ?? 'text-muted')}>
              {t(SEND_STATE_KEYS[state], { partner: thread.partner.name })}
            </p>
          ) : null}
          {letter.mine && letter.up ? <FilesOnTheirWay up={letter.up} now={now} /> : letter.mine && letter.delivery ? <Delivery of={letter.delivery} /> : null}
          <LetterBody letter={letter} veiled={thread.box === 'junk' || (Boolean(letter.who.known) && !letter.who.proven)} onFilesChanged={onFilesChanged} />
          {waits ? (
            <SendDecision
              letter={letter}
              partner={thread.partner.name}
              now={now}
              inContacts={inContacts}
              addsHere={addsHere}
              deciding={deciding}
              changed={changed}
              from={activeFrom}
              onChooseFrom={setChosenFrom}
              onAddPerson={onAddPerson}
              onDecide={onDecide}
            />
          ) : null}
          {/* What one does after reading a letter stands under it, and is about this one: also one of ours, once it
              does not wait for his answer any more. */}
          {!waits && onTalk ? (
            <div data-letter-talk="" className="flex">
              <Explained on={finePointer} hint={t('contacts.mail.thread.talkHint', { partner: thread.partner.name })}>
                <TalkButton partner={thread.partner.name} onTalk={() => onTalk(letter.id)} />
              </Explained>
            </div>
          ) : null}
        </div>
      ) : null}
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
  onAddPerson,
  onBlock,
  onNotJunk,
  onNotJunkAll,
  onOpenCard,
  onOpenPartner,
  onOpenPerson,
  onEarlier,
  loadingEarlier = false,
  onFilesChanged,
  inContacts,
  onDecide,
  partnerGone = false,
  deciding = null,
  changedLetterId = null,
}: ThreadViewProps) {
  const { t, i18n } = useTranslation();
  const language = i18n.resolvedLanguage ?? i18n.language;
  const headElsRef = useRef<Map<string, HTMLDivElement>>(new Map());
  const pendingPinRef = useRef<{ id: string; top: number; scrollEl: HTMLElement | null; padded: boolean } | null>(null);
  const cushionScrollElRef = useRef<HTMLElement | null>(null);
  const [bottomCushion, setBottomCushion] = useState(0);

  const toggleWithPin = (letterId: string) => {
    const headEl = headElsRef.current.get(letterId);
    if (headEl) {
      const scrollEl = findScrollContainer(headEl);
      pendingPinRef.current = { id: letterId, top: headEl.getBoundingClientRect().top, scrollEl, padded: false };
      if (scrollEl) cushionScrollElRef.current = scrollEl;
    }
    onToggle(letterId);
  };

  // Keep the toggled head under the user's finger: adjust `scrollTop` by any vertical shift, and if folding a long
  // letter near the end of the page shrinks the container below `scrollTop + clientHeight`, add an outer bottom
  // cushion for the shortfall so the row still stays put (then shrink that cushion back to 0 as the user scrolls up).
  useLayoutEffect(() => {
    const pin = pendingPinRef.current;
    if (!pin) return;
    const headEl = headElsRef.current.get(pin.id);
    const scrollEl = pin.scrollEl;
    if (!headEl || !scrollEl) {
      pendingPinRef.current = null;
      return;
    }
    const delta = headEl.getBoundingClientRect().top - pin.top;
    if (Math.abs(delta) > 0.5) {
      scrollEl.scrollTop += delta;
      const remaining = headEl.getBoundingClientRect().top - pin.top;
      if (remaining > 0.5 && !pin.padded) {
        pin.padded = true;
        setBottomCushion((prev) => prev + Math.ceil(remaining));
        return;
      }
    }
    pendingPinRef.current = null;
  }, [open, bottomCushion]);

  // Release any temporary bottom cushion cleanly as the user scrolls back up or unfolds content.
  useEffect(() => {
    if (bottomCushion <= 0) return;
    const scrollEl = cushionScrollElRef.current;
    if (!scrollEl) return;
    const isDoc = scrollEl === document.scrollingElement || scrollEl === document.documentElement;
    const target: EventTarget = isDoc ? window : scrollEl;
    const reclaim = () => {
      const maxScroll = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight);
      const slack = Math.max(0, maxScroll - scrollEl.scrollTop);
      if (slack > 0.5) {
        setBottomCushion((prev) => Math.max(0, prev - Math.floor(slack)));
      }
    };
    target.addEventListener('scroll', reclaim, { passive: true });
    return () => target.removeEventListener('scroll', reclaim);
  }, [bottomCushion]);

  const people = threadPeople(thread);
  // Why the thread lies where it lies, and every warning, is about the one who wrote the newest letter that came.
  const about = thread.about ?? [...thread.letters].reverse().find((letter) => !letter.mine)?.who ?? people[0];
  const aboutDomain = about.address.split('@').pop() ?? '';
  const nobody = about.nobody === true || thread.addable === false;
  const partner = thread.partner.name;
  // The name the mail was written to, when nobody here has it.
  const written = thread.partner.name.split('@')[0];
  const subject = sanitizeDisplayText(thread.subject).trim();
  const strange = thread.box === 'strangers';
  const junk = thread.box === 'junk';
  const posing = thread.reason === 'outside_posing' || thread.reason === 'outside_unchecked';
  // A warning stands under the subject: it uses a name he knows without proof, or its key is another than before.
  const warned = posing || thread.reason === 'new_key';
  // He knows the address, but its domain offers no proof: it lies with the strangers and is in Contacts all the same.
  const waits = thread.reason === 'outside_waits';
  // Of a long thread the middle is one line: the first, that line, the two before the newest, the newest.
  const KEEP = 4;
  const folded = !unfolded && thread.letters.length > KEEP + 2 ? thread.letters.length - 1 - 3 : 0;

  // Once our partner has written in it, nobody can say the partner was not woken.
  const oursIn = thread.ours ?? thread.letters.some((letter) => letter.mine);
  // He added the person from this head: the button says so in its place, and nothing moves under the finger.
  const [addedHere, setAddedHere] = useState<string | null>(null);
  const headAdds = strange && !posing && !waits && !nobody && Boolean(onAddPerson);
  const headAdded = addedHere === thread.id;

  // Under the subject: whole sentences, each on a line of its own, then one line of short facts.
  const sentences: string[] = [];
  const status: string[] = [];
  // What is said of a stranger is true of this one: he is not in Contacts, one that waits for proof is in Contacts and says why it lies here, a mail without a sender says so.
  if (strange && !warned) {
    if (waits) sentences.push(t('contacts.mailFriends.strangers.outside.facts.waits', { partner }));
    else if (nobody && about.kind !== 'stranger') sentences.push(t('contacts.mailFriends.strangers.outside.facts.nobody', { partner })); // Another Avibe always has an address.
    else if (oursIn) status.push(t('contacts.mail.thread.notInContacts')); // Whom our partner has written to may well wake it.
    else sentences.push(t('contacts.mail.thread.stranger'));
  }
  // Our partner wrote to another Avibe that is not in Contacts: its letters lie among all the others, and say what they are.
  // Only once one has come: before that there is nothing whose sender could be spoken of.
  const came = Boolean(thread.about) || thread.letters.some((letter) => !letter.mine);
  if (thread.box === 'all' && came && about.kind === 'stranger') sentences.push(t('contacts.mailFriends.exchanged.fromStranger', { avibe: aboutDomain }));
  // Junk: why it lies here, that no partner was told, and who judged it. What he blocked himself needs no sentence.
  if (junk) {
    if (thread.reason === 'spam') sentences.push(t('contacts.mailFriends.quiet.letter.factsSpam', { partner }));
    else if (thread.reason === 'advertising') sentences.push(t('contacts.mailFriends.quiet.letter.factsAdvertising', { partner }));
    else if (thread.reason === 'scam') sentences.push(t('contacts.mailFriends.quiet.letter.factsScam', { partner }));
    else if (thread.reason === 'virus') {
      sentences.push(thread.partner.bot ? t('contacts.mailFriends.quiet.letter.factsVirus', { partner }) : t('contacts.mailFriends.quiet.letter.factsVirusNoName', { name: written }));
    } else if (thread.reason === 'no_name') sentences.push(t('contacts.mailFriends.quiet.letter.factsNoName', { name: written }));
    else if (thread.reason) status.push(t(senderReasonKey(thread.reason), { name: about.address, domain: aboutDomain }));
  }
  // Somebody he knows, or somebody posing as him: how to make sure.
  if (strange && (posing || waits || thread.reason === 'new_key')) sentences.push(t('contacts.mailFriends.strangers.askElsewhere'));
  if (thread.deleteOn) status.push(t('contacts.mail.thread.deletedOn', { day: dayOf(thread.deleteOn, now, t) }));
  // The short facts, joined as the language joins them.
  const statusLine = status.reduce((all, each) => (all ? t('contacts.mail.thread.statusJoin', { first: all, second: each }) : each), '');
  const talk = junk ? undefined : onTalk;

  const addHint = t('contacts.mailFriends.strangers.addHint', { partner });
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
            // The answer first: an address can be refused, and one whose key is another than he knew needs his word in the window for adding.
            void Promise.resolve(onAddPerson(about.address)).then((added) => {
              if (added !== false) setAddedHere(thread.id);
            });
          }}
        >
          <UserPlus aria-hidden="true" />
          {t('contacts.mailFriends.strangers.add')}
        </Button>
      </Explained>,
    );
  } else if (headAdded) {
    acts.push(
      <span key="added" data-thread-added="" role="status" className="inline-flex h-9 items-center gap-1.5 text-xs font-medium text-muted md:h-8">
        <Check aria-hidden="true" className="size-3.5 text-mint-ink" />
        {t('contacts.mail.thread.added')}
      </span>,
    );
  }
  if (strange && onBlock && thread.blockable !== false && !nobody) {
    hints.push(blockHint);
    // Alone in the row it has no ground of its own: its sign stands on the sheet's left edge, not a padding inside it.
    const alone = acts.length === 0;
    // A page that warns pushes no answer: under a warning, adding and blocking are buttons of one weight.
    const even = warned && !alone;
    acts.push(
      <Explained key="block" on={finePointer} hint={blockHint}>
        <Button
          type="button"
          variant={even ? 'secondary' : 'ghost'}
          size="sm"
          className={clsx(!even && 'text-muted', CARD_BUTTON, alone && '-ml-4 md:-ml-3')}
          data-thread-act="block"
          onClick={() => onBlock(about)}
        >
          <Ban aria-hidden="true" />
          {t('contacts.mailFriends.strangers.block')}
        </Button>
      </Explained>,
    );
  }
  if (junk && partnerGone) {
    // Nobody to hand it over to: the sentence stands where the button would.
    acts.push(
      <p key="gone" data-thread-partner-gone="" className="flex min-h-9 items-center text-xs leading-relaxed text-muted md:min-h-8">
        {t('contacts.mailFriends.quiet.letter.noPartner', { partner })}
      </p>,
    );
  } else if (junk && onNotJunk) {
    // What he blocked himself, and what had a virus, was not judged to be junk: handing it over says no more than that.
    const judged = thread.reason !== 'blocked' && thread.reason !== 'virus';
    acts.push(
      <Button key="notjunk" type="button" variant="secondary" size="sm" className={CARD_BUTTON} data-thread-act="notjunk" onClick={onNotJunk}>
        <Forward aria-hidden="true" />
        {judged ? t('contacts.mailFriends.quiet.letter.notJunkHandOver', { partner }) : t('contacts.mailFriends.quiet.letter.handOver', { partner })}
      </Button>,
    );
  }
  if (junk && onNotJunkAll) {
    acts.push(
      // On a phone it stands on a line of its own, its sign on the sheet's left edge like every act that has no ground.
      <Button key="notjunkall" type="button" variant="ghost" size="sm" className={clsx('text-muted max-md:-ml-4', CARD_BUTTON)} data-thread-act="notjunkall" onClick={onNotJunkAll}>
        <MailCheck aria-hidden="true" />
        {t('contacts.mail.notJunkAll')}
      </Button>,
    );
  }

  return (
    <div className="flex w-full min-w-0 flex-col gap-3" style={bottomCushion > 0 ? { paddingBottom: bottomCushion } : undefined}>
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
    <div data-thread-open={thread.id} className="flex w-full min-w-0 flex-col overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0">
      <header className="flex flex-col gap-3 px-4 pb-4 pt-4 md:px-5 md:pt-5">
        <div className="flex flex-col gap-1">
          <h2 data-thread-subject="" className="break-words text-xl font-semibold leading-snug text-foreground">
            <bdi>{subject || t('contacts.mail.thread.between', { people: nameList(people.map((who) => (who.nobody ? t('contacts.mail.thread.noSender') : partyName(who))), language), partner })}</bdi>
          </h2>
          {warned ? (
            <p data-thread-status={posing ? 'posing' : 'new_key'} className="flex items-start gap-2 text-xs leading-relaxed text-gold-ink">
              <TriangleAlert aria-hidden="true" className="mt-0.5 size-3.5 shrink-0" />
              <span>
                {posing
                  ? t(thread.reason === 'outside_unchecked' ? 'contacts.mailFriends.strangers.outside.facts.unchecked' : 'contacts.mailFriends.strangers.outside.facts.posing', {
                      name: sanitizeStrangerName(about.known ?? '').trim(),
                      domain: aboutDomain,
                      partner,
                    })
                  : t('contacts.mailFriends.strangers.facts.new_key', { partner })}
              </span>
            </p>
          ) : null}
          {sentences.map((sentence) => (
            <p key={sentence} data-thread-facts="" className="text-xs leading-relaxed text-muted">
              {sentence}
            </p>
          ))}
          {status.length > 0 ? (
            <p data-thread-status="" className="text-xs leading-relaxed text-muted">
              {statusLine}
            </p>
          ) : headAdded ? (
            // The line above the button he has just tapped is no longer true; its room stays, so that the button's
            // answer stands exactly where the finger is.
            <p aria-hidden="true" className="invisible text-xs leading-relaxed">
              {t('contacts.mail.thread.notInContacts')}
            </p>
          ) : null}
        </div>
        {acts.length > 0 ? (
          // The two acts on junk are too long for one line of a phone: there each has its own, never a line broken by chance.
          <div data-thread-acts="" className={clsx('flex gap-2', junk ? 'flex-col items-start md:flex-row md:flex-wrap md:items-center' : 'flex-wrap items-center')}>
            {acts}
            {/* A finger cannot rest on a button: one ⓘ at the row's end says what each of them does. */}
            {!finePointer && hints.length > 0 ? (
              <InfoHint
                label={t('contacts.mail.thread.whatTheButtonsDo')}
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
      <ol className="flex flex-col divide-y divide-border border-t border-border [overflow-anchor:none]">
        {thread.earlier && onEarlier ? (
          <li key="before">
            <button
              type="button"
              data-thread-before=""
              disabled={loadingEarlier}
              onClick={onEarlier}
              className="press-surface flex h-10 w-full items-center px-4 text-left text-xs font-medium text-muted transition-colors hover:bg-wash hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring disabled:opacity-60 md:px-5"
            >
              {loadingEarlier ? t('common.loading') : t('contacts.mail.more')}
            </button>
          </li>
        ) : null}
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
                  <span aria-hidden="true" className="grid w-5 place-items-center">
                    <Ellipsis className="size-4" />
                  </span>
                  {t('contacts.mail.thread.earlier', { count: folded })}
                </button>
              </li>
            ) : null;
          }
          return (
            <ThreadLetter
              key={letter.id}
              letter={letter}
              thread={thread}
              now={now}
              expanded={open.has(letter.id)}
              finePointer={finePointer}
              inContacts={inContacts?.(letter.who.address) ?? false}
              addsHere={!headAdds && !headAdded}
              deciding={deciding?.letterId === letter.id ? deciding.answer : null}
              changed={changedLetterId === letter.id}
              onToggle={() => toggleWithPin(letter.id)}
              onTalk={talk}
              onOpenCard={onOpenCard}
              onOpenPartner={onOpenPartner}
              onOpenPerson={onOpenPerson}
              onFilesChanged={onFilesChanged}
              onAddPerson={onAddPerson}
              onDecide={onDecide}
              headRef={(el) => {
                if (el) headElsRef.current.set(letter.id, el);
                else headElsRef.current.delete(letter.id);
              }}
            />
          );
        })}
      </ol>
    </div>
    </div>
  );
}

export interface SendLetterCardProps {
  /** A letter of ours to an ordinary address, as its thread holds it. */
  letter: MailLetter;
  partner: Partner;
  subject: string;
  /** The letter it answers: who wrote that one, and when. */
  answers?: { name: string; at: string } | null;
  now: number;
  inContacts: boolean;
  deciding?: 'send' | 'decline' | null;
  changed?: boolean;
  onAddPerson?: (address: string) => void;
  onDecide?: SendAnswer;
  onOpenThread?: () => void;
}

/** The same letter as a card in the partner's chat, where approvals stand: there the thread is not around it, so
 *  the card names the subject and which letter it answers. */
export function SendLetterCard({ letter, partner, subject: rawSubject, answers = null, now, inContacts, deciding = null, changed = false, onAddPerson, onDecide, onOpenThread }: SendLetterCardProps) {
  const { t } = useTranslation();
  const [chosenFrom, setChosenFrom] = useState<string | null>(null);
  // Once it is decided the letter says itself how it went, whoever decided it and wherever.
  const state = letter.delivery ? null : letter.state ?? 'asks';
  const activeFrom = state === 'asks' ? resolvedSendFrom(letter, chosenFrom) : undefined;
  const subject = sanitizeDisplayText(rawSubject).trim();
  return (
    <div data-send-card={letter.id} className="flex w-full min-w-0 max-w-xl flex-col gap-3 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0">
      {state === 'asks' ? <p data-letter-asks="" className="text-xs font-semibold text-mint-ink">{t(SEND_STATE_KEYS.asks)}</p> : null}
      <LetterHeadRow letter={letter} partner={partner} now={now} inCard chosenFrom={activeFrom} />
      {state === 'asks' ? <AsksWhy letter={letter} partner={partner.name} inContacts={inContacts} /> : null}
      {subject ? (
        <h3 className="break-words text-base font-semibold leading-snug text-foreground">
          <bdi>{subject}</bdi>
        </h3>
      ) : null}
      <LetterBody letter={letter} clamp />
      {answers && onOpenThread ? (
        <button
          type="button"
          data-send-answers=""
          onClick={onOpenThread}
          className="inline-flex items-center gap-0.5 self-start text-xs text-muted underline-offset-4 hover:text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {t('contacts.mail.send.answersTo', { name: answers.name, day: dayOf(answers.at, now, t) })}
          <ChevronRight aria-hidden="true" className="size-3 shrink-0" />
        </button>
      ) : null}
      <div className="border-t border-border pt-3">
        <SendDecision
          letter={letter}
          partner={partner.name}
          now={now}
          inContacts={inContacts}
          addsHere
          deciding={deciding}
          changed={changed}
          from={activeFrom}
          onChooseFrom={setChosenFrom}
          onAddPerson={onAddPerson}
          onDecide={onDecide}
        />
      </div>
    </div>
  );
}
