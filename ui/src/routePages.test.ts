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

  it('ask for no line once the shell is gone, and the one that was cut keeps its turn for the next', async () => {
    vi.useFakeTimers();
    const health = vi.fn(async () => { throw new TypeError('Load failed'); });
    vi.stubGlobal('fetch', health);
    const cut = { preload: vi.fn(async () => { throw new TypeError('Importing a module script failed.'); }) };
    const queue = [cut, { preload: vi.fn(async () => undefined) }];
    const all = [...queue];
    const stop = prefetchInTurn(queue);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(queue).toEqual(all.slice(1));
    stop();
    await vi.advanceTimersByTimeAsync(0);
    expect(queue).toEqual(all);
    const asked = health.mock.calls.length;
    await vi.advanceTimersByTimeAsync(60_000);
    expect(health).toHaveBeenCalledTimes(asked);
  });

  it('ask for no line when the one on its way is cut after the shell is gone', async () => {
    vi.useFakeTimers();
    const health = vi.fn(async () => Response.json({ status: 'ok' }));
    vi.stubGlobal('fetch', health);
    let cut: (error: Error) => void = () => {};
    const onItsWay = { preload: vi.fn(() => new Promise((_, reject) => { cut = reject; })) };
    const queue = [onItsWay];
    const stop = prefetchInTurn(queue);
    await vi.advanceTimersByTimeAsync(10_000);
    stop();
    cut(new TypeError('Importing a module script failed.'));
    await vi.advanceTimersByTimeAsync(0);
    expect(queue).toEqual([onItsWay]);
    expect(health).not.toHaveBeenCalled();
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
