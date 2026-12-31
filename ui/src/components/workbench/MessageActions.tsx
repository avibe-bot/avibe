// What one can do with a message that stands there: a tap on its bubble brings the bar, a mouse finds the same beside
// it (ui/design: chat/quote). Links, pictures and buttons in a bubble keep their own tap, and selected words have a
// bar of their own (SelectionQuoteToolbar).
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { Check, Copy, SmilePlus, Square, TextQuote, Undo2, Volume2 } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { canBeQuoted } from '../../lib/messageQuotes';
import { useAtHand } from '../../lib/atHand';
import { BAR_GAP, barRoom, barTop } from '../../lib/barRoom';
import { leavesFrom } from '../../lib/emojiMotion';
import type { Passage } from '../../lib/letters';
import { lightLines } from '../../lib/lightUp';
import { canReadAloud, readAloud, stopAloud, useAloud } from '../../lib/readAloud';
import { keyOf, myReaction } from '../../lib/reactions';
import { useRouteSurfaceActive } from '../../lib/routeSurfaceActivity';
import { cn, copyTextToClipboard } from '../../lib/utils';
import { useReadAloudOffered } from '../../lib/voiceConsent';
import { passageAt, passageBoxes } from '../../lib/wordPlaces';
import { Drawing } from './EmojiDrawing';
import { TodoBarItems, type TodoChatPlace } from './todo/TodoMarks';

const EmojiCatalog = lazy(() => import('./bots/BotEmojiCatalog'));

/** So much above and below the finger stays free of the bar: the words he touched can still be read. */
const FINGER = 56;
/** A bubble's end no further from the finger than this has the bar outside it, and none of its words are covered. */
const NEAR = 200;
/** What was touched may be out of view by so much: a button at the edge can be pressed while its middle is not in view. */
const SLIVER = 40;
/** The press that closed the bar ends in a tap on the same bubble: that one opens nothing. */
const SAME_TAP_MS = 600;
const COPIED_MS = 800;
const SCROLL_KEYS = new Set(['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' ']);
/** The two small buttons beside a bubble, three beside words that can be read aloud, one beside what can only be taken
 *  back, and the gap to them. */
const BESIDE_ONE = 28;
const BESIDE = 58;
const BESIDE_THREE = 88;
const GAP = 6;
const OWN_TAP = 'a, button, input, textarea, select, summary, img, video, audio, [role="button"], [contenteditable="true"]';
const TEXT_FIELD = 'input, textarea, select, [contenteditable="true"]';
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
/** His own messages that the instance still holds, and what takes one back into the input. */
export type TakeBack = { ids: ReadonlySet<string>; run: (message: WorkbenchMessage) => void };
export type EmojiTarget = { id: string; words?: Passage | null };
/** Where the finger or the mouse came down: across the window, and down from the top of the bubble, which may move.
 *  A press by the keyboard or a screen reader may name no point: `null`, the nearest of the bubble in view. */
type Point = { x: number; y: number | null };
const pointOn = (bubble: HTMLElement, x: number, y: number): Point => ({ x, y: x || y ? y - bubble.getBoundingClientRect().top : null });

/** `pickFor`: the message he looks for another emoji for, in the whole set. `aloud`: he may write here, and so may have a
 *  partner's message read aloud, where this Avibe offers it. */
export function MessageActions({ scrollRef, messageById, pickFor, onPickFor, onQuote, onReact, onTakeBack, todoPlace, aloud = false }: MessageDeeds & {
  onTakeBack?: TakeBack;
  scrollRef: RefObject<HTMLElement | null>;
  messageById: ReadonlyMap<string, WorkbenchMessage>;
  pickFor: EmojiTarget | null;
  onPickFor: (target: EmojiTarget | null) => void;
  todoPlace?: TodoChatPlace | null;
  aloud?: boolean;
}) {
  const [open, setOpen] = useState<EmojiTarget & { bubble: HTMLElement; at: Point; emojisOnly?: boolean; held?: boolean } | null>(null);
  const [near, setNear] = useState<{ id: string; bubble: HTMLElement; row: HTMLElement } | null>(null);
  const closed = useRef<{ id: string; at: number } | null>(null);
  const messages = useRef(messageById);
  const canReactRef = useRef(Boolean(onReact));
  const heldIds = useRef(onTakeBack?.ids);
  useLayoutEffect(() => {
    messages.current = messageById;
    canReactRef.current = Boolean(onReact);
    heldIds.current = onTakeBack?.ids;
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
      const held = Boolean(id && heldIds.current?.has(id));
      if (!message || !bubble || !(held || canBeQuoted(message))) return;
      const key = mark ?? passageAt(bubble, event.clientX, event.clientY);
      const words = key === null ? null : message.marks?.find((each) => keyOf(each) === key) ?? null;
      if (words && !canReactRef.current) return;
      if (closed.current?.id === nameOf({ id, words }) && performance.now() - closed.current.at < SAME_TAP_MS) return;
      if (words) lightLines(bubble, passageBoxes(bubble, keyOf(words)).map((box) => within(bubble, box)));
      setOpen({ id, bubble, at: pointOn(bubble, event.clientX, event.clientY), words: words && { text: words.text, nth: words.nth }, emojisOnly: Boolean(words), held });
    };
    const mouse = window.matchMedia?.('(hover: hover) and (pointer: fine)').matches;
    const over = (event: MouseEvent) => {
      const row = rowOf(event.target);
      const id = row?.dataset.messageId;
      const bubble = row?.querySelector<HTMLElement>(BUBBLE);
      if (row && id && bubble && (heldIds.current?.has(id) || canBeQuoted(messages.current.get(id)))) setNear((held) => (held?.bubble === bubble ? held : { id, bubble, row }));
      // Standing by itself, the arrow would be a sign of a message that waits: it goes with the pointer.
      else setNear((before) => (before && heldIds.current?.has(before.id) ? null : before));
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

  // Leaving the chat, for another one too, ends what is being read.
  const room = todoPlace?.sessionId;
  const here = useRouteSurfaceActive();
  useEffect(() => (here ? stopAloud : undefined), [here, room]);
  const canRead = useReadAloudOffered() && aloud && room !== undefined;
  const besideAloud = useAloud(near?.id);
  const read = (message: WorkbenchMessage) => readAloud(room!, message);
  const close = useCallback(() => setOpen(null), []);
  const pressedAway = useCallback((id: string) => {
    closed.current = { id, at: performance.now() };
    setOpen(null);
  }, []);
  const message = open ? messageById.get(open.id) : undefined;
  const beside = near ? messageById.get(near.id) : undefined;
  const hasBarActions = Boolean(onReact || onQuote || todoPlace || message?.text?.trim());
  // Once it has gone out, what the bar offered is over, and no other bar takes its place under his finger.
  const held = open?.held && message && onTakeBack?.ids.has(open.id) ? message : null;
  if (open?.held && !held) setOpen(null);
  const besideHeld = beside && onTakeBack?.ids.has(beside.id) ? beside : null;
  return (
    <>
      {open && held && (
        <MessageBar
          key={nameOf(open)}
          message={held}
          bubble={open.bubble}
          at={open.at}
          scrollRef={scrollRef}
          onTakeBack={onTakeBack!.run}
          onClose={close}
          onPressedAway={pressedAway}
        />
      )}
      {near && besideHeld && near.bubble.isConnected && (
        <BesideBubble bubble={near.bubble} row={near.row} onTakeBack={() => onTakeBack!.run(besideHeld)} reading={false} />
      )}
      {open && !open.held && canBeQuoted(message) && hasBarActions && (
        <MessageBar
          key={nameOf(open)}
          message={message}
          bubble={open.bubble}
          at={open.at}
          scrollRef={scrollRef}
          words={open.words}
          emojisOnly={open.emojisOnly}
          onQuote={onQuote}
          onReact={onReact}
          onRead={canRead && canReadAloud(message) ? read : undefined}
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
          onEmojis={(x, y) => setOpen({ id: near.id, bubble: near.bubble, at: pointOn(near.bubble, x, y), emojisOnly: true })}
          reading={Boolean(besideAloud.phase)}
          onRead={canRead && canReadAloud(beside) ? () => (besideAloud.phase ? stopAloud() : read(beside)) : undefined}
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

function MessageBar({ message, bubble, at, scrollRef, words = null, emojisOnly = false, onQuote, onReact, onRead, onTakeBack, todoPlace, onMore, onClose, onPressedAway }: MessageDeeds & {
  message: WorkbenchMessage;
  bubble: HTMLElement;
  at: Point;
  scrollRef: RefObject<HTMLElement | null>;
  words?: Passage | null;
  emojisOnly?: boolean;
  onRead?: (message: WorkbenchMessage) => void;
  onTakeBack?: (message: WorkbenchMessage) => void;
  todoPlace?: TodoChatPlace | null;
  onMore?: () => void;
  onClose: () => void;
  onPressedAway: (id: string) => void;
}) {
  const { t } = useTranslation();
  const bar = useRef<HTMLDivElement>(null);
  const [copied, setCopied] = useState(false);
  // A row whose items do not fit side by side keeps their words and drops the small icons, the whole row or none: measured
  // as it stands with them, each time the bar comes.
  const row = useRef<HTMLDivElement>(null);
  const [tight, setTight] = useState(false);
  useLayoutEffect(() => {
    const el = row.current;
    if (el && onRead && !tight && el.scrollWidth > el.clientWidth) setTight(true);
  }, [onRead, tight]);
  const reading = useAloud(message.id).phase !== null;
  const name = nameOf({ id: message.id, words });
  // Above or under the bubble where that end is near the finger, on a longer one just over the finger or under it, and
  // always between the title bar and the input box (owner, 2026-12-30). At words: under the end of their last line, so
  // that they stay in sight, and above them only where there is no room.
  const place = useCallback(() => {
    const el = bar.current;
    const chat = scrollRef.current?.getBoundingClientRect();
    if (!el || !chat || !bubble.isConnected) return false;
    const box = bubble.getBoundingClientRect();
    const lines = words ? passageBoxes(bubble, keyOf(words)) : [];
    const [first, last] = [lines[0], lines[lines.length - 1]];
    const touched = last ? { top: first.top, bottom: last.bottom } : at.y === null ? box
      : { top: Math.min(box.top + at.y, box.bottom), bottom: Math.min(box.top + at.y, box.bottom) };
    const y = last ? (first.top + last.bottom) / 2 : Math.max(box.top, chat.top, Math.min(touched.top, chat.bottom));
    const over = (edge: number) => edge - BAR_GAP - el.offsetHeight;
    const under = (edge: number) => edge + BAR_GAP;
    const places = last ? [under(last.bottom), over(first.top)] : [
      ...(y - box.top <= NEAR ? [over(box.top)] : []),
      ...(box.bottom - y <= NEAR ? [under(box.bottom)] : []),
      over(y - FINGER),
      under(y + FINGER),
    ];
    const top = barTop(barRoom(chat, el.offsetHeight), el.offsetHeight, places, y);
    const own = bubble.matches('[data-own-bubble]');
    const x = last ? (own ? first.left : last.right) : Math.max(box.left, Math.min(at.x, box.right));
    el.style.top = `${top}px`;
    el.style.left = `${Math.max(chat.left + BAR_GAP, Math.min(chat.right - el.offsetWidth - BAR_GAP, x - el.offsetWidth / 2))}px`;
    return (!words || Boolean(last)) && touched.bottom >= chat.top - SLIVER && touched.top <= chat.bottom + SLIVER;
  }, [at, bubble, scrollRef, words]);
  useLayoutEffect(() => void place(), [place, tight]);
  // What the page does by itself takes the bar along with the words, until they are out of view: a tap takes the focus
  // from the input box, the keyboard goes, the chat gets higher and scrolls. What he does closes it: a press (a finger
  // scrolls with one), the wheel, a key that scrolls; and so does a chat that gets wider or narrower, or a zoom.
  useEffect(() => {
    const scroller = scrollRef.current;
    const viewport = window.visualViewport;
    const across = () => {
      const chat = scroller?.getBoundingClientRect();
      return `${chat?.left} ${chat?.right} ${viewport?.scale}`;
    };
    const was = across();
    const moved = () => {
      if (across() !== was || !place()) onClose();
    };
    const sized = typeof ResizeObserver === 'undefined' || !scroller ? null : new ResizeObserver(moved);
    if (scroller) sized?.observe(scroller);
    window.addEventListener('scroll', moved, true);
    window.addEventListener('resize', moved);
    viewport?.addEventListener('resize', moved);
    viewport?.addEventListener('scroll', moved);
    return () => {
      sized?.disconnect();
      window.removeEventListener('scroll', moved, true);
      window.removeEventListener('resize', moved);
      viewport?.removeEventListener('resize', moved);
      viewport?.removeEventListener('scroll', moved);
    };
  }, [onClose, place, scrollRef]);
  useEffect(() => {
    const inBar = (event: Event) => event.target instanceof Node && Boolean(bar.current?.contains(event.target));
    const press = (event: Event) => {
      if (!inBar(event)) onPressedAway(name);
    };
    const key = (event: KeyboardEvent) => {
      if (event.key === 'Escape') event.stopPropagation();
      else if (!SCROLL_KEYS.has(event.key) || inBar(event) || (event.target instanceof Element && event.target.closest(TEXT_FIELD))) return;
      onClose();
    };
    const wheel = (event: Event) => {
      if (!inBar(event)) onClose();
    };
    document.addEventListener('pointerdown', press, true);
    document.addEventListener('keydown', key, true);
    document.addEventListener('wheel', wheel, { capture: true, passive: true });
    return () => {
      document.removeEventListener('pointerdown', press, true);
      document.removeEventListener('keydown', key, true);
      document.removeEventListener('wheel', wheel, true);
    };
  }, [name, onClose, onPressedAway]);
  useEffect(() => {
    if (!copied) return undefined;
    const timer = window.setTimeout(onClose, COPIED_MS);
    return () => window.clearTimeout(timer);
  }, [copied, onClose]);
  // With the fifth word in the row they stand a little closer on a phone narrower than 390; without it, as they always did.
  const item = cn('h-9 gap-1.5 rounded-none px-3 text-[13px] font-medium', onRead && 'max-[389px]:px-2.5 max-[374px]:px-2');
  const hasCopy = Boolean(message.text?.trim());
  const hasActionRow = !emojisOnly && Boolean(onQuote || hasCopy || todoPlace || onRead || onTakeBack);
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
            onMore?.();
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
        {onRead ? (
          // The last of the row, after what his hand knows: on a partner's bubble it is the nearest to a right thumb.
          <>
            {onQuote || hasCopy || todoPlace ? <span className="h-5 w-px shrink-0 bg-border" /> : null}
            <Button
              variant="ghost"
              className={item}
              data-bar-read=""
              onClick={() => {
                if (reading) stopAloud();
                else onRead(message);
                onClose();
              }}
            >
              {reading ? <Square className="size-3 fill-current text-muted" /> : <Volume2 className="size-3.5 text-muted" />}
              {t(reading ? 'chat.aloud.stop' : 'chat.aloud.read')}
            </Button>
          </>
        ) : null}
        {onTakeBack ? (
          <>
            {hasCopy ? <span className="h-5 w-px shrink-0 bg-border" /> : null}
            <Button
              variant="ghost"
              className={item}
              data-bar-take-back=""
              onClick={() => {
                onTakeBack(message);
                onClose();
              }}
            >
              <Undo2 className="size-3.5 text-muted" />
              {t('chat.queue.recall')}
            </Button>
          </>
        ) : null}
      </div>}
    </div>,
    document.body,
  );
}

/** With a mouse: beside the bubble under the pointer, on the side where the column is empty. */
function BesideBubble({ bubble, row, onQuote, onEmojis, onRead, onTakeBack, reading }: {
  bubble: HTMLElement;
  row: HTMLElement;
  onQuote?: () => void;
  onEmojis?: (x: number, y: number) => void;
  /** The only one there, beside his own message that has not gone out. */
  onTakeBack?: () => void;
  /** Reads it aloud, or stops reading it. */
  onRead?: () => void;
  reading: boolean;
}) {
  const { t } = useTranslation();
  const buttons = useRef<HTMLDivElement>(null);
  const third = useRef<HTMLButtonElement>(null);
  const hasThird = Boolean(onRead);
  const width = onTakeBack ? BESIDE_ONE : BESIDE;
  const column = bubble.parentElement!;
  useLayoutEffect(() => {
    const el = buttons.current;
    if (!el) return;
    const home = column.getBoundingClientRect();
    const box = bubble.getBoundingClientRect();
    const edges = row.getBoundingClientRect();
    const left = bubble.matches('[data-own-bubble]') ? box.left - GAP - width : box.right + GAP;
    // Never over the words. Where the bubble leaves no room, a tap on it brings the same.
    el.hidden = left < edges.left || left + width > edges.right;
    // The third is the outermost and gives way first: the two before it keep their place at every width.
    if (third.current) third.current.hidden = left + BESIDE_THREE > edges.right;
    el.style.left = `${left - home.left}px`;
    el.style.top = `${box.top - home.top + GAP}px`;
  }, [bubble, column, row, hasThird, width]);
  return createPortal(
    <div ref={buttons} data-message-beside="" className="absolute z-10 flex items-center gap-0.5 [&[hidden]]:hidden">
      {onTakeBack ? (
        <Button
          variant="ghost"
          size="icon"
          data-beside-take-back=""
          aria-label={t('chat.queue.recall')}
          title={t('chat.queue.recall')}
          className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground"
          onClick={onTakeBack}
        >
          <Undo2 className="size-3.5" />
        </Button>
      ) : null}
      {onEmojis ? <Button
        variant="ghost"
        size="icon"
        aria-label={t('chat.react.more')}
        className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground"
        onClick={({ currentTarget }) => {
          const button = currentTarget.getBoundingClientRect();
          onEmojis(button.left + button.width / 2, button.top + button.height / 2);
        }}
      >
        <SmilePlus className="size-3.5" />
      </Button> : null}
      {onQuote ? <Button
        variant="ghost"
        size="icon"
        aria-label={t('chat.selection.quote')}
        className="size-7 rounded-full text-muted hover:bg-surface hover:text-foreground"
        onClick={onQuote}
      >
        <TextQuote className="size-3.5" />
      </Button> : null}
      {onRead ? (
        <Button
          ref={third}
          variant="ghost"
          size="icon"
          data-beside-read=""
          aria-label={t(reading ? 'chat.aloud.stop' : 'chat.aloud.read')}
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
