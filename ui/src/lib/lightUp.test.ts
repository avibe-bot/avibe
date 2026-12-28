/** @vitest-environment jsdom */
import { afterEach, describe, expect, it } from 'vitest';

import { lightUp } from './lightUp';

describe('the light on quoted words', () => {
  afterEach(() => { document.body.innerHTML = ''; });

  it.each([
    ['Ask @Vibey first', true],
    ['Ask @<bot:main> first', false],
    ['in Tea notes today', true],
    ['Login | slow', true],
    ['a | b, or c', true],
    ['Now. Ask', true],
  ])('finds %j where a mention is drawn with a face: %s', (words, found) => {
    document.body.innerHTML = '<div><p>Now.<span data-message-marks="">2</span> Ask <span data-bot-mention="main"><span class="bot-avatar">V</span><span>@Vibey</span></span> first, then go. It stands in <span data-session-mention="ses1">#Tea notes</span> today.</p><table><tbody><tr><td>Login</td><td>slow</td></tr></tbody></table><p>a | b, or c</p></div>';
    Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
    expect(lightUp(document.body.firstElementChild as HTMLElement, words)).toBe(found);
  });

  it('finds words with marks inside in their other form, and the place he picked of several', () => {
    document.body.innerHTML = '<div><p>one: yes</p><p>two: yes</p><p>「so」 he said</p><p>ask <span data-bot-mention="main">@Cheese</span></p><p>then ask <span data-bot-mention="main">@Cheese</span></p></div>';
    const bubble = document.body.firstElementChild as HTMLElement;
    const lit: string[] = [];
    Range.prototype.getClientRects = function rects(this: Range) {
      lit.push(`${this.startContainer.textContent} ${this.startOffset}`);
      return [] as unknown as DOMRectList;
    };
    expect([lightUp(bubble, 'yes'), lightUp(bubble, 'yes', { text: 'yes', nth: 1 }), lightUp(bubble, 'yes', { text: 'yes', nth: 7 }), lightUp(bubble, '『so』 he')]).toEqual([true, true, true, true]);
    expect(lit).toEqual(['one: yes 5', 'two: yes 5', 'one: yes 5', '「so」 he said 0']);
    lit.length = 0;
    expect(lightUp(bubble, 'ask @Cheese', { text: 'ask @<bot:main>', nth: 1 })).toBe(true);
    expect(lit[0]).toBe('then ask  5');
  });
});
