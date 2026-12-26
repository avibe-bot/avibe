// The quote that stands above the box of each chat. Keeping it is the draft's matter (`draftWithQuote.ts`); this is only
// what the page shows, as the box is of the text.
import type { MessageQuote } from '../context/ApiContext';
import { splitDraft, type QuoteTarget } from './draftWithQuote';

const shown = new Map<string, MessageQuote>();
/** How a quoted message reads, as far as this page has seen it. A draft names only which one it is. */
const known = new Map<string, MessageQuote>();
const listeners = new Set<() => void>();
let reader = {};

/** What the instance is told of a quote. It finds the words itself, and never takes them from here. */
export const quoteToSend = (quote: MessageQuote): QuoteTarget => ({ message_id: quote.message_id, text: quote.selection ?? null });
const nameOf = ({ message_id, text }: QuoteTarget) => JSON.stringify([message_id, text]);

function show(sessionId: string, quote: MessageQuote | null) {
  if (JSON.stringify(shown.get(sessionId) ?? null) === JSON.stringify(quote)) return;
  if (quote) shown.set(sessionId, quote);
  else shown.delete(sessionId);
  for (const listener of listeners) listener();
}

export const sessionDraftQuotes = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => void listeners.delete(listener);
  },
  get: (sessionId: string): MessageQuote | null => shown.get(sessionId) ?? null,
  target(sessionId: string): QuoteTarget | null {
    const quote = shown.get(sessionId);
    return quote ? quoteToSend(quote) : null;
  },
  /** He chose it, or put it away. Whoever calls this keeps the draft too. */
  set(sessionId: string, quote: MessageQuote | null) {
    if (quote) known.set(nameOf(quoteToSend(quote)), quote);
    show(sessionId, quote);
  },
  /** The draft as it was read, `quote` as the instance shows the one it holds. */
  read(sessionId: string, draft: string, quote: MessageQuote | null | undefined) {
    const { quote: target } = splitDraft(draft);
    if (!target) return show(sessionId, null);
    if (quote && nameOf(quoteToSend(quote)) === nameOf(target)) known.set(nameOf(target), quote);
    show(sessionId, known.get(nameOf(target)) ?? {
      message_id: target.message_id, number: null, author: 'agent', author_name: null, at: '', state: 'ok',
      text: target.text ?? '…', selection: target.text, ...(target.text ? { picked: true } : {}),
    });
  },
  /** Whose quotes these are. Another one after a sign-out. */
  reader: (): object => reader,
  discardAll() {
    reader = {};
    known.clear();
    const had = shown.size > 0;
    shown.clear();
    if (had) for (const listener of listeners) listener();
  },
};
