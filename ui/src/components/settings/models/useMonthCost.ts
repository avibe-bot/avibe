import * as React from 'react';

import type { UsageReport } from './types';

export type MonthCost = { usd: number; lowerBound: boolean; excluded: boolean };

/** What 30 days of a source's use cost at list price; null while unknown or unpriced. */
export function useMonthCost(sourceId: string, read: () => Promise<UsageReport>): MonthCost | null {
  const [known, setKnown] = React.useState<{ sourceId: string; cost: MonthCost } | null>(null);
  React.useEffect(() => {
    let current = true;
    read().then((report) => {
      const row = report.sources.find((source) => source.source_id === sourceId);
      if (!current || (row !== undefined && typeof row.api_cost_usd !== 'number')) return;
      setKnown({
        sourceId,
        cost: { usd: row?.api_cost_usd ?? 0, lowerBound: row?.api_cost_lower_bound === true, excluded: (row?.excluded_tokens ?? 0) > 0 },
      });
    }).catch(() => undefined);
    return () => { current = false; };
  }, [read, sourceId]);
  return known?.sourceId === sourceId ? known.cost : null;
}
