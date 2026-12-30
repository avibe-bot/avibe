// Detect Apple's Lockdown Mode in WebKit browsers without an official API.
//
// In Lockdown Mode (iOS 16+ / macOS 13+, measured on macOS 26.6.2 WKWebView),
// WebKit removes several web platform interfaces in a secure context — among
// them WebAssembly, indexedDB, AudioContext, navigator.locks, and
// navigator.mediaDevices — while keeping modern primitives such as
// BroadcastChannel and crypto.subtle.
//
// Requiring all of:
//  1. a secure context (excludes plain http:// pages),
//  2. a WebKit user agent (excludes Chrome, Edge, Firefox, Android, jsdom),
//  3. a modern browser floor (BroadcastChannel + crypto.subtle; excludes old
//     pre-15.4 Safari/WebKit), and
//  4. all five Lockdown-stripped interfaces absent together (excludes Safari
//     Private Browsing and ordinary browsers)
// avoids false positives outside genuine WebKit Lockdown Mode.

const NON_WEBKIT_UA = /(?:Chrome|Chromium|Edg|EdgA|Firefox|OPR|Android|jsdom)\b/i;

function isWebKitUserAgent(ua: string): boolean {
  return /AppleWebKit\//.test(ua) && !NON_WEBKIT_UA.test(ua);
}

function isUndefinedSafe(read: () => unknown): boolean {
  try {
    return typeof read() === 'undefined';
  } catch {
    // A getter that throws (e.g. a storage SecurityError) is not the same as
    // Lockdown Mode removing the interface from the global scope.
    return false;
  }
}

function isPresentSafe(read: () => unknown): boolean {
  try {
    return typeof read() !== 'undefined';
  } catch {
    return false;
  }
}

/** True when this page is running under Apple's Lockdown Mode in WebKit. */
export function isLockdownMode(): boolean {
  if (typeof window === 'undefined' || typeof navigator === 'undefined') return false;
  if (window.isSecureContext !== true) return false;
  if (!isWebKitUserAgent(navigator.userAgent || '')) return false;

  // Modern floor: Safari 15.4+ ships both BroadcastChannel and crypto.subtle,
  // and Lockdown Mode keeps both. Old browsers that predate navigator.locks
  // or WebAssembly also predate BroadcastChannel.
  const hasModernFloor =
    isPresentSafe(() => globalThis.BroadcastChannel) &&
    isPresentSafe(() => globalThis.crypto?.subtle);
  if (!hasModernFloor) return false;

  // All five interfaces are present in ordinary modern WebKit (including
  // Safari Private Browsing) and removed together by Lockdown Mode.
  const win = window as Window & { webkitAudioContext?: unknown };
  return (
    isUndefinedSafe(() => globalThis.WebAssembly) &&
    isUndefinedSafe(() => globalThis.indexedDB) &&
    isUndefinedSafe(() => globalThis.AudioContext) &&
    isUndefinedSafe(() => win.webkitAudioContext) &&
    isUndefinedSafe(() => navigator.locks) &&
    isUndefinedSafe(() => navigator.mediaDevices)
  );
}
