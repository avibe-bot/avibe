/**
 * Routes whose desktop `<main id="app-shell-scroll">` owns vertical scrolling
 * instead of the document (`window`).
 *
 * Scoped strictly to the pages that benefit from an isolated desktop inner
 * scroller without breaking routes with their own scrolling contracts
 * (e.g. Contacts' split shell, Chat, Search, or `/harness` window pagination).
 */
export const DESKTOP_SHELL_SCROLL_PATHS: ReadonlySet<string> = new Set([
  '/agents',
  '/skills',
  '/vaults',
  '/inbox',
]);

const MAX_ENTRIES = 64;
const scrollPositions = new Map<string, number>();

export function hasDesktopShellScroll(historyKey: string): boolean {
  return scrollPositions.has(historyKey);
}

export function readDesktopShellScroll(historyKey: string): number | null {
  const value = scrollPositions.get(historyKey);
  return value === undefined ? null : value;
}

export function writeDesktopShellScroll(historyKey: string, scrollTop: number): void {
  if (!historyKey) return;
  const clamped = Math.max(0, Math.round(scrollTop));
  if (scrollPositions.has(historyKey)) {
    scrollPositions.delete(historyKey);
  }
  scrollPositions.set(historyKey, clamped);
  while (scrollPositions.size > MAX_ENTRIES) {
    const oldest = scrollPositions.keys().next().value;
    if (oldest === undefined) break;
    scrollPositions.delete(oldest);
  }
}
