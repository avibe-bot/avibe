// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';

import { prefetchInTurn } from './routePages';

describe('the pages fetched in idle time', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('keep their turn while there is no line, and are all fetched when it is back', async () => {
    vi.useFakeTimers();
    let away = false;
    vi.stubGlobal('fetch', vi.fn(async () => {
      if (away) throw new TypeError('Load failed');
      return Response.json({ status: 'ok' });
    }));
    const fetched: string[] = [];
    const page = (name: string) => ({
      preload: vi.fn(async () => {
        if (away) throw new TypeError('Importing a module script failed.');
        fetched.push(name);
        if (name === 'chat') away = true;
      }),
    });
    const pages = ['chat', 'inbox', 'settings'].map(page);
    const stop = prefetchInTurn([...pages]);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(fetched).toEqual(['chat']);
    expect(pages[1].preload).toHaveBeenCalledTimes(1);
    expect(pages[2].preload).not.toHaveBeenCalled();
    away = false;
    await vi.advanceTimersByTimeAsync(20_000);
    expect(fetched).toEqual(['chat', 'inbox', 'settings']);
    stop();
  });

  it('do not stand still at one that is gone', async () => {
    vi.useFakeTimers();
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ status: 'ok' })));
    const gone = { preload: vi.fn(async () => { throw new TypeError('Importing a module script failed.'); }) };
    const next = { preload: vi.fn(async () => undefined) };
    const stop = prefetchInTurn([gone, next]);
    await vi.advanceTimersByTimeAsync(20_000);
    expect(gone.preload).toHaveBeenCalledTimes(1);
    expect(next.preload).toHaveBeenCalledTimes(1);
    stop();
  });
});
