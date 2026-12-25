import * as React from 'react';

import type { UsageReport } from './types';

const PRICES_REREAD_MS = 2_000;
const PRICES_REREADS = 10;

export type MonthCost = { usd: number; lowerBound: boolean; excluded: boolean };

/** What 30 days of a source's use cost at list price; null while unknown, also while the first prices are on their way. */
export function useMonthCost(sourceId: string, read: () => Promise<UsageReport>): MonthCost | null {
  const [known, setKnown] = React.useState<{ sourceId: string; cost: MonthCost } | null>(null);
  React.useEffect(() => {
    let current = true;
    let timer: number | undefined;
    const ask = (rereads: number) => {
      read().then((report) => {
        if (current && report.pricing?.pending && rereads > 0) {
          timer = window.setTimeout(() => ask(rereads - 1), PRICES_REREAD_MS);
          return;
        }
        const row = report.sources.find((source) => source.source_id === sourceId);
        if (!current || (row !== undefined && typeof row.api_cost_usd !== 'number')) return;
        setKnown({
          sourceId,
          cost: { usd: row?.api_cost_usd ?? 0, lowerBound: row?.api_cost_lower_bound === true, excluded: (row?.excluded_tokens ?? 0) > 0 },
        });
      }).catch(() => undefined);
    };
    ask(PRICES_REREADS);
    return () => {
      current = false;
      window.clearTimeout(timer);
    };
  }, [read, sourceId]);
  return known?.sourceId === sourceId ? known.cost : null;
}
