export type StorageLike = Pick<Storage, 'getItem' | 'setItem'>
  & Partial<Pick<Storage, 'removeItem' | 'key' | 'length'>>;

/**
 * Return an explicitly injected storage handle, or `window.localStorage` when
 * available. Returns `undefined` during SSR or when storage access throws
 * (e.g. `SecurityError` in restricted / private contexts).
 */
export function getSafeLocalStorage(): Storage | undefined;
export function getSafeLocalStorage<T extends StorageLike>(
  override?: T | null,
): T | Storage | undefined;
export function getSafeLocalStorage<T extends StorageLike>(
  override?: T | null,
): T | Storage | undefined {
  if (override) return override;
  try {
    return typeof window !== 'undefined' ? (window.localStorage ?? undefined) : undefined;
  } catch {
    return undefined;
  }
}
