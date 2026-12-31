// A lazy module that failed to load, worded differently by Chromium, Firefox, and Safari, plus
// Vite's own message when a lazy chunk's CSS fails to preload. The usual cause is a page left open
// across an Avibe update: its old file is gone, so the card offers a reload rather than a retry.
const CHUNK_LOAD_ERROR =
  /Failed to fetch dynamically imported module|error loading dynamically imported module|Importing a module script failed|Unable to preload CSS/i;

const MAX_CAUSE_DEPTH = 4;

export function isChunkLoadError(error: unknown): boolean {
  const seen = new Set<unknown>();
  let current: unknown = error;
  for (let depth = 0; depth <= MAX_CAUSE_DEPTH && current instanceof Error; depth += 1) {
    if (CHUNK_LOAD_ERROR.test(current.message)) return true;
    if (seen.has(current)) return false;
    seen.add(current);
    current = (current as Error & { cause?: unknown }).cause;
  }
  return false;
}
