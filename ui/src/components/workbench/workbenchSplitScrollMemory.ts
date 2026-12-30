export type SavedSplitScroll = { listTop: number; detailTop: number };

const MAX_SAVED_ENTRIES = 60;
const savedSplitScrollByKey = new Map<string, SavedSplitScroll>();

export function readSplitScroll(key: string): SavedSplitScroll | undefined {
  return savedSplitScrollByKey.get(key);
}

export function rememberSplitScroll(key: string, value: SavedSplitScroll): void {
  savedSplitScrollByKey.delete(key);
  savedSplitScrollByKey.set(key, value);
  if (savedSplitScrollByKey.size > MAX_SAVED_ENTRIES) {
    const oldest = savedSplitScrollByKey.keys().next().value;
    if (oldest !== undefined) savedSplitScrollByKey.delete(oldest);
  }
}

/** Test-only reset helper so independent test cases start with empty scroll history. */
export function resetWorkbenchSplitScrollMemory(): void {
  savedSplitScrollByKey.clear();
}
