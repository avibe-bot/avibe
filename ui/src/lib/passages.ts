// Words he quotes stand in his own text, between marks, and from there they are his: he moves, changes and deletes them.
// Which of them came from a message is kept beside the text. Only what still stands there as it was put in is told to
// the instance, which looks it up itself (`storage/message_quotes.py`). What he types between marks is never looked up.
import type { PlacedPassage, WorkbenchMessage } from '../context/ApiContext';

/** `source`: how the message writes the words, where that is not how he sees them. A mention is a name to him.
 *  `nth`: which of the places where they stand in it, and `revision`: in which version of it he picked them. */
export type QuotedPassage = { message_id: string; text: string; source?: string; nth?: number; revision?: number };
/** The same words, from the same place. */
const same = (one: QuotedPassage, other: QuotedPassage) => (
  one.message_id === other.message_id && one.text === other.text && one.nth === other.nth && one.revision === other.revision
);

const MARKS = [['「', '」'], ['“', '”']] as const;
const INSIDE = [{ '「': '『', '」': '』' }, { '“': '‘', '”': '’' }] as Record<string, string>[];

/** The words as they go into the box. Marks like the outer ones become their other form, so the end is always the end. */
export function markWords(words: string, language: string): { text: string; marked: string } {
  const form = language.startsWith('zh') ? 0 : 1;
  const text = words.trim().replace(/[「」“”]/g, (mark) => INSIDE[form][mark] ?? mark);
  return { text, marked: MARKS[form][0] + text + MARKS[form][1] };
}

/** Where these words stand between marks. */
function places(text: string, words: string): number[] {
  const at: number[] = [];
  for (const [open, close] of MARKS) {
    for (let from = text.indexOf(open + words + close); from >= 0; from = text.indexOf(open + words + close, from + 1)) at.push(from);
  }
  return at.sort((one, other) => one - other);
}

/** Where each of these passages stands in the text: the longest first, and none within another. The same words are told
 *  apart by the order in which he put them in; once one of them is gone, nobody can say which, unless they are the same
 *  anyway. The instance places them alike (`message_quotes.passages`). */
function match(text: string, all: readonly QuotedPassage[]): Map<QuotedPassage, number> {
  const found = new Map<QuotedPassage, number>();
  const taken: [number, number][] = [];
  for (const words of [...new Set(all.map((each) => each.text))].sort((one, other) => other.length - one.length)) {
    const alike = all.filter((each) => each.text === words);
    const free = places(text, words).filter((at) => taken.every(([start, end]) => at >= end || at + words.length + 2 <= start));
    if (free.length < alike.length && !alike.every((each) => same(each, alike[0]))) continue;
    alike.slice(0, free.length).forEach((each, index) => {
      found.set(each, free[index]);
      taken.push([free[index], free[index] + words.length + 2]);
    });
  }
  return found;
}

/** What he put in, in each chat. It outlives its place in the text: what he cuts he may put elsewhere. */
const put = new Map<string, QuotedPassage[]>();

export const passages = {
  /** He put it in, or it came back with its text at the end. `around` is what stood before and behind it: the same words
   *  from two messages are told apart by their order, and those of which none stands there any more are forgotten. */
  add(sessionId: string, passage: QuotedPassage, around?: { before: string; after: string }) {
    const count = (text: string) => places(text, passage.text).length;
    const known = put.get(sessionId) ?? [];
    const all = around && !count(around.before) && !count(around.after) ? known.filter((each) => each.text !== passage.text) : known;
    const next = around && all.filter((each) => each.text === passage.text)[count(around.before)];
    put.set(sessionId, next ? all.flatMap((each) => (each === next ? [passage, each] : [each])) : [...all, passage]);
  },
  /** What the saved draft says it holds. `shown`: the page shows just that text now, so this is all there is. Else only
   *  words are taken that this page knows nothing of. */
  read(sessionId: string, saved: unknown, shown = false) {
    const held = Array.isArray(saved) ? (saved as QuotedPassage[]) : [];
    const known = shown ? [] : put.get(sessionId) ?? [];
    put.set(sessionId, [...known, ...held.filter((each) => !known.some((other) => other.text === each.text))]);
  },
  /** Those that stand in this text as they were put in. */
  in(sessionId: string, text: string): QuotedPassage[] {
    const all = put.get(sessionId) ?? [];
    const found = match(text, all);
    return all.filter((each) => found.has(each));
  },
  known: (sessionId: string): readonly QuotedPassage[] => put.get(sessionId) ?? [],
  /** The box went out with these known, whether they stood in it or not. The same words typed later are his own. */
  sent(sessionId: string, gone: readonly QuotedPassage[]) {
    put.set(sessionId, (put.get(sessionId) ?? []).filter((each) => !gone.includes(each)));
  },
  discardAll: () => put.clear(),
};

/** Where each stands in the text, as the instance will say it (`WorkbenchMessage.passages`). */
export function placed(text: string, found: readonly QuotedPassage[]): PlacedPassage[] {
  return [...match(text, found)].map(([{ text: words, ...said }, start]) => ({ start, end: start + words.length + 2, ...said }))
    .sort((one, other) => one.start - other.start);
}

/** The passages of a message of his that comes back into the box. */
export const passagesOf = (row: WorkbenchMessage): QuotedPassage[] => (row.passages ?? []).map(({ start, end, ...said }) => (
  { ...said, text: (row.text ?? '').slice(start + 1, end - 1) }
));

/** One passage in a drawn text: which of its marks opens and which closes it, counted. Marks go through Markdown
 *  unchanged, while everything between them may be drawn otherwise. */
export type MarkedPassage = { open: string; close: string; first: number; last: number; message_id: string; words: string; source?: string; nth?: number };

export function markedPassages(text: string, found: readonly PlacedPassage[] | undefined): { marks: Record<string, number>; found: MarkedPassage[] } | undefined {
  if (!found?.length) return undefined;
  const count = (mark: string, until = text.length) => text.slice(0, until).split(mark).length - 1;
  return {
    marks: Object.fromEntries(MARKS.flat().map((mark) => [mark, count(mark)])),
    found: found.map(({ start, end, message_id, source, nth }) => ({
      open: text[start], close: text[end - 1], first: count(text[start], start), last: count(text[end - 1], end - 1),
      message_id, words: text.slice(start + 1, end - 1), source, nth,
    })),
  };
}

type HastNode = { type: string; tagName?: string; value?: string; properties?: Record<string, unknown>; children?: HastNode[] };

/** Draws each passage as one that can be tapped (`quoted-passage`). A link in it stays a link. */
export function rehypePassages({ marks, found }: NonNullable<ReturnType<typeof markedPassages>>) {
  return () => (tree: HastNode) => {
    const texts: { node: HastNode; parent: HastNode; link: boolean }[] = [];
    const walk = (parent: HastNode, link: boolean) => {
      for (const node of parent.children ?? []) {
        if (node.type === 'text') texts.push({ node, parent, link });
        else walk(node, link || node.tagName === 'a');
      }
    };
    walk(tree, false);
    const seen: Record<string, number> = {};
    const at = new Map<string, [number, number]>();
    texts.forEach(({ node }, index) => {
      for (const { 0: mark, index: offset } of (node.value ?? '').matchAll(/[「」“”]/g)) {
        seen[mark] = (seen[mark] ?? 0) + 1;
        at.set(`${mark}${seen[mark] - 1}`, [index, offset]);
      }
    });
    const cuts = new Map<number, { from: number; to: number; passage: number }[]>();
    found.forEach(({ open, close, first, last }, passage) => {
      // A mark that is not drawn, or drawn twice, and the count means nothing.
      if (seen[open] !== marks[open] || seen[close] !== marks[close]) return;
      const start = at.get(open + first)!;
      const end = at.get(close + last)!;
      for (let index = start[0]; index <= end[0]; index += 1) {
        const from = index === start[0] ? start[1] : 0;
        const to = index === end[0] ? end[1] + 1 : texts[index].node.value!.length;
        if (!texts[index].link && texts[index].node.value!.slice(from, to).trim()) cuts.set(index, [...(cuts.get(index) ?? []), { from, to, passage }]);
      }
    });
    for (const [index, ranges] of cuts) {
      const { node, parent } = texts[index];
      let done = 0;
      const pieces = ranges.flatMap(({ from, to, passage }): HastNode[] => {
        const before = node.value!.slice(done, from);
        done = to;
        return [
          ...(before ? [{ type: 'text', value: before }] : []),
          { type: 'element', tagName: 'quoted-passage', properties: { passage, first: index === at.get(found[passage].open + found[passage].first)![0] }, children: [{ type: 'text', value: node.value!.slice(from, to) }] },
        ];
      });
      const rest = node.value!.slice(done);
      parent.children!.splice(parent.children!.indexOf(node), 1, ...pieces, ...(rest ? [{ type: 'text', value: rest }] : []));
    }
  };
}
