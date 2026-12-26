// The message he is about to answer, or words picked from it. It stands above the box and is part of the chat's draft:
// the instance keeps it beside the text (`storage/message_quotes.py`), and it goes with the next thing he sends.
import type { MessageQuote } from '../context/ApiContext';
import { getSafeLocalStorage } from './safeStorage';

type Held = { quote: MessageQuote | null; unsaved: boolean };

const quotes = new Map<string, Held>();
/** What the instance was not told yet stays on this device until it is, as the text beside it does. */
const STORED = 'avibe.session-draft-quote.v1.';
const keyOf = (sessionId: string) => STORED + encodeURIComponent(sessionId);
function store(sessionId: string, held: Held) {
  try {
    if (held.unsaved) getSafeLocalStorage()?.setItem(keyOf(sessionId), JSON.stringify(held.quote));
    else getSafeLocalStorage()?.removeItem(keyOf(sessionId));
  } catch {
    // A full or closed storage: this page still holds it.
  }
}
function put(sessionId: string, held: Held) {
  quotes.set(sessionId, held);
  store(sessionId, held);
}
/** What this page holds, or an earlier one left behind. */
function find(sessionId: string): Held | undefined {
  const held = quotes.get(sessionId);
  if (held || sealed) return held;
  try {
    const left = getSafeLocalStorage()?.getItem(keyOf(sessionId));
    const quote = left ? JSON.parse(left) as MessageQuote | null : undefined;
    if (quote === undefined || (quote && typeof quote.message_id !== 'string')) return undefined;
    quotes.set(sessionId, { quote, unsaved: true });
  } catch {
    return undefined;
  }
  return quotes.get(sessionId);
}
/** What a chat without a quote holds. Another one after a sign-out, so that a read begun before it lands on nothing. */
let nothing: Held = { quote: null, unsaved: false };
let sealed = false;
const listeners = new Set<() => void>();
const changed = () => listeners.forEach((listener) => listener());

export const sessionDraftQuotes = {
  subscribe(listener: () => void) {
    listeners.add(listener);
    return () => void listeners.delete(listener);
  },
  get: (sessionId: string): MessageQuote | null => find(sessionId)?.quote ?? null,
  /** He chose it, or put it away. The next save of the draft tells the instance. */
  set(sessionId: string, quote: MessageQuote | null) {
    if (sealed) return;
    put(sessionId, { quote, unsaved: true });
    changed();
  },
  /** It leaves with a message, and the instance clears its own with it. */
  take(sessionId: string): MessageQuote | null {
    const quote = this.get(sessionId);
    if (quote) {
      put(sessionId, { quote: null, unsaved: false });
      changed();
    }
    return quote;
  },
  /** Whose quotes these are. Another one after a sign-out. */
  reader: (): object => nothing,
  /** The message did not leave. Its quote returns to who sent it, unless he has chosen another one. */
  giveBack(sessionId: string, quote: MessageQuote, reader: object) {
    if (reader === nothing && !this.get(sessionId)) this.set(sessionId, quote);
  },
  /** What this page holds now, to tell later whether it is still the same. */
  held: (sessionId: string): Held => find(sessionId) ?? nothing,
  saved(sessionId: string, held: Held) {
    if (quotes.get(sessionId) === held) put(sessionId, { ...held, unsaved: false });
  },
  /** The instance's draft, read while this page changed nothing. */
  read(sessionId: string, before: Held, quote: MessageQuote | null) {
    const held = quotes.get(sessionId) ?? nothing;
    if (sealed || held !== before || held.unsaved || held.quote === quote) return;
    // The same message can read differently by now: taken back, or as the instance shows its first line.
    if (JSON.stringify(held.quote) === JSON.stringify(quote)) return;
    quotes.set(sessionId, { quote, unsaved: false });
    changed();
  },
  /** The reader signed out. Nothing of his is shown to the next one, also not by an answer still on its way. */
  discardAll() {
    sealed = true;
    quotes.clear();
    const storage = getSafeLocalStorage();
    try {
      for (const key of Array.from({ length: storage?.length ?? 0 }, (_, index) => storage!.key(index))) {
        if (key?.startsWith(STORED)) storage!.removeItem(key);
      }
    } catch {
      // Nothing can be read there either.
    }
    nothing = { quote: null, unsaved: false };
    changed();
  },
  reopen() {
    sealed = false;
  },
};

/** What the instance is told of a quote. It finds the words itself, and never takes them from here. */
export const quoteToSend = (quote: MessageQuote) => ({ message_id: quote.message_id, text: quote.selection ?? null });
