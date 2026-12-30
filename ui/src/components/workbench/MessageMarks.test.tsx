/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MessageReaction } from '../../context/ApiContext';
import type { Passage } from '../../lib/letters';
import { afterMyTap, counted, withTapped } from '../../lib/reactions';
import { stillOf } from '../../lib/emojiStills';
import { systemDraws } from '../../lib/systemEmoji';
import { MessageMarks } from './MessageMarks';

const drawn = vi.hoisted(() => [] as string[]);
vi.mock('../../lib/emojiMotion', async (real) => ({
  ...(await real<typeof import('../../lib/emojiMotion')>()),
  playEmoji: (_: HTMLElement, emoji: string, { only }: { only?: string } = {}) => { drawn.push(only ? `${emoji} ${only}` : emoji); },
  leaveEmoji: (_: HTMLElement, glyph: HTMLElement) => { drawn.push(`-${glyph.parentElement!.dataset.drawing}`); },
}));
vi.mock('../../lib/systemEmoji', async (real) => ({ ...(await real<typeof import('../../lib/systemEmoji')>()), systemDraws: vi.fn(() => true) }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const his: MessageReaction = { emoji: '👍', by: 'user', mine: true };
const its: MessageReaction = { emoji: '🎉', by: 'agent' };
const other: MessageReaction = { emoji: '👍', by: 'user' };

describe('what a tap does', () => {
  const tap = (message: Parameters<typeof afterMyTap>[0], emoji: string, words: Passage | null = null) => (
    withTapped(message, { words, emoji: afterMyTap(message, emoji, words) })
  );

  it('puts one there, changes it, and takes it back', () => {
    expect(tap({}, '👍')).toEqual({ reactions: [his] });
    expect(tap({ reactions: [his, its] }, '❤️')).toEqual({ reactions: [its, { emoji: '❤️', by: 'user', mine: true }] });
    expect(tap({ reactions: [other, his] }, '👍')).toEqual({ reactions: [other] });
  });

  it('does the same for some words, however their spaces are written, and leaves the rest alone', () => {
    const [here, there] = [{ ...his, text: 'the end', nth: 0 }, { ...his, text: 'the end', nth: 1 }];
    const message = { reactions: [his], marks: [here, there, { ...other, text: 'the end', nth: 0 }] };
    expect(tap(message, '👍', { text: 'theend', nth: 0 })).toEqual({ reactions: [his], marks: message.marks.slice(1) });
    expect(tap(message, '❤️', { text: 'the end', nth: 1 }).marks).toEqual([here, message.marks[2], { ...there, emoji: '❤️' }]);
    expect(tap(message, '👍', { text: 'end', nth: 0 }).marks).toHaveLength(4);
  });

  it('counts each once', () => {
    expect(counted([other, its, his])).toEqual([{ emoji: '👍', count: 2, mine: true }, { emoji: '🎉', count: 1, mine: false }]);
  });
});

describe('what stands on the corner', () => {
  beforeEach(() => {
    drawn.length = 0;
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    Object.assign(Element.prototype, { animate: () => ({ finished: Promise.resolve() }) });
  });
  afterEach(() => {
    cleanup();
    Reflect.deleteProperty(Element.prototype, 'animate');
    vi.unstubAllGlobals();
  });
  const open = (reactions?: MessageReaction[], seen?: 'live' | 'still', read = true) => {
    const view = render(<MessageMarks own reactions={reactions} seen={seen} read={read} />);
    return {
      text: () => Array.from(view.container.querySelectorAll('[data-drawing], .tabular-nums'), (each) => each.getAttribute('data-drawing') ?? each.textContent).join(''),
      now: (next?: MessageReaction[], eyes?: 'live' | 'still', nowRead = true) => view.rerender(<MessageMarks own reactions={next} seen={eyes} read={nowRead} />),
    };
  };

  it('is nothing on a message nobody touched', () => {
    expect(open().text()).toBe('');
  });

  it('comes at rest, and its pupils go once round when the message is read', () => {
    const page = open(undefined, 'live', false);
    expect(drawn).toEqual(['👀 comes']);
    page.now([his], 'live', false);
    page.now([his], 'live', true);
    page.now([his], 'live', true);
    expect(drawn).toEqual(['👀 comes', '👍', '👀 moves']);
  });

  it('does not move for a message that was read before he came', () => {
    open(undefined, 'still', true);
    expect(drawn).toEqual([]);
  });

  it('moves only when something comes while it stands there', () => {
    const page = open([his]);
    expect(drawn).toEqual([]);
    page.now([his, its]);
    expect(drawn).toEqual(['🎉']);
    page.now([his, other, its]);
    expect(page.text()).toBe('👍2🎉');
    expect(drawn).toEqual(['🎉', '👍']);
    page.now([its]);
    page.now([its]);
    expect(drawn).toEqual(['🎉', '👍', '-👍']);
  });

  it('gives the place of the eyes to an emoji of the partner, and keeps them beside his own', () => {
    const page = open(undefined, 'live');
    expect([page.text(), drawn]).toEqual(['👀', ['👀']]);
    page.now([his], 'still');
    expect(page.text()).toBe('👍👀');
    page.now([his, its], 'still');
    expect([page.text(), drawn]).toEqual(['👍🎉', ['👀', '👍', '-👀', '🎉']]);
    expect(document.querySelector('[data-seen-sign]')).toBeNull();
  });

  it('can be tapped by who may write, and only by him', () => {
    const tap = vi.fn();
    const view = render(<MessageMarks own={false} reactions={[his]} onReact={tap} />);
    fireEvent.click(view.getByRole('button'));
    view.rerender(<MessageMarks own={false} reactions={[his]} />);
    fireEvent.click(view.getByRole('button'));
    expect(tap.mock.calls).toEqual([['👍']]);
  });
});

describe('on a device that draws no emoji', () => {
  afterEach(() => {
    cleanup();
    vi.mocked(systemDraws).mockReturnValue(true);
  });

  it('is a picture where there is one, and else stays the character', async () => {
    vi.mocked(systemDraws).mockReturnValue(false);
    const view = render(<MessageMarks own reactions={[his, { emoji: '🧭', by: 'agent' }]} />);
    const shown = (emoji: string) => Array.from(view.container.querySelectorAll<HTMLElement>('[data-drawing]')).find((each) => each.dataset.drawing === emoji)!;
    await waitFor(() => expect(shown('👍').querySelector('img')?.getAttribute('src')).toBe(stillOf('👍')));
    expect([shown('👍').textContent, shown('🧭').textContent]).toEqual(['', '🧭']);
  });
});
