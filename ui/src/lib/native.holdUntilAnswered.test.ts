/** @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest';

const originalFetch = window.fetch;
let visibility: DocumentVisibilityState = 'visible';
Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
const settle = async () => { for (let i = 0; i < 12; i += 1) await Promise.resolve(); };

const open = async (direct = 4) => {
  vi.useFakeTimers();
  const calls: { params: unknown; resolve: (value: unknown) => void; reject: (error: unknown) => void }[] = [];
  Object.defineProperty(window, 'avibeNative', { configurable: true, value: {
    contract: 1, platform: 'ios', shellVersion: '1.0 (1)', capabilities: { direct }, on: () => () => undefined,
    call: (_method: string, params: unknown) => new Promise((resolve, reject) => { calls.push({ params, resolve, reject }); }),
  } });
  vi.resetModules();
  const sent: string[] = [];
  window.fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
    sent.push(init?.method ?? 'GET');
    return new Response(null, { status: 204 });
  }) as typeof window.fetch;
  (await import('./pageConnections')).installPageFetchCounting();
  const native = await import('./native');
  // The page ships without its word; this is what the word stands on.
  native.directWriteHold.ships = true;
  native.nativeDirectBaselineState();
  calls[0].resolve({ preferred: 'tunnel', sequence: 1, closure: 0 });
  await settle();
  await vi.advanceTimersByTimeAsync(1);
  visibility = 'hidden';
  document.dispatchEvent(new Event('visibilitychange'));
  visibility = 'visible';
  document.dispatchEvent(new Event('visibilitychange'));
  void window.fetch('/api/read');
  void window.fetch('/api/messages', { method: 'POST' });
  return { calls, sent };
};

afterEach(() => {
  vi.useRealTimers();
  Reflect.deleteProperty(window, 'avibeNative');
  window.fetch = originalFetch;
});

describe('the page keeps its word until the call that carried it is answered', () => {
  it('lets reads go when the return hold is over, and no write before the answer', async () => {
    const { calls, sent } = await open();
    expect(calls[1].params).toEqual({ writes: 'held' });
    await vi.advanceTimersByTimeAsync(1_050); // The page stood still; the answer is on its way.
    expect(sent).toEqual(['GET']);
    calls[1].resolve({ preferred: 'direct', sequence: 2, closure: 0, yes: 'owed' });
    await vi.advanceTimersByTimeAsync(50);
    expect(sent).toEqual(['GET']);
  });

  it('lets them go at once after an answer that owes nothing, and after a failed call', async () => {
    for (const end of ['answer', 'failure']) {
      const { calls, sent } = await open();
      await vi.advanceTimersByTimeAsync(1_050);
      if (end === 'answer') calls[1].resolve({ preferred: 'direct', sequence: 2, closure: 0 });
      else calls[1].reject({ code: 'unavailable' });
      await vi.advanceTimersByTimeAsync(1);
      expect(sent).toEqual(['GET', 'POST']);
    }
  });

  it('never waits longer than the shell can read ahead, and not at all below version 4', async () => {
    const silent = await open();
    await vi.advanceTimersByTimeAsync(4_100);
    expect(silent.sent).toEqual(['GET', 'POST']);
    const older = await open(3);
    await vi.advanceTimersByTimeAsync(1_050);
    expect(older.sent).toEqual(['GET', 'POST']);
  });
});
