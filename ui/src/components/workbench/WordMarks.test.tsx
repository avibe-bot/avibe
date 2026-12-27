/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MessageMark, WorkbenchMessage } from '../../context/ApiContext';
import { bare, passageOf, rangeOf, spanOf, spanRead, wordsOf } from '../../lib/letters';
import { keyOf } from '../../lib/reactions';
import { givingWay, passageAt } from '../../lib/wordPlaces';
import { Markdown } from '../ui/markdown';
import { MessageActions } from './MessageActions';
import { WordMarks } from './WordMarks';

const drawn = vi.hoisted(() => [] as string[]);
vi.mock('../../lib/drawings', async (real) => ({ ...(await real<typeof import('../../lib/drawings')>()), playDrawing: (_: HTMLElement, emoji: string) => { drawn.push(emoji); } }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string, words?: Record<string, string>) => (key === 'chat.react.onWords' ? `${words?.emoji} ${words?.words}` : key) }) }));

const TEXT = '1. Look at the **title**, only two words.\n2. Keep [the end](https://example.com), or drop the end?';
const mark = (text: string, emoji = '✅', over: Partial<MessageMark> = {}): MessageMark => ({ emoji, by: 'user', mine: true, text, nth: 0, ...over });
const message = (marks: MessageMark[], over: Partial<WorkbenchMessage> = {}) => (
  { id: 'its', author: 'agent', type: 'result', platform: 'avibe', text: TEXT, content: {}, metadata: {}, marks, ...over } as WorkbenchMessage
);
/** Letters are ten wide and stand in lines of forty; an element stands where its style says. */
const WIDE = 10;
const LINE = 40;
const box = (left: number, top: number, width: number, height: number) => ({ left, top, width, height, right: left + width, bottom: top + height, x: left, y: top }) as DOMRect;
const played: string[] = [];
const bubble = () => document.querySelector<HTMLElement>('[data-message-bubble]')!;

beforeEach(() => {
  played.length = drawn.length = 0;
  vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  Range.prototype.getClientRects = function rects(this: Range) {
    const { letters } = wordsOf(bubble());
    const [from, to] = [[this.startContainer, this.startOffset], [this.endContainer, this.endOffset - 1]]
      .map(([node, at]) => letters.findIndex((each) => each.node === node && each.at === at));
    const lines = new Map<number, DOMRect>();
    for (let at = from; at <= to; at += 1) {
      const [row, x] = [Math.floor(at / LINE), (at % LINE) * WIDE];
      const left = lines.get(row)?.left ?? x;
      lines.set(row, box(left, row * 20, x + WIDE - left, 16));
    }
    return [...lines.values()] as unknown as DOMRectList;
  };
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function where(this: HTMLElement) {
    const [left, top, width, height] = (['left', 'top', 'width', 'height'] as const).map((side) => parseFloat(this.style[side]) || 0);
    return box(left, top, width, height);
  });
  Object.assign(Element.prototype, {
    animate(this: HTMLElement) {
      played.push(this.dataset.emoji ?? 'line');
      return { finished: Promise.resolve() };
    },
  });
});
afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  Reflect.deleteProperty(Range.prototype, 'getClientRects');
  Reflect.deleteProperty(Element.prototype, 'animate');
});

const row = (its: WorkbenchMessage, canReact = true) => (
  <div data-message-id="its">
    <div data-message-bubble="">
      <Markdown content={its.text ?? ''} />
      <WordMarks message={its} canReact={canReact} />
    </div>
  </div>
);
/** Which words have a line, and which emoji stands on them. */
const stand = () => {
  const { letters } = wordsOf(bubble());
  const lines = Array.from(bubble().querySelectorAll<HTMLElement>('[data-word-line]'), (el) => {
    const first = (parseFloat(el.style.top) / 20) * LINE + parseFloat(el.style.left) / WIDE;
    return letters.slice(Math.ceil(first), Math.round(first + parseFloat(el.style.width) / WIDE)).map(({ node, at }) => node.data[at]).join('');
  });
  return [lines.join('|'), Array.from(bubble().querySelectorAll<HTMLElement>('[data-word-mark]'), (el) => el.dataset.emoji).join('')];
};

describe('an emoji on some words', () => {
  it('stands on their upper right corner, with a line under each of their lines', () => {
    render(row(message([mark('title, only two words. Keep', '👍')])));
    expect(stand()).toEqual(['title,onlytwowords.Keep', '👍']);
    const button = screen.getByRole('button');
    // Its middle is 3 right of the last letter and 1 above it.
    expect([button.style.left, button.style.top, button.style.width]).toEqual([`${32 * WIDE + 3 - 6}px`, '-7px', '12px']);
    expect(button.getAttribute('aria-label')).toMatch(/^👍 title, only two words\.\s*Keep$/);
    cleanup();
    render(row(message([mark('Keep the end, or drop')])));
    expect(stand()).toEqual(['Keeptheend,o|rdrop', '✅']);
  });

  it('is found at the place that is meant, and nowhere when its words are gone', () => {
    const view = render(row(message([mark('the end', '✅', { nth: 1 })])));
    expect(stand()[0]).toBe('theend');
    expect(parseFloat(bubble().querySelector<HTMLElement>('[data-word-line]')!.style.top)).toBe(20);
    view.rerender(row(message([mark('the end', '✅', { nth: 2 }), mark('not there')])));
    expect(stand()).toEqual(['', '']);
  });

  it('gives way to a new one of his that reaches into it, but not to that of somebody else', () => {
    const [old, side, theirs] = [mark('only two words'), mark('Keep'), mark('two words', '🎉', { mine: undefined })];
    render(row(message([old, side, theirs])));
    expect(givingWay(bubble(), [old, side, theirs], { text: 'title, only', nth: 0 })).toEqual([keyOf(old)]);
    expect([{ text: 'only two words', nth: 0 }, { text: 'title,', nth: 0 }, { text: 'not there', nth: 0 }].flatMap((to) => givingWay(bubble(), [old, side, theirs], to))).toEqual([]);
    cleanup();
    render(row(message([old, mark('title, only', '❤️', { mine: undefined }), mark('only two words', '🎉', { mine: undefined })])));
    expect(stand()).toEqual(['title,only|onlytwowords', '❤️✅🎉']);
  });

  it('keeps two passages that touch apart', () => {
    render(row(message([mark('only two'), mark('title,')])));
    const [first, second] = Array.from(bubble().querySelectorAll<HTMLElement>('[data-word-line]'), (el) => el.getBoundingClientRect());
    expect(second.left - first.right).toBe(3);
  });

  it('is cut off with each of its lines by the box that line stands in, and by no other', () => {
    // Forty letters before the box, twenty in it, of which it shows the first ten.
    const [before, inside] = ['a'.repeat(38) + 'bc', 'defghijklmnopqrstuvw'];
    const its = { ...message([mark(`bc${inside.slice(0, 4)}`)]), text: '' };
    const page = (over: Partial<WorkbenchMessage>) => (
      <div data-message-bubble="">
        <p>{before}</p>
        <div data-testid="box" style={{ overflowX: 'hidden', overflowY: 'hidden', left: 0, top: 20 }}>{inside}</div>
        <p>xyz</p>
        <WordMarks message={{ ...its, ...over }} canReact />
      </div>
    );
    const size = { clientWidth: 10 * WIDE, clientHeight: 20 };
    const restore = Object.keys(size).map((side) => [side, Object.getOwnPropertyDescriptor(Element.prototype, side)!] as const);
    for (const [side, value] of Object.entries(size)) Object.defineProperty(Element.prototype, side, { configurable: true, get: () => value });
    const view = render(page({}));
    expect(stand()).toEqual(['bc|defg', '✅']);
    view.rerender(page({ marks: [mark('bcdefghijklmnop')] })); // Its end is out of sight, and what is seen has its line.
    expect(stand()).toEqual(['bc|defghijklm', '']);
    for (const [side, was] of restore) Object.defineProperty(Element.prototype, side, was);
  });

  it('stands still when the row is drawn, and lands once when he puts it there', () => {
    const view = render(row(message([mark('title')])));
    expect([played, drawn]).toEqual([[], []]);
    view.rerender(row(message([mark('title'), mark('two', '🎉')])));
    expect([played, drawn]).toEqual([['🎉', 'line'], ['🎉']]);
    view.rerender(row(message([mark('two', '🎉', { text: 'two' }), mark('title')]))); // As the instance tells it.
    view.rerender(row(message([mark('title'), mark('two', '👍')]))); // Another in its place: the words had their line.
    expect([played, drawn]).toEqual([['🎉', 'line'], ['🎉', '👍']]);
  });

  it('is one thing with its words to the finger', () => {
    render(row(message([mark('title')])));
    const [left, right] = [9 * WIDE, 14 * WIDE];
    expect([[left, 0], [right, 18], [right + 13, -10], [left - 3, 5], [left, 25]].map(([x, y]) => passageAt(bubble(), x, y) !== null)).toEqual([true, true, true, false, false]);
  });

  it('is only looked at by whoever may not react', () => {
    render(row(message([mark('title')]), false));
    expect(screen.getByRole<HTMLButtonElement>('button').disabled).toBe(true);
  });
});

describe('a tap', () => {
  const react = vi.fn();
  const open = (marks: MessageMark[]) => {
    react.mockClear();
    const its = message(marks);
    const scroller = { current: null as HTMLDivElement | null };
    const page = () => (
      <>
        <div ref={scroller}>{row(its)}</div>
        <MessageActions scrollRef={scroller} messageById={new Map([['its', its]])} pickFor={null} onPickFor={vi.fn()} onQuote={vi.fn()} onReact={react} />
      </>
    );
    render(page());
  };
  const bar = () => document.querySelector<HTMLElement>('[data-message-bar]');
  const tap = (target: Element, x = 0, y = 0) => {
    fireEvent.pointerDown(target);
    fireEvent.click(target, { clientX: x, clientY: y });
  };
  const pressed = () => bar()?.querySelector('[aria-pressed="true"]')?.getAttribute('aria-label') ?? null;

  it('on the words or on the emoji brings the emojis alone, his own among them, for these words', () => {
    open([mark('title', '👍')]);
    tap(screen.getByText('title'), 9 * WIDE + 5, 5);
    expect([bar()!.querySelectorAll('button').length, pressed()]).toEqual([6, '👍']);
    expect(document.querySelectorAll('[data-lit]').length + played.length).toBeGreaterThan(0);
    fireEvent.click(within(bar()!).getByRole('button', { name: '🎉' }));
    expect(react).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'its' }), '🎉', { text: 'title', nth: 0 });
    expect(bar()).toBeNull();
    tap(screen.getByRole('button', { name: '👍 title' }));
    expect(pressed()).toBe('👍');
    tap(screen.getByRole('button', { name: '👍 title' }));
    expect(bar()).toBeNull();
  });

  it('beside them is about the whole message, and a link in them opens', () => {
    open([mark('Keep the end')]);
    tap(screen.getByText('title'), 9 * WIDE + 5, 5);
    expect([bar()!.querySelectorAll('button').length, pressed()]).toEqual([8, null]);
    fireEvent.click(within(bar()!).getByRole('button', { name: '🎉' }));
    expect(react).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'its' }), '🎉', null);
    tap(screen.getByText('the end'), 35 * WIDE, 5);
    expect(bar()).toBeNull();
  });
});

describe('the words he has selected', () => {
  const select = (from: [Node, number], to: [Node, number]) => {
    const range = document.createRange();
    range.setStart(...from);
    range.setEnd(...to);
    return passageOf(bubble(), range);
  };

  it('are told as the message writes them, with the place they stand at', () => {
    render(row(message([])));
    const all = wordsOf(bubble()).letters;
    const last = all[all.length - 1];
    expect(select([last.node, last.at - 7], [last.node, last.at])).toEqual({ text: 'theend', nth: 1 });
    expect(select([bubble(), 0], [bubble(), 0])).toBeNull();
  });

  it('count what the message quotes, as the instance does, but not the quote at its top', () => {
    render(
      <div data-message-bubble="">
        <button type="button" data-message-quote="">slow</button>
        <Markdown content={'> slow\n\nslow'} sentences={[{ line: 0, lines: 1, text: 'slow', message_id: 'his' }]} />
      </div>,
    );
    expect(document.querySelectorAll('blockquote[data-message-quote]')).toHaveLength(1);
    const all = wordsOf(bubble()).letters;
    const last = all[all.length - 1];
    expect(select([last.node, last.at - 3], [last.node, last.at + 1])).toEqual({ text: 'slow', nth: 1 });
    // Who quotes from it means what it says itself.
    expect(wordsOf(bubble(), 'read').text).toBe('slow');
  });

  it.each(['written', 'read'] as const)('stand where they are after an emoji too, as they are %s', (by) => {
    render(<div data-message-bubble=""><Markdown content="😀👍🏽 hello there" /></div>);
    const all = wordsOf(bubble(), by);
    expect(rangeOf(all, by === 'read' ? spanRead(all, 'hello')! : spanOf(all, { text: 'hello', nth: 0 })!)?.toString()).toBe('hello');
  });

  it('leave out what is not the message, and call an Agent as the message does', () => {
    render(
      <MemoryRouter>
        <div data-message-bubble="">
          <Markdown content="Ask @<agent:Merge Helper> now" agentMentions references={[{ kind: 'agent', name: 'merge-helper' }] as never} />
          <div data-not-words="">notes.pdf</div>
        </div>
      </MemoryRouter>,
    );
    // The message calls it by the name it has, in capitals or not.
    expect(document.querySelector('[data-agent-mention]')?.getAttribute('data-agent-mention')).toBe('merge-helper');
    expect(wordsOf(bubble()).text).toBe('Ask@merge-helpernow');
    expect(bare('Ask @<agent:Merge Helper> now')).toBe('Ask@merge-helpernow');
    const file = screen.getByText('notes.pdf').firstChild!;
    expect(select([file, 0], [file, 5])).toBeNull();
  });

  it('take a marker that is only text as the mention it is for the instance', () => {
    render(<div data-message-bubble=""><Markdown content={'Not `#<sesunknown12>` but #<sesunknown12>.'} /></div>);
    const all = wordsOf(bubble());
    expect(all.text).toBe('Not#sesunknown12but#sesunknown12.');
    const last = all.letters[all.letters.length - 4];
    const picked = select([last.node, last.at], [last.node, last.at + 2]);
    expect(picked).toEqual({ text: '#<sesunknown12>', nth: 1 });
    expect(spanOf(all, picked!)).not.toBeNull();
  });

  it('take a mention as a whole, by whom it names', () => {
    render(
      <div data-message-bubble="">
        Ask <a data-bot-mention="main"><span className="bot-avatar">P</span><span>Cheese</span></a> or <span data-session-mention="sesabc">#A title</span>, not Cheese
        <button type="button">Copy</button>
      </div>,
    );
    const cheese = screen.getByText('Cheese').firstChild!;
    expect(wordsOf(bubble()).text).toBe('Ask@mainor#sesabc,notCheese');
    expect(select([cheese, 2], [screen.getByText('#A title').firstChild!, 2])).toEqual({ text: '@<bot:main>or#<sesabc>', nth: 0 });
    const after = screen.getByText('#A title').nextSibling!;
    expect(select([after, 6], [after, 12])).toEqual({ text: 'Cheese', nth: 0 });
  });
});
