// @vitest-environment jsdom

import { afterEach, describe, expect, it, vi } from 'vitest';

import { getSafeLocalStorage, type StorageLike } from './safeStorage';

const originalLocalStorage = Object.getOwnPropertyDescriptor(window, 'localStorage');

afterEach(() => {
  vi.unstubAllGlobals();
  if (originalLocalStorage) {
    Object.defineProperty(window, 'localStorage', originalLocalStorage);
  }
});

describe('getSafeLocalStorage', () => {
  it('returns window.localStorage when no override is supplied', () => {
    expect(getSafeLocalStorage()).toBe(window.localStorage);
    expect(getSafeLocalStorage(null)).toBe(window.localStorage);
  });

  it('prefers an explicit override without accessing window.localStorage', () => {
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new DOMException('Blocked', 'SecurityError');
      },
    });
    const fake: StorageLike = {
      getItem: () => null,
      setItem: () => {},
    };
    expect(getSafeLocalStorage(fake)).toBe(fake);
  });

  it('returns undefined when window.localStorage throws SecurityError', () => {
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() {
        throw new DOMException('Blocked', 'SecurityError');
      },
    });
    expect(getSafeLocalStorage()).toBeUndefined();
  });

  it('returns undefined when window is unavailable (SSR)', () => {
    vi.stubGlobal('window', undefined);
    expect(getSafeLocalStorage()).toBeUndefined();
  });
});
