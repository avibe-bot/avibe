/* @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from 'vitest';

import { isLockdownMode } from './lockdownMode';

const SAFARI_MAC_UA =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.6 Safari/605.1.15';
const SAFARI_IOS_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.6 Mobile/15E148 Safari/604.1';
const IOS_STANDALONE_PWA_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148';
const IOS_CHROME_UA =
  'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) CriOS/140.0.0.0 Mobile/15E148 Safari/604.1';
const CHROME_MAC_UA =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36';
const EDGE_WIN_UA =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0';
const FIREFOX_MAC_UA =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:140.0) Gecko/20100101 Firefox/140.0';
const ANDROID_CHROME_UA =
  'Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Mobile Safari/537.36';

type EnvOverrides = {
  isSecureContext?: boolean;
  userAgent?: string;
  BroadcastChannel?: unknown;
  crypto?: unknown;
  WebAssembly?: unknown;
  indexedDB?: unknown;
  indexedDBThrows?: boolean;
  AudioContext?: unknown;
  webkitAudioContext?: unknown;
  locks?: unknown;
  mediaDevices?: unknown;
};

const savedDescriptors = new Map<object, Map<PropertyKey, PropertyDescriptor | undefined>>();

function setProp(target: object, key: PropertyKey, descriptor: PropertyDescriptor) {
  let map = savedDescriptors.get(target);
  if (!map) {
    map = new Map();
    savedDescriptors.set(target, map);
  }
  if (!map.has(key)) {
    map.set(key, Object.getOwnPropertyDescriptor(target, key));
  }
  Object.defineProperty(target, key, { configurable: true, ...descriptor });
}

function restoreProps() {
  for (const [target, map] of savedDescriptors.entries()) {
    for (const [key, desc] of map.entries()) {
      if (desc) Object.defineProperty(target, key, desc);
      else Reflect.deleteProperty(target, key);
    }
  }
  savedDescriptors.clear();
}

/** Configures a WebKit Lockdown Mode baseline; individual overrides test each negative. */
function configureEnv(overrides: EnvOverrides = {}) {
  setProp(window, 'isSecureContext', { value: overrides.isSecureContext ?? true });
  setProp(navigator, 'userAgent', { value: overrides.userAgent ?? SAFARI_MAC_UA });
  setProp(globalThis, 'BroadcastChannel', {
    value: 'BroadcastChannel' in overrides ? overrides.BroadcastChannel : class FakeBroadcastChannel {},
  });
  setProp(globalThis, 'crypto', {
    value: 'crypto' in overrides ? overrides.crypto : { subtle: {} },
  });
  setProp(globalThis, 'WebAssembly', {
    value: 'WebAssembly' in overrides ? overrides.WebAssembly : undefined,
  });
  if (overrides.indexedDBThrows) {
    setProp(globalThis, 'indexedDB', {
      get() {
        throw new DOMException('The operation is insecure.', 'SecurityError');
      },
    });
  } else {
    setProp(globalThis, 'indexedDB', {
      value: 'indexedDB' in overrides ? overrides.indexedDB : undefined,
    });
  }
  setProp(globalThis, 'AudioContext', {
    value: 'AudioContext' in overrides ? overrides.AudioContext : undefined,
  });
  setProp(window, 'webkitAudioContext', {
    value: 'webkitAudioContext' in overrides ? overrides.webkitAudioContext : undefined,
  });
  setProp(navigator, 'locks', {
    value: 'locks' in overrides ? overrides.locks : undefined,
  });
  setProp(navigator, 'mediaDevices', {
    value: 'mediaDevices' in overrides ? overrides.mediaDevices : undefined,
  });
}

afterEach(() => {
  restoreProps();
  vi.unstubAllGlobals();
});

describe('isLockdownMode', () => {
  it.each([
    ['macOS Safari', SAFARI_MAC_UA],
    ['iOS Safari', SAFARI_IOS_UA],
    ['iOS Home-Screen PWA', IOS_STANDALONE_PWA_UA],
    ['iOS Chrome (WebKit)', IOS_CHROME_UA],
  ])('returns true in secure WebKit Lockdown Mode on %s', (_label, userAgent) => {
    configureEnv({ userAgent });
    expect(isLockdownMode()).toBe(true);
  });

  it('returns false in an ordinary Safari browser with standard APIs present', () => {
    configureEnv({
      WebAssembly: {},
      indexedDB: {},
      AudioContext: class {},
      locks: { request: vi.fn() },
      mediaDevices: { getUserMedia: vi.fn() },
    });
    expect(isLockdownMode()).toBe(false);
  });

  it('returns false on an insecure http:// address even when all Lockdown-stripped APIs are absent', () => {
    configureEnv({ isSecureContext: false });
    expect(isLockdownMode()).toBe(false);
  });

  it.each([
    ['missing BroadcastChannel (old pre-15.4 Safari)', { BroadcastChannel: undefined }],
    ['missing crypto.subtle (old browser)', { crypto: {} }],
    ['WebAssembly still present', { WebAssembly: {} }],
    ['indexedDB still present', { indexedDB: {} }],
    ['AudioContext still present', { AudioContext: class {} }],
    ['webkitAudioContext still present', { webkitAudioContext: class {} }],
    ['navigator.locks still present', { locks: {} }],
    ['navigator.mediaDevices still present', { mediaDevices: {} }],
  ])('returns false when %s', (_label, overrides) => {
    configureEnv(overrides);
    expect(isLockdownMode()).toBe(false);
  });

  it('returns false in a Safari private window where indexedDB throws or is missing while other APIs stay', () => {
    configureEnv({
      indexedDBThrows: true,
      WebAssembly: {},
      AudioContext: class {},
      locks: { request: vi.fn() },
      mediaDevices: { getUserMedia: vi.fn() },
    });
    expect(isLockdownMode()).toBe(false);

    // Even if other APIs were absent, a SecurityError getter is not Lockdown Mode's removal.
    configureEnv({ indexedDBThrows: true });
    expect(isLockdownMode()).toBe(false);
  });

  it.each([
    ['macOS Chrome', CHROME_MAC_UA],
    ['Windows Edge', EDGE_WIN_UA],
    ['macOS Firefox', FIREFOX_MAC_UA],
    ['Android Chrome', ANDROID_CHROME_UA],
    ['jsdom default UA', 'Mozilla/5.0 (darwin) AppleWebKit/537.36 (KHTML, like Gecko) jsdom/26.0.0'],
  ])('returns false on non-WebKit browser %s even if every API is missing', (_label, userAgent) => {
    configureEnv({ userAgent });
    expect(isLockdownMode()).toBe(false);
  });
});
