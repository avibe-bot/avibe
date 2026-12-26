// A draft is what he typed and what he quotes. Everything that keeps a draft (offline, across a conflict, a sign-out, a
// send under way) compares and stores one string and never looks inside, so the quote travels in that string, behind a
// letter nobody can type. Apart they are only here, on the way to the instance and to the page.
const MARK = '\u0000';

/** A message, or the words picked from it. */
export type QuoteTarget = { message_id: string; text: string | null };

export const sameQuote = (one: QuoteTarget | null, other: QuoteTarget | null): boolean => (
  one?.message_id === other?.message_id && (one?.text ?? null) === (other?.text ?? null)
);

export const joinDraft = (text: string, quote: QuoteTarget | null | undefined): string => (
  quote ? `${text}${MARK}${JSON.stringify([quote.message_id, quote.text])}` : text
);

export function splitDraft(draft: string): { text: string; quote: QuoteTarget | null } {
  const at = draft.lastIndexOf(MARK);
  if (at < 0) return { text: draft, quote: null };
  try {
    const [message_id, text] = JSON.parse(draft.slice(at + 1)) as [string, string | null];
    if (typeof message_id === 'string') return { text: draft.slice(0, at), quote: { message_id, text } };
  } catch {
    // Not ours: it is text.
  }
  return { text: draft, quote: null };
}

/** On the device the two stand apart, so that an older version of the page finds the text it knows. */
export function storedDraft<T extends { text: string }>(record: T): T & { quote?: QuoteTarget } {
  const { text, quote } = splitDraft(record.text);
  return quote ? { ...record, text, quote } : record;
}
export function readStoredDraft<T extends { text: string; quote?: QuoteTarget }>(record: T): T {
  const { quote, ...rest } = record;
  return quote && typeof quote.message_id === 'string' ? { ...rest, text: joinDraft(record.text, quote) } as T : record;
}
