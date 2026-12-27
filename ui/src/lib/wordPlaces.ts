// Where the emojis on some words of a message are drawn over its bubble, and what a finger finds there
// (ui/design: chat/words). Everything is measured on the letters as they stand; nothing is put between them.
import type { MessageMark } from '../context/ApiContext';
import { linesOf, rangeOf, spanOf, wordsOf, type Line, type Passage } from './letters';
import { counted, keyOf, type ReactionCount } from './reactions';

export const SIZE = 12;
/** Its middle: right of the upper right corner of the last line, and above it. */
const [RIGHT, UP] = [3, 1];
/** Clear ground around it, so that it stands off the letters it touches. */
export const RING = 1.5;
/** Two passages that touch are two lines. */
const APART = 3;

export type Place = {
  key: string;
  words: string;
  lines: Line[];
  /** Null where the end of the words is out of sight, in a table pushed sideways. */
  emojis: { left: number; top: number; ground: string; each: ReactionCount[] } | null;
};

let pixel: CanvasRenderingContext2D | null = null;
/** The opaque colour under a block: every ground from the page down to it, one over the other. */
function groundOf(block: HTMLElement): string {
  pixel ??= document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  if (!pixel) return 'transparent';
  const grounds: string[] = [];
  for (let at: HTMLElement | null = block; at; at = at.parentElement) grounds.push(getComputedStyle(at).backgroundColor);
  for (const ground of ['white', ...grounds.reverse()]) {
    // A colour the canvas does not read leaves nothing, not the one before it again.
    pixel.fillStyle = 'transparent';
    pixel.fillStyle = ground;
    pixel.fillRect(0, 0, 1, 1);
  }
  const [red, green, blue] = pixel.getImageData(0, 0, 1, 1).data;
  return `rgb(${red} ${green} ${blue})`;
}
function blockOf(text: Node, bubble: HTMLElement): HTMLElement {
  let el = text.parentElement ?? bubble;
  while (el !== bubble && getComputedStyle(el).display.startsWith('inline')) el = el.parentElement ?? bubble;
  return el;
}

/** Between which edges the box is seen that a piece of text stands in. `short`: what is cut off there reads "…". */
type Cut = Line & { short: boolean };
function cutOf(text: Node, bubble: HTMLElement, [x, y]: [number, number]): Cut {
  const cut = { left: -Infinity, right: Infinity, top: -Infinity, bottom: Infinity, short: false };
  for (let el = text.parentElement; el && el !== bubble; el = el.parentElement) {
    const { overflowX, overflowY, textOverflow } = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    const [left, top] = [box.left + el.clientLeft - x, box.top + el.clientTop - y];
    if (overflowX !== 'visible') {
      cut.left = Math.max(cut.left, left);
      cut.right = Math.min(cut.right, left + el.clientWidth);
      cut.short ||= textOverflow === 'ellipsis';
    }
    if (overflowY !== 'visible') {
      cut.top = Math.max(cut.top, top);
      cut.bottom = Math.min(cut.bottom, top + el.clientHeight);
    }
  }
  return cut;
}
/** Each asked once for each element while everything is measured. */
const once = <Of extends Node, Is>(ask: (of: Of) => Is) => {
  const known = new Map<Of, Is>();
  return (of: Of) => {
    if (!known.has(of)) known.set(of, ask(of));
    return known.get(of) as Is;
  };
};

/** His own passages that a new one reaches into: they give way to it, as the instance does it. */
export function givingWay(bubble: HTMLElement, marks: readonly MessageMark[], to: Passage): string[] {
  const words = wordsOf(bubble);
  const span = spanOf(words, to);
  return marks.filter((mark) => {
    const old = mark.mine && span && keyOf(mark) !== keyOf(to) ? spanOf(words, mark) : null;
    return old && span && old.start < span.end && span.start < old.end;
  }).map(keyOf);
}

export function placesIn(bubble: HTMLElement, marks: readonly MessageMark[]): Place[] {
  const words = wordsOf(bubble);
  const found = marks.flatMap((mark) => {
    const span = spanOf(words, mark);
    return span ? [{ mark, span, key: keyOf(mark) }] : [];
  });
  const passages = [...new Map(found.map((each) => [each.key, each])).values()].sort((one, other) => one.span.start - other.span.start);
  const home = bubble.getBoundingClientRect();
  const [x, y] = [home.left + bubble.clientLeft, home.top + bubble.clientTop];
  const pill = bubble.querySelector(':scope > [data-message-marks]')?.getBoundingClientRect();
  const cut = once((text: Node) => cutOf(text, bubble, [x, y]));
  const ground = once(groundOf);
  return passages.flatMap(({ key, span }, index) => {
    const lines = linesOf(bubble, words, span, cut);
    const range = rangeOf(words, span);
    if (!lines.length || !range) return [];
    const last = lines[lines.length - 1];
    const each = counted(found.filter((one) => one.key === key).map(({ mark }) => mark));
    const width = each.length * SIZE;
    const top = last.top - UP - SIZE / 2;
    let left = last.right + RIGHT - SIZE / 2;
    // The bubble's corner is the whole message's: beside its pill, never under it.
    if (pill && top - RING < pill.bottom - y + 1 && left + width + RING > pill.left - x - 1) {
      left = pill.left - x - 2 - RING - width;
    }
    const touches = passages[index - 1]?.span.end === span.start;
    if (touches) lines[0].left += APART;
    return [{
      key,
      words: range.toString().replace(/\s+/g, ' ').trim(),
      lines: lines.filter((line) => line.right - line.left > 1),
      emojis: endIsSeen(range, cut, [x, y]) ? { left, top, each, ground: ground(blockOf(range.endContainer, bubble)) } : null,
    }];
  });
}

function endIsSeen({ endContainer, endOffset }: Range, cutOf: (text: Node) => Cut, [x, y]: [number, number]): boolean {
  const letter = document.createRange();
  letter.setStart(endContainer, endOffset - 1);
  letter.setEnd(endContainer, endOffset);
  const box = Array.from(letter.getClientRects()).pop();
  if (!box) return false;
  const [cut, right, middle] = [cutOf(endContainer), box.right - x, (box.top + box.bottom) / 2 - y];
  return middle > cut.top && middle < cut.bottom && right > cut.left && (cut.short || right < cut.right + 1);
}

/** Where the words of a passage stand in the window, line by line. */
export const passageBoxes = (bubble: HTMLElement, key: string) => (
  Array.from(bubble.querySelectorAll<HTMLElement>('[data-word-line]')).filter((el) => el.dataset.wordLine === key).map((el) => el.getBoundingClientRect())
);

/** The passage at a point of the window: on its words, the whole height of their lines, or on its emoji with a little
 *  room around it. */
export function passageAt(bubble: HTMLElement, x: number, y: number): string | null {
  const on = (el: HTMLElement, wide: number, high: number) => {
    const box = el.getBoundingClientRect();
    return x >= box.left - wide && x <= box.right + wide && y >= box.top - high && y <= box.bottom + high;
  };
  const line = Array.from(bubble.querySelectorAll<HTMLElement>('[data-word-line]')).find((el) => on(el, 1, 3));
  if (line) return line.dataset.wordLine!;
  return Array.from(bubble.querySelectorAll<HTMLElement>('[data-word-mark]')).find((el) => on(el, 5, 5))?.dataset.wordMark ?? null;
}
