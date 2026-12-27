// The words of a message as its bubble shows them, letter by letter, and where each of them stands. Spaces do not count:
// a line break here is a space there. Nor does a `|`, which stands between two cells where the page has only an edge.
// The instance counts the same way (`message_quotes.standing`).

type Letter = { node: Text; at: number };
/** What counts as one: a letter, or a mention, which is drawn by a name and written as whom it names. */
type Unit = { from: number; to: number; start: number; said: string; written: string };
export type Line = { left: number; right: number; top: number; bottom: number };
export type Words = { text: string; units: Unit[]; letters: Letter[] };
/** Some words of a message as it writes them, and which of the places where they stand is meant. */
export type Passage = { text: string; nth: number };

/** What stands in or on a bubble and is not the message's words. A face in a mention is drawn, also when it is a letter. */
const NOT_WORDS = '[data-not-words], [data-message-quote]:not(blockquote), [data-message-marks], [data-message-beside], [data-word-marks], [data-since-line], .bot-avatar, .sr-only, button';
const WRITTEN = '[data-bot-mention], [data-agent-mention], [data-session-mention], [data-citation-label]';

/** A mention or a source as the message writes it. */
export function writtenOf(chip: HTMLElement): string {
  const { botMention, agentMention, sessionMention, citationLabel } = chip.dataset;
  if (citationLabel) return citationLabel;
  return botMention ? `@<bot:${botMention}>` : agentMention ? `@<agent:${agentMention}>` : `#<${sessionMention}>`;
}

/** Written words for comparing. */
export const bare = (written: string) => written.replace(/([@#])<(?:(?:agent|bot):)?([^<>\n]+)>/g, '$1$2').replace(/[\s|]+/g, '');
/** What the message itself quotes are its words too, but nobody means them who quotes from it. */
const NOT_MEANT = `${NOT_WORDS}, blockquote[data-message-quote]`;
/** The same as they are read, mentions by their names. The `#` before the name of a chat may be missing there. */
const read = (words: string) => words.replace(/[\s|#]+/g, '');

export function wordsOf(bubble: HTMLElement, by: 'written' | 'read' = 'written'): Words {
  const [bareOf, not] = by === 'written' ? [bare, NOT_WORDS] : [read, NOT_MEANT];
  const walker = document.createTreeWalker(bubble, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => (node.parentElement?.closest(not) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  const words: Words = { text: '', units: [], letters: [] };
  let chip: HTMLElement | null = null;
  for (let node = walker.nextNode() as Text | null; node; node = walker.nextNode() as Text | null) {
    const within = by === 'written' ? node.parentElement?.closest<HTMLElement>(WRITTEN) ?? null : null;
    for (let at = 0; at < node.data.length; at += 1) {
      const letter = bareOf(node.data[at]);
      if (!letter) continue;
      const index = words.letters.push({ node, at }) - 1;
      if (within && within === chip) {
        words.units[words.units.length - 1].to = index;
        continue;
      }
      chip = within;
      const written = within ? writtenOf(within) : letter;
      const said = within ? bareOf(written) : letter;
      words.units.push({ from: index, to: index, start: words.text.length, said, written });
      words.text += said;
    }
  }
  return words;
}

/** Each place where these letters begin. */
function placesOf(text: string, said: string): number[] {
  const found: number[] = [];
  for (let at = said ? text.indexOf(said) : -1; at >= 0; at = text.indexOf(said, at + 1)) found.push(at);
  return found;
}

type Span = { start: number; end: number };

export function spanOf({ text }: Words, { text: written, nth }: Passage): Span | null {
  const said = bare(written);
  const start = placesOf(text, said)[nth];
  return start === undefined ? null : { start, end: start + said.length };
}

/** The first place where words stand as they are read. */
export function spanRead({ text }: Words, words: string): Span | null {
  const said = read(words);
  const start = said ? text.indexOf(said) : -1;
  return start < 0 ? null : { start, end: start + said.length };
}

/** The passage a selection covers. A mention it touches is in it as a whole. */
export function passageOf(bubble: HTMLElement, range: Range): Passage | null {
  const { text, units, letters } = wordsOf(bubble);
  const picked = units.filter(({ from, to }) => letters.slice(from, to + 1).some(({ node, at }) => (
    range.intersectsNode(node) && range.comparePoint(node, at) === 0 && range.comparePoint(node, at + 1) === 0
  )));
  if (!picked.length) return null;
  const last = picked[picked.length - 1];
  const said = text.slice(picked[0].start, last.start + last.said.length);
  return { text: picked.map((each) => each.written).join(''), nth: placesOf(text, said).indexOf(picked[0].start) };
}

const lettersIn = ({ units, letters }: Words, { start, end }: Span) => {
  const within = units.filter((each) => each.start < end && each.start + each.said.length > start);
  return within.length ? letters.slice(within[0].from, within[within.length - 1].to + 1) : [];
};

/** The words of a span from the first letter to the last, as one range. */
export function rangeOf(words: Words, span: Span): Range | null {
  const letters = lettersIn(words, span);
  if (!letters.length) return null;
  const last = letters[letters.length - 1];
  const range = document.createRange();
  range.setStart(letters[0].node, letters[0].at);
  range.setEnd(last.node, last.at + 1);
  return range;
}

/** Where they stand inside the bubble, line by line: one stretch for each line, through bold and code. */
export function linesOf(bubble: HTMLElement, words: Words, span: Span): Line[] {
  const letters = lettersIn(words, span);
  const home = bubble.getBoundingClientRect();
  const dx = home.left + bubble.clientLeft;
  const dy = home.top + bubble.clientTop;
  const lines: Line[] = [];
  const piece = document.createRange();
  for (let index = 0; index < letters.length;) {
    // One piece of text at a time: a range over whole elements would answer with their blocks.
    const { node, at } = letters[index];
    let to = index;
    while (letters[to + 1]?.node === node) to += 1;
    piece.setStart(node, at);
    piece.setEnd(node, letters[to].at + 1);
    for (const box of Array.from(piece.getClientRects?.() ?? [])) {
      if (box.width < 0.5) continue;
      const now = { left: box.left - dx, right: box.right - dx, top: box.top - dy, bottom: box.bottom - dy };
      const line = lines.find((each) => Math.min(each.bottom, now.bottom) - Math.max(each.top, now.top) > Math.min(each.bottom - each.top, now.bottom - now.top) / 2);
      if (!line) lines.push(now);
      else {
        line.left = Math.min(line.left, now.left);
        line.right = Math.max(line.right, now.right);
        line.top = Math.min(line.top, now.top);
        line.bottom = Math.max(line.bottom, now.bottom);
      }
    }
    index = to + 1;
  }
  return lines.sort((one, other) => one.top - other.top || one.left - other.left);
}
