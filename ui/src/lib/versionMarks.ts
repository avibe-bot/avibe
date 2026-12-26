// What a rewritten message's version changed against the one before it, marked in the rendered message
// itself (ui/design: chat/versions). Both wordings are rendered by the message renderer; this works on
// copies of that output, so headings, tables and code stay what they are:
//   taken out   struck and quiet, where it stood
//   come in     on mint
//   a tick box  only the new box is marked
// A version that kept too little of the one before stands plain: striking all of it says nothing.

type Part = { kind: 'same' | 'out' | 'in'; text: string };

/** Above this many cells the letters of two pieces are not compared: the piece counts as replaced. */
const MAX_CELLS = 4_000_000;
/** Fewer than three letters in ten kept: written anew. */
const ANEW_KEPT = 0.3;

/** The table of longest common runs of two lists, read from its start. */
function commonTable<T>(a: readonly T[], b: readonly T[]): Uint32Array[] {
  const table = Array.from({ length: a.length + 1 }, () => new Uint32Array(b.length + 1));
  for (let i = a.length - 1; i >= 0; i -= 1) {
    for (let j = b.length - 1; j >= 0; j -= 1) {
      table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
  }
  return table;
}

/** Letter by letter: what was taken out, what stayed, what came in. */
export function diffLetters(before: string, after: string): Part[] {
  const a = Array.from(before);
  const b = Array.from(after);
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head += 1;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail += 1;
  const parts: Part[] = [];
  const push = (kind: Part['kind'], text: string) => {
    if (!text) return;
    const last = parts[parts.length - 1];
    if (last?.kind === kind) last.text += text;
    else parts.push({ kind, text });
  };
  push('same', a.slice(0, head).join(''));
  const was = a.slice(head, a.length - tail);
  const now = b.slice(head, b.length - tail);
  if (was.length * now.length > MAX_CELLS) {
    push('out', was.join(''));
    push('in', now.join(''));
  } else {
    const table = commonTable(was, now);
    let i = 0;
    let j = 0;
    while (i < was.length || j < now.length) {
      if (i < was.length && j < now.length && was[i] === now[j]) {
        push('same', was[i]);
        i += 1;
        j += 1;
      } else if (j >= now.length || (i < was.length && table[i + 1][j] >= table[i][j + 1])) {
        push('out', was[i]);
        i += 1;
      } else {
        push('in', now[j]);
        j += 1;
      }
    }
  }
  push('same', a.slice(a.length - tail).join(''));
  return parts;
}

const keptLetters = (parts: Part[]) => parts.reduce((sum, part) => sum + (part.kind === 'same' ? part.text.length : 0), 0);

const OUT = ['text-muted', 'line-through'];
const IN = ['rounded-sm', 'bg-mint/25'];
const CHANGED = 'ins, del, [data-changed-piece]';

/** A list line that holds a list of its own: its words, apart from that list. */
const OWN_LINE = 'data-own-line';
/** What a rendered message is compared by: a paragraph, a list line, a table row, a code block, a heading. */
const PIECES = `p, li, tr, pre, h1, h2, h3, h4, h5, h6, [${OWN_LINE}]`;
const piecesOf = (root: Element) => Array.from(root.querySelectorAll<HTMLElement>(PIECES)).filter((each) => !each.querySelector(PIECES));
const wording = (el: Element) => (el.textContent ?? '').replace(/\s+/g, ' ').trim();
const boxOf = (piece: Element) => piece.querySelector<HTMLInputElement>('input[type="checkbox"]');
const tickedState = (piece: Element) => boxOf(piece)?.hasAttribute('checked') ?? null;
/** A list line stays one when it gets a list of its own, or blank lines around it. */
const kindOf = (piece: Element) => (piece.hasAttribute(OWN_LINE) || piece.parentElement?.tagName === 'LI' ? 'LI' : piece.tagName);
const keyOf = (piece: Element) => `${kindOf(piece)}|${tickedState(piece)}|${wording(piece)}`;

/** A copy of the renderer's output, ready to compare: tick boxes as the bubble draws them, and the words
 *  of a list line apart from the list inside it. */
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
    if (!line.querySelector(PIECES)) continue;
    const own: ChildNode[] = [];
    for (const child of Array.from(line.childNodes)) {
      if (child instanceof Element && (child.matches(PIECES) || child.querySelector(PIECES))) break;
      own.push(child);
    }
    if (!own.some((child) => child.textContent?.trim())) continue;
    const span = document.createElement('span');
    span.setAttribute(OWN_LINE, '');
    own[0].before(span);
    span.append(...own);
  }
  return copy;
}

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
      come.classList.add(...IN, 'no-underline');
      const letters = each.node.splitText(from - each.from);
      letters.splitText(to - from);
      letters.before(come);
      come.append(letters);
    }
  }
}

/** A whole piece that came in, or went out. A table row is marked cell by cell, a code block keeps its frame. */
function markWhole(piece: HTMLElement, kind: 'in' | 'out') {
  for (const target of piece.tagName === 'TR' ? Array.from(piece.children) : [piece]) {
    if (kind === 'out') target.classList.add(...OUT);
    else if (target.tagName === 'PRE') (target as HTMLElement).style.background = 'color-mix(in srgb, var(--color-mint) 22%, transparent)';
    else target.classList.add(...IN);
  }
  piece.dataset.changedPiece = kind;
}

/** Marks `piece` against the one that stood in its place. The letters kept, or null when they are two different pieces. */
function markAgainst(piece: HTMLElement, old: HTMLElement): number | null {
  if (kindOf(piece) !== kindOf(old)) return null;
  const cells = Array.from(piece.children) as HTMLElement[];
  const oldCells = Array.from(old.children) as HTMLElement[];
  // A row is compared cell by cell: letters do not move from one cell into the next.
  const byCell = piece.tagName === 'TR' && cells.length === oldCells.length;
  const pairs = byCell ? cells.map((cell, index) => [cell, oldCells[index]] as const) : [[piece, old] as const];
  const compared = pairs.map(([now, was]) => ({ now, parts: diffLetters(was.textContent ?? '', now.textContent ?? '') }));
  const kept = compared.reduce((sum, each) => sum + keptLetters(each.parts), 0);
  if (kept * 2 < Math.min(old.textContent?.length ?? 0, piece.textContent?.length ?? 0)) return null;
  for (const { now, parts } of compared) markLetters(now, parts);
  const box = boxOf(piece);
  if (box && tickedState(piece) !== tickedState(old)) {
    box.classList.add('rounded-sm', 'ring-3', 'ring-mint/50');
    box.dataset.changedPiece = 'in';
  }
  return kept;
}

/** What stands for a piece among its neighbours: a list line's own words stand for the line. */
const unitOf = (piece: HTMLElement) => (piece.hasAttribute(OWN_LINE) ? (piece.closest('li') ?? piece) : piece);

/** Puts a piece that went out back where it stood: before the piece that follows it (`next`), else after
 *  the one before it (`last`), among its own kind; else as a block of the message. Returns where it stands. */
function putBack(blocks: HTMLElement, old: HTMLElement, next: HTMLElement | null, last: HTMLElement | null): HTMLElement {
  let gone = old.cloneNode(true) as HTMLElement;
  if (old.hasAttribute(OWN_LINE)) {
    gone = document.createElement('li');
    gone.className = old.parentElement?.className ?? '';
    gone.append(...Array.from(old.cloneNode(true).childNodes));
  }
  markWhole(gone, 'out');
  if (next?.tagName === gone.tagName) next.before(gone);
  else if (last?.tagName === gone.tagName) last.after(gone);
  else {
    // None of its kind is left beside it: a list line or a table row brings its list or table along.
    let block = gone;
    if (gone.tagName === 'LI' || gone.tagName === 'TR') {
      const top = gone.tagName === 'LI' ? 'ul, ol' : 'table';
      for (let home = old.parentElement; home; home = home.parentElement) {
        if (gone.tagName === 'LI' && !home.matches(top)) continue;
        const shell = home.cloneNode(false) as HTMLElement;
        shell.append(block);
        block = shell;
        if (home.matches(top)) break;
      }
    }
    const blockOf = (piece: HTMLElement | null) => (piece ? (Array.from(blocks.children).find((child) => child.contains(piece)) ?? null) : null);
    const after = blockOf(last);
    const before = blockOf(next);
    if (before) before.before(block);
    else if (after) after.after(block);
    else blocks.append(block);
  }
  return gone;
}

/**
 * Draws the rendered `now` into `into`, marked against the rendered `was` (null: the first version, plain).
 * Returns whether the version was written anew, and so stands plain too.
 */
export function drawVersion(into: HTMLElement, now: HTMLElement, was: HTMLElement | null): { anew: boolean } {
  const plain = copyOf(now);
  into.replaceChildren(...Array.from(plain.childNodes));
  if (!was) return { anew: false };
  const before = piecesOf(copyOf(was));
  const after = piecesOf(into);
  const letters = (pieces: HTMLElement[]) => pieces.reduce((sum, each) => sum + wording(each).length, 0);
  const total = Math.max(letters(before), letters(after), 1);
  const a = before.map(keyOf);
  const b = after.map(keyOf);
  const table = commonTable(a, b);
  const blocks = into.querySelector<HTMLElement>('.vr-markdown') ?? into;

  let kept = 0;
  let last: HTMLElement | null = null;
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) {
      kept += wording(after[j]).length;
      last = unitOf(after[j]);
      i += 1;
      j += 1;
      continue;
    }
    // Everything up to the next piece both versions share.
    const from = { i, j };
    while ((i < a.length || j < b.length) && !(i < a.length && j < b.length && a[i] === b[j])) {
      if (j >= b.length || (i < a.length && table[i + 1][j] >= table[i][j + 1])) i += 1;
      else j += 1;
    }
    const old = before.slice(from.i, i);
    const fresh = after.slice(from.j, j);
    const next = j < after.length ? unitOf(after[j]) : null;
    for (let index = 0; index < Math.max(old.length, fresh.length); index += 1) {
      const piece = fresh[index];
      const gone = old[index];
      const same = piece && gone ? markAgainst(piece, gone) : null;
      if (same !== null) kept += same;
      else {
        if (gone) last = putBack(blocks, gone, piece ? unitOf(piece) : next, last);
        if (piece) markWhole(piece, 'in');
      }
      if (piece) last = unitOf(piece);
    }
  }
  if (kept < total * ANEW_KEPT) {
    into.replaceChildren(...Array.from(copyOf(now).childNodes));
    return { anew: true };
  }
  return { anew: false };
}

/** The first change marked inside `root`. */
export const firstChange = (root: Element) => root.querySelector<HTMLElement>(CHANGED);
