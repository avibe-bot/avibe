/** @vitest-environment jsdom */
import { expect, it, vi } from 'vitest';

it('does not say "I hold" while a write that left before is without its answer', async () => {
  vi.resetModules();
  let answer: (r: Response) => void = () => {};
  const before = window.fetch;
  window.fetch = vi.fn(() => new Promise<Response>((resolve) => { answer = resolve; })) as typeof fetch;
  try {
    const page = await import('./pageConnections');
    page.installPageFetchCounting();
    expect(page.pageCanHoldWrites()).toBe(true);
    const read = window.fetch('/api/sessions');
    await Promise.resolve();
    expect(page.pageCanHoldWrites()).toBe(true);
    answer(new Response('{}'));
    await read;
    const write = window.fetch('/api/messages', { method: 'POST', body: '{}' });
    await Promise.resolve();
    expect(page.pageCanHoldWrites()).toBe(false);
    answer(new Response('{}'));
    await write;
    expect(page.pageCanHoldWrites()).toBe(true);
  } finally {
    window.fetch = before;
  }
});
