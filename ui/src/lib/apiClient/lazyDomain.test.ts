import { describe, expect, it, vi } from 'vitest';

import { createLazyApiDomain } from './lazyDomain';

type SampleDomain = {
  greet: (name: string) => Promise<string>;
  add: (a: number, b: number) => Promise<number>;
};

describe('createLazyApiDomain', () => {
  it('defers loading until first call, memoizes concurrent/subsequent loads, and forwards args', async () => {
    let resolveLoad!: (domain: SampleDomain) => void;
    const load = vi.fn(
      () => new Promise<SampleDomain>((resolve) => {
        resolveLoad = resolve;
      }),
    );

    const api = createLazyApiDomain<SampleDomain>(load, { greet: true, add: true });

    expect(typeof api.greet).toBe('function');
    expect(typeof api.add).toBe('function');
    expect(load).not.toHaveBeenCalled();

    const first = api.greet('Avibe');
    const second = api.add(2, 3);
    expect(load).toHaveBeenCalledTimes(1);

    resolveLoad({
      greet: async (name) => `hello ${name}`,
      add: async (a, b) => a + b,
    });

    await expect(first).resolves.toBe('hello Avibe');
    await expect(second).resolves.toBe(5);

    await expect(api.greet('again')).resolves.toBe('hello again');
    expect(load).toHaveBeenCalledTimes(1);
  });

  it('clears a failed load so a subsequent call retries cleanly', async () => {
    const load = vi.fn<() => Promise<SampleDomain>>()
      .mockRejectedValueOnce(new Error('chunk failed'))
      .mockResolvedValueOnce({
        greet: async (name) => `recovered ${name}`,
        add: async (a, b) => a + b,
      });

    const api = createLazyApiDomain<SampleDomain>(load, { greet: true, add: true });

    await expect(api.greet('first')).rejects.toThrow('chunk failed');
    await expect(api.greet('second')).resolves.toBe('recovered second');
    expect(load).toHaveBeenCalledTimes(2);
  });
});
