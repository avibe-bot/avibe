export type AsyncApiMethod = (...args: never[]) => Promise<unknown>;

/**
 * Builds an object with real own async methods that dynamically load their domain
 * module on the first call. Requiring a `Record<keyof T, true>` map makes missing
 * or stale method names a compile-time TypeScript error.
 */
export function createLazyApiDomain<T extends Record<string, AsyncApiMethod>>(
  load: () => Promise<T>,
  methods: Record<keyof T, true>,
): T {
  let loaded: T | null = null;
  let pending: Promise<T> | null = null;
  const get = () => {
    if (loaded) return Promise.resolve(loaded);
    if (!pending) {
      pending = load().then(
        (resolved) => {
          loaded = resolved;
          return resolved;
        },
        (error) => {
          pending = null;
          throw error;
        },
      );
    }
    return pending;
  };
  const domain = {} as T;
  for (const key of Object.keys(methods) as (keyof T)[]) {
    domain[key] = ((...args: unknown[]) => {
      if (loaded) return (loaded[key] as unknown as (...params: unknown[]) => Promise<unknown>)(...args);
      return get().then((resolved) => (resolved[key] as unknown as (...params: unknown[]) => Promise<unknown>)(...args));
    }) as unknown as T[typeof key];
  }
  return domain;
}
