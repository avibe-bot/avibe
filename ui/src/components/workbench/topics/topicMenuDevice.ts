/**
 * Whether this device lacks hover (phone, iPad, touch-only tablet) and therefore
 * opens a topic's row menu as a bottom sheet on a long press.
 */
export function prefersLongPressSheet(
  win: Pick<Window, 'matchMedia'> | null = typeof window === 'undefined' ? null : window,
): boolean {
  if (!win || typeof win.matchMedia !== 'function') return false;
  return Boolean(win.matchMedia('(hover: none)')?.matches);
}
