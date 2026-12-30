/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MessageReaction } from '../../context/ApiContext';
import type { Passage } from '../../lib/letters';
import { afterMyTap, counted, withTapped } from '../../lib/reactions';
import { TURNS_MS } from '../../lib/emojiMotion';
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
  const open = (reactions?: MessageReaction[], seen?: 'live' | 'still', taken = true) => {
    const view = render(<MessageMarks own reactions={reactions} seen={seen} taken={taken} />);
    return {
      text: () => Array.from(view.container.querySelectorAll('[data-drawing], .tabular-nums'), (each) => each.getAttribute('data-drawing') ?? each.textContent).join(''),
      now: (next?: MessageReaction[], eyes?: 'live' | 'still', nowTaken = true) => view.rerender(<MessageMarks own reactions={next} seen={eyes} taken={nowTaken} />),
    };
  };

  it('is nothing on a message nobody touched', () => {
    expect(open().text()).toBe('');
  });

  it('comes at rest, and its pupils go round when the message is taken in', () => {
    const page = open(undefined, 'live', false);
    expect(drawn).toEqual(['👀 comes']);
    page.now([his], 'live', false);
    page.now([his], 'live', true);
    page.now([his], 'live', true);
    expect(drawn).toEqual(['👀 comes', '👍', '👀 moves']);
  });

  it('does not move for a message that was taken in before he came', () => {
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

describe('while the partner is at the message', () => {
  let views: ((inView: boolean) => void)[] = [];
  let hidden = false;
  beforeEach(() => {
    [drawn.length, views, hidden] = [0, [], false];
    vi.useFakeTimers();
    vi.spyOn(document, 'hidden', 'get').mockImplementation(() => hidden);
  });
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });
  const eyes = (over: Partial<Parameters<typeof MessageMarks>[0]> = {}) => <MessageMarks own seen="still" taken atWork {...over} />;
  /** How long it takes until the pupils go round. */
  const next = () => {
    const [from, had] = [Date.now(), drawn.length];
    vi.advanceTimersToNextTimer();
    expect(drawn.slice(had)).toEqual(['👀 moves']);
    return Date.now() - from;
  };
  const show = (now: boolean) => {
    hidden = !now;
    document.dispatchEvent(new Event('visibilitychange'));
  };

  it('they go round again and again, each time after 3 to 10 seconds of their own', () => {
    vi.spyOn(Math, 'random').mockReturnValueOnce(0).mockReturnValueOnce(1).mockReturnValueOnce(0.5).mockReturnValue(0.1);
    render(eyes());
    expect([next(), next(), next(), next()]).toEqual([3000, 10_000, 6500, 3700]);
  });

  it('rest that long after a turn, not from when it began', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0);
    const view = render(eyes({ atWork: false }));
    view.container.querySelector<HTMLElement>('[data-drawing]')!.dataset.playing = '';
    view.rerender(eyes());
    expect(next()).toBe(3000 + TURNS_MS);
  });

  it('do not start over because the row is drawn again', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0);
    const view = render(eyes());
    vi.advanceTimersByTime(2000);
    view.rerender(eyes({ onReact: () => undefined }));
    view.rerender(eyes({ seen: 'live', reactions: [his] }));
    vi.advanceTimersByTime(999);
    expect(drawn).toEqual(['👍']);
    vi.advanceTimersByTime(1);
    expect(drawn).toEqual(['👍', '👀 moves']);
  });

  it.each<[string, Partial<Parameters<typeof MessageMarks>[0]>]>([
    ['it waits', { taken: false }],
    ['nobody is at work', { atWork: false }],
    ['the eyes are gone', { seen: undefined, reactions: [his] }],
    ['an emoji of the partner has their place', { reactions: [its] }],
  ])('rest where %s, and also when that comes later', (_, over) => {
    const view = render(eyes(over));
    expect(vi.getTimerCount()).toBe(0);
    view.rerender(eyes());
    expect(vi.getTimerCount()).toBe(1);
    view.rerender(eyes(over));
    expect(vi.getTimerCount()).toBe(0);
  });

  it('leave nothing behind when the row goes', () => {
    render(eyes()).unmount();
    show(true);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('rest with Reduce Motion', () => {
    vi.stubGlobal('matchMedia', () => ({ matches: true, addEventListener() {}, removeEventListener() {} }));
    render(eyes());
    expect(vi.getTimerCount()).toBe(0);
  });

  it('rest while the page is hidden or they are scrolled away, and begin with a new pause when he sees them again', () => {
    vi.stubGlobal('IntersectionObserver', class {
      constructor(tell: (entries: { isIntersecting: boolean }[]) => void) { views.push((inView) => tell([{ isIntersecting: inView }])); }
      observe() {}
      disconnect() { views = []; }
    });
    vi.spyOn(Math, 'random').mockReturnValue(0);
    const view = render(eyes());
    const [scroll] = views;
    expect(vi.getTimerCount()).toBe(0); // Not known yet.
    scroll(true);
    vi.advanceTimersByTime(2000);
    scroll(false);
    show(false);
    show(true);
    expect(vi.getTimerCount()).toBe(0);
    scroll(true);
    vi.advanceTimersByTime(2000);
    show(false);
    expect(vi.getTimerCount()).toBe(0);
    show(true);
    expect(next()).toBe(3000);
    view.unmount();
    expect([views, vi.getTimerCount()]).toEqual([[], 0]);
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
