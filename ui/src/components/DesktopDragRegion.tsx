import type { Ref } from 'react';
import clsx from 'clsx';
import { desktopDragRegion } from '../lib/desktopShell';

/** Makes existing traffic-light clearance draggable without adding layout height. */
export function DesktopDragRegion({ className, ref }: { className: string; ref?: Ref<HTMLDivElement> }) {
  const region = desktopDragRegion();
  if (region === undefined) return null;
  return <div ref={ref} aria-hidden="true" data-tauri-drag-region={region} className={clsx('h-[var(--shell-titlebar-inset)] select-none', className)} />;
}
