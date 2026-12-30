// What one can do with a message that stands there: a tap on its bubble brings the bar, a mouse finds the same beside
// it (ui/design: chat/quote). Links, pictures and buttons in a bubble keep their own tap, and selected words have a
// bar of their own (SelectionQuoteToolbar).
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { Check, Copy, SmilePlus, Square, TextQuote, Volume2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { canBeQuoted } from '../../lib/messageQuotes';
import { useAtHand } from '../../lib/atHand';
import { leavesFrom } from '../../lib/emojiMotion';
import type { Passage } from '../../lib/letters';
import { lightLines } from '../../lib/lightUp';
import { canReadAloud, readAloud, stopAloud, useAloud, useAloudAvailable } from '../../lib/readAloud';
import { keyOf, myReaction } from '../../lib/reactions';
import { cn, copyTextToClipboard } from '../../lib/utils';
import { passageAt, passageBoxes } from '../../lib/wordPlaces';
import { Drawing } from './EmojiDrawing';
import { TodoBarItems, type TodoChatPlace } from './todo/TodoMarks';

const EmojiCatalog = lazy(() => import('./bots/BotEmojiCatalog'));

const EDGE = 8;
/** The press that closed the bar ends in a tap on the same bubble: that one opens nothing. */
const SAME_TAP_MS = 600;
const COPIED_MS = 800;
/** The two small buttons beside a bubble, and the gap to them. SCRATCH (the read-aloud lab): a third beside a
 *  partner's words, the first to go where there is no room for three. */
const BESIDE = 58;
const BESIDE_THREE = 88;
const GAP = 6;
const OWN_TAP = 'a, button, input, textarea, select, summary, img, video, audio, [role="button"], [contenteditable="true"]';
const BUBBLE = '[data-message-bubble], [data-own-bubble]';

/** A message, or some words of it, among all that can be pointed at. */
const nameOf = ({ id, words }: EmojiTarget) => (words ? `${id} ${keyOf(words)}` : id);
/** A box of the window, from the bubble's inner edge. */
const within = (bubble: HTMLElement, box: DOMRect) => {
  const home = bubble.getBoundingClientRect();
  const [dx, dy] = [home.left + bubble.clientLeft, home.top + bubble.clientTop];
  return { left: box.left - dx, right: box.right - dx, top: box.top - dy, bottom: box.bottom - dy };
};

const rowOf = (target: EventTarget | null) => (target instanceof Element ? target.closest<HTMLElement>('[data-message-id]') : null);

export type MessageDeeds = {
  onQuote?: (message: WorkbenchMessage) => void;
  /** Put this emoji there, or on these words of it; the same once more takes it back. */
  onReact?: (message: WorkbenchMessage, emoji: string, words?: Passage | null) => void;
};
export type EmojiTarget = { id: string; words?: Passage | null };

/** `pickFor`: the message he looks for another emoji for, in the whole set. */
export function MessageActions({ scrollRef, messageById, pickFor, onPickFor, onQuote, onReact, todoPlace }: MessageDeeds & {
  scrollRef: RefObject<HTMLElement | null>;
  messageById: ReadonlyMap<string, WorkbenchMessage>;
  pickFor: EmojiTarget | null;
  onPickFor: (target: EmojiTarget | null) => void;
  todoPlace?: TodoChatPlace | null;
}) {
  const [open, setOpen] = useState<EmojiTarget & { bubble: HTMLElement; emojisOnly?: boolean } | null>(null);
  const [near, setNear] = useState<{ id: string; bubble: HTMLElement; row: HTMLElement } | null>(null);
  const closed = useRef<{ id: string; at: number } | null>(null);
  const messages = useRef(messageById);
  const canReactRef = useRef(Boolean(onReact));
  useLayoutEffect(() => {
    messages.current = messageById;
    canReactRef.current = Boolean(onReact);
  });

  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return undefined;
    const tapped = (event: MouseEvent) => {
      if (!(event.target instanceof Element)) return;
      const mark = event.target.closest<HTMLElement>('[data-word-mark]')?.dataset.wordMark;
      if (!mark && (event.target.closest(OWN_TAP) || window.getSelection()?.isCollapsed === false)) return;
      const id = rowOf(event.target)?.dataset.messageId;
      const bubble = event.target.closest<HTMLElement>(BUBBLE);
      const message = id && messages.current.get(id);
      if (!message || !bubble || !canBeQuoted(message)) return;
      const key = mark ?? passageAt(bubble, event.clientX, event.clientY);
      const words = key === null ? null : message.marks?.find((each) => keyOf(each) === key) ?? null;
      if (words && !canReactRef.current) return;
      if (closed.current?.id === nameOf({ id, words }) && performance.now() - closed.current.at < SAME_TAP_MS) return;
      if (words) lightLines(bubble, passageBoxes(bubble, keyOf(words)).map((box) => within(bubble, box)));
      setOpen({ id, bubble, words: words && { text: words.text, nth: words.nth }, emojisOnly: Boolean(words) });
    };
    const mouse = window.matchMedia?.('(hover: hover) and (pointer: fine)').matches;
    const over = (event: MouseEvent) => {
      const row = rowOf(event.target);
      const id = row?.dataset.messageId;
      const bubble = row?.querySelector<HTMLElement>(BUBBLE);
      if (row && id && bubble && canBeQuoted(messages.current.get(id))) setNear((held) => (held?.bubble === bubble ? held : { id, bubble, row }));
    };
    const away = () => setNear(null);
    scroller.addEventListener('click', tapped);
    if (mouse) {
      scroller.addEventListener('mouseover', over);
      scroller.addEventListener('mouseleave', away);
    }
    return () => {
      scroller.removeEventListener('click', tapped);
      scroller.removeEventListener('mouseover', over);
      scroller.removeEventListener('mouseleave', away);
    };
  }, [scrollRef]);

  // SCRATCH (the read-aloud lab): leaving the chat, for another one too, ends what is being read.
  const chatId = todoPlace?.sessionId;
  useEffect(() => stopAloud, [chatId]);
  const canSpeak = useAloudAvailable();
  const besideAloud = useAloud(near?.id);
  const close = useCallback(() => setOpen(null), []);
  const pressedAway = useCallback((id: string) => {
    closed.current = { id, at: performance.now() };
    setOpen(null);
  }, []);
  const message = open ? messageById.get(open.id) : undefined;
  const beside = near ? messageById.get(near.id) : undefined;
  const hasBarActions = Boolean(onReact || onQuote || todoPlace || message?.text?.trim());
  const readBeside = canSpeak && canReadAloud(beside) ? beside : null;
  return (
    <>
      {open && canBeQuoted(message) && hasBarActions && (
        <MessageBar
          key={nameOf(open)}
          message={message}
          bubble={open.bubble}
          words={open.words}
          emojisOnly={open.emojisOnly}
          onQuote={onQuote}
          onReact={onReact}
          todoPlace={todoPlace}
          onMore={() => onPickFor(open)}
          onClose={close}
          onPressedAway={pressedAway}
        />
      )}
      {onReact && onQuote && near && canBeQuoted(beside) && near.bubble.isConnected && (
        <BesideBubble
          bubble={near.bubble}
          row={near.row}
          onQuote={() => onQuote(beside)}
          onEmojis={() => setOpen({ id: near.id, bubble: near.bubble, emojisOnly: true })}
          reading={Boolean(besideAloud.phase)}
          onRead={readBeside ? () => (besideAloud.phase ? stopAloud() : readAloud(readBeside)) : undefined}
        />
      )}
      {onReact ? (
        <EmojiPicker message={pickFor ? messageById.get(pickFor.id) : undefined} words={pickFor?.words} onReact={onReact} onClose={() => onPickFor(null)} />
      ) : null}
    </>
  );
}

const EMOJI_BUTTON = 'grid size-10 place-items-center rounded-full p-0 text-xl leading-none';

/** The emojis at hand, and the way to all of them. */
function EmojiRow({ message, words, onReact, onMore }: { message: WorkbenchMessage; words?: Passage | null; onReact: (emoji: string) => void; onMore: () => void }) {
  const { t } = useTranslation();
  const mine = myReaction(message, words);
  const hand = useAtHand();
  return (
    <div className="flex items-center justify-between px-1">
      {hand.map((emoji) => (
        <button key={emoji} type="button" className={EMOJI_BUTTON} aria-pressed={emoji === mine} aria-label={emoji} onClick={(event) => { if (emoji !== mine) leavesFrom(event.currentTarget, emoji); onReact(emoji); }}>
          <Drawing emoji={emoji} size={22} />
        </button>
      ))}
      <button type="button" className={`${EMOJI_BUTTON} text-muted`} aria-label={t('chat.react.more')} onClick={onMore}>
        <SmilePlus className="size-4" aria-hidden="true" />
      </button>
    </div>
  );
}

function EmojiPicker({ message, words, onReact, onClose }: { message?: WorkbenchMessage; words?: Passage | null; onReact: NonNullable<MessageDeeds['onReact']>; onClose: () => void }) {
  const { t } = useTranslation();
  return (
    <Dialog open={Boolean(message)} onOpenChange={(open) => (open ? undefined : onClose())}>
      <DialogContent mobileSheetHeight="tall" closeLabel={t('common.close')} aria-describedby={undefined} className="flex flex-col gap-3 overflow-hidden md:h-[32rem] md:max-w-md">
        <DialogHeader>
          <DialogTitle className="text-sm">{t('chat.react.more')}</DialogTitle>
        </DialogHeader>
        <div className="flex min-h-0 flex-1 flex-col">
          {message && (
            <Suspense fallback={null}>
              <EmojiCatalog
                current={myReaction(message, words)}
                columns={8}
                forMessages
                onPick={(emoji) => {
                  onReact(message, emoji, words);
                  onClose();
                }}
              />
            </Suspense>
          )}
        </div>
      </DialogContent>
    </Dialog>
  );
}

function MessageBar({ message, bubble, words = null, emojisOnly = false, onQuote, onReact, todoPlace, onMore, onClose, onPressedAway }: MessageDeeds & {
  message: WorkbenchMessage;
  bubble: HTMLElement;
  words?: Passage | null;
  emojisOnly?: boolean;
  todoPlace?: TodoChatPlace | null;
  onMore: () => void;
  onClose: () => void;
  onPressedAway: (id: string) => void;
}) {
  const { t } = useTranslation();
  const bar = useRef<HTMLDivElement>(null);
  const row = useRef<HTMLDivElement>(null);
  const [copied, setCopied] = useState(false);
  // SCRATCH (the read-aloud lab): a row whose items do not fit side by side keeps their words and drops the small
  // icons, the whole row or none. Measured as it stands with them, once for each time the bar comes.
  const [tight, setTight] = useState(false);
  useLayoutEffect(() => {
    const el = row.current;
    if (el && !tight && el.scrollWidth > el.clientWidth) setTight(true);
  });
  // SCRATCH (the read-aloud lab): a partner's words can be read aloud, where this Avibe can speak.
  const canSpeak = useAloudAvailable();
  const aloud = useAloud(message.id);
  const canRead = canSpeak && canReadAloud(message);
  const name = nameOf({ id: message.id, words });
  // Above the bubble when there is room, else under it, at its inner corner, and never past the window's edge. At words:
  // under the end of their last line, so that they stay in sight, and above them only where there is no room.
  useLayoutEffect(() => {
    const el = bar.current;
    if (!el) return;
    const lines = words ? passageBoxes(bubble, keyOf(words)) : [];
    const [first, last] = lines.length ? [lines[0], lines[lines.length - 1]] : [bubble.getBoundingClientRect(), bubble.getBoundingClientRect()];
    const end = bubble.matches('[data-own-bubble]') ? first.left : last.right;
    const [above, below] = [first.top - el.offsetHeight - EDGE, last.bottom + EDGE];
    const room = window.innerHeight - el.offsetHeight - EDGE;
    el.style.top = `${lines.length && below <= room ? below : above >= EDGE ? above : Math.min(room, below)}px`;
    el.style.left = `${Math.max(EDGE, Math.min(window.innerWidth - el.offsetWidth - EDGE, end - el.offsetWidth / 2))}px`;
  }, [bubble, words, tight]);
  useEffect(() => {
    const press = (event: Event) => {
      if (event.target instanceof Node && bar.current?.contains(event.target)) return;
      onPressedAway(name);
    };
    const key = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.stopPropagation();
      onClose();
    };
    document.addEventListener('pointerdown', press, true);
    document.addEventListener('keydown', key, true);
    window.addEventListener('scroll', onClose, true);
    window.addEventListener('resize', onClose);
    return () => {
      document.removeEventListener('pointerdown', press, true);
      document.removeEventListener('keydown', key, true);
      window.removeEventListener('scroll', onClose, true);
      window.removeEventListener('resize', onClose);
    };
  }, [name, onClose, onPressedAway]);
  useEffect(() => {
    if (!copied) return undefined;
    const timer = window.setTimeout(onClose, COPIED_MS);
    return () => window.clearTimeout(timer);
  }, [copied, onClose]);
  // Five words in a row: on a phone narrower than 390 they stand a little closer, so that none is cut off. A row
  // without the fifth stands as it always did.
  const item = cn('h-9 gap-1.5 rounded-none px-3 text-[13px] font-medium', canRead && 'max-[389px]:px-2.5 max-[374px]:px-2');
  const hasCopy = Boolean(message.text?.trim());
  const hasActionRow = !emojisOnly && Boolean(onQuote || hasCopy || todoPlace || canRead);
  return createPortal(
    <div
      ref={bar}
      role="toolbar"
      data-message-bar=""
      className="motion-pop-in fixed z-[60] flex w-max max-w-[calc(100vw-16px)] flex-col overflow-hidden rounded-lg border border-edge bg-popover shadow-elevation-2"
    >
      {onReact ? (
        <EmojiRow
          message={message}
          words={words}
          onReact={(emoji) => {
            onReact(message, emoji, words);
            onClose();
          }}
          onMore={() => {
            onMore();
            onClose();
          }}
        />
      ) : null}
      {hasActionRow && <div ref={row} data-bar-row={tight ? 'words' : 'full'} className={cn('flex items-center overflow-x-auto', onReact && 'border-t border-border', tight && '[&_svg]:hidden')}>
        {onQuote ? (
          <Button
            variant="ghost"
            className={item}
            onClick={() => {
              onQuote(message);
              onClose();
            }}
          >
            <TextQuote className="size-3.5 text-muted" />
            {t('chat.selection.quote')}
          </Button>
        ) : null}
        {hasCopy && (
          <>
            {onQuote ? <span className="h-5 w-px bg-border" /> : null}
            {/* Without its icon the word itself answers the tap. */}
            <Button variant="ghost" className={cn(item, tight && copied && 'text-mint-ink')} onClick={() => void copyTextToClipboard(message.text ?? '').then(setCopied)}>
              {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5 text-muted" />}
              {t('chat.selection.copy')}
            </Button>
          </>
        )}
        <TodoBarItems
          message={message}
          place={todoPlace}
          itemClass={item}
          hasLeading={Boolean(onQuote || hasCopy)}
          onDone={onClose}
        />
        {canRead ? (
          // The last of the row, after what his hand knows: on a partner's bubble it is the nearest to a right thumb.
          <>
            {onQuote || hasCopy || todoPlace ? <span className="h-5 w-px shrink-0 bg-border" /> : null}
            <Button
              variant="ghost"
              className={item}
              data-bar-read=""
              onClick={() => {
                if (aloud.phase) stopAloud();
                else readAloud(message);
                onClose();
              }}
            >
              {aloud.phase ? <Square className="size-3 fill-current text-muted" /> : <Volume2 className="size-3.5 text-muted" />}
              {aloud.phase ? t('chat.aloud.stop') : t('chat.aloud.read')}
            </Button>
          </>
        ) : null}
      </div>}
    </div>,
    document.body,
  );
}

/** With a mouse: beside the bubble under the pointer, on the side where the column is empty. */
function BesideBubble({ bubble, row, onQuote, onEmojis, onRead, reading = false }: {
  bubble: HTMLElement;
  row: HTMLElement;
  onQuote: () => void;
  onEmojis: () => void;
  /** Reads it aloud, or stops reading it: beside a partner's words only. */
  onRead?: () => void;
  reading?: boolean;
}) {
  const { t } = useTranslation();
  const buttons = useRef<HTMLDivElement>(null);
  const third = useRef<HTMLButtonElement>(null);
  const column = bubble.parentElement!;
  useLayoutEffect(() => {
    const el = buttons.current;
    if (!el) return;
    const home = column.getBoundingClientRect();
    const box = bubble.getBoundingClientRect();
    const edges = row.getBoundingClientRect();
    const left = bubble.matches('[data-own-bubble]') ? box.left - GAP - BESIDE : box.right + GAP;
    // Never over the words. Where the bubble leaves no room, a tap on it brings the same.
    el.hidden = left < edges.left || left + BESIDE > edges.right;
    // The third is the outermost, and gives way first: the two before it keep their place at every width.
    if (third.current) third.current.hidden = left + BESIDE_THREE > edges.right;
    el.style.left = `${left - home.left}px`;
    el.style.top = `${box.top - home.top + GAP}px`;
  }, [bubble, column, row, onRead]);
  return createPortal(
    <div ref={buttons} data-message-beside="" className="absolute z-10 flex items-center gap-0.5 [&[hidden]]:hidden">
      <Button
        variant="ghost"
        size="icon"
        aria-label={t('chat.react.more')}
        className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground"
        onClick={onEmojis}
      >
        <SmilePlus className="size-3.5" />
      </Button>
      <Button
        variant="ghost"
        size="icon"
        aria-label={t('chat.selection.quote')}
        className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground"
        onClick={onQuote}
      >
        <TextQuote className="size-3.5" />
      </Button>
      {onRead ? (
        <Button
          ref={third}
          variant="ghost"
          size="icon"
          data-beside-read=""
          aria-label={reading ? t('chat.aloud.stop') : t('chat.aloud.read')}
          className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground [&[hidden]]:hidden"
          onClick={onRead}
        >
          {reading ? <Square className="size-3 fill-current" /> : <Volume2 className="size-3.5" />}
        </Button>
      ) : null}
    </div>,
    column,
  );
}
