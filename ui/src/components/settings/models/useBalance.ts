import * as React from 'react';

import { startVisibleTicker } from '@/lib/useVisibleNow';
import { createLatestAsyncAuthority } from './asyncLifetime';
import { modelsApi } from './modelsApi';
import { beginRegionRead, foldRegionRead, loadingRegion, readRegion, settleRegionRead, type RegionRead } from './regionRead';
import type { BalanceSummary } from './types';

const BALANCE_POLL_MS = 5 * 60_000;
const PENDING_REREAD_MS = 2_000;
const PENDING_REREADS = 10;

export type BalanceRead = {
  read: RegionRead<BalanceSummary>;
  /** The last figures, also while a newer read runs or after one failed. */
  summary: BalanceSummary | null;
  refreshing: boolean;
  /** The last read, asked for or not, did not arrive. */
  failed: boolean;
  refresh: () => Promise<void>;
  /** The `topic` whose own read has come back, whatever it said. */
  answered: string | null;
};

/**
 * The balances, read only while something on screen shows them, every five
 * minutes while the page is visible. The server decides when a host is asked;
 * a read here is served from its last figures until one is due. A new `topic`
 * reads at once, because the figures at hand may be older than it.
 */
export function useBalance(active: boolean, topic: string | null = null): BalanceRead {
  const [read, setRead] = React.useState<RegionRead<BalanceSummary>>(loadingRegion);
  const [refreshing, setRefreshing] = React.useState(false);
  const [answered, setAnswered] = React.useState<string | null>(null);
  const rereads = React.useRef(0);
  const [authority] = React.useState(() => createLatestAsyncAuthority<RegionRead<BalanceSummary>>((incoming) => {
    setRead((previous) => settleRegionRead(previous, incoming));
  }));
  const load = React.useCallback(async (force: boolean) => {
    setRead(beginRegionRead);
    return authority.run(() => readRegion(() => (force ? modelsApi.refreshBalance() : modelsApi.getBalance())));
  }, [authority]);

  React.useEffect(() => {
    if (!active) return undefined;
    let current = true;
    const stop = startVisibleTicker(() => {
      rereads.current = 0;
      void load(false).then(() => { if (current) setAnswered(topic); });
    }, BALANCE_POLL_MS);
    return () => {
      current = false;
      stop();
    };
  }, [active, load, topic]);

  const pending = foldRegionRead(read, {
    loading: () => false, unread: () => false, degraded: () => false, ready: (data) => (data.pending?.length ?? 0) > 0,
  });
  React.useEffect(() => {
    if (!active || !pending || rereads.current >= PENDING_REREADS) return undefined;
    const timer = window.setTimeout(() => {
      rereads.current += 1;
      void load(false);
    }, PENDING_REREAD_MS);
    return () => window.clearTimeout(timer);
    // `read` re-arms the timer after each answer that is still pending.
  }, [active, load, pending, read]);

  const refresh = React.useCallback(async () => {
    rereads.current = 0;
    setRefreshing(true);
    try {
      await load(true);
    } finally {
      setRefreshing(false);
    }
  }, [load]);

  return {
    read,
    summary: foldRegionRead<BalanceSummary, BalanceSummary | null>(read, {
      loading: () => null, unread: () => null, ready: (data) => data, degraded: (data) => data,
    }),
    refreshing,
    failed: foldRegionRead(read, {
      loading: () => false, unread: () => true, ready: () => false, degraded: (_data, cause) => cause === 'read_failed',
    }),
    refresh,
    answered,
  };
}
