import { useState } from 'react';

/**
 * Keeps dialog content unmounted until the first time `open` becomes `true`,
 * then keeps it mounted so Radix / dialog exit animations complete cleanly.
 */
export function useMountOnOpen(open: boolean): boolean {
  const [mounted, setMounted] = useState(open);
  if (open && !mounted) setMounted(true);
  return mounted || open;
}
