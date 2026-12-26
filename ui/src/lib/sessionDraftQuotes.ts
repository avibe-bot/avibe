// The message he is about to answer, or words picked from it. It stands above the box and is part of the chat's draft:
// the instance keeps it beside the text (`storage/message_quotes.py`), and it goes with the next thing he sends.
import type { MessageQuote } from '../context/ApiContext';

type Held = { quote: MessageQuote | null; unsaved: boolean };

const quotes = new Map<string, Held>();
const listeners = new Set<() => void>();
const changed = () => listeners.forEach((listener) => listener());

export const sessionDraftQuotes = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => void listeners.delete(listener);
  },
  get: (sessionId: string): MessageQuote | null => quotes.get(sessionId)?.quote ?? null,
  /** He chose it, or put it away. The next save of the draft tells the instance. */
  set(sessionId: string, quote: MessageQuote | null) {
    quotes.set(sessionId, { quote, unsaved: true });
    changed();
  },
  /** It leaves with a message, and the instance clears its own with it. */
  take(sessionId: string): MessageQuote | null {
    const { quote = null } = quotes.get(sessionId) ?? {};
    if (quote) {
      quotes.set(sessionId, { quote: null, unsaved: false });
      changed();
    }
    return quote;
  },
  /** What this page holds now, to tell later whether it is still the same. */
  held: (sessionId: string): Held | undefined => quotes.get(sessionId),
  saved(sessionId: string, held: Held) {
    if (quotes.get(sessionId) === held) quotes.set(sessionId, { ...held, unsaved: false });
  },
  /** The instance's draft, read while this page changed nothing. */
  read(sessionId: string, before: Held | undefined, quote: MessageQuote | null) {
    const held = quotes.get(sessionId);
    if (held !== before || held?.unsaved || (held?.quote ?? null) === quote) return;
    if (held?.quote && quote && JSON.stringify(quoteToSend(held.quote)) === JSON.stringify(quoteToSend(quote))) return;
    quotes.set(sessionId, { quote, unsaved: false });
    changed();
  },
  discardAll() {
    quotes.clear();
    changed();
  },
};

/** What the instance is told of a quote. It finds the words itself, and never takes them from here. */
export const quoteToSend = (quote: MessageQuote) => ({ message_id: quote.message_id, text: quote.selection ?? null });
