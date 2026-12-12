import { memo, useState, type ReactNode } from 'react';

/**
 * Mounts a Radix dialog only on first open, keeps it mounted through exit animation,
 * and skips re-renders while it stays closed.
 */
export const LazyDialogSlot = memo(
  function LazyDialogSlot({ open, render }: { open: boolean; render: () => ReactNode }) {
    const [mounted, setMounted] = useState(open);
    if (open && !mounted) setMounted(true);
    return mounted ? <>{render()}</> : null;
  },
  (prev, next) => !prev.open && !next.open,
);
