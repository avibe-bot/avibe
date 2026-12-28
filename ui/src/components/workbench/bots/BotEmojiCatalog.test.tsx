/* @vitest-environment jsdom */

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import catalog from 'virtual:emoji-catalog';

import { BOT_AVATAR_EMOJIS } from '@/lib/bots';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'zh-CN' } }),
}));

vi.stubGlobal('ResizeObserver', class {
  observe() {}
  unobserve() {}
  disconnect() {}
});

// jsdom lays nothing out; give every row and the viewport a height so the
// virtualized list renders its first rows.
const clientHeight = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'clientHeight');
beforeEach(() => {
  Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 36 });
  window.localStorage.clear();
});
afterEach(() => {
  cleanup();
  if (clientHeight) Object.defineProperty(HTMLElement.prototype, 'clientHeight', clientHeight);
  vi.restoreAllMocks();
  vi.resetModules();
});

// The emoji the newest Emoji version in the catalog added, and the Chinese name of one
// that no other emoji's names or keywords contain, so a search for it finds only it.
const newestVersion = Math.max(...catalog.map(([, , version]) => version));
const newest = new Set(catalog.filter(([, , version]) => version === newestVersion).map(([emoji]) => emoji));
const newestName = catalog
  .filter(([emoji]) => newest.has(emoji))
  .map(([, , , , , , zh]) => zh[0])
  .find((name) => catalog.filter(([, , , , , en, zh]) => [...en, ...zh].some((text) => text.includes(name))).length === 1)!;

/** A system whose emoji font draws as color glyphs everything except what `lacks` says. */
function systemDrawing(lacks: (emoji: string) => boolean) {
  const context = {
    canvas: { width: 0, height: 0 },
    font: '',
    textBaseline: '',
    fillStyle: '',
    measureText: (text: string) => ({ width: lacks(text) ? 16 : 8 }),
    clearRect: () => {},
    fillText: () => {},
    getImageData: () => ({ data: new Uint8ClampedArray(256).fill(200) }),
  };
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as unknown as CanvasRenderingContext2D);
}

async function renderCatalog(onPick = vi.fn(), forMessages = false) {
  const { default: BotEmojiCatalog } = await import('./BotEmojiCatalog');
  render(<BotEmojiCatalog current={null} onPick={onPick} columns={8} forMessages={forMessages} />);
  return onPick;
}

const search = (text: string) => fireEvent.change(screen.getByRole('searchbox'), { target: { value: text } });

describe('the emoji catalog', () => {
  it('holds every emoji the server accepts, the leading set included', () => {
    // The server's one-emoji cap (core/bots.py), in code points, as Python counts them.
    const cap = Number(/^EMOJI_MAX_LENGTH = (\d+)$/m.exec(readFileSync(resolve(process.cwd(), '../core/bots.py'), 'utf8'))?.[1]);
    const offered = catalog.flatMap(([emoji, , , , , , , skins]) => [emoji, ...(skins ?? [])]);
    expect(offered.length).toBeGreaterThan(3500);
    for (const emoji of offered) {
      expect([...emoji].length, emoji).toBeLessThanOrEqual(cap);
      expect(emoji, emoji).not.toMatch(/[\s\p{Cc}]/u);
    }
    // Picked from either surface, the same emoji is the same string.
    const known = new Set(catalog.map(([emoji]) => emoji));
    expect(BOT_AVATAR_EMOJIS.filter((emoji) => !known.has(emoji))).toEqual([]);
    // Skin-tone and hair swatches are not emoji on their own.
    expect(known.has('🏽')).toBe(false);
  });
});

describe('BotEmojiCatalog', () => {
  it('lets a touch keep its tap, and a mouse leave the cursor in the search field', async () => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    await renderCatalog();
    search('火箭');
    const rocket = await screen.findByRole('gridcell', { name: '火箭' });
    const down = (pointerType: string) => fireEvent(rocket, Object.assign(new MouseEvent('pointerdown', { bubbles: true, cancelable: true }), { pointerType }));
    expect(['touch', 'pen', 'mouse'].map(down)).toEqual([true, true, false]);
  });

  it('finds an emoji by its Chinese or English name, picks it, and lists it first next time', async () => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    const onPick = await renderCatalog();

    search('狐狸');
    fireEvent.click(await screen.findByRole('gridcell', { name: '狐狸' }));
    expect(onPick).toHaveBeenCalledWith('🦊');

    search('octopus');
    fireEvent.click(await screen.findByRole('gridcell', { name: '章鱼' }));
    expect(onPick).toHaveBeenLastCalledWith('🐙');

    cleanup();
    await renderCatalog();
    const recent = screen.getByRole('group', { name: 'bots.emojiPicker.recent' });
    expect([...recent.querySelectorAll('button')].map((button) => button.textContent)).toEqual(['🐙', '🦊']);
  });

  it.each([['火箭', '🚀'], ['rocket', '🚀'], ['Eyes', '👀']])('puts the one that is called just so first: %s', async (name, emoji) => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);
    await renderCatalog();
    search(name);
    await waitFor(() => expect(screen.getAllByRole('gridcell')[0].textContent).toBe(emoji));
  });

  it.each([
    ['an emoji newer than the system draws', (emoji: string) => newest.has(emoji), newestName, true],
    ['a flag the system spells as letters', (emoji: string) => /\p{RI}/u.test(emoji), '旗: 中国', true],
    ['an emoji the system draws', () => false, '狐狸', false],
  ])('leaves out %s', async (_case, lacks, name, missing) => {
    systemDrawing(lacks);
    await renderCatalog();
    search(name);
    if (missing) {
      expect(await screen.findByText('bots.emojiPicker.empty')).toBeTruthy();
    } else {
      expect(await screen.findByRole('gridcell', { name })).toBeTruthy();
    }
  });

  // 👀 says "seen", and the page puts it there by itself. A device without an emoji font has pictures of the common ones.
  it.each([
    ['狐狸', '🦊', () => false, true],
    ['指南针', '🧭', () => false, true],
    ['旗: 中国', '🇨🇳', () => false, false],
    ['眼睛', '👀', () => false, false],
    ['狐狸', '🦊', () => true, true],
    ['指南针', '🧭', () => true, false],
  ])('offers for a message what the server takes and the device can show: %s', async (name, emoji, lacks, there) => {
    systemDrawing(lacks);
    await renderCatalog(vi.fn(), true);
    search(name);
    await waitFor(() => expect(screen.queryByText('bots.emojiPicker.empty') ?? screen.queryAllByRole('gridcell')[0]).toBeTruthy());
    expect(screen.queryAllByRole('gridcell').some((cell) => cell.querySelector<HTMLElement>('[data-drawing]')?.dataset.drawing === emoji)).toBe(there);
  });
});
