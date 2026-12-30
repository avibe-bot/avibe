import * as React from 'react';
import { ArrowDown, ArrowDownToLine, CircleHelp, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';
import { atLeast, formatCost, formatPercent, formatUsd, shortCountFormatter, shortUsdFormatter } from './format';
import type { UsageCounters, UsageTotals } from './types';
import {
  usageCachedInputShare,
  usageHasNoPrice,
  usageIsPriced,
  usageMetricValue,
  usageNonCachedInput,
  usageReportShortfall,
  usageTokensAreKnown,
  type ServiceTotals,
  type UsageMetric,
} from './usageProjection';

export type UsageTableRowData = {
  key: string;
  label: string;
  detail: string;
  removed: boolean;
  counters: UsageCounters;
};

export type UsageServiceRowData = {
  key: string;
  label: string;
  service: string;
  detail: string;
  tool?: string;
  removed: boolean;
  totals: ServiceTotals;
};

type UsageTranslate = (key: string, options?: Record<string, unknown>) => string;

const tokenText = (
  counters: UsageCounters,
  metric: UsageMetric,
  count: (value: number) => string,
  blank: string,
): string => {
  const value = usageMetricValue(counters, metric);
  return value === null ? blank : count(value);
};

export const StatCard = React.memo(function StatCard({
  label,
  value,
  exact,
  note,
}: {
  label: string;
  value: React.ReactNode;
  /** The figure in full, where `value` shortens it. */
  exact?: string;
  note: React.ReactNode;
}) {
  return (
    <div className="model-hub-usage-stat-card">
      <span className="model-hub-usage-stat-label">{label}</span>
      <strong className="model-hub-usage-stat-value" title={exact}>{value}</strong>
      <span className="model-hub-usage-stat-note">{note}</span>
    </div>
  );
});

export const UsageStatGrid = React.memo(function UsageStatGrid({
  totals,
  priced,
  historyOnlyUnknown,
  costOnlyUnknown,
  pricingPending,
  noPrice,
  blank,
  language,
  count,
}: {
  totals: UsageTotals;
  priced: boolean;
  historyOnlyUnknown: boolean;
  costOnlyUnknown: boolean;
  pricingPending: boolean;
  noPrice: string;
  blank: string;
  language: string;
  count: (value: number) => string;
}) {
  const translation = useTranslation();
  const t = translation.t as unknown as UsageTranslate;
  const short = React.useMemo(() => shortCountFormatter(language), [language]);
  const shortUsd = React.useMemo(() => shortUsdFormatter(language), [language]);
  const cachedShare = usageCachedInputShare(totals);
  // A note says only what the figure above it does not: nothing when all is as expected.
  const tokensKnown = !historyOnlyUnknown && usageTokensAreKnown(totals);
  const shortfall = historyOnlyUnknown ? 0 : usageReportShortfall(totals);
  const cost = totals.api_cost_usd ?? 0;

  const costNote = React.useMemo(() => {
    if (!priced) return '';
    return [
      t('settings.models.usage.cost.notBilled'),
      // Part of it is priced already, and the rest is on its way.
      pricingPending && !usageHasNoPrice(totals) ? t('settings.models.usage.cost.fetching') : null,
      // The vendors' own figures sit beside the list valuation, never in it.
      (totals.service_reported_usd ?? 0) > 0
        ? t('settings.models.usage.cost.reported', { usd: formatUsd(totals.service_reported_usd ?? 0, language) })
        : null,
      (totals.excluded_tokens ?? 0) > 0 && !usageHasNoPrice(totals) && !pricingPending
        ? t('settings.models.usage.cost.excluded', { count: totals.excluded_tokens ?? 0, tokens: short(totals.excluded_tokens ?? 0) })
        : null,
      (totals.excluded_service_requests ?? 0) > 0 && !usageHasNoPrice(totals)
        ? t('settings.models.usage.cost.excludedServices', {
          count: totals.excluded_service_requests ?? 0,
          requests: count(totals.excluded_service_requests ?? 0),
        })
        : null,
    ].filter(Boolean).join(' · ');
  }, [count, language, priced, pricingPending, short, t, totals]);

  return (
    <div className={cn('model-hub-usage-stat-grid', priced && 'model-hub-usage-stat-grid--priced')}>
      <StatCard
        label={t('settings.models.usage.stats.tokens')}
        value={historyOnlyUnknown ? blank : tokenText(totals, 'tokens', short, blank)}
        exact={tokensKnown ? tokenText(totals, 'tokens', count, blank) : undefined}
        note={tokensKnown
          ? t('settings.models.usage.stats.tokenSplit', { input: short(totals.input_tokens), output: short(totals.output_tokens) })
          : null}
      />
      <StatCard
        label={t('settings.models.usage.stats.requests')}
        value={historyOnlyUnknown ? blank : short(totals.requests)}
        exact={historyOnlyUnknown ? undefined : count(totals.requests)}
        note={shortfall > 0
          ? t('settings.models.usage.stats.shortfall', { count: shortfall, requests: short(shortfall) })
          : null}
      />
      <StatCard
        label={t('settings.models.usage.stats.cached')}
        value={historyOnlyUnknown || cachedShare === null ? blank : formatPercent(cachedShare, language, 1)}
        note={historyOnlyUnknown || cachedShare === null
          ? null
          : t('settings.models.usage.stats.cacheSplit', { cached: short(totals.cached_input_tokens) })}
      />
      {priced && (
        <StatCard
          label={t('settings.models.usage.stats.cost')}
          value={costOnlyUnknown || !usageIsPriced(totals)
            ? blank
            : usageHasNoPrice(totals)
              ? noPrice
              : atLeast(shortUsd(cost), totals.api_cost_lower_bound)}
          exact={costOnlyUnknown || !usageIsPriced(totals) || usageHasNoPrice(totals)
            ? undefined
            : formatCost(cost, totals.api_cost_lower_bound, language)}
          note={costNote}
        />
      )}
    </div>
  );
});

export const UsageModelRow = React.memo(function UsageModelRow({
  row,
  metric,
  totalValue,
  tableTotalLowerBound,
  noPrice,
  blank,
  language,
  count,
  format,
}: {
  row: UsageTableRowData;
  metric: UsageMetric;
  totalValue: number | null;
  tableTotalLowerBound: boolean;
  noPrice: string;
  blank: string;
  language: string;
  count: (value: number) => string;
  format: (value: number) => string;
}) {
  const value = usageMetricValue(row.counters, metric);
  const unpricedRow = usageHasNoPrice(row.counters);
  // A share of a floor or of an unpriced part is not a known fraction.
  const shareUnknown = metric === 'cost' && (row.counters.api_cost_lower_bound === true
    || tableTotalLowerBound || unpricedRow);
  const share = shareUnknown || value === null || totalValue === null || totalValue === 0 ? null : value / totalValue;
  const metricTextValue = metric === 'cost' && unpricedRow
    ? noPrice
    : (() => {
      const text = tokenText(row.counters, metric, format, blank);
      return metric === 'cost' ? atLeast(text, row.counters.api_cost_lower_bound) : text;
    })();
  return (
    <tr className={cn(row.removed && 'is-removed')}>
      <th scope="row">
        <span className="model-hub-usage-row-name">{row.label}</span>
        {row.detail && <span className="model-hub-usage-row-detail">{row.detail}</span>}
      </th>
      <td>{count(row.counters.requests)}</td>
      <td>{tokenText(row.counters, 'input', count, blank)}</td>
      <td>{usageTokensAreKnown(row.counters) ? count(usageNonCachedInput(row.counters)) : blank}</td>
      <td>{tokenText(row.counters, 'cache', count, blank)}</td>
      <td>{tokenText(row.counters, 'output', count, blank)}</td>
      <td className={cn('model-hub-usage-table-total', metric === 'cost' && unpricedRow && 'is-unpriced')}>
        {metricTextValue}
      </td>
      <td>{share === null ? blank : formatPercent(share, language, 1)}</td>
    </tr>
  );
});

export const UsageModelBreakdownSection = React.memo(function UsageModelBreakdownSection({
  sortedRows,
  tableTotal,
  metric,
  tableGroup,
  sortAscending,
  activePinnedKey,
  subtitle,
  priceNote,
  noPrice,
  blank,
  language,
  count,
  format,
  onClearPin,
  onTableGroupChange,
  onToggleSort,
  onExportCsv,
  exportError,
}: {
  sortedRows: readonly UsageTableRowData[];
  tableTotal: UsageCounters;
  metric: UsageMetric;
  tableGroup: 'model' | 'source';
  sortAscending: boolean;
  activePinnedKey: string | null;
  /** The bucket a pin narrows the table to; nothing for the whole range. */
  subtitle: string | null;
  /** How current the prices are, or that they are on their way. */
  priceNote: string | null;
  noPrice: string;
  blank: string;
  language: string;
  count: (value: number) => string;
  format: (value: number) => string;
  onClearPin: () => void;
  onTableGroupChange: (group: 'model' | 'source') => void;
  onToggleSort: () => void;
  onExportCsv: () => void;
  exportError?: string | null;
}) {
  const translation = useTranslation();
  const t = translation.t as unknown as UsageTranslate;
  const metricName = t(`settings.models.usage.metric.${metric}`);
  const totalValue = usageMetricValue(tableTotal, metric);
  const tableTotalLowerBound = tableTotal.api_cost_lower_bound === true;
  const totalMetricText = metric === 'cost' && usageHasNoPrice(tableTotal)
    ? noPrice
    : (() => {
      const text = tokenText(tableTotal, metric, format, blank);
      return metric === 'cost' ? atLeast(text, tableTotal.api_cost_lower_bound) : text;
    })();

  return (
    <section className="model-hub-usage-card model-hub-usage-details" aria-labelledby="model-hub-usage-details-title">
      <div className="model-hub-usage-card-header model-hub-usage-details-header">
        <div>
          <h3 id="model-hub-usage-details-title">{t('settings.models.usage.table.title')} <span>{sortedRows.length}</span></h3>
          {subtitle && <p>{subtitle}</p>}
        </div>
        <div className="model-hub-usage-details-actions">
          {activePinnedKey !== null && (
            <Button type="button" variant="ghost" size="sm" onClick={onClearPin}>
              <X aria-hidden className="size-3" />
              {t('settings.models.usage.table.allBuckets')}
            </Button>
          )}
          <div className="model-hub-usage-table-group" role="group" aria-label={t('settings.models.usage.table.group') as string}>
            <button type="button" className={tableGroup === 'model' ? 'is-selected' : ''} aria-pressed={tableGroup === 'model'} onClick={() => onTableGroupChange('model')}>
              {t('settings.models.usage.table.byModel')}
            </button>
            <button type="button" className={tableGroup === 'source' ? 'is-selected' : ''} aria-pressed={tableGroup === 'source'} onClick={() => onTableGroupChange('source')}>
              {t('settings.models.usage.table.bySource')}
            </button>
          </div>
          <Button type="button" variant="outline" size="sm" onClick={onExportCsv}>
            <ArrowDownToLine aria-hidden className="size-3.5" />
            {t('settings.models.usage.table.export')}
          </Button>
        </div>
      </div>
      {exportError && <p role="alert" className="px-3 text-sm text-destructive-ink">{exportError}</p>}
      <div className="model-hub-usage-table-scroll">
        <table>
          <thead>
            <tr>
              <th scope="col">{t('settings.models.usage.table.identity')}</th>
              <th scope="col">{t('settings.models.usage.table.requests')}</th>
              <th scope="col">{t('settings.models.usage.table.input')}</th>
              <th scope="col">{t('settings.models.usage.table.nonCache')}</th>
              <th scope="col">{t('settings.models.usage.table.cache')}</th>
              <th scope="col">{t('settings.models.usage.table.output')}</th>
              <th scope="col" aria-sort={sortAscending ? 'ascending' : 'descending'}>
                <button
                  type="button"
                  aria-label={t(`settings.models.usage.table.${sortAscending ? 'sortAscending' : 'sortDescending'}`, { metric: metricName })}
                  onClick={onToggleSort}
                >
                  {metricName} <ArrowDown aria-hidden className={cn('size-3', sortAscending && 'rotate-180')} />
                </button>
              </th>
              <th scope="col">{t('settings.models.usage.table.share')}</th>
            </tr>
          </thead>
          <tbody>
            {sortedRows.map((row) => (
              <UsageModelRow
                key={row.key}
                row={row}
                metric={metric}
                totalValue={totalValue}
                tableTotalLowerBound={tableTotalLowerBound}
                noPrice={noPrice}
                blank={blank}
                language={language}
                count={count}
                format={format}
              />
            ))}
            {sortedRows.length === 0 && (
              <tr>
                <td colSpan={8} className="model-hub-usage-table-empty">{t('settings.models.usage.table.empty')}</td>
              </tr>
            )}
          </tbody>
          {sortedRows.length > 0 && (
            <tfoot>
              <tr>
                <th scope="row">{t('settings.models.usage.table.total')}</th>
                <td>{count(tableTotal.requests)}</td>
                <td>{tokenText(tableTotal, 'input', count, blank)}</td>
                <td>{usageTokensAreKnown(tableTotal) ? count(usageNonCachedInput(tableTotal)) : blank}</td>
                <td>{tokenText(tableTotal, 'cache', count, blank)}</td>
                <td>{tokenText(tableTotal, 'output', count, blank)}</td>
                <td>{totalMetricText}</td>
                <td>{totalValue === null || totalValue === 0 ? blank : formatPercent(1, language)}</td>
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      <div className="model-hub-usage-table-foot">
        <CircleHelp aria-hidden className="size-3.5 shrink-0" />
        <span className="inline-flex flex-wrap gap-x-1">
          <span>{t('settings.models.usage.table.accounting')}</span>
          {priceNote && <span>{priceNote}</span>}
        </span>
      </div>
    </section>
  );
});

const ServiceBillableCell: React.FC<{
  totals: ServiceTotals;
  count: (value: number) => string;
  t: UsageTranslate;
}> = ({ totals, count, t }) => (
  <>
    {count(totals.billable_requests)}
    {totals.uncertain_requests > 0 && (
      <span className="model-hub-usage-row-detail">
        {t('settings.models.usage.services.uncertain', { count: totals.uncertain_requests, requests: count(totals.uncertain_requests) })}
      </span>
    )}
  </>
);

export const UsageServiceRow = React.memo(function UsageServiceRow({
  row,
  priced,
  noPrice,
  blank,
  language,
  count,
}: {
  row: UsageServiceRowData;
  priced: boolean;
  noPrice: string;
  blank: string;
  language: string;
  count: (value: number) => string;
}) {
  const translation = useTranslation();
  const t = translation.t as unknown as UsageTranslate;
  const unpriced = usageHasNoPrice(row.totals);
  const costText = unpriced
    ? noPrice
    : formatCost(row.totals.api_cost_usd ?? 0, row.totals.api_cost_lower_bound, language);
  const reportedText = row.totals.reported_requests > 0
    ? formatUsd(row.totals.reported_usd ?? 0, language)
    : blank;

  return (
    <tr className={cn(row.removed && 'is-removed')}>
      <th scope="row">
        <span className="model-hub-usage-row-name">{row.label}</span>
        <span className="model-hub-usage-row-detail">{row.detail}</span>
      </th>
      <td>{count(row.totals.requests)}</td>
      <td><ServiceBillableCell totals={row.totals} count={count} t={t} /></td>
      {priced && <td className={cn('model-hub-usage-table-total', unpriced && 'is-unpriced')}>{costText}</td>}
      {priced && <td>{reportedText}</td>}
    </tr>
  );
});

export const UsageServiceBreakdownSection = React.memo(function UsageServiceBreakdownSection({
  serviceRows,
  serviceTotal,
  priced,
  subtitle,
  noPrice,
  blank,
  servicePriceDate,
  language,
  count,
}: {
  serviceRows: readonly UsageServiceRowData[];
  serviceTotal: ServiceTotals;
  priced: boolean;
  subtitle: string | null;
  noPrice: string;
  blank: string;
  servicePriceDate: string | null | undefined;
  language: string;
  count: (value: number) => string;
}) {
  const translation = useTranslation();
  const t = translation.t as unknown as UsageTranslate;
  const hasWebFetch = React.useMemo(() => serviceRows.some((row) => row.tool === 'web_fetch'), [serviceRows]);
  const totalCostText = usageHasNoPrice(serviceTotal)
    ? noPrice
    : formatCost(serviceTotal.api_cost_usd ?? 0, serviceTotal.api_cost_lower_bound, language);
  const totalReportedText = serviceTotal.reported_requests > 0
    ? formatUsd(serviceTotal.reported_usd ?? 0, language)
    : blank;

  return (
    <section className="model-hub-usage-card model-hub-usage-details" aria-labelledby="model-hub-usage-services-title">
      <div className="model-hub-usage-card-header model-hub-usage-details-header">
        <div>
          <h3 id="model-hub-usage-services-title">
            {t(hasWebFetch ? 'settings.models.usage.services.hostedTitle' : 'settings.models.usage.services.title')} <span>{serviceRows.length}</span>
          </h3>
          {subtitle && <p>{subtitle}</p>}
        </div>
      </div>
      <div className="model-hub-usage-table-scroll">
        <table>
          <thead>
            <tr>
              <th scope="col">{t('settings.models.usage.services.identity')}</th>
              <th scope="col">{t('settings.models.usage.table.requests')}</th>
              <th scope="col">{t('settings.models.usage.services.billable')}</th>
              {priced && <th scope="col">{t('settings.models.usage.metric.cost')}</th>}
              {priced && <th scope="col">{t('settings.models.usage.services.reported')}</th>}
            </tr>
          </thead>
          <tbody>
            {serviceRows.map((row) => (
              <UsageServiceRow
                key={row.key}
                row={row}
                priced={priced}
                noPrice={noPrice}
                blank={blank}
                language={language}
                count={count}
              />
            ))}
            {serviceRows.length === 0 && (
              <tr>
                <td colSpan={priced ? 5 : 3} className="model-hub-usage-table-empty">{t('settings.models.usage.table.empty')}</td>
              </tr>
            )}
          </tbody>
          {serviceRows.length > 0 && (
            <tfoot>
              <tr>
                <th scope="row">{t('settings.models.usage.table.total')}</th>
                <td>{count(serviceTotal.requests)}</td>
                <td><ServiceBillableCell totals={serviceTotal} count={count} t={t} /></td>
                {priced && <td>{totalCostText}</td>}
                {priced && <td>{totalReportedText}</td>}
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      <div className="model-hub-usage-table-foot">
        <CircleHelp aria-hidden className="size-3.5 shrink-0" />
        <span className="inline-flex flex-wrap gap-x-1">
          <span>{t('settings.models.usage.services.accounting')}</span>
          {servicePriceDate && <span>{t('settings.models.usage.priceDate', { date: servicePriceDate })}</span>}
        </span>
      </div>
    </section>
  );
});
