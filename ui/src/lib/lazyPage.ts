import { createElement, use } from 'react';
import type { ComponentType } from 'react';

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

/**
 * A component loaded on demand (docs/plans/web-ui-first-load.md). `preload`
 * starts the fetch early — for the page the app opens on, and for the other
 * pages once the first screen is up — and once the code is here the component
 * renders at once, as itself (no wrapper, so nothing remounts when it arrives).
 * Before that it suspends to the nearest `<Suspense>`; a router navigation is a
 * transition, which keeps the current screen up meanwhile. A fetch that fails
 * under a render stays cached so React hands it to the nearest error boundary
 * once without looping, until `reset()` (or `resetFailedPages()`). One that no
 * render waited for, a prefetch, leaves nothing behind: the first opening
 * fetches anew.
 */
export function lazyPage<P extends object>(load: () => Promise<ComponentType<P>>): LazyPage<P> {
  let loaded: ComponentType<P> | null = null;
  let pending: Promise<ComponentType<P>> | null = null;
  let failed = false;
  let usedSuspense = false;
  const preload = () => {
    pending ??= load().then(
      (component) => {
        loaded = component;
        return component;
      },
      (error) => {
        if (usedSuspense) {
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
