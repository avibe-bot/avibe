import { describe, expect, it } from 'vitest';

import { sortFileEntries } from './sortFileEntries';

describe('sortFileEntries', () => {
  it('places directories before files, sorted by name.localeCompare, without mutating input', () => {
    const input = [
      { kind: 'file', name: 'zeta.ts', size: 12 },
      { kind: 'dir', name: 'src', size: null },
      { kind: 'file', name: 'alpha.ts', size: 4 },
      { kind: 'dir', name: 'assets', size: null },
      { kind: 'file', name: 'README.md', size: 8 },
    ] as const;

    const sorted = sortFileEntries(input);

    expect(sorted.map((entry) => `${entry.kind}:${entry.name}`)).toEqual([
      'dir:assets',
      'dir:src',
      'file:alpha.ts',
      'file:README.md',
      'file:zeta.ts',
    ]);
    // Input array order is preserved.
    expect(input.map((entry) => entry.name)).toEqual(['zeta.ts', 'src', 'alpha.ts', 'assets', 'README.md']);
    // Extra properties on generic entries are preserved by reference.
    expect(sorted[2]).toBe(input[2]);
  });

  it('orders distinct non-directory kinds deterministically by name after directories', () => {
    const entries = [
      { kind: 'symlink', name: 'b-link' },
      { kind: 'file', name: 'a-file' },
      { kind: 'dir', name: 'z-dir' },
      { kind: 'symlink', name: 'c-link' },
    ];
    expect(sortFileEntries(entries).map((e) => e.name)).toEqual(['z-dir', 'a-file', 'b-link', 'c-link']);
  });
});
