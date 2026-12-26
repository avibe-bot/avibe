// What one can do with a message that stands there: a tap on its bubble brings the bar, a mouse finds the same beside
// it (ui/design: chat/quote). Links, pictures and buttons in a bubble keep their own tap, and selected words have a
// bar of their own (SelectionQuoteToolbar).
import { lazy, Suspense, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { Check, Copy, SmilePlus, TextQuote } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../ui/dialog';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { canBeQuoted } from '../../lib/messageQuotes';
import { AT_HAND, REACTION_EMOJIS } from '../../lib/reactionEmojis';
import { myReaction } from '../../lib/reactions';
import { copyTextToClipboard } from '../../lib/utils';
import { Drawing } from './EmojiDrawing';

const EmojiCatalog = lazy(() => import('./bots/BotEmojiCatalog'));

const EDGE = 8;
/** The press that closed the bar ends in a tap on the same bubble: that one opens nothing. */
const SAME_TAP_MS = 600;
const COPIED_MS = 800;
/** The two small buttons beside a bubble, and the gap to them. */
const BESIDE = 58;
const GAP = 6;
const OWN_TAP = 'a, button, input, textarea, select, summary, img, video, audio, [role="button"], [contenteditable="true"]';
const BUBBLE = '[data-message-bubble], [data-own-bubble]';

const rowOf = (target: EventTarget | null) => (target instanceof Element ? target.closest<HTMLElement>('[data-message-id]') : null);

export type MessageDeeds = {
  onQuote: (message: WorkbenchMessage) => void;
  /** Put this emoji there; the same once more takes it back. */
  onReact: (message: WorkbenchMessage, emoji: string) => void;
};

/** `pickFor`: the message he looks for another emoji for, in the whole set. */
export function MessageActions({ scrollRef, messageById, pickFor, onPickFor, onQuote, onReact }: MessageDeeds & {
  scrollRef: RefObject<HTMLElement | null>;
  messageById: ReadonlyMap<string, WorkbenchMessage>;
  pickFor: string | null;
  onPickFor: (messageId: string | null) => void;
}) {
  const [open, setOpen] = useState<{ id: string; bubble: HTMLElement; emojisOnly?: boolean } | null>(null);
  const [near, setNear] = useState<{ id: string; bubble: HTMLElement; row: HTMLElement } | null>(null);
  const closed = useRef<{ id: string; at: number } | null>(null);
  const messages = useRef(messageById);
  useLayoutEffect(() => {
    messages.current = messageById;
  });

  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return undefined;
    const tapped = (event: MouseEvent) => {
      if (!(event.target instanceof Element) || event.target.closest(OWN_TAP)) return;
      if (window.getSelection()?.isCollapsed === false) return;
      const id = rowOf(event.target)?.dataset.messageId;
      const bubble = event.target.closest<HTMLElement>(BUBBLE);
      if (!id || !bubble || !canBeQuoted(messages.current.get(id))) return;
      if (closed.current?.id === id && performance.now() - closed.current.at < SAME_TAP_MS) return;
      setOpen({ id, bubble });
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

  const close = useCallback(() => setOpen(null), []);
  const pressedAway = useCallback((id: string) => {
    closed.current = { id, at: performance.now() };
    setOpen(null);
  }, []);
  const message = open ? messageById.get(open.id) : undefined;
  const beside = near ? messageById.get(near.id) : undefined;
  return (
    <>
      {open && canBeQuoted(message) && (
        <MessageBar
          key={open.id}
          message={message}
          bubble={open.bubble}
          emojisOnly={open.emojisOnly}
          onQuote={onQuote}
          onReact={onReact}
          onMore={() => onPickFor(open.id)}
          onClose={close}
          onPressedAway={pressedAway}
        />
      )}
      {near && canBeQuoted(beside) && near.bubble.isConnected && (
        <BesideBubble
          bubble={near.bubble}
          row={near.row}
          onQuote={() => onQuote(beside)}
          onEmojis={() => setOpen({ id: near.id, bubble: near.bubble, emojisOnly: true })}
        />
      )}
      <EmojiPicker message={pickFor ? messageById.get(pickFor) : undefined} onReact={onReact} onClose={() => onPickFor(null)} />
    </>
  );
}

const EMOJI_BUTTON = 'grid size-10 place-items-center rounded-full p-0 text-xl leading-none';

/** The emojis at hand, and the way to all of them. */
function EmojiRow({ message, onReact, onMore }: { message: WorkbenchMessage; onReact: (emoji: string) => void; onMore: () => void }) {
  const { t } = useTranslation();
  const mine = myReaction(message);
  return (
    <div className="flex items-center justify-between px-1">
      {AT_HAND.map((emoji) => (
        <button key={emoji} type="button" className={EMOJI_BUTTON} aria-pressed={emoji === mine} aria-label={emoji} onClick={() => onReact(emoji)}>
          <Drawing emoji={emoji} size={26} />
        </button>
      ))}
      <button type="button" className={`${EMOJI_BUTTON} text-muted`} aria-label={t('chat.react.more')} onClick={onMore}>
        <SmilePlus className="size-4" aria-hidden="true" />
      </button>
    </div>
  );
}

function EmojiPicker({ message, onReact, onClose }: { message?: WorkbenchMessage; onReact: MessageDeeds['onReact']; onClose: () => void }) {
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
                current={myReaction(message)}
                columns={8}
                only={REACTION_EMOJIS}
                onPick={(emoji) => {
                  onReact(message, emoji);
                  onClose();
                }}
              />
            </Suspense>
          )}
        </div>
        <p className="text-center text-[11px] text-muted">
          <a href="https://googlefonts.github.io/noto-emoji-animation/" target="_blank" rel="noreferrer" className="hover:underline">Noto Emoji</a>
          {' · Google · '}
          <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noreferrer" className="hover:underline">CC BY 4.0</a>
          {` · ${t('chat.react.changed')}`}
        </p>
      </DialogContent>
    </Dialog>
  );
}

function MessageBar({ message, bubble, emojisOnly = false, onQuote, onReact, onMore, onClose, onPressedAway }: MessageDeeds & {
  message: WorkbenchMessage;
  bubble: HTMLElement;
  emojisOnly?: boolean;
  onMore: () => void;
  onClose: () => void;
  onPressedAway: (id: string) => void;
}) {
  const { t } = useTranslation();
  const bar = useRef<HTMLDivElement>(null);
  const [copied, setCopied] = useState(false);
  // Above the bubble when there is room, else under it, at its inner corner, and never past the window's edge.
  useLayoutEffect(() => {
    const el = bar.current;
    if (!el) return;
    const box = bubble.getBoundingClientRect();
    const own = bubble.matches('[data-own-bubble]');
    const above = box.top - el.offsetHeight - EDGE;
    el.style.top = `${above >= EDGE ? above : Math.min(window.innerHeight - el.offsetHeight - EDGE, box.bottom + EDGE)}px`;
    el.style.left = `${Math.max(EDGE, Math.min(window.innerWidth - el.offsetWidth - EDGE, (own ? box.left : box.right) - el.offsetWidth / 2))}px`;
  }, [bubble]);
  useEffect(() => {
    const press = (event: Event) => {
      if (event.target instanceof Node && bar.current?.contains(event.target)) return;
      onPressedAway(message.id);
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
  }, [message.id, onClose, onPressedAway]);
  useEffect(() => {
    if (!copied) return undefined;
    const timer = window.setTimeout(onClose, COPIED_MS);
    return () => window.clearTimeout(timer);
  }, [copied, onClose]);
  const item = 'h-9 gap-1.5 rounded-none px-3 text-[13px] font-medium';
  return createPortal(
    <div
      ref={bar}
      role="toolbar"
      data-message-bar=""
      className="motion-pop-in fixed z-[60] flex w-max max-w-[calc(100vw-16px)] flex-col overflow-hidden rounded-lg border border-edge bg-popover shadow-elevation-2"
    >
      <EmojiRow
        message={message}
        onReact={(emoji) => {
          onReact(message, emoji);
          onClose();
        }}
        onMore={() => {
          onMore();
          onClose();
        }}
      />
      {!emojisOnly && <div className="flex items-center border-t border-border">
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
        {message.text?.trim() && (
          <>
            <span className="h-5 w-px bg-border" />
            <Button variant="ghost" className={item} onClick={() => void copyTextToClipboard(message.text ?? '').then(setCopied)}>
              {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5 text-muted" />}
              {t('chat.selection.copy')}
            </Button>
          </>
        )}
      </div>}
    </div>,
    document.body,
  );
}

/** With a mouse: beside the bubble under the pointer, on the side where the column is empty. */
function BesideBubble({ bubble, row, onQuote, onEmojis }: { bubble: HTMLElement; row: HTMLElement; onQuote: () => void; onEmojis: () => void }) {
  const { t } = useTranslation();
  const buttons = useRef<HTMLDivElement>(null);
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
    el.style.left = `${left - home.left}px`;
    el.style.top = `${box.top - home.top + GAP}px`;
  }, [bubble, column, row]);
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
    </div>,
    column,
  );
}
