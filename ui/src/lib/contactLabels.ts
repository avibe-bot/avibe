// The user's own words on those in 通讯录, people and partners alike (`core/contact_labels.py`).

/** Each label with when it was first made: every list has them in that order. */
export type ContactLabels = Readonly<Record<string, string>>;

/** A change, never the whole list: a partner may give one at the same moment. */
export interface ContactLabelsChange {
  give: string[];
  take: string[];
}

/** As the server's `LONGEST`. */
export const CONTACT_LABEL_MAX_LENGTH = 16;

/** Absent where there is none, and from a server older than the labels. */
export function parseContactLabels(raw: unknown): ContactLabels | undefined {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return undefined;
  const labels = Object.entries(raw).filter((entry): entry is [string, string] => typeof entry[1] === 'string');
  return labels.length > 0 ? Object.fromEntries(labels) : undefined;
}

/** A label may be any word, also one that every object answers to, like `constructor`. */
export const hasWord = (words: object | undefined, word: string): boolean => words !== undefined && Object.hasOwn(words, word);

export function changeContactLabels(labels: ContactLabels | undefined, { give, take }: ContactLabelsChange): ContactLabels {
  const now = new Date().toISOString();
  return {
    ...Object.fromEntries(Object.entries(labels ?? {}).filter(([word]) => !take.includes(word))),
    ...Object.fromEntries(give.map((word) => [word, hasWord(labels, word) ? labels![word] : now])),
  };
}
