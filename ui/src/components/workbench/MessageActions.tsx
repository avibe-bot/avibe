// What one can do with a message that stands there: a tap on its bubble brings the bar, a mouse finds the same beside
// it (ui/design: chat/quote). Links, pictures and buttons in a bubble keep their own tap, and selected words have a
// bar of their own (SelectionQuoteToolbar).
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import { Check, Copy, TextQuote } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '../ui/button';
import type { WorkbenchMessage } from '../../context/ApiContext';
import { canBeQuoted } from '../../lib/messageQuotes';
import { copyTextToClipboard } from '../../lib/utils';

const EDGE = 8;
/** The press that closed the bar ends in a tap on the same bubble: that one opens nothing. */
const SAME_TAP_MS = 600;
const COPIED_MS = 800;
/** One small button beside a bubble, and the gap to it. */
const BESIDE = 28;
const GAP = 6;
const OWN_TAP = 'a, button, input, textarea, select, summary, img, video, audio, [role="button"], [contenteditable="true"]';
const BUBBLE = '[data-message-bubble], [data-own-bubble]';

const rowOf = (target: EventTarget | null) => (target instanceof Element ? target.closest<HTMLElement>('[data-message-id]') : null);

export function MessageActions({ scrollRef, messageById, onQuote }: {
  scrollRef: RefObject<HTMLElement | null>;
  messageById: ReadonlyMap<string, WorkbenchMessage>;
  onQuote: (message: WorkbenchMessage) => void;
}) {
  const [open, setOpen] = useState<{ id: string; bubble: HTMLElement } | null>(null);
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
        <MessageBar key={open.id} message={message} bubble={open.bubble} onQuote={onQuote} onClose={close} onPressedAway={pressedAway} />
      )}
      {near && canBeQuoted(beside) && near.bubble.isConnected && (
        <BesideBubble bubble={near.bubble} row={near.row} onQuote={() => onQuote(beside)} />
      )}
    </>
  );
}

function MessageBar({ message, bubble, onQuote, onClose, onPressedAway }: {
  message: WorkbenchMessage;
  bubble: HTMLElement;
  onQuote: (message: WorkbenchMessage) => void;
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
      <div className="flex items-center">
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
      </div>
    </div>,
    document.body,
  );
}

/** With a mouse: beside the bubble under the pointer, on the side where the column is empty. */
function BesideBubble({ bubble, row, onQuote }: { bubble: HTMLElement; row: HTMLElement; onQuote: () => void }) {
  const { t } = useTranslation();
  const buttons = useRef<HTMLDivElement>(null);
  const column = bubble.parentElement!;
  useLayoutEffect(() => {
    const el = buttons.current;
    if (!el) return;
    const home = column.getBoundingClientRect();
    const box = bubble.getBoundingClientRect();
    const edges = row.getBoundingClientRect();
    const left = bubble.matches('[data-own-bubble]')
      ? Math.max(edges.left, box.left - GAP - BESIDE)
      : Math.min(edges.right - BESIDE, box.right + GAP);
    el.style.left = `${left - home.left}px`;
    el.style.top = `${box.top - home.top + GAP}px`;
  }, [bubble, column, row]);
  return createPortal(
    <div ref={buttons} data-message-beside="" className="absolute z-10 flex items-center">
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
