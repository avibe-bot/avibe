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

  it('invokes onLoadError once per failed shared load, maps rejection, and still allows retry', async () => {
    let rejectLoad!: (reason: unknown) => void;
    const load = vi.fn<() => Promise<SampleDomain>>()
      .mockImplementationOnce(() => new Promise<SampleDomain>((_, reject) => {
        rejectLoad = reject;
      }))
      .mockResolvedValueOnce({
        greet: async (name) => `back ${name}`,
        add: async (a, b) => a + b,
      });

    const rawError = new TypeError('Failed to fetch dynamically imported module: sample.js');
    const normalizedError = new Error('Reload to continue', { cause: rawError });
    const onLoadError = vi.fn(() => normalizedError);

    const api = createLazyApiDomain<SampleDomain>(load, { greet: true, add: true }, { onLoadError });

    const first = api.greet('a');
    const second = api.add(1, 2);
    rejectLoad(rawError);

    await expect(first).rejects.toBe(normalizedError);
    await expect(second).rejects.toBe(normalizedError);
    expect(onLoadError).toHaveBeenCalledTimes(1);
    expect(onLoadError).toHaveBeenCalledWith(rawError);

    await expect(api.greet('b')).resolves.toBe('back b');
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('preserves the original error when onLoadError returns undefined', async () => {
    const original = new Error('module factory failure');
    const load = vi.fn<() => Promise<SampleDomain>>().mockRejectedValueOnce(original);
    const onLoadError = vi.fn(() => undefined);

    const api = createLazyApiDomain<SampleDomain>(load, { greet: true, add: true }, { onLoadError });

    await expect(api.greet('first')).rejects.toBe(original);
    expect(onLoadError).toHaveBeenCalledTimes(1);
    expect(onLoadError).toHaveBeenCalledWith(original);
  });
});
