/**
 * Whether somebody uses this window, as against it merely standing open in front of an empty chair
 * (the owner, 2026-12-25: a message counts as read by a sign of life, not by an open window).
 *
 * A sign of life is a real move of the mouse, a key, a wheel, a touch, or the window coming back to
 * the front or into sight. Scrolling is none: the page scrolls itself when a message comes. Nor is a pointer event
 * that did not move the pointer: browsers send one when the page changes under a mouse at rest.
 *
 * All this is for a computer. A phone with the chat in front and its screen lit is in somebody's hand: he
 * waits and reads without touching it, and put down it locks itself, which hides the page.
 */

import { isStandalonePwa } from './platform';

/** This long after its last sign of life a window still counts as in use. The one place for the number. */
export const IN_USE_MS = 20_000;

const listeners = new Set<() => void>();
let lastSignAt: number | null = null;
let pointerAt: { x: number; y: number } | null = null;

const sign = () => {
  lastSignAt = Date.now();
  for (const listener of [...listeners]) listener();
};

const moved = (event: PointerEvent) => {
  const from = pointerAt;
  pointerAt = { x: event.screenX, y: event.screenY };
  // Where the mouse rests is learned from its first event; only a move from there is a sign.
  const travelled = from ? from.x !== event.screenX || from.y !== event.screenY : Boolean(event.movementX || event.movementY);
  if (travelled) sign();
};

// How the page was loaded, and at which address: this module may come only later, with the first chat.
const [navigation] = (globalThis.performance?.getEntriesByType?.('navigation') ?? []) as PerformanceNavigationTiming[];

if (typeof window !== 'undefined') {
  const options = { capture: true, passive: true } as const;
  window.addEventListener('pointermove', moved, options);
  for (const type of ['pointerdown', 'keydown', 'wheel', 'touchstart', 'touchmove'] as const) window.addEventListener(type, sign, options);
  window.addEventListener('focus', sign);
  // Back, out of the browser's memory: no load, and not always a focus.
  window.addEventListener('pageshow', (event) => { if (event.persisted) sign(); });
  document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') sign(); });
  // Somebody has just opened this page, unless it loaded itself again (after an update, say).
  if (navigation?.type !== 'reload') lastSignAt = Date.now();
}

// The chat this page came up with, if it came up with one: the load has spoken for it. The app on an
// iPhone's home screen loads at its root and goes to the last chat by itself.
const loadedPath = navigation?.name ? new URL(navigation.name).pathname : globalThis.location?.pathname ?? '';
let loadedWithAChat = loadedPath.startsWith('/chat/') || (loadedPath === '/' && typeof window !== 'undefined' && isStandalonePwa());

/** A chat opens in this window. Somebody did that, also from a notification with nothing moving in the
 *  window itself; only the one the page loaded with may have come up by itself. */
export function chatOpened(): void {
  if (!loadedWithAChat) sign();
  loadedWithAChat = false;
}

/** A screen for fingers alone. A tablet counts as a computer while a mouse or trackpad is there. */
const isHeld = () => typeof window !== 'undefined'
  && Boolean(window.matchMedia?.('(pointer: coarse)')?.matches)
  && !window.matchMedia('(any-pointer: fine)').matches;

export function isWindowInUse(): boolean {
  if (isHeld()) return true;
  return lastSignAt !== null && Date.now() - lastSignAt <= IN_USE_MS;
}

/** Calls back at every sign of life; subscribe only while waiting for one. */
export function onSignOfLife(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
