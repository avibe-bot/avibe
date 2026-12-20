import {
  getLocalSnapshotEpoch,
  subscribeLocalSnapshotEpoch,
  subscribeLocalSnapshotForget,
} from '@/lib/localSnapshots';

interface CacheEntry<T> {
  epoch: number;
  value: T;
}

export interface BoardSummaryCache<T> {
  read: (api: object, principal: string) => T | null;
  write: (api: object, principal: string, value: T | null, expectedEpoch?: number) => void;
}

/**
 * In-memory last-known snapshot cache keyed by `(ApiProvider instance, readerPrincipal)` so
 * returning to the Inbox paints immediately on frame 1 without pushing the list down.
 *
 * Connected to the global authorization / sign-out / revocation invalidation lifecycle
 * (`clearLocalSnapshots` / `forgetLocalSnapshots`), so caches are wiped even while no hook is
 * mounted, and late responses started before a clear cannot repopulate them.
 */
export function createBoardSummaryCache<T>(): BoardSummaryCache<T> {
  let byApi = new WeakMap<object, Map<string, CacheEntry<T>>>();

  const clearAll = () => {
    byApi = new WeakMap();
  };

  subscribeLocalSnapshotEpoch(clearAll);
  subscribeLocalSnapshotForget(clearAll);

  return {
    read(api: object, principal: string): T | null {
      const entry = byApi.get(api)?.get(principal);
      if (!entry) return null;
      if (entry.epoch !== getLocalSnapshotEpoch()) {
        byApi.get(api)?.delete(principal);
        return null;
      }
      return entry.value;
    },
    write(api: object, principal: string, value: T | null, expectedEpoch?: number): void {
      if (!value) {
        byApi.get(api)?.delete(principal);
        return;
      }
      const currentEpoch = getLocalSnapshotEpoch();
      if (expectedEpoch !== undefined && expectedEpoch !== currentEpoch) {
        return;
      }
      let byPrincipal = byApi.get(api);
      if (!byPrincipal) {
        byPrincipal = new Map();
        byApi.set(api, byPrincipal);
      }
      byPrincipal.set(principal, { epoch: currentEpoch, value });
    },
  };
}
