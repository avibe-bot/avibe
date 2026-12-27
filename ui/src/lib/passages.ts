// Words he quotes stand in his own text, between marks, and from there they are his: he moves, changes and deletes them.
// Which of them came from a message is kept beside the text. Only what still stands there as it was put in is told to
// the instance, which looks it up itself (`storage/message_quotes.py`). What he types between marks is never looked up.
import type { PlacedPassage, WorkbenchMessage } from '../context/ApiContext';

/** `source`: how the message writes the words, where that is not how he sees them. A mention is a name to him.
 *  `nth`: which of the places where they stand in the message. */
export type QuotedPassage = { message_id: string; text: string; source?: string; nth?: number };
/** The same words, from the same place. */
const same = (one: QuotedPassage, other: QuotedPassage) => one.message_id === other.message_id && one.text === other.text && one.nth === other.nth;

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

const put = new Map<string, QuotedPassage[]>();

export const passages = {
  /** He put it in, or it came back with its text at the end. `before` is what stood before it: the same words from two
   *  messages are told apart by their order. */
  add(sessionId: string, passage: QuotedPassage, before?: string) {
    const all = put.get(sessionId) ?? [];
    const alike = all.filter((each) => each.text === passage.text);
    const next = before === undefined ? undefined : alike[places(before, passage.text).length];
    put.set(sessionId, next ? all.flatMap((each) => (each === next ? [passage, each] : [each])) : [...all, passage]);
  },
  /** What a draft says it holds, beside what this page knows already. */
  read(sessionId: string, saved: unknown) {
    const held = Array.isArray(saved) ? (saved as QuotedPassage[]) : [];
    const count = (list: readonly QuotedPassage[], one: QuotedPassage) => list.filter((other) => same(one, other)).length;
    for (const each of held) {
      const all = put.get(sessionId) ?? [];
      if (count(held, each) > count(all, each)) put.set(sessionId, [...all, each]);
    }
  },
  /** Those that stand in this text as they were put in. Of the same words from two places none, once one of them is gone:
   *  nobody can say which. */
  in(sessionId: string, text: string): QuotedPassage[] {
    const all = put.get(sessionId) ?? [];
    return all.filter((each, index) => {
      const alike = all.filter((other) => other.text === each.text);
      const there = places(text, each.text).length;
      return there >= alike.length || (alike.every((other) => same(other, each))
        && all.slice(0, index).filter((other) => other.text === each.text).length < there);
    });
  },
  /** They went out with a message. The same words typed later are his own. */
  sent(sessionId: string, gone: readonly QuotedPassage[]) {
    put.set(sessionId, (put.get(sessionId) ?? []).filter((each) => !gone.includes(each)));
  },
  discardAll: () => put.clear(),
};

/** Where each stands in the text, as the instance will say it (`WorkbenchMessage.passages`). */
export function placed(text: string, found: readonly QuotedPassage[]): PlacedPassage[] {
  const taken = new Set<number>();
  return found.flatMap(({ message_id, text: words, nth }) => {
    const start = places(text, words).find((at) => !taken.has(at));
    if (start === undefined) return [];
    taken.add(start);
    return [{ start, end: start + words.length + 2, message_id, ...(nth === undefined ? {} : { nth }) }];
  }).sort((one, other) => one.start - other.start);
}

/** The passages of a message of his that comes back into the box. */
export const passagesOf = (row: WorkbenchMessage): QuotedPassage[] => (row.passages ?? []).map(({ start, end, message_id, nth }) => (
  { message_id, text: (row.text ?? '').slice(start + 1, end - 1), ...(nth === undefined ? {} : { nth }) }
));

/** One passage in a drawn text: which of its marks opens and which closes it, counted. Marks go through Markdown
 *  unchanged, while everything between them may be drawn otherwise. */
export type MarkedPassage = { open: string; close: string; first: number; last: number; message_id: string; words: string; nth?: number };

export function markedPassages(text: string, found: readonly PlacedPassage[] | undefined): { marks: Record<string, number>; found: MarkedPassage[] } | undefined {
  if (!found?.length) return undefined;
  const count = (mark: string, until = text.length) => text.slice(0, until).split(mark).length - 1;
  return {
    marks: Object.fromEntries(MARKS.flat().map((mark) => [mark, count(mark)])),
    found: found.map(({ start, end, message_id, nth }) => ({
      open: text[start], close: text[end - 1], first: count(text[start], start), last: count(text[end - 1], end - 1),
      message_id, words: text.slice(start + 1, end - 1), nth,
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
