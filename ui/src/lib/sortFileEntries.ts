/**
 * Return a new array of file-browser entries sorted with directories first,
 * then alphabetically by `name.localeCompare`.
 */
export function sortFileEntries<T extends { kind: string; name: string }>(
  entries: readonly T[],
): T[] {
  return [...entries].sort((a, b) => {
    const aIsDir = a.kind === 'dir';
    const bIsDir = b.kind === 'dir';
    if (aIsDir !== bIsDir) return aIsDir ? -1 : 1;
    return a.name.localeCompare(b.name);
  });
}
