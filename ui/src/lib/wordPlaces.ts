// Where the emojis on some words of a message are drawn over its bubble, and what a finger finds there
// (ui/design: chat/words). Everything is measured on the letters as they stand; nothing is put between them.
import type { MessageMark } from '../context/ApiContext';
import { linesOf, rangeOf, spanOf, wordsOf, type Line } from './letters';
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

/** The opaque colour under some words: every ground from the page down to their block, one over the other. */
function groundOf(node: Node, bubble: HTMLElement): string {
  let el = node.parentElement;
  while (el && el !== bubble && getComputedStyle(el).display.startsWith('inline')) el = el.parentElement;
  const canvas = document.createElement('canvas').getContext('2d', { willReadFrequently: true });
  if (!canvas) return 'transparent';
  const grounds: string[] = [];
  for (let at = el; at; at = at.parentElement) grounds.push(getComputedStyle(at).backgroundColor);
  canvas.canvas.width = canvas.canvas.height = 1;
  for (const ground of ['white', ...grounds.reverse()]) {
    // A colour the canvas does not read leaves nothing, not the one before it again.
    canvas.fillStyle = 'transparent';
    canvas.fillStyle = ground;
    canvas.fillRect(0, 0, 1, 1);
  }
  const [red, green, blue] = canvas.getImageData(0, 0, 1, 1).data;
  return `rgb(${red} ${green} ${blue})`;
}

/** Between which edges the box is seen that some words stand in: nothing is drawn beyond them. */
function cutOf(node: Node, bubble: HTMLElement, [x, y]: [number, number]): Line {
  const cut = { left: -Infinity, right: Infinity, top: -Infinity, bottom: Infinity };
  for (let el = node.parentElement; el && el !== bubble; el = el.parentElement) {
    const { overflowX, overflowY } = getComputedStyle(el);
    const box = el.getBoundingClientRect();
    const [left, top] = [box.left + el.clientLeft - x, box.top + el.clientTop - y];
    if (overflowX !== 'visible') {
      cut.left = Math.max(cut.left, left);
      cut.right = Math.min(cut.right, left + el.clientWidth);
    }
    if (overflowY !== 'visible') {
      cut.top = Math.max(cut.top, top);
      cut.bottom = Math.min(cut.bottom, top + el.clientHeight);
    }
  }
  return cut;
}
/** Whether a line of words is seen between these edges, its better half at least. */
const seen = (line: Line, cut: Line) => (line.top + line.bottom) / 2 > cut.top && (line.top + line.bottom) / 2 < cut.bottom;

export function placesIn(bubble: HTMLElement, marks: readonly MessageMark[]): Place[] {
  const words = wordsOf(bubble);
  const found = marks.flatMap((mark) => {
    const span = spanOf(words, mark);
    return span ? [{ mark, span, key: keyOf(mark) }] : [];
  });
  // A new passage of his that reaches into an old one takes its place, before the instance has said so.
  const stand = found.filter(({ mark, span, key }, index) => !mark.mine || !found.slice(index + 1).some((later) => (
    later.mark.mine && later.key !== key && later.span.start < span.end && span.start < later.span.end
  )));
  const passages = [...new Map(stand.map((each) => [each.key, each])).values()].sort((one, other) => one.span.start - other.span.start);
  const home = bubble.getBoundingClientRect();
  const [x, y] = [home.left + bubble.clientLeft, home.top + bubble.clientTop];
  const pill = bubble.querySelector(':scope > [data-message-marks]')?.getBoundingClientRect();
  return passages.flatMap(({ key, span }, index) => {
    const lines = linesOf(bubble, words, span);
    const range = rangeOf(words, span);
    const last = lines[lines.length - 1];
    if (!last || !range) return [];
    const each = counted(stand.filter((one) => one.key === key).map(({ mark }) => mark));
    const cut = cutOf(range.endContainer, bubble, [x, y]);
    const width = each.length * SIZE;
    const top = last.top - UP - SIZE / 2;
    let left = last.right + RIGHT - SIZE / 2;
    // The bubble's corner is the whole message's: beside its pill, never under it.
    if (pill && top - RING < pill.bottom - y + 1 && left + width + RING > pill.left - x - 1) {
      left = pill.left - x - 2 - RING - width;
    }
    const touches = passages[index - 1]?.span.end === span.start;
    return [{
      key,
      words: range.toString().replace(/\s+/g, ' ').trim(),
      lines: lines
        .map((line, row) => ({ ...line, left: Math.max(line.left + (touches && row === 0 ? APART : 0), cut.left), right: Math.min(line.right, cut.right) }))
        .filter((line) => line.right - line.left > 1 && seen(line, cut)),
      emojis: last.right > cut.right + 1 || last.right < cut.left || !seen(last, cut) ? null : { left, top, each, ground: groundOf(range.endContainer, bubble) },
    }];
  });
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
