import { createElement, use } from 'react';
import type { ComponentType } from 'react';

import { isChunkLoadError } from './chunkLoadError';
import { getLocalSnapshotPrincipal } from './localSnapshots';
import { whenLineStands } from './unansweredReads';

/** A component whose code is its own chunk, fetched by `preload` or on first render. */
export type LazyPage<P extends object> = ComponentType<P> & {
  preload: () => Promise<ComponentType<P>>;
  /** Clears a failed load so an explicit retry can attempt `load()` again. */
  reset: () => void;
};

/** The components whose load failed in a render. */
const failedPages = new Set<() => void>();

/**
 * Forgets every load that failed in a render. The error boundary (components/ui/error-boundary)
 * calls it once its fallback is up, so opening the page or dialog again fetches it again instead
 * of repeating the old failure.
 */
export function resetFailedPages(): void {
  for (const reset of [...failedPages]) reset();
}

const RETRY_MS = 1_000;
/** How long a load goes on trying while the document is being left. */
const LEAVING_MS = 30_000;
let leavingAt = -Infinity;
globalThis.addEventListener?.('beforeunload', () => { leavingAt = Date.now(); });

/** The wait for the line ends when the reader changes. The next one may stand on the same page: it is tried
 *  again for him. After a sign-out nobody waits for it. */
const anotherReaderIsHere = (ended: unknown): true => {
  if (getLocalSnapshotPrincipal() === null) throw ended;
  return true;
};
const wasEnded = (error: unknown) => error instanceof DOMException && error.name === 'AbortError';

/**
 * Loads a page a render waits for, with one quiet second try. From the start of a
 * reload until the next document arrives, WebKit answers every import with an error
 * and asks the server for nothing, and that reload can be slow or never come: then
 * the tries go on for a while, since the first one after it succeeds.
 *
 * With `waitsForLine`, code that was cut on its way waits for the line to come back,
 * like a read (`lib/unansweredReads`), and is tried again: only a file this instance
 * does not have any more, since it was updated, is a reason to ask for a reload.
 */
async function loadPatiently<T>(load: () => Promise<T>, awaited: () => boolean, waitsForLine: boolean): Promise<T> {
  for (let tries = 1; ; tries += 1) {
    try {
      return await load();
    } catch (error) {
      if (!awaited() || !isChunkLoadError(error)) throw error;
      const leaving = Date.now() - leavingAt < LEAVING_MS;
      if (waitsForLine && !leaving && await whenLineStands().catch(anotherReaderIsHere)) {
        tries = 0;
        continue;
      }
      if (tries > 1 && !leaving) throw error;
    }
    await new Promise((resolve) => { setTimeout(resolve, RETRY_MS); });
  }
}

/**
 * A component loaded on demand (docs/plans/web-ui-first-load.md). `preload`
 * starts the fetch early — for the page the app opens on, and for the other
 * pages once the first screen is up — and once the code is here the component
 * renders at once, as itself (no wrapper, so nothing remounts when it arrives).
 * Before that it suspends to the nearest `<Suspense>`; a router navigation is a
 * transition, which keeps the current screen up meanwhile. A fetch that fails
 * under a render is tried again (`loadPatiently`), then stays cached so React hands it to the nearest error boundary
 * once without looping, until `reset()` (or `resetFailedPages()`). One that no
 * render waited for, a prefetch, leaves nothing behind: the first opening
 * fetches anew.
 */
export function lazyPage<P extends object>(load: () => Promise<ComponentType<P>>, { waitsForLine = false } = {}): LazyPage<P> {
  let loaded: ComponentType<P> | null = null;
  let pending: Promise<ComponentType<P>> | null = null;
  let failed = false;
  let usedSuspense = false;
  const preload = () => {
    pending ??= loadPatiently(load, () => usedSuspense, waitsForLine).then(
      (component) => {
        loaded = component;
        return component;
      },
      (error) => {
        if (wasEnded(error)) {
          // Not a failure of the page: its next opening starts anew.
          pending = null;
          usedSuspense = false;
        } else if (usedSuspense) {
          failed = true;
          failedPages.add(reset);
        } else {
          pending = null;
        }
        throw error;
      },
    );
    return pending;
  };
  const reset = () => {
    failedPages.delete(reset);
    if (!loaded && failed) {
      pending = null;
      failed = false;
      usedSuspense = false;
    }
  };
  const Page = (props: P) => {
    // Once a render has suspended on `use(preload())`, keep reading the same
    // promise via `use()` on every retry and subsequent render so React 19
    // never sees `use()` disappear after a suspended mount (react.dev/warnings/conditional-use-of-use).
    // When `preload()` already resolved before any mount, render `loaded`
    // directly so the first mount does not suspend for a microtask.
    if (loaded && !usedSuspense) return createElement(loaded, props);
    usedSuspense = true;
    return createElement(use(preload()), props);
  };
  return Object.assign(Page, { preload, reset });
}

/**
 * The page of a route: with no line there is nothing to show in its place, so it waits for
 * the line. A dialog or a part of a page (`lazyPage`) does not: it has words or a plainer
 * form for code that did not come, and nothing that was pressed opens by itself later.
 */
export function routePage<P extends object>(load: () => Promise<ComponentType<P>>): LazyPage<P> {
  return lazyPage(load, { waitsForLine: true });
}
