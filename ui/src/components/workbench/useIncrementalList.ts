import { useCallback, useEffect, useRef, useState, type RefObject } from 'react';

export const DEFAULT_INCREMENTAL_INITIAL = 60;
export const DEFAULT_INCREMENTAL_BATCH = 60;

export interface IncrementalListOptions {
  initialCount?: number;
  batchSize?: number;
  /** Minimum number of items that must stay rendered (e.g. a deep-linked row). */
  minVisibleCount?: number;
  /** Optional scroll container for IntersectionObserver; defaults to viewport. */
  rootRef?: RefObject<HTMLElement | null>;
}

/**
 * Progressive rendering slice for large client-side lists.
 *
 * Filtering, searching, and sorting always run over the full dataset upstream;
 * this hook bounds the DOM slice rendered initially and expands it smoothly as
 * the user scrolls near the end (or clicks a fallback Load More control).
 */
export function useIncrementalList(
  totalCount: number,
  resetKey: string,
  {
    initialCount = DEFAULT_INCREMENTAL_INITIAL,
    batchSize = DEFAULT_INCREMENTAL_BATCH,
    minVisibleCount = 0,
    rootRef,
  }: IncrementalListOptions = {},
) {
  const [state, setState] = useState<{ key: string; limit: number }>({
    key: resetKey,
    limit: initialCount,
  });

  // Reset synchronously during render when filter/search/tab changes (React's
  // "adjusting state when a prop changes" pattern — avoids cascading effects).
  if (state.key !== resetKey) {
    setState({ key: resetKey, limit: initialCount });
  }

  const activeLimit = state.key === resetKey ? state.limit : initialCount;
  const visibleCount = Math.min(totalCount, Math.max(activeLimit, minVisibleCount));
  const hasMore = visibleCount < totalCount;
  const sentinelRef = useRef<HTMLDivElement | null>(null);

  const loadMore = useCallback(() => {
    setState((prev) => {
      const base = prev.key === resetKey ? prev.limit : initialCount;
      const next = Math.min(totalCount, Math.max(base, minVisibleCount) + batchSize);
      if (prev.key === resetKey && next === prev.limit) return prev;
      return { key: resetKey, limit: next };
    });
  }, [batchSize, initialCount, minVisibleCount, resetKey, totalCount]);

  useEffect(() => {
    if (!hasMore || typeof IntersectionObserver === 'undefined') return;
    const node = sentinelRef.current;
    if (!node) return;
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((entry) => entry.isIntersecting)) {
          loadMore();
        }
      },
      { root: rootRef?.current ?? null, rootMargin: '240px 0px' },
    );
    observer.observe(node);
    return () => observer.disconnect();
  }, [hasMore, loadMore, rootRef, visibleCount]);

  return { visibleCount, hasMore, loadMore, sentinelRef };
}
