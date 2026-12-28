import { useMemo } from 'react';

/** Whether this device has a fine pointer with hover (mouse/trackpad), by pointer capability
 *  rather than viewport width. */
export function useFinePointer(): boolean {
  return useMemo(
    () => typeof window !== 'undefined'
      && typeof window.matchMedia === 'function'
      && window.matchMedia('(hover: hover) and (pointer: fine)').matches,
    [],
  );
}
