// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { IN_USE_MS, isWindowInUse, onSignOfLife } from './signsOfLife';

const at = (x: number, y: number, moved = 0) => {
  const event = new Event('pointermove');
  Object.assign(event, { screenX: x, screenY: y, movementX: moved, movementY: 0 });
  window.dispatchEvent(event);
};

describe('signs of life in this window', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    window.dispatchEvent(new Event('keydown'));
  });
  afterEach(() => { vi.useRealTimers(); vi.restoreAllMocks(); vi.unstubAllGlobals(); });
  const later = (ms: number) => vi.setSystemTime(Date.now() + ms);

  it('counts as in use for a while after the last one, and no longer', () => {
    later(IN_USE_MS);
    expect(isWindowInUse()).toBe(true);
    later(1);
    expect(isWindowInUse()).toBe(false);
  });

  it.each([
    ['a phone in the hand', { coarse: true, fine: false }, true],
    ['a tablet with a trackpad', { coarse: true, fine: true }, false],
    ['a computer', { coarse: false, fine: true }, false],
  ])('asks for a sign of life only where there is a mouse: %s', (_name, pointer, inUse) => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: query === '(pointer: coarse)' ? pointer.coarse : query === '(any-pointer: fine)' && pointer.fine }));
    later(IN_USE_MS + 1);
    expect(isWindowInUse()).toBe(inUse);
  });

  it.each(['pointerdown', 'keydown', 'wheel', 'touchstart', 'touchmove'])('takes a %s for one', (type) => {
    later(IN_USE_MS + 1);
    window.dispatchEvent(new Event(type));
    expect(isWindowInUse()).toBe(true);
  });

  it('takes a move of the mouse for one, and neither the page moving under it nor its own scrolling', () => {
    at(100, 100);
    later(IN_USE_MS + 1);
    const heard = vi.fn();
    const stop = onSignOfLife(heard);
    at(100, 100);
    window.dispatchEvent(new Event('scroll'));
    expect(isWindowInUse()).toBe(false);
    expect(heard).not.toHaveBeenCalled();
    at(101, 100);
    expect(isWindowInUse()).toBe(true);
    expect(heard).toHaveBeenCalledTimes(1);
    stop();
    at(140, 100);
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it.each([['focus', () => window.dispatchEvent(new Event('focus'))], ['into sight', () => document.dispatchEvent(new Event('visibilitychange'))]])('takes the window coming back (%s) for one', (_name, back) => {
    later(IN_USE_MS + 1);
    window.dispatchEvent(new Event('blur'));
    expect(isWindowInUse()).toBe(false);
    back();
    expect(isWindowInUse()).toBe(true);
  });

  it('takes a page out of the browser’s memory for one, and an ordinary load for none', () => {
    later(IN_USE_MS + 1);
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: false }));
    expect(isWindowInUse()).toBe(false);
    window.dispatchEvent(Object.assign(new Event('pageshow'), { persisted: true }));
    expect(isWindowInUse()).toBe(true);
  });

  it.each([['/chat/ses1', false, false], ['/inbox', false, true], ['/', false, true], ['/', true, false]])('loaded at %s (home screen app: %s), takes the first chat that opens for one: %s', async (path, standalone, counts) => {
    vi.stubGlobal('matchMedia', (query: string) => ({ matches: standalone && query.includes('standalone') }));
    // The module comes with the first chat, so the address has moved on by then.
    vi.spyOn(performance, 'getEntriesByType').mockReturnValue([{ name: `http://localhost${path}`, type: 'reload' } as unknown as PerformanceEntry]);
    window.history.replaceState(null, '', '/chat/ses1');
    vi.resetModules();
    const fresh = await import('./signsOfLife');
    later(IN_USE_MS + 1);
    fresh.chatOpened();
    expect(fresh.isWindowInUse()).toBe(counts);
    later(IN_USE_MS + 1);
    fresh.chatOpened();
    expect(fresh.isWindowInUse()).toBe(true);
  });
});
