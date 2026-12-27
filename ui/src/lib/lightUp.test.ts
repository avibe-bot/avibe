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
});
