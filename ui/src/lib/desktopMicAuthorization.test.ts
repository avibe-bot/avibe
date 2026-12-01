/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const setDesktopShell = (enabled: boolean) => {
  if (enabled) {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
  } else {
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  }
};

const setDesktopMic = (value: unknown) => {
  if (value === undefined) {
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_MIC__');
  } else {
    Object.defineProperty(window, '__AVIBE_DESKTOP_MIC__', {
      configurable: true,
      writable: false,
      value,
    });
  }
};

const loadModule = async () => {
  vi.resetModules();
  return import('./desktopMicAuthorization');
};

beforeEach(() => {
  setDesktopShell(false);
  setDesktopMic(undefined);
});

afterEach(() => {
  setDesktopShell(false);
  setDesktopMic(undefined);
});

describe('desktopMicAuthorization', () => {
  it('returns true on Desktop when the macOS snapshot is authorized', async () => {
    setDesktopShell(true);
    setDesktopMic('authorized');
    const { isDesktopMicAuthorized } = await loadModule();
    expect(isDesktopMicAuthorized()).toBe(true);
  });

  it.each([
    ['notDetermined', 'notDetermined'],
    ['denied', 'denied'],
    ['restricted', 'restricted'],
    ['absent', undefined],
    ['unknown string', 'unknown'],
    ['non-string', true],
  ] as const)('returns false on Desktop when the snapshot is %s', async (_label, value) => {
    setDesktopShell(true);
    setDesktopMic(value);
    const { isDesktopMicAuthorized } = await loadModule();
    expect(isDesktopMicAuthorized()).toBe(false);
  });

  it('returns false outside Desktop even when the marker value is authorized', async () => {
    setDesktopShell(false);
    setDesktopMic('authorized');
    const { isDesktopMicAuthorized } = await loadModule();
    expect(isDesktopMicAuthorized()).toBe(false);
  });

  it('ignores a read-only authorized snapshot for the rest of this page after a refusal', async () => {
    setDesktopShell(true);
    // Writable is false so any attempted mutation of the snapshot throws in strict mode,
    // while configurable stays true so afterEach cleanly resets window for any later test.
    setDesktopMic('authorized');
    const { ignoreDesktopMicAuthorization, isDesktopMicAuthorized } = await loadModule();
    expect(isDesktopMicAuthorized()).toBe(true);
    ignoreDesktopMicAuthorization();
    expect(isDesktopMicAuthorized()).toBe(false);
  });
});
