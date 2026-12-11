import { createElement, lazy, type ComponentType } from 'react';

export type PreloadableLazy<P extends object> = ComponentType<P> & {
  preload: () => Promise<{ default: ComponentType<P> }>;
  reset: () => void;
};

/**
 * Standard React.lazy with preload + reset. Keeps a stable element type across
 * suspense resolution (no post-load remount) and avoids `use(promise)` re-checks
 * on shell-level and overlay slots during unrelated route transitions.
 */
export function preloadableLazy<P extends object>(
  load: () => Promise<ComponentType<P>>,
): PreloadableLazy<P> {
  let pending: Promise<{ default: ComponentType<P> }> | null = null;
  let resolved = false;
  const loadOnce = () => {
    pending ??= load().then(
      (component) => {
        resolved = true;
        return { default: component };
      },
      (error) => {
        pending = null;
        throw error;
      },
    );
    return pending;
  };
  let LazyComponent = lazy(loadOnce);
  const Component = (props: P) => createElement(LazyComponent, props);
  return Object.assign(Component, {
    preload: loadOnce,
    reset: () => {
      if (resolved) return;
      pending = null;
      LazyComponent = lazy(loadOnce);
    },
  });
}
