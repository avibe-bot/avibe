import { describe, expect, it } from 'vitest';

import { isChunkLoadError } from './chunkLoadError';

describe('isChunkLoadError', () => {
  it('detects direct browser and Vite chunk-load errors', () => {
    expect(isChunkLoadError(new TypeError('Failed to fetch dynamically imported module: /assets/a.js'))).toBe(true);
    expect(isChunkLoadError(new TypeError('Importing a module script failed.'))).toBe(true);
    expect(isChunkLoadError(new Error('error loading dynamically imported module'))).toBe(true);
    expect(isChunkLoadError(new Error('Unable to preload CSS for /assets/a.css'))).toBe(true);
  });

  it('walks nested Error.cause chains up to the depth limit and guards cycles', () => {
    const root = new TypeError('Failed to fetch dynamically imported module: /assets/systemApi.js');
    const wrapped = new Error('Localized reload prompt', { cause: root });
    expect(isChunkLoadError(wrapped)).toBe(true);

    const cyclicA = new Error('outer') as Error & { cause?: unknown };
    const cyclicB = new Error('inner', { cause: cyclicA });
    cyclicA.cause = cyclicB;
    expect(isChunkLoadError(cyclicA)).toBe(false);

    // Beyond MAX_CAUSE_DEPTH (4): 5 wrappers around root stops without looping indefinitely.
    let deep: Error = root;
    for (let i = 0; i < 5; i += 1) {
      deep = new Error(`layer ${i}`, { cause: deep });
    }
    expect(isChunkLoadError(deep)).toBe(false);
  });

  it('returns false for non-chunk errors and non-Error values', () => {
    expect(isChunkLoadError(new Error('ordinary runtime error'))).toBe(false);
    expect(isChunkLoadError('Failed to fetch dynamically imported module')).toBe(false);
    expect(isChunkLoadError(null)).toBe(false);
  });
});
