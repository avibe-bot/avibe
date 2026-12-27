/** @vitest-environment jsdom */
import { afterEach, describe, expect, it } from 'vitest';

import { lightUp } from './lightUp';

describe('the light on quoted words', () => {
  afterEach(() => { document.body.innerHTML = ''; });

  it.each([
    ['Ask @Vibey first', true],
    ['Ask @<bot:main> first', false],
  ])('finds %j where a mention is drawn with a face: %s', (words, found) => {
    document.body.innerHTML = '<div><p>Now. Ask <span data-bot-mention="main"><span class="bot-avatar">V</span><span>@Vibey</span></span> first, then go.</p></div>';
    Range.prototype.getClientRects = () => [] as unknown as DOMRectList;
    expect(lightUp(document.body.firstElementChild as HTMLElement, words)).toBe(found);
  });
});
