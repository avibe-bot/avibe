/** @vitest-environment jsdom */
import { cleanup, fireEvent, render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { MessageReaction } from '../../context/ApiContext';
import { afterMyTap, counted } from '../../lib/reactions';
import { stillOf } from '../../lib/drawings';
import { REACTION_EMOJIS } from '../../lib/reactionEmojis';
import { MessageMarks } from './MessageMarks';

const drawn = vi.hoisted(() => [] as string[]);
vi.mock('../../lib/drawings', async (real) => ({ ...(await real<typeof import('../../lib/drawings')>()), playDrawing: (_: HTMLElement, emoji: string) => { drawn.push(emoji); } }));
vi.mock('react-i18next', () => ({ useTranslation: () => ({ t: (key: string) => key }) }));

const his: MessageReaction = { emoji: '👍', by: 'user', mine: true };
const its: MessageReaction = { emoji: '🎉', by: 'agent' };
const other: MessageReaction = { emoji: '👍', by: 'user' };

describe('what a tap does', () => {
  it('puts one there, changes it, and takes it back', () => {
    expect(afterMyTap({}, '👍')).toEqual({ mine: '👍', reactions: [his] });
    expect(afterMyTap({ reactions: [his, its] }, '❤️')).toEqual({ mine: '❤️', reactions: [its, { emoji: '❤️', by: 'user', mine: true }] });
    expect(afterMyTap({ reactions: [other, his] }, '👍')).toEqual({ mine: null, reactions: [other] });
  });

  it('counts each once', () => {
    expect(counted([other, its, his])).toEqual([{ emoji: '👍', count: 2, mine: true }, { emoji: '🎉', count: 1, mine: false }]);
  });
});

describe('what stands on the corner', () => {
  const played: string[] = [];
  beforeEach(() => {
    played.length = 0;
    drawn.length = 0;
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    Object.assign(Element.prototype, {
      animate(this: Element) {
        played.push(this.getAttribute('data-reaction') ?? 'all');
        return { finished: Promise.resolve() };
      },
    });
  });
  afterEach(() => {
    cleanup();
    Reflect.deleteProperty(Element.prototype, 'animate');
    vi.unstubAllGlobals();
  });
  const open = (reactions?: MessageReaction[], seen?: 'live' | 'still') => {
    const view = render(<MessageMarks own reactions={reactions} seen={seen} />);
    return {
      text: () => Array.from(view.container.querySelectorAll('[data-drawing], .tabular-nums'), (each) => each.getAttribute('data-drawing') ?? each.textContent).join(''),
      now: (next?: MessageReaction[], eyes?: 'live' | 'still') => view.rerender(<MessageMarks own reactions={next} seen={eyes} />),
    };
  };

  it('is nothing on a message nobody touched', () => {
    expect(open().text()).toBe('');
  });

  it('moves only when something comes while it stands there', () => {
    const page = open([his]);
    expect(played).toEqual([]);
    page.now([his, its]);
    expect(played).toEqual(['🎉']);
    page.now([his, other, its]);
    expect(page.text()).toBe('👍2🎉');
    expect(played).toEqual(['🎉', '👍']);
    page.now([its]);
    page.now([its]);
    expect(played).toEqual(['🎉', '👍']);
    expect(drawn).toEqual(['🎉', '👍']);
  });

  it('gives the place of the eyes to an emoji of the partner, and keeps them beside his own', () => {
    const page = open(undefined, 'live');
    expect([page.text(), played]).toEqual(['👀', ['all']]);
    page.now([his], 'still');
    expect(page.text()).toBe('👍👀');
    page.now([his, its], 'still');
    expect(page.text()).toBe('👍🎉');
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

describe('the set', () => {
  it('has a picture of every one that can be put on a message, and of the eyes', () => {
    expect([...REACTION_EMOJIS, '👀'].filter((emoji) => !stillOf(emoji))).toEqual([]);
    expect(stillOf('🧭')).toBeUndefined();
  });
});
