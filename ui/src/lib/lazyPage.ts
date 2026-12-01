import { createElement, use, useRef } from 'react';
import type { ComponentType } from 'react';

/** A component whose code is its own chunk, fetched by `preload` or on first render. */
export type LazyPage<P extends object> = ComponentType<P> & {
  preload: () => Promise<ComponentType<P>>;
  /** Clears a failed load so an explicit retry can attempt `load()` again. */
  reset: () => void;
};

/**
 * A component loaded on demand (docs/plans/web-ui-first-load.md). `preload`
 * starts the fetch early — for the page the app opens on, and for the other
 * pages once the first screen is up — and once the code is here the component
 * renders at once, as itself (no wrapper, so nothing remounts when it arrives).
 * Before that it suspends to the nearest `<Suspense>`; a router navigation is a
 * transition, which keeps the current screen up meanwhile. A failed fetch stays
 * cached for the render pass so React hands it to the nearest error boundary
 * once without looping; callers with an explicit retry UI may call `reset()`
 * before retrying.
 */
export function lazyPage<P extends object>(load: () => Promise<ComponentType<P>>): LazyPage<P> {
  let loaded: ComponentType<P> | null = null;
  let pending: Promise<ComponentType<P>> | null = null;
  let failed = false;
  const preload = () => {
    pending ??= load().then(
      (component) => {
        loaded = component;
        return component;
      },
      (error) => {
        failed = true;
        throw error;
      },
    );
    return pending;
  };
  const reset = () => {
    if (!loaded && failed) {
      pending = null;
      failed = false;
    }
  };
  const Page = (props: P) => {
    const initial = useRef(loaded);
    return createElement(initial.current ?? use(preload()), props);
  };
  return Object.assign(Page, { preload, reset });
}
