// What a rewritten message's version changed against the one before it, marked in the rendered message
// itself (ui/design: chat/versions). Both wordings are rendered by the message renderer; this works on
// copies of that output, so headings, tables and code stay what they are:
//   taken out   struck and quiet, where it stood
//   come in     on mint
//   a tick box  only the new box is marked
// The two are compared along the message's own structure, container by container (list, line, quote, table),
// so what went out of a list or a quote stays in it. A version that kept too little of the one before stands
// plain: striking all of it says nothing.

type Step = 'same' | 'out' | 'in';
type Part = { kind: Step; text: string };

/** What one drawing may spend on comparing: beyond it, what is left counts as replaced (a phone must not freeze). */
const MAX_LETTER_CELLS = 2_000_000;
const MAX_WORD_CELLS = 1_000_000;
const MAX_PIECE_CELLS = 250_000;
type Budget = { cells: number };
/** Fewer than three letters in ten kept: written anew. */
const ANEW_KEPT = 0.3;

/** How `a` becomes `b`, one step per item: kept, taken out, come in. Not `exact` when the budget did not
 *  reach: then everything between their common start and end counts as replaced. */
function stepsOf(a: readonly string[], b: readonly string[], budget: Budget): { steps: Step[]; exact: boolean } {
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail += 1;
  const was = a.slice(head, a.length - tail);
  const now = b.slice(head, b.length - tail);
  const steps: Step[] = Array(head).fill('same');
  const cells = was.length * now.length;
  const exact = cells <= budget.cells;
  if (!exact) {
    for (let n = 0; n < was.length; n += 1) steps.push('out');
    for (let n = 0; n < now.length; n += 1) steps.push('in');
  } else {
    budget.cells -= cells;
    // The longest common run of the two, read from its start.
    const table = Array.from({ length: was.length + 1 }, () => new Uint16Array(now.length + 1));
    for (let i = was.length - 1; i >= 0; i -= 1) {
      for (let j = now.length - 1; j >= 0; j -= 1) {
        table[i][j] = was[i] === now[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
      }
    }
    let i = 0;
    let j = 0;
    while (i < was.length || j < now.length) {
      if (i < was.length && j < now.length && was[i] === now[j]) {
        steps.push('same');
        i += 1;
        j += 1;
      } else if (j >= now.length || (i < was.length && table[i + 1][j] >= table[i][j + 1])) {
        steps.push('out');
        i += 1;
      } else {
        steps.push('in');
        j += 1;
      }
    }
  }
  for (let n = 0; n < tail; n += 1) steps.push('same');
  return { steps, exact };
}

/** Letter by letter: what was taken out, what stayed, what came in. Where that costs too much, word by word
 *  (Chinese: up to the next mark). */
export function diffLetters(
  before: string,
  after: string,
  letters: Budget = { cells: MAX_LETTER_CELLS },
  words: Budget = { cells: MAX_WORD_CELLS },
): Part[] {
  let a: string[] = Array.from(before);
  let b: string[] = Array.from(after);
  let found = stepsOf(a, b, letters);
  if (!found.exact) {
    [a, b] = [before, after].map((text) => text.match(/[\p{L}\p{N}]+|[^\p{L}\p{N}]/gu) ?? []);
    found = stepsOf(a, b, words);
  }
  const parts: Part[] = [];
  let i = 0;
  let j = 0;
  for (const kind of found.steps) {
    const unit = kind === 'out' ? a[i] : b[j];
    if (kind !== 'in') i += 1;
    if (kind !== 'out') j += 1;
    const last = parts[parts.length - 1];
    if (last?.kind === kind) last.text += unit;
    else parts.push({ kind, text: unit });
  }
  return parts;
}

// ----- What a person can read -----

/** A glyph that says something by itself: a Chinese, Japanese or Korean character, an emoji. */
const GLYPH = /[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}\p{So}]/gu;
const WORD = /(?:(?![\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Hangul}])[\p{L}\p{N}])+/gu;
const SENTENCE_END = /[。！？；!?;]+|\.+(?=\s|$)|\n+/gu;
/** Unchanged between two changes, fewer glyphs than this are chance, not something that stayed. */
const FEWEST_GLYPHS = 4;
/** More changes than this in one sentence cannot be read: the sentence is marked as a whole. */
const MOST_CHANGES = 4;

const joined = (parts: Part[], side: 'out' | 'in') => parts.filter((part) => part.kind === 'same' || part.kind === side).map((part) => part.text).join('');
const asOneChange = (parts: Part[]): Part[] =>
  (['out', 'in'] as const).map((kind): Part => ({ kind, text: joined(parts, kind) })).filter((part) => part.text);

/** Whether an unchanged run says something by itself: four glyphs, or a word that is whole in it. */
function standsAlone(text: string, before: Part[], after: Part[]): boolean {
  if ((text.match(GLYPH)?.length ?? 0) >= FEWEST_GLYPHS) return true;
  const cutBefore = before.some((part) => part.kind !== 'same' && /[\p{L}\p{N}]$/u.test(part.text));
  const cutAfter = after.some((part) => part.kind !== 'same' && /^[\p{L}\p{N}]/u.test(part.text));
  return Array.from(text.matchAll(WORD)).some((word) => !(cutBefore && word.index === 0) && !(cutAfter && word.index + word[0].length === text.length));
}

/** One sentence: what stayed by chance between two changes goes into the change. */
function readableSentence(parts: Part[]): Part[] {
  const out: Part[] = [];
  let change: Part[] = [];
  for (let i = 0; i < parts.length; i += 1) {
    const part = parts[i];
    if (part.kind !== 'same') {
      change.push(part);
      continue;
    }
    const next: Part[] = [];
    for (let n = i + 1; n < parts.length && parts[n].kind !== 'same'; n += 1) next.push(parts[n]);
    if (change.length && next.length && !standsAlone(part.text, change.slice(-2), next)) {
      change.push(part);
      continue;
    }
    out.push(...asOneChange(change), part);
    change = [];
  }
  out.push(...asOneChange(change));
  const changes = out.filter((part, at) => part.kind !== 'same' && (at === 0 || out[at - 1].kind === 'same')).length;
  return changes > MOST_CHANGES ? asOneChange(parts) : out;
}

/** The same change, for a reader: no single letters standing between marks, sentence by sentence. */
export function readable(parts: Part[]): Part[] {
  const sentences: Part[][] = [[]];
  for (const [index, part] of parts.entries()) {
    if (part.kind !== 'same') {
      sentences[sentences.length - 1].push(part);
      continue;
    }
    let from = 0;
    for (const end of part.text.matchAll(SENTENCE_END)) {
      const to = end.index + end[0].length;
      // A full stop where a change begins may stand inside a number or a word: 3.5, e.g.
      if (end[0].startsWith('.') && to === part.text.length && [parts[index + 1], parts[index + 2]].some((next) => next && next.kind !== 'same' && /^\S/u.test(next.text))) continue;
      sentences[sentences.length - 1].push({ kind: 'same', text: part.text.slice(from, to) });
      sentences.push([]);
      from = to;
    }
    if (from < part.text.length) sentences[sentences.length - 1].push({ kind: 'same', text: part.text.slice(from) });
  }
  return sentences.flatMap(readableSentence);
}

const OUT = ['text-muted', 'line-through'];
const IN = ['rounded-sm', 'bg-mint/25'];

const wordsOf = (text: string | null) => (text ?? '').replace(/\s+/g, '');

// ----- The message's structure -----

const BLOCK = 'p, h1, h2, h3, h4, h5, h6, hr, pre, ul, ol, li, blockquote, table, thead, tbody, tr, div, section';
/** What holds blocks and has no words of its own; everything else is a piece, compared letter by letter. */
const CONTAINER = 'ul, ol, li, blockquote, table, thead, tbody, div, section';
/** The words of a list line that is not split into paragraphs, apart from a list inside it. */
const LINE_WORDS = 'data-line-words';

const isContainer = (el: Element) =>
  el.matches(CONTAINER) && el.children.length > 0 && !Array.from(el.childNodes).some((node) => node instanceof Text && node.data.trim());
const childrenOf = (el: Element) => Array.from(el.children) as HTMLElement[];
/** Every piece inside `el`, itself included. */
const piecesOf = (el: HTMLElement): HTMLElement[] => (isContainer(el) ? childrenOf(el).flatMap(piecesOf) : [el]);
const boxOf = (piece: Element) => piece.querySelector<HTMLInputElement>('input[type="checkbox"]');
/** A list line's words are the same thing whether blank lines stand around them or not. */
const kindOf = (el: Element) => (el.parentElement?.tagName === 'LI' && (el.tagName === 'P' || el.hasAttribute(LINE_WORDS)) ? 'words' : el.tagName);
/** The same key only where nothing is there to mark: a container goes by what it holds, a row by its cells,
 *  code by every space and line break in it. */
function keyOf(el: HTMLElement): string {
  const cells = el.tagName === 'TR';
  if (cells || isContainer(el)) return `${kindOf(el)}\u0001${childrenOf(el).map(keyOf).join('\u0002')}\u0003`;
  const boxes = Array.from(el.querySelectorAll('input'), (box) => (box.hasAttribute('checked') ? 'x' : 'o')).join('');
  const text = el.textContent ?? '';
  return `${kindOf(el)}|${boxes}|${el.tagName === 'PRE' ? text : text.replace(/\s+/g, ' ').trim()}`;
}

/** A copy of the renderer's output, ready to compare: tick boxes as the bubble draws them, a list line's own
 *  words in one element, and every number of a numbered list written down, so that a line that went out
 *  does not count the others up. */
function copyOf(rendered: HTMLElement): HTMLElement {
  const copy = rendered.cloneNode(true) as HTMLElement;
  for (const glyph of copy.querySelectorAll<HTMLElement>('[data-task-box]')) {
    const box = document.createElement('input');
    box.type = 'checkbox';
    box.disabled = true;
    if (glyph.dataset.taskBox === 'checked') box.setAttribute('checked', '');
    glyph.replaceWith(box);
  }
  for (const line of copy.querySelectorAll('li')) {
    let words: HTMLElement | null = null;
    for (const node of Array.from(line.childNodes)) {
      if (node instanceof Element && node.matches(BLOCK)) words = null;
      else if (words) words.append(node);
      else if (node instanceof Element || node.textContent?.trim()) {
        words = document.createElement('span');
        words.setAttribute(LINE_WORDS, '');
        node.before(words);
        words.append(node);
      }
    }
  }
  for (const list of copy.querySelectorAll('ol')) {
    const start = Number(list.getAttribute('start') ?? 1);
    childrenOf(list).forEach((line, index) => line.setAttribute('value', String(start + index)));
  }
  return copy;
}

// ----- Which of the old became which of the new -----

type Facts = { el: HTMLElement; kind: string; words: string; counts: Map<string, number>; lead: string };

function factsOf(el: HTMLElement): Facts {
  const words = wordsOf(el.textContent);
  const counts = new Map<string, number>();
  for (const letter of words) counts.set(letter, (counts.get(letter) ?? 0) + 1);
  return { el, kind: `${kindOf(el)}|${isContainer(el)}`, words, counts, lead: el.tagName === 'LI' ? wordsOf(el.firstElementChild?.textContent ?? '') : '' };
}

/** One wording grew out of the other: a few letters alone say nothing. */
const holds = (a: string, b: string) => a === b || (Math.min(a.length, b.length) >= 4 && (a.includes(b) || b.includes(a)));

/** Enough stayed to show the rest as an edit: half of the shorter wording, and of the longer one what a whole
 *  version must keep, so that a word or two never stand for a paragraph. */
const enoughKept = (kept: number, a: number, b: number) => kept * 2 >= Math.min(a, b) && kept >= Math.max(a, b) * ANEW_KEPT;

/** How much speaks for `now` being `was`, edited: 0 when nothing does. */
function likeness(was: Facts, now: Facts): number {
  if (was.kind !== now.kind || !was.words || !now.words) return 0;
  let shared = 0;
  for (const [letter, count] of was.counts) shared += Math.min(count, now.counts.get(letter) ?? 0);
  const longer = Math.max(was.words.length, now.words.length);
  const like = enoughKept(shared, was.words.length, now.words.length)
    || holds(was.words, now.words)
    // A line is its own words, whatever list it holds; any other container is looked into anyway.
    || (was.lead ? holds(was.lead, now.lead) : isContainer(now.el) && shared * 2 >= Math.min(was.words.length, now.words.length));
  return like ? (shared * shared) / longer : 0;
}

/** Looking at one pair costs about as much as this many cells. */
const PAIR_CELLS = 10;

/** The old and the new of one gap in order, paired so that the pairs are alike in all as much as they can be. */
function pairsOf(old: Facts[], fresh: Facts[], budget: Budget): [Facts | null, Facts | null][] {
  const pairs: [Facts | null, Facts | null][] = [];
  const cells = old.length * fresh.length * PAIR_CELLS;
  if (cells > budget.cells) return [...old.map((each): [Facts, null] => [each, null]), ...fresh.map((each): [null, Facts] => [null, each])];
  budget.cells -= cells;
  const like = old.map((was) => fresh.map((now) => likeness(was, now)));
  const best = Array.from({ length: old.length + 1 }, () => new Float64Array(fresh.length + 1));
  for (let i = old.length - 1; i >= 0; i -= 1) {
    for (let j = fresh.length - 1; j >= 0; j -= 1) {
      best[i][j] = Math.max(best[i + 1][j], best[i][j + 1], like[i][j] > 0 ? best[i + 1][j + 1] + like[i][j] : 0);
    }
  }
  let i = 0;
  let j = 0;
  while (i < old.length || j < fresh.length) {
    if (i < old.length && j < fresh.length && like[i][j] > 0 && best[i][j] === best[i + 1][j + 1] + like[i][j]) pairs.push([old[i++], fresh[j++]]);
    else if (j >= fresh.length || (i < old.length && best[i + 1][j] >= best[i][j + 1])) pairs.push([old[i++], null]);
    else pairs.push([null, fresh[j++]]);
  }
  return pairs;
}

// ----- The marks -----

/** Marks, inside the rendered `now`, the letters that changed: in place, across whatever elements hold them. */
function markLetters(now: HTMLElement, parts: Part[]) {
  const walker = document.createTreeWalker(now, NodeFilter.SHOW_TEXT);
  const nodes: { node: Text; from: number; to: number }[] = [];
  let length = 0;
  for (let node = walker.nextNode() as Text | null; node; node = walker.nextNode() as Text | null) {
    nodes.push({ node, from: length, to: length + node.data.length });
    length += node.data.length;
  }
  // What came in spans letters of the new wording; what went out stands at a point in it.
  const changes: { from: number; to: number; out?: string }[] = [];
  let at = 0;
  for (const part of parts) {
    if (part.kind === 'out') changes.push({ from: at, to: at, out: part.text });
    else {
      if (part.kind === 'in') changes.push({ from: at, to: at + part.text.length });
      at += part.text.length;
    }
  }
  // From the end, so that the positions before a change stay true.
  for (const change of changes.reverse()) {
    if (change.out !== undefined) {
      const gone = document.createElement('del');
      gone.dataset.changedPiece = 'out';
      gone.classList.add(...OUT);
      gone.textContent = change.out;
      const home = nodes.find((each) => change.from > each.from && change.from <= each.to) ?? nodes.find((each) => change.from === each.from);
      if (home) home.node.splitText(change.from - home.from).before(gone);
      else now.append(gone);
      continue;
    }
    for (const each of nodes) {
      const from = Math.max(change.from, each.from);
      const to = Math.min(change.to, each.to);
      if (from >= to) continue;
      const come = document.createElement('ins');
      come.dataset.changedPiece = 'in';
      come.classList.add(...IN, 'no-underline');
      const letters = each.node.splitText(from - each.from);
      letters.splitText(to - from);
      letters.before(come);
      come.append(letters);
    }
  }
}

/** A whole element that came in, or went out: every piece in it. A table row is marked cell by cell, a code
 *  block keeps its frame, a list line without a list inside is marked over its whole width. */
function markWhole(el: HTMLElement, kind: 'in' | 'out') {
  for (const piece of piecesOf(el)) {
    const whole = kindOf(piece) === 'words' && piece.parentElement?.children.length === 1 ? piece.parentElement : piece;
    for (const target of whole.tagName === 'TR' ? childrenOf(whole) : [whole]) {
      if (kind === 'out') target.classList.add(...OUT);
      else if (target.tagName === 'PRE') target.style.background = 'color-mix(in srgb, var(--color-mint) 22%, transparent)';
      else target.classList.add(...IN);
    }
    whole.dataset.changedPiece = kind;
  }
}

type Compare = { pieces: Budget; letters: Budget; words: Budget };

/** Marks a piece against the one that stood in its place. The letters kept, or null when too few are. */
function markPiece(now: HTMLElement, was: HTMLElement, { letters, words }: Compare): number | null {
  // A row is compared cell by cell: letters do not move from one cell into the next.
  const pairs = now.tagName === 'TR' ? childrenOf(now).map((cell, index) => [cell, childrenOf(was)[index]] as const) : [[now, was] as const];
  const compared = pairs.map(([cell, old]) => ({ cell, parts: diffLetters(old?.textContent ?? '', cell.textContent ?? '', letters, words) }));
  const kept = compared.reduce((sum, { parts }) => sum + parts.reduce((own, part) => own + (part.kind === 'same' ? wordsOf(part.text).length : 0), 0), 0);
  const [before, after] = [wordsOf(was.textContent).length, wordsOf(now.textContent).length];
  if (!enoughKept(kept, before, after) && kept < Math.min(before, after)) return null;
  for (const { cell, parts } of compared) markLetters(cell, now.tagName === 'PRE' ? parts : readable(parts));
  const box = boxOf(now);
  if (box && box.hasAttribute('checked') !== boxOf(was)?.hasAttribute('checked')) {
    box.classList.add('rounded-sm', 'ring-3', 'ring-mint/50');
    box.dataset.changedPiece = 'in';
  }
  return kept;
}

const columnsOf = (el: Element) => (el.matches('table, div, tr') ? (el.matches('tr') ? el : el.querySelector('tr'))?.children.length : undefined);

/** The letters of the cells that both tables hold, whatever their columns. */
function cellsKept(was: HTMLElement, now: HTMLElement): number {
  const old = new Set(Array.from(was.querySelectorAll('th, td'), (cell) => wordsOf(cell.textContent)));
  return Array.from(now.querySelectorAll('th, td'), (cell) => wordsOf(cell.textContent)).reduce((sum, words) => sum + (old.has(words) ? words.length : 0), 0);
}

/** Marks what `now` holds against what `was` held, one container at a time. Returns the letters kept. */
function markInside(now: HTMLElement, was: HTMLElement, compare: Compare): number {
  const before = childrenOf(was);
  const after = childrenOf(now);
  const { steps } = stepsOf(before.map(keyOf), after.map(keyOf), compare.pieces);
  let kept = 0;
  let last: Element | null = null;
  let i = 0;
  let j = 0;
  const takeOut = (old: HTMLElement) => {
    const gone = old.cloneNode(true) as HTMLElement;
    if (last) last.after(gone);
    else now.prepend(gone);
    markWhole(gone, 'out');
    last = gone;
  };
  for (let step = 0; step < steps.length; ) {
    if (steps[step] === 'same') {
      last = after[j];
      kept += wordsOf(after[j].textContent).length;
      i += 1;
      j += 1;
      step += 1;
      continue;
    }
    // Everything up to the next child both hold: which of the old became which of the new?
    const from = { i, j };
    for (; step < steps.length && steps[step] !== 'same'; step += 1) {
      if (steps[step] === 'out') i += 1;
      else j += 1;
    }
    for (const [gone, come] of pairsOf(before.slice(from.i, i).map(factsOf), after.slice(from.j, j).map(factsOf), compare.pieces)) {
      let own: number | null = null;
      if (gone && come) {
        // A table with other columns than before is another table: its cells have no counterpart.
        if (columnsOf(gone.el) !== columnsOf(come.el)) kept += cellsKept(gone.el, come.el);
        else own = isContainer(come.el) ? markInside(come.el, gone.el, compare) : markPiece(come.el, gone.el, compare);
      }
      if (own !== null) kept += own;
      else {
        if (gone) takeOut(gone.el);
        if (come) markWhole(come.el, 'in');
      }
      if (come) last = come.el;
    }
  }
  return kept;
}

const messageOf = (root: HTMLElement) => root.querySelector<HTMLElement>('.vr-markdown') ?? root;

/**
 * Draws the rendered `now` into `into`, marked against the rendered `was` (null: the first version, plain).
 * Returns whether the version was written anew, and so stands plain too.
 */
export function drawVersion(into: HTMLElement, now: HTMLElement, was: HTMLElement | null): { anew: boolean } {
  into.replaceChildren(...Array.from(copyOf(now).childNodes));
  if (!was) return { anew: false };
  const old = messageOf(copyOf(was));
  const total = Math.max(wordsOf(old.textContent).length, wordsOf(into.textContent).length, 1);
  const kept = markInside(messageOf(into), old, {
    pieces: { cells: MAX_PIECE_CELLS }, letters: { cells: MAX_LETTER_CELLS }, words: { cells: MAX_WORD_CELLS },
  });
  if (kept >= total * ANEW_KEPT) return { anew: false };
  into.replaceChildren(...Array.from(copyOf(now).childNodes));
  return { anew: true };
}

/** The first change marked inside `root`; a message's own strikethrough is none. */
export const firstChange = (root: Element) => root.querySelector<HTMLElement>('[data-changed-piece]');
