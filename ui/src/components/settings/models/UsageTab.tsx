import * as React from 'react';
import {
  ChevronDown,
  CircleHelp,
  Cpu,
  Filter,
  LoaderCircle,
  Network,
  Pin,
  PinOff,
  Search,
  X,
  Zap,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';

import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { SearchBox } from '@/components/ui/search-box';
import { SegmentedRadio } from '@/components/ui/segmented';
import { saveNativeGeneratedDocument } from '@/lib/native';
import { cn } from '@/lib/utils';
import { atLeast, formatUsd } from './format';
import { foldRegionRead, regionFailed, type RegionRead } from './regionRead';
import type { UsageBucket, UsageBucketRow, UsageReport, UsageWindowKey } from './types';
import {
  aggregateCounters,
  aggregateServiceRows,
  costIsFloor,
  costIsUnpriced,
  filterBucketRows,
  filteredRows,
  foldUsageSelection,
  formatBucketAxisLabel,
  formatBucketLabel,
  formatBucketHeading,
  formatBucketRange,
  emptyCounters,
  isModelRow,
  isServiceRow,
  metricRows,
  reportHasPartialHistory,
  reportIsPriced,
  reportHasUnknownTokens,
  resolveUsageFilter,
  seriesFor,
  serviceUsageRows,
  unpricedServices,
  usageIdentities,
  usageIsEmpty,
  usageMetricValue,
  type UsageFilter,
  type UsageGroup,
  type UsageMetric,
  type UsageSeries,
  type UsageText,
} from './usageProjection';
import { USAGE_WINDOW_OPTIONS } from './usageProjection';
import { buildUsageCsv } from './usageCsv';
import {
  UsageModelBreakdownSection,
  UsageServiceBreakdownSection,
  UsageStatGrid,
  type UsageServiceRowData,
  type UsageTableRowData,
} from './UsageTabRows';
import './modelHubSurface.css';

const SERIES_COLORS = [
  'var(--mint)',
  'var(--violet)',
  'var(--cyan)',
  'var(--gold)',
  'var(--destructive)',
  'var(--primary)',
] as const;

/** The removed-Sources aggregate reads as history, not as one more supplier. */
const seriesColor = (item: UsageSeries): string => (item.removed
  ? 'var(--muted)'
  : SERIES_COLORS[item.colorIndex % SERIES_COLORS.length]);

type FilterOption = { key: string; label: string; detail?: string };
type UsageTranslate = (key: string, options?: Record<string, unknown>) => string;

const EMPTY_FILTER_OPTIONS: FilterOption[] = [];
const EMPTY_BUCKETS: UsageBucket[] = [];
const EMPTY_USAGE_ROWS: ReturnType<typeof filteredRows> = [];
const EMPTY_TABLE_ROWS: UsageTableRowData[] = [];
const EMPTY_SERVICE_ROWS: UsageServiceRowData[] = [];
const EMPTY_UNPRICED: ReadonlySet<string> = new Set();
const EMPTY_COUNTERS = emptyCounters();
const EMPTY_SERVICE_TOTALS = aggregateServiceRows([], EMPTY_UNPRICED);
const EMPTY_FILTER: UsageFilter = { sourceIds: [], modelKeys: [] };

const SOURCE_FILTER_ICON = <Network aria-hidden className="size-3.5" />;
const MODEL_FILTER_ICON = <Cpu aria-hidden className="size-3.5" />;

const metricKeys: UsageMetric[] = ['tokens', 'input', 'output', 'cache', 'requests'];
const pricedMetricKeys: UsageMetric[] = [...metricKeys, 'cost'];
/** 折合 API 价格 is offered only when the server priced the report. */
const metricKeysFor = (report: UsageReport): UsageMetric[] => (reportIsPriced(report) ? pricedMetricKeys : metricKeys);
/** Metrics with one series only, where 按类型 has nothing to split. */
const unsplitMetric = (metric: UsageMetric) => metric === 'requests' || metric === 'cost';
const groupKeys: UsageGroup[] = ['total', 'type', 'model', 'source'];

const useUsageTranslation = () => {
  const translation = useTranslation();
  return {
    ...translation,
    t: translation.t as unknown as UsageTranslate,
  };
};

const useUsageText = (t: UsageTranslate): UsageText => {
  const unknownModel = t('settings.models.usage.unknownModel');
  const removedSources = t('settings.models.usage.removedSources');
  const searchServices = t('settings.models.usage.services.title');
  const webFetch = t('settings.models.tools.tool.web_fetch.name');
  return React.useMemo(
    () => ({ unknownModel, removedSources, searchServices, webFetch }),
    [unknownModel, removedSources, searchServices, webFetch],
  );
};

const useCount = () => {
  const { i18n } = useTranslation();
  const formatter = React.useMemo(() => new Intl.NumberFormat(i18n.language), [i18n.language]);
  return React.useCallback((value: number) => formatter.format(value), [formatter]);
};

/** The formatter for one metric's figures: dollars for 折合 API 价格, a count for the rest. */
const useMetricFormat = (metric: UsageMetric) => {
  const { i18n } = useTranslation();
  const count = useCount();
  return React.useCallback(
    (value: number) => (metric === 'cost' ? formatUsd(value, i18n.language) : count(value)),
    [count, i18n.language, metric],
  );
};

/** What a cost with nothing priced in it reads as: prices on their way while a first fetch runs, else none. */
const noPriceText = (report: UsageReport, t: UsageTranslate): string => (report.pricing?.pending
  ? t('settings.models.usage.cost.fetching')
  : t('settings.models.usage.cost.noPrice'));

const metricLabel = (metric: UsageMetric, t: UsageTranslate): string =>
  t(`settings.models.usage.metric.${metric}`);

const MultiFilter = React.memo(function MultiFilter({
  label,
  allLabel,
  searchLabel,
  icon,
  options,
  selected,
  onChange,
}: {
  label: string;
  /** The trigger and the menu row with nothing picked, as a whole phrase per locale. */
  allLabel: string;
  searchLabel: string;
  icon: React.ReactNode;
  options: FilterOption[];
  selected: readonly string[];
  onChange: (next: string[]) => void;
}) {
  const { t } = useUsageTranslation();
  const [open, setOpen] = React.useState(false);
  const [query, setQuery] = React.useState('');
  const rootRef = React.useRef<HTMLDivElement>(null);
  const triggerRef = React.useRef<HTMLButtonElement>(null);

  React.useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event: PointerEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) {
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        setOpen(false);
        triggerRef.current?.focus();
      }
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [open]);

  const selectedSet = React.useMemo(() => new Set(selected), [selected]);
  const optionLabelByKey = React.useMemo(
    () => new Map(options.map((option) => [option.key, option.label])),
    [options],
  );
  const visibleOptions = React.useMemo(() => {
    if (!open) return EMPTY_FILTER_OPTIONS;
    const normalized = query.toLocaleLowerCase();
    if (!normalized) return options;
    return options.filter((option) => (
      option.label.toLocaleLowerCase().includes(normalized)
        || option.detail?.toLocaleLowerCase().includes(normalized)
    ));
  }, [open, options, query]);

  const buttonLabel = selected.length === 0
    ? allLabel
    : selected.length === 1
      ? optionLabelByKey.get(selected[0]) ?? label
      : t('settings.models.usage.filters.selected', { label, count: selected.length });

  const toggle = (key: string) => {
    onChange(selectedSet.has(key) ? selected.filter((item) => item !== key) : [...selected, key]);
  };

  return (
    <div className="model-hub-usage-filter" ref={rootRef}>
      <Button
        ref={triggerRef}
        type="button"
        variant="outline"
        size="sm"
        aria-expanded={open}
        aria-haspopup="listbox"
        className={cn('model-hub-usage-filter-trigger', selected.length > 0 && 'is-filtered')}
        onClick={() => { setOpen((value) => !value); setQuery(''); }}
      >
        {icon}
        <span className="truncate">{buttonLabel}</span>
        <ChevronDown aria-hidden className="size-3 shrink-0" />
      </Button>
      {open && (
        <div className="model-hub-usage-filter-menu" role="listbox" aria-label={label} aria-multiselectable="true">
          <SearchBox
            size="sm"
            autoFocus
            value={query}
            onValueChange={setQuery}
            aria-label={searchLabel}
            placeholder={searchLabel}
          />
          <button
            type="button"
            role="option"
            aria-selected={selected.length === 0}
            className="model-hub-usage-filter-option"
            onClick={() => onChange([])}
          >
            <Checkbox checked={selected.length === 0} presentational />
            {allLabel}
          </button>
          <div className="model-hub-usage-filter-divider" />
          {visibleOptions.map((option) => {
            const checked = selectedSet.has(option.key);
            return (
              <button
                type="button"
                role="option"
                aria-selected={checked}
                className="model-hub-usage-filter-option"
                key={option.key}
                onClick={() => toggle(option.key)}
              >
                <Checkbox checked={checked} presentational />
                <span className="min-w-0 truncate">
                  <span className="block truncate">{option.label}</span>
                  {option.detail && <span className="block truncate text-[10px] text-muted">{option.detail}</span>}
                </span>
              </button>
            );
          })}
          {visibleOptions.length === 0 && <p className="model-hub-usage-filter-empty">{t('settings.models.usage.filters.noMatch')}</p>}
          <p className="model-hub-usage-filter-foot">{t('settings.models.usage.filters.hint')}</p>
        </div>
      )}
    </div>
  );
});

/** A legend item's border and padding before its swatch. */
const LEGEND_SWATCH_OFFSET = 7;

type LegendSummaryItem = {
  item: UsageSeries;
  hasValues: boolean;
  total: number;
  floor: boolean;
  unpriced: boolean;
};

const ChartLegend = React.memo(function ChartLegend({
  series,
  hiddenSet,
  onToggle,
  labels,
  count,
  blank,
  noPrice,
  ariaLabel,
  inset,
}: {
  series: UsageSeries[];
  hiddenSet: ReadonlySet<string>;
  onToggle: (key: string) => void;
  labels: Map<string, string>;
  count: (value: number) => string;
  blank: string;
  noPrice: string;
  ariaLabel: string;
  /** The plot's left edge, which the first swatch lines up with. */
  inset: number;
}) {
  const summaries = React.useMemo<LegendSummaryItem[]>(() => series.map((item) => {
    let total = 0;
    let hasValues = false;
    for (let i = 0; i < item.values.length; i += 1) {
      const value = item.values[i];
      if (value !== null) {
        hasValues = true;
        total += value;
      }
    }
    const floor = item.floors.some(Boolean);
    // Costs are never negative, so a zero total with an unpriced bucket has nothing priced in it.
    const unpriced = total === 0 && item.unpriced.some(Boolean);
    return { item, hasValues, total, floor, unpriced };
  }), [series]);

  return (
    <div className="model-hub-usage-legend" aria-label={ariaLabel} style={{ marginLeft: Math.max(0, inset - LEGEND_SWATCH_OFFSET) }}>
      {summaries.map(({ item, hasValues, total, floor, unpriced }) => {
        const isHidden = hiddenSet.has(item.key);
        return (
          <button
            type="button"
            key={item.key}
            aria-pressed={!isHidden}
            className={cn('model-hub-usage-legend-item', isHidden && 'is-hidden')}
            onClick={() => onToggle(item.key)}
          >
            <span className="model-hub-usage-legend-swatch" style={{ background: seriesColor(item) }} />
            <span>{labels.get(item.key) ?? item.label}</span>
            <strong>{!hasValues ? blank : unpriced ? noPrice : atLeast(count(total), floor)}</strong>
          </button>
        );
      })}
    </div>
  );
});

const TOOLTIP_WIDTH = 264;
const TOOLTIP_INSET = 8;
const TOOLTIP_GAP = 6;
/** Below this chart width the detail docks full-width across the top, for touch. */
const TOOLTIP_DOCK_BELOW = 560;
const HOUR_TICK_STEPS = [1, 2, 3, 4, 6, 12];
const DAY_TICK_STEPS = [1, 2, 3, 5, 7, 10, 14, 15, 30];

/**
 * The buckets that carry an x-axis label: the finest step whose labels stay a
 * readable distance apart. Hours align to the clock (every 3h lands on 00, 03,
 * 06 …); days count back from the newest, so today always has its label.
 */
function axisTickIndexes(report: UsageReport, bucketSpan: number, narrow: boolean): number[] {
  const count = report.buckets.length;
  if (count === 0) return [];
  const minGap = narrow ? 52 : 68;
  const hourly = report.granularity === 'hour';
  const steps = hourly ? HOUR_TICK_STEPS : DAY_TICK_STEPS;
  const step = steps.find((candidate) => candidate * bucketSpan >= minGap) ?? steps[steps.length - 1];
  const indexes: number[] = [];
  for (let index = 0; index < count; index += 1) {
    if (hourly) {
      const hour = Number(report.buckets[index].start_at.slice(11, 13));
      if (Number.isFinite(hour) && hour % step === 0) indexes.push(index);
    } else if ((count - 1 - index) % step === 0) {
      indexes.push(index);
    }
  }
  return indexes;
}

const UsageChart = React.memo(function UsageChart({
  report,
  filter,
  metric,
  group,
  pinnedKey,
  scopeKey,
  unpriced,
  usageTextValue,
  onPin,
}: {
  report: UsageReport;
  filter: UsageFilter;
  metric: UsageMetric;
  group: UsageGroup;
  pinnedKey: string | null;
  scopeKey: string;
  unpriced: ReadonlySet<string>;
  usageTextValue: UsageText;
  onPin: (key: string | null) => void;
}) {
  const { t, i18n } = useUsageTranslation();
  const count = useCount();
  const format = useMetricFormat(metric);
  const [hovered, setHovered] = React.useState<number | null>(null);
  const [inspected, setInspected] = React.useState<number | null>(null);
  const [dismissed, setDismissed] = React.useState(false);
  const [hidden, setHidden] = React.useState<string[]>([]);
  const [width, setWidth] = React.useState(920);
  const [keyboardActivation, setKeyboardActivation] = React.useState(0);
  const hostRef = React.useRef<HTMLDivElement>(null);
  const svgRef = React.useRef<SVGSVGElement>(null);
  const pinButtonRef = React.useRef<HTMLButtonElement>(null);
  const bucketButtonRefs = React.useRef(new Map<string, HTMLButtonElement>());
  const invokingBucketKeyRef = React.useRef<string | null>(null);
  const suppressNextBucketFocusRef = React.useRef(false);
  const focusPinAfterOpenRef = React.useRef(false);
  const previousUsageInputRef = React.useRef({ report, scopeKey, group, metric });
  const hoverClearTimer = React.useRef<number | null>(null);
  const [escapeDismissed, setEscapeDismissed] = React.useState(false);

  const interactionRef = React.useRef({
    escapeDismissed,
    pinnedKey,
    inspected,
    buckets: report.buckets,
  });
  React.useLayoutEffect(() => {
    interactionRef.current = {
      escapeDismissed,
      pinnedKey,
      inspected,
      buckets: report.buckets,
    };
  });

  const bucketIndexByKey = React.useMemo(
    () => new Map(report.buckets.map((currentBucket, index) => [currentBucket.key, index])),
    [report.buckets],
  );
  const pinnedIndex = pinnedKey === null ? -1 : (bucketIndexByKey.get(pinnedKey) ?? -1);
  const requestedIndex = dismissed || escapeDismissed
    ? null
    : pinnedIndex >= 0 ? pinnedIndex : inspected ?? hovered;
  const activeIndex = requestedIndex !== null
    && requestedIndex >= 0
    && requestedIndex < report.buckets.length
    ? requestedIndex
    : null;
  const bars = report.window_key === '30d' || report.window_key === '60d';
  const series = React.useMemo(
    () => seriesFor(report, filter, group, metric, usageTextValue),
    [filter, group, metric, report, usageTextValue],
  );
  const seriesLengthRef = React.useRef(series.length);
  React.useLayoutEffect(() => {
    seriesLengthRef.current = series.length;
  });

  const labels = React.useMemo(() => new Map(series.map((item) => [
    item.key,
    item.key === 'total'
      ? metricLabel(metric, t)
      : item.key === 'input'
        ? t('settings.models.usage.series.input')
        : item.key === 'cache'
          ? t('settings.models.usage.series.cache')
          : item.key === 'output'
            ? t('settings.models.usage.series.output')
            : item.key === 'requests'
              ? t('settings.models.usage.series.requests')
              : item.key === 'cost'
                ? metricLabel('cost', t)
                : item.label,
  ])), [metric, series, t]);

  const hiddenSet = React.useMemo(() => new Set(hidden), [hidden]);
  const visibleSeries = React.useMemo(
    () => series.filter((item) => !hiddenSet.has(item.key)),
    [hiddenSet, series],
  );
  const narrow = width < 560;
  const height = narrow ? 236 : 292;
  const left = narrow ? 40 : 54;
  const right = 16;
  const top = 18;
  const bottom = 38;
  const plotWidth = Math.max(1, width - left - right);
  const plotHeight = Math.max(1, height - top - bottom);
  const bucketCount = report.buckets.length;
  // One bucket's share of the plot: a bar's column, or the span a line point
  // owns between its neighbours' midpoints.
  const bucketSpan = bars ? plotWidth / Math.max(1, bucketCount) : plotWidth / Math.max(1, bucketCount - 1);

  const max = React.useMemo(() => {
    let rawMax = 1;
    for (let index = 0; index < report.buckets.length; index += 1) {
      if (bars) {
        let sum = 0;
        for (let s = 0; s < visibleSeries.length; s += 1) {
          sum += visibleSeries[s].values[index] ?? 0;
        }
        if (sum > rawMax) rawMax = sum;
      } else {
        for (let s = 0; s < visibleSeries.length; s += 1) {
          const val = visibleSeries[s].values[index] ?? 0;
          if (val > rawMax) rawMax = val;
        }
      }
    }
    const scale = 10 ** Math.floor(Math.log10(rawMax));
    return Math.ceil(rawMax / scale / 0.5) * scale * 0.5;
  }, [bars, report.buckets, visibleSeries]);

  const x = (index: number) => left + (bars
    ? (index + 0.5) / bucketCount
    : index / Math.max(1, bucketCount - 1)) * plotWidth;
  const y = (value: number) => top + plotHeight * (1 - value / max);

  const activeDetails = React.useMemo(() => {
    if (activeIndex === null || activeIndex < 0) return null;
    const bucket = report.buckets[activeIndex];
    if (!bucket) return null;
    const bucketRows = metricRows(filterBucketRows(bucket, filter), metric);
    const bucketTotals = aggregateCounters(bucketRows, unpriced);
    const activeValue = !bucket.history_complete && bucketRows.length === 0
      ? null
      : usageMetricValue(bucketTotals, metric);
    const currentPartialHour = report.window_key === '24h'
      && activeIndex === report.buckets.length - 1
      && Date.parse(bucket.end_at) - Date.parse(bucket.start_at) < 60 * 60 * 1000;
    const heading = formatBucketHeading(bucket, i18n.language);
    const accessibleRange = formatBucketRange(bucket, i18n.language, true);
    const hasModelRows = bucketRows.some(isModelRow);
    const unpricedBucket = costIsUnpriced(bucketRows, metric, unpriced);
    const floorBucket = costIsFloor(bucketRows, metric);
    return {
      bucket,
      bucketTotals,
      activeValue,
      currentPartialHour,
      heading,
      accessibleRange,
      hasModelRows,
      unpricedBucket,
      floorBucket,
    };
  }, [activeIndex, filter, i18n.language, metric, report.buckets, report.window_key, unpriced]);

  const tickIndexes = React.useMemo(
    () => axisTickIndexes(report, bucketSpan, narrow),
    [bucketSpan, narrow, report],
  );
  const gradientId = React.useId().replace(/[^a-zA-Z0-9_-]/g, '');

  const cancelHoverClear = React.useCallback(() => {
    if (hoverClearTimer.current !== null) {
      window.clearTimeout(hoverClearTimer.current);
      hoverClearTimer.current = null;
    }
  }, []);

  // Entering a bucket shows it at once; only leaving the plot waits (see
  // scheduleHoverClear), so the pointer can cross into the detail.
  const setHover = React.useCallback((index: number, reopenAfterEscape = false) => {
    const { escapeDismissed: esc, pinnedKey: pinned, inspected: insp, buckets } = interactionRef.current;
    if ((esc && !reopenAfterEscape) || pinned !== null || insp !== null) return;
    cancelHoverClear();
    const next = Math.max(0, Math.min(buckets.length - 1, index));
    if (reopenAfterEscape) setEscapeDismissed(false);
    setDismissed(false);
    setHovered((current) => (current === next ? current : next));
  }, [cancelHoverClear, setEscapeDismissed]);

  const openDetail = React.useCallback((index: number) => {
    if (interactionRef.current.pinnedKey !== null) return;
    invokingBucketKeyRef.current = null;
    focusPinAfterOpenRef.current = false;
    setEscapeDismissed(false);
    setDismissed(false);
    setInspected(index);
    setHovered(null);
  }, [setEscapeDismissed]);

  const openKeyboardDetail = React.useCallback((index: number) => {
    if (interactionRef.current.pinnedKey !== null) return;
    invokingBucketKeyRef.current = interactionRef.current.buckets[index]?.key ?? null;
    focusPinAfterOpenRef.current = true;
    setKeyboardActivation((value) => value + 1);
    setEscapeDismissed(false);
    setDismissed(false);
    setInspected(index);
    setHovered(null);
  }, [setEscapeDismissed]);

  const handleBucketFocus = React.useCallback((index: number) => {
    if (suppressNextBucketFocusRef.current) {
      suppressNextBucketFocusRef.current = false;
      return;
    }
    setHover(index, true);
  }, [setHover]);

  // Everything that does not depend on the hovered bucket. A hover change
  // re-renders only the highlight, crosshair, active dots, and tooltip.
  const seriesLayer = React.useMemo(() => {
    const xAt = (index: number) => left + (bars
      ? (index + 0.5) / bucketCount
      : index / Math.max(1, bucketCount - 1)) * plotWidth;
    const yAt = (value: number) => top + plotHeight * (1 - value / max);
    const colorOf = seriesColor;
    const columnWidth = plotWidth / Math.max(1, bucketCount);
    if (bars) {
      return report.buckets.map((currentBucket, index) => {
        let offset = 0;
        return (
          <g key={currentBucket.key}>
            {visibleSeries.map((item) => {
              const value = item.values[index];
              const start = offset;
              offset += value ?? 0;
              return (
                <rect
                  key={item.key}
                  x={xAt(index) - columnWidth * 0.32}
                  y={yAt(offset)}
                  width={columnWidth * 0.64}
                  height={value === null ? 4 : Math.max(0, yAt(start) - yAt(offset))}
                  fill={value === null ? 'url(#usage-unknown-pattern)' : colorOf(item)}
                  opacity={0.88}
                  rx="2"
                />
              );
            })}
          </g>
        );
      });
    }
    const baseline = yAt(0);
    return visibleSeries.map((item, seriesIndex) => {
      // Contiguous known runs; an unknown bucket breaks the line.
      const runs: number[][] = [];
      item.values.forEach((value, index) => {
        if (value === null) return;
        const previous = item.values[index - 1];
        if (previous === null || previous === undefined) runs.push([index]);
        else runs[runs.length - 1].push(index);
      });
      const line = runs.map((run) => run
        .map((index, position) => `${position === 0 ? 'M' : 'L'}${xAt(index)},${yAt(item.values[index] as number)}`)
        .join(' ')).join(' ');
      const area = runs.filter((run) => run.length > 1).map((run) => [
        ...run.map((index, position) => `${position === 0 ? 'M' : 'L'}${xAt(index)},${yAt(item.values[index] as number)}`),
        `L${xAt(run[run.length - 1])},${baseline}`,
        `L${xAt(run[0])},${baseline}`,
        'Z',
      ].join(' ')).join(' ');
      const color = colorOf(item);
      return (
        <g key={item.key}>
          <defs>
            <linearGradient id={`${gradientId}-area-${seriesIndex}`} x1="0" x2="0" y1="0" y2="1">
              <stop offset="0%" style={{ stopColor: color, stopOpacity: 0.16 }} />
              <stop offset="100%" style={{ stopColor: color, stopOpacity: 0 }} />
            </linearGradient>
          </defs>
          {area && <path d={area} fill={`url(#${gradientId}-area-${seriesIndex})`} stroke="none" className="model-hub-usage-area" />}
          <path d={line} fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" />
          {/* A point with no known neighbour draws no segment, so it needs a dot to be seen at all. */}
          {runs.filter((run) => run.length === 1).map(([index]) => (
            <circle key={`solo-${index}`} cx={xAt(index)} cy={yAt(item.values[index] as number)} r="2.5" fill={color} stroke="var(--background)" strokeWidth="1.5" />
          ))}
          {item.values.map((value, index) => (value === null
            ? <circle key={`unknown-${index}`} cx={xAt(index)} cy={baseline} r="3" className="model-hub-usage-unknown-point" />
            : null))}
        </g>
      );
    });
  }, [bars, bucketCount, gradientId, left, max, plotHeight, plotWidth, report.buckets, visibleSeries]);

  const gridLayer = React.useMemo(() => [0, 1, 2, 3, 4].map((step) => {
    const value = max * step / 4;
    const lineY = top + plotHeight * (1 - step / 4);
    return (
      <g key={step}>
        <line x1={left} x2={width - right} y1={lineY} y2={lineY} className="model-hub-usage-grid" />
        <text x={left - 10} y={lineY + 4} textAnchor="end" className="model-hub-usage-tick model-hub-usage-tick--y">{format(value)}</text>
      </g>
    );
  }), [format, left, max, plotHeight, width]);

  const hitAreasLayer = React.useMemo(() => {
    const xAt = (index: number) => left + (bars
      ? (index + 0.5) / bucketCount
      : index / Math.max(1, bucketCount - 1)) * plotWidth;
    return report.buckets.map((currentBucket, index) => (
      <rect
        key={`hit-${currentBucket.key}`}
        className="model-hub-usage-hit-area"
        x={xAt(index) - bucketSpan / 2}
        y={top}
        width={bucketSpan}
        height={plotHeight}
        onClick={() => openDetail(index)}
      />
    ));
  }, [bars, bucketCount, bucketSpan, left, openDetail, plotHeight, plotWidth, report.buckets]);

  const xAxisTicksLayer = React.useMemo(() => {
    const xAt = (index: number) => left + (bars
      ? (index + 0.5) / bucketCount
      : index / Math.max(1, bucketCount - 1)) * plotWidth;
    return tickIndexes.map((index) => {
      const tickX = xAt(index);
      return (
        <text
          key={`tick-${report.buckets[index].key}`}
          x={tickX}
          y={height - 12}
          textAnchor={tickX - left < 20 ? 'start' : width - right - tickX < 20 ? 'end' : 'middle'}
          className="model-hub-usage-tick"
        >
          {formatBucketAxisLabel(report.buckets[index], i18n.language)}
        </text>
      );
    });
  }, [bars, bucketCount, height, i18n.language, left, plotWidth, report.buckets, tickIndexes, width]);

  const accessibleBucketsLayer = React.useMemo(() => report.buckets.map((currentBucket, index) => {
    const formattedRange = formatBucketRange(currentBucket, i18n.language, true);
    return (
      <button
        type="button"
        key={`accessible-${currentBucket.key}`}
        ref={(element) => {
          if (element) bucketButtonRefs.current.set(currentBucket.key, element);
          else bucketButtonRefs.current.delete(currentBucket.key);
        }}
        aria-label={t('settings.models.usage.chart.bucket', { bucket: formattedRange }) as string}
        onPointerEnter={() => {
          setHover(index);
        }}
        onFocus={() => handleBucketFocus(index)}
        onClick={() => openKeyboardDetail(index)}
      >
        {formattedRange}
      </button>
    );
  }), [handleBucketFocus, i18n.language, openKeyboardDetail, report.buckets, setHover, t]);

  // The hovered bucket's own stack, redrawn over the dimmed columns at full strength.
  const activeColumn = bars && activeIndex !== null
    ? (() => {
      let offset = 0;
      const columnWidth = plotWidth / Math.max(1, bucketCount);
      return (
        <g className="model-hub-usage-active-column">
          {visibleSeries.map((item) => {
            const value = item.values[activeIndex];
            const start = offset;
            offset += value ?? 0;
            return (
              <rect
                key={item.key}
                x={x(activeIndex) - columnWidth * 0.32}
                y={y(offset)}
                width={columnWidth * 0.64}
                height={value === null ? 4 : Math.max(0, y(start) - y(offset))}
                fill={value === null ? 'url(#usage-unknown-pattern)' : seriesColor(item)}
                opacity={0.88}
                rx="2"
              />
            );
          })}
        </g>
      );
    })()
    : null;

  // Beside the crosshair, right by default, flipped left where it would pass
  // the chart's right edge, and kept inside the chart either way. A narrow
  // chart docks it full-width across the top instead, for touch.
  const docked = width < TOOLTIP_DOCK_BELOW;
  const tooltipWidth = Math.min(TOOLTIP_WIDTH, width - 2 * TOOLTIP_INSET);
  // The detail starts past the active bucket's own edge: a pointer moving
  // across the plot enters the next bucket (and the detail moves on) before it
  // could land on the detail, while a deliberate jump onto it still holds it.
  const tooltipGap = bucketSpan / 2 + TOOLTIP_GAP;
  let tooltipLeft = 0;
  let tooltipSide: 'left' | 'right' = 'right';
  if (activeIndex !== null && !docked) {
    const anchor = x(activeIndex);
    const roomRight = width - TOOLTIP_INSET - (anchor + tooltipGap);
    const roomLeft = anchor - tooltipGap - TOOLTIP_INSET;
    // Flip only when the right side is short and the left side has more room;
    // the clamp below covers a chart too narrow for either.
    if (roomRight < tooltipWidth && roomLeft > roomRight) tooltipSide = 'left';
    tooltipLeft = tooltipSide === 'right' ? anchor + tooltipGap : anchor - tooltipGap - tooltipWidth;
    tooltipLeft = Math.max(TOOLTIP_INSET, Math.min(width - TOOLTIP_INSET - tooltipWidth, tooltipLeft));
  }

  const handleEscape = React.useCallback(() => {
    if (hoverClearTimer.current !== null) {
      window.clearTimeout(hoverClearTimer.current);
      hoverClearTimer.current = null;
    }
    const invokingButton = invokingBucketKeyRef.current === null
      ? null
      : bucketButtonRefs.current.get(invokingBucketKeyRef.current) ?? null;
    if (pinnedKey !== null) {
      onPin(null);
    }
    setEscapeDismissed(true);
    setHovered(null);
    setInspected(null);
    setDismissed(true);
    focusPinAfterOpenRef.current = false;
    invokingBucketKeyRef.current = null;
    if (activeIndex !== null && invokingButton !== null
      && hostRef.current?.contains(document.activeElement)) {
      suppressNextBucketFocusRef.current = true;
      invokingButton.focus();
    }
  }, [activeIndex, onPin, pinnedKey]);

  React.useEffect(() => {
    const previousInput = previousUsageInputRef.current;
    const inputChanged = previousInput.report !== report
      || previousInput.scopeKey !== scopeKey
      || previousInput.group !== group
      || previousInput.metric !== metric;
    if (!inputChanged) return;
    const scopeChanged = previousInput.scopeKey !== scopeKey;
    previousUsageInputRef.current = { report, scopeKey, group, metric };
    const invokingKey = invokingBucketKeyRef.current;
    const invokingDetailSurvives = !scopeChanged
      && pinnedKey !== null
      && invokingKey !== null
      && bucketIndexByKey.has(invokingKey);
    setHovered(null);
    setInspected(null);
    setDismissed(false);
    setEscapeDismissed(false);
    setHidden((current) => (current.length === 0 ? current : []));
    if (!invokingDetailSurvives) invokingBucketKeyRef.current = null;
    suppressNextBucketFocusRef.current = false;
    focusPinAfterOpenRef.current = false;
  }, [bucketIndexByKey, group, metric, pinnedKey, report, scopeKey]);

  React.useEffect(() => {
    if (!focusPinAfterOpenRef.current || activeIndex === null) return;
    focusPinAfterOpenRef.current = false;
    pinButtonRef.current?.focus();
  }, [activeIndex, keyboardActivation]);

  React.useEffect(() => {
    if (!hostRef.current || typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver((entries) => {
      const next = Math.max(280, entries[0]?.contentRect.width ?? 920);
      setWidth((current) => (current === next ? current : next));
    });
    observer.observe(hostRef.current);
    return () => observer.disconnect();
  }, []);

  React.useEffect(() => {
    const onPointerDown = (event: PointerEvent) => {
      if (pinnedKey !== null || hostRef.current?.contains(event.target as Node)) return;
      setHovered(null);
      setInspected(null);
      setDismissed(true);
      invokingBucketKeyRef.current = null;
      focusPinAfterOpenRef.current = false;
    };
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      handleEscape();
    };
    document.addEventListener('pointerdown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('pointerdown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [handleEscape, pinnedKey]);

  React.useEffect(() => () => {
    if (hoverClearTimer.current !== null) window.clearTimeout(hoverClearTimer.current);
  }, []);

  const scheduleHoverClear = React.useCallback(() => {
    const { pinnedKey: pinned, inspected: insp } = interactionRef.current;
    if (pinned !== null || insp !== null) return;
    cancelHoverClear();
    hoverClearTimer.current = window.setTimeout(() => {
      hoverClearTimer.current = null;
      setHovered(null);
    }, 100);
  }, [cancelHoverClear]);

  const toggleHidden = React.useCallback((key: string) => {
    setHidden((current) => {
      if (current.includes(key)) return current.filter((item) => item !== key);
      if (current.length >= seriesLengthRef.current - 1) return current;
      return [...current, key];
    });
  }, []);

  // One pointer path for the whole chart, the detail included: a sweep that
  // crosses the detail keeps moving the bucket. Only the detail's header,
  // which holds the pin control, holds the bucket still so it can be reached.
  const trackPointer = React.useCallback((event: React.PointerEvent<HTMLDivElement>) => {
    const svg = svgRef.current;
    if (event.pointerType === 'touch' || !svg) return;
    if ((event.target as Element).closest('.model-hub-usage-tooltip-head')) {
      cancelHoverClear();
      return;
    }
    const bounds = svg.getBoundingClientRect();
    const position = ((event.clientX - bounds.left) / bounds.width) * width;
    const index = bars
      ? Math.floor((position - left) / plotWidth * report.buckets.length)
      : Math.round((position - left) / plotWidth * (report.buckets.length - 1));
    setHover(index, true);
  }, [bars, cancelHoverClear, left, plotWidth, report.buckets.length, setHover, width]);

  const pinLabel = pinnedKey !== null
    ? t('settings.models.usage.chart.unpin')
    : t('settings.models.usage.chart.pin');
  const noPriceLabel = noPriceText(report, t);
  const blankLabel = t('settings.models.usage.blank') as string;

  return (
    <div className="model-hub-usage-chart-content">
      <ChartLegend
        series={series}
        hiddenSet={hiddenSet}
        onToggle={toggleHidden}
        labels={labels}
        count={format}
        blank={blankLabel}
        noPrice={noPriceLabel}
        ariaLabel={t('settings.models.usage.chart.legend') as string}
        inset={left}
      />
      <div
        className="model-hub-usage-chart-wrap"
        ref={hostRef}
        onPointerMove={trackPointer}
        onPointerLeave={scheduleHoverClear}
      >
        <svg
          ref={svgRef}
          className="model-hub-usage-svg"
          viewBox={`0 0 ${width} ${height}`}
          aria-hidden="true"
        >
          <defs>
            <pattern id="usage-unknown-pattern" width="6" height="6" patternUnits="userSpaceOnUse">
              <path d="M-1,1 l2,-2 M0,6 L6,0 M5,7 l2,-2" stroke="var(--model-hub-usage-unknown)" strokeWidth="1" />
            </pattern>
          </defs>
          {gridLayer}
          {activeIndex !== null && (
            <rect
              x={x(activeIndex) - (bars ? bucketSpan / 2 : Math.min(18, bucketSpan / 2))}
              y={top}
              width={bars ? bucketSpan : Math.min(36, bucketSpan)}
              height={plotHeight}
              className="model-hub-usage-highlight"
              rx="3"
            />
          )}
          <g className={cn('model-hub-usage-series', bars && activeIndex !== null && 'is-dimmed')}>{seriesLayer}</g>
          {activeColumn}
          {activeIndex !== null && (
            <line x1={x(activeIndex)} x2={x(activeIndex)} y1={top} y2={top + plotHeight} className="model-hub-usage-crosshair" />
          )}
          {!bars && activeIndex !== null && visibleSeries.map((item) => {
            const value = item.values[activeIndex];
            if (value === null || value === undefined) return null;
            return (
              <circle
                key={`active-${item.key}`}
                cx={x(activeIndex)}
                cy={y(value)}
                r="4"
                fill={seriesColor(item)}
                stroke="var(--background)"
                strokeWidth="2"
              />
            );
          })}
          {hitAreasLayer}
          {xAxisTicksLayer}
        </svg>
        <div
          className="sr-only"
          role="group"
          aria-label={t('settings.models.usage.chart.detail') as string}
        >
          {accessibleBucketsLayer}
        </div>
        {activeDetails && (
          <div
            className={cn('model-hub-usage-tooltip', pinnedKey !== null && 'is-pinned', docked && 'is-docked')}
            role="dialog"
            aria-label={t('settings.models.usage.chart.detail') as string}
            data-pinned={pinnedKey !== null ? 'true' : 'false'}
            data-side={docked ? 'docked' : tooltipSide}
            style={docked ? undefined : { width: tooltipWidth, transform: `translateX(${tooltipLeft}px)` }}
            onKeyDownCapture={(event) => {
              if (event.key !== 'Escape') return;
              event.stopPropagation();
              handleEscape();
            }}
          >
            <div className="model-hub-usage-tooltip-head">
              <span className="model-hub-usage-tooltip-range">
                <span aria-hidden="true">{activeDetails.heading.range}</span>
                {activeDetails.heading.zone && <small aria-hidden="true">{activeDetails.heading.zone}</small>}
                <span className="sr-only">{activeDetails.accessibleRange}</span>
              </span>
              <div className="model-hub-usage-tooltip-actions">
                {pinnedKey !== null && <span>{t('settings.models.usage.chart.pinned')}</span>}
                <button
                  type="button"
                  ref={pinButtonRef}
                  className="model-hub-usage-pin"
                  aria-label={pinLabel as string}
                  aria-pressed={pinnedKey !== null}
                  title={pinLabel as string}
                  onClick={() => onPin(pinnedKey !== null ? null : activeDetails.bucket.key)}
                >
                  {pinnedKey !== null ? <PinOff aria-hidden className="size-3.5" /> : <Pin aria-hidden className="size-3.5" />}
                </button>
              </div>
            </div>
            <div className="model-hub-usage-tooltip-total">
              <strong>{activeDetails.activeValue === null
                ? blankLabel
                : activeDetails.unpricedBucket
                  ? noPriceLabel
                  : atLeast(format(activeDetails.activeValue), activeDetails.floorBucket)}</strong>
              <span>{metricLabel(metric, t)}</span>
            </div>
            <div className="model-hub-usage-tooltip-lines">
              {visibleSeries.map((item) => (
                <div key={item.key}>
                  <span><i style={{ background: seriesColor(item) }} />{labels.get(item.key) ?? item.label}</span>
                  <b>{item.values[activeIndex as number] === null
                    ? blankLabel
                    : item.unpriced[activeIndex as number]
                      ? noPriceLabel
                      : atLeast(format(item.values[activeIndex as number] ?? 0), item.floors[activeIndex as number])}</b>
                </div>
              ))}
            </div>
            <div className="model-hub-usage-tooltip-foot">
              <span>
                {activeDetails.bucket.history_complete || activeDetails.hasModelRows ? count(activeDetails.bucketTotals.requests) : blankLabel}
                {' '}
                {t('settings.models.usage.requests.unit')}
              </span>
              {activeDetails.currentPartialHour && <span>{t('settings.models.usage.chart.currentPartial')}</span>}
              <span>{activeDetails.bucket.history_complete ? t('settings.models.usage.chart.complete') : t('settings.models.usage.chart.partial')}</span>
            </div>
          </div>
        )}
      </div>
      <div className="model-hub-usage-chart-foot">
        <span>{t('settings.models.usage.chart.points', { count: report.buckets.length, granularity: t(`settings.models.usage.granularity.${report.granularity}`) })}</span>
        {metric === 'cost' && <span className="model-hub-usage-cost-note">{t('settings.models.usage.cost.notBilled')}</span>}
        <span>{hidden.length > 0 ? t('settings.models.usage.chart.legendOnly') : t('settings.models.usage.chart.interaction')}</span>
      </div>
    </div>
  );
});

function buildTableRows(
  report: UsageReport,
  modelRows: readonly UsageBucketRow[],
  group: 'model' | 'source',
  text: UsageText,
  t: UsageTranslate,
): UsageTableRowData[] {
  const identities = usageIdentities(report, group, text);
  const grouped = new Map<string, UsageBucketRow[]>();
  for (let i = 0; i < modelRows.length; i += 1) {
    const row = modelRows[i];
    const key = identities.keyOf(row);
    const list = grouped.get(key);
    if (list) list.push(row);
    else grouped.set(key, [row]);
  }
  const removedHint = t('settings.models.usage.removedSourcesHint');
  const removedModel = t('settings.models.usage.removedModel');
  return identities.of(modelRows).map((identity) => ({
    key: identity.key,
    label: identity.label,
    detail: identity.removed
      ? removedHint
      : identity.unlisted
        ? `${identity.sourceLabel} · ${removedModel}`
        : identity.sourceLabel,
    removed: identity.removed,
    counters: aggregateCounters(grouped.get(identity.key) ?? []),
  }));
}

export const UsageTab: React.FC<{
  usage: RegionRead<UsageReport>;
  windowKey: UsageWindowKey;
  onWindowChange: (window: UsageWindowKey) => void;
  onRetry?: () => void | Promise<void>;
}> = React.memo(function UsageTab({ usage: usageRead, windowKey, onWindowChange, onRetry }) {
  const { t, i18n } = useUsageTranslation();
  const count = useCount();
  const usageTextValue = useUsageText(t);
  const report = foldRegionRead<UsageReport, UsageReport | null>(usageRead, {
    loading: () => null,
    ready: (data) => data,
    unread: () => null,
    degraded: (staleData) => staleData,
  });
  const [sourceIds, setSourceIds] = React.useState<string[]>([]);
  const [modelKeys, setModelKeys] = React.useState<string[]>([]);
  const [metric, setMetric] = React.useState<UsageMetric>('tokens');
  const format = useMetricFormat(metric);
  const [group, setGroup] = React.useState<UsageGroup>('type');
  const [tableGroup, setTableGroup] = React.useState<'model' | 'source'>('model');
  const [sortAscending, setSortAscending] = React.useState(false);
  const [pinnedKey, setPinnedKey] = React.useState<string | null>(null);
  const exportAttempt = React.useRef<AbortController | null>(null);
  const [exportError, setExportError] = React.useState<'too_large' | 'failed' | null>(null);
  React.useEffect(() => () => exportAttempt.current?.abort(), []);

  // What the filters show selected: this report's own options, never a key it no longer offers.
  const selection = React.useMemo(
    () => (report === null ? { sourceIds, modelKeys } : foldUsageSelection(report, { sourceIds, modelKeys })),
    [report, sourceIds, modelKeys],
  );
  const scopeKey = React.useMemo(
    () => JSON.stringify([windowKey, selection.sourceIds, selection.modelKeys, metric, group]),
    [windowKey, selection.sourceIds, selection.modelKeys, metric, group],
  );

  const bucketByKey = React.useMemo(
    () => new Map((report?.buckets ?? EMPTY_BUCKETS).map((bucket) => [bucket.key, bucket])),
    [report],
  );

  React.useEffect(() => {
    setSourceIds((current) => (current.length === 0 ? current : []));
    setModelKeys((current) => (current.length === 0 ? current : []));
    setPinnedKey((current) => (current === null ? current : null));
  }, [windowKey]);

  React.useEffect(() => {
    setPinnedKey((current) => (current === null ? current : null));
  }, [scopeKey]);

  React.useEffect(() => {
    if (report !== null && metric === 'cost' && !reportIsPriced(report)) setMetric('tokens');
  }, [report, metric]);

  React.useEffect(() => {
    if (report !== null && pinnedKey !== null && !bucketByKey.has(pinnedKey)) {
      setPinnedKey(null);
    }
  }, [bucketByKey, pinnedKey, report]);

  // The kept selection is the reconciled one, so a key this report dropped
  // cannot come back unseen once a later report offers it again.
  React.useEffect(() => {
    const same = (left: readonly string[], right: readonly string[]) =>
      left.length === right.length && left.every((key, index) => key === right[index]);
    if (!same(selection.sourceIds, sourceIds)) setSourceIds([...selection.sourceIds]);
    if (!same(selection.modelKeys, modelKeys)) setModelKeys([...selection.modelKeys]);
  }, [selection, sourceIds, modelKeys]);

  const allRows = React.useMemo(
    () => (report ? filteredRows(report, EMPTY_FILTER) : EMPTY_USAGE_ROWS),
    [report],
  );

  // A Source that metered nothing in this window still offers itself.
  const sourceOptions = React.useMemo<FilterOption[]>(() => {
    if (!report) return EMPTY_FILTER_OPTIONS;
    return usageIdentities(report, 'source', usageTextValue)
      .of([...allRows, ...[...report.sources, ...report.services].map((source) => ({ ...EMPTY_COUNTERS, source_id: source.source_id, model_id: '' }))])
      .map((identity) => ({ key: identity.key, label: identity.label }));
  }, [allRows, report, usageTextValue]);

  const modelOptions = React.useMemo<FilterOption[]>(() => {
    if (!report) return EMPTY_FILTER_OPTIONS;
    const removedModel = t('settings.models.usage.removedModel');
    return usageIdentities(report, 'model', usageTextValue)
      .of(allRows.filter(isModelRow))
      .map((identity) => ({
        key: identity.key,
        label: identity.label,
        detail: identity.unlisted ? removedModel : undefined,
      }));
  }, [allRows, report, t, usageTextValue]);

  const filter = React.useMemo<UsageFilter>(
    () => (report ? resolveUsageFilter(report, selection) : EMPTY_FILTER),
    [report, selection],
  );
  const scopedRows = React.useMemo(
    () => (report ? filteredRows(report, filter) : EMPTY_USAGE_ROWS),
    [filter, report],
  );
  const unpriced = React.useMemo(
    () => (report ? unpricedServices(report) : EMPTY_UNPRICED),
    [report],
  );
  // Every figure counts model calls; only the cost also counts search requests.
  const totals = React.useMemo(
    () => (report ? aggregateCounters(scopedRows, unpriced) : EMPTY_COUNTERS),
    [report, scopedRows, unpriced],
  );
  const partialHistory = React.useMemo(
    () => (report ? reportHasPartialHistory(report, filter) : false),
    [filter, report],
  );
  const hasUnknownTokens = React.useMemo(
    () => (report ? reportHasUnknownTokens(report, filter) : false),
    [filter, report],
  );
  const reportEmpty = React.useMemo(
    () => (report ? usageIsEmpty(report) : false),
    [report],
  );
  const scopedHasModelRow = React.useMemo(
    () => scopedRows.some(isModelRow),
    [scopedRows],
  );
  const reportHasServices = React.useMemo(
    () => allRows.some(isServiceRow),
    [allRows],
  );

  const pinnedBucket = pinnedKey === null ? null : (bucketByKey.get(pinnedKey) ?? null);
  const activePinnedKey = pinnedBucket?.key ?? null;

  const tableScope = React.useMemo(() => {
    if (!report) return EMPTY_USAGE_ROWS;
    if (pinnedBucket !== null) return filterBucketRows(pinnedBucket, filter);
    return scopedRows;
  }, [filter, pinnedBucket, report, scopedRows]);

  const tableModelRows = React.useMemo(
    () => tableScope.filter(isModelRow),
    [tableScope],
  );
  const tableServiceRows = React.useMemo(
    () => tableScope.filter(isServiceRow),
    [tableScope],
  );
  const rows = React.useMemo(
    () => (report ? buildTableRows(report, tableModelRows, tableGroup, usageTextValue, t) : EMPTY_TABLE_ROWS),
    [report, t, tableGroup, tableModelRows, usageTextValue],
  );
  const sortedRows = React.useMemo(() => {
    if (rows.length <= 1) return rows;
    const direction = sortAscending ? -1 : 1;
    return [...rows].sort((left, right) => {
      const removedDiff = Number(left.removed) - Number(right.removed);
      if (removedDiff !== 0) return removedDiff;
      const leftValue = usageMetricValue(left.counters, metric) ?? -1;
      const rightValue = usageMetricValue(right.counters, metric) ?? -1;
      return (rightValue - leftValue) * direction;
    });
  }, [metric, rows, sortAscending]);

  const tableTotal = React.useMemo(
    () => (report ? aggregateCounters(tableModelRows) : EMPTY_COUNTERS),
    [report, tableModelRows],
  );
  const serviceRows = React.useMemo(() => {
    if (!report || !reportHasServices) return EMPTY_SERVICE_ROWS;
    const removedHint = t('settings.models.usage.removedSourcesHint');
    const webFetchName = t('settings.models.tools.tool.web_fetch.name');
    return serviceUsageRows(report, filter, activePinnedKey, usageTextValue).map((row) => ({
      ...row,
      detail: `${row.removed ? removedHint : row.service}${row.tool === 'web_fetch' ? ` · ${webFetchName}` : ''}`,
    }));
  }, [activePinnedKey, filter, report, reportHasServices, t, usageTextValue]);
  const serviceTotal = React.useMemo(
    () => (report && reportHasServices ? aggregateServiceRows(tableServiceRows, unpriced) : EMPTY_SERVICE_TOTALS),
    [report, reportHasServices, tableServiceRows, unpriced],
  );

  const handleClearPin = React.useCallback(() => setPinnedKey(null), []);
  const handleToggleSort = React.useCallback(() => setSortAscending((value) => !value), []);
  const handleResetFiltersOnly = React.useCallback(() => {
    setSourceIds([]);
    setModelKeys([]);
  }, []);
  const handleResetAllFilters = React.useCallback(() => {
    setSourceIds([]);
    setModelKeys([]);
    setMetric('tokens');
    setGroup('type');
  }, []);

  const exportCsv = React.useCallback(() => {
    if (!report || exportAttempt.current) return;
    const csv = buildUsageCsv(report, filter, activePinnedKey, {
      bucketKey: t('settings.models.usage.csv.bucketKey') as string,
      startAt: t('settings.models.usage.csv.startAt') as string,
      endAt: t('settings.models.usage.csv.endAt') as string,
      historyComplete: t('settings.models.usage.csv.historyComplete') as string,
      sourceId: t('settings.models.usage.csv.sourceId') as string,
      modelId: t('settings.models.usage.csv.modelId') as string,
      ledgerKey: t('settings.models.usage.csv.ledgerKey') as string,
      sourceLabel: t('settings.models.usage.csv.sourceLabel') as string,
      modelLabel: t('settings.models.usage.csv.modelLabel') as string,
      requests: t('settings.models.usage.table.requests') as string,
      tokenReports: t('settings.models.usage.csv.tokenReports') as string,
      inputTokens: t('settings.models.usage.csv.inputTokens') as string,
      nonCachedInputTokens: t('settings.models.usage.csv.nonCachedInputTokens') as string,
      cachedInputTokens: t('settings.models.usage.csv.cachedInputTokens') as string,
      outputTokens: t('settings.models.usage.csv.outputTokens') as string,
      totalTokens: t('settings.models.usage.csv.totalTokens') as string,
    }, t('settings.models.usage.unknownModel') as string);
    const file = new Blob([`\ufeff${csv}`], { type: 'text/csv;charset=utf-8' });
    const filename = `model-usage-${report.window_key}.csv`;
    const attempt = new AbortController();
    const nativeSave = saveNativeGeneratedDocument(file, filename, attempt.signal);
    if (nativeSave) {
      exportAttempt.current = attempt;
      setExportError(null);
      void nativeSave.then((outcome) => {
        exportAttempt.current = null;
        if (!attempt.signal.aborted && (outcome === 'too_large' || outcome === 'failed')) setExportError(outcome);
      });
      return;
    }
    const url = URL.createObjectURL(file);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    anchor.click();
    window.setTimeout(() => URL.revokeObjectURL(url), 0);
  }, [activePinnedKey, filter, report, t]);

  if (report === null) {
    return (
      <div className="model-hub-usage-analytics">
        <UsageHeading report={null} windowKey={windowKey} onWindowChange={onWindowChange} />
        {regionFailed(usageRead) ? (
          <FailureState onRetry={onRetry} />
        ) : (
          <div className="model-hub-usage-loading" role="status">
            <LoaderCircle className="size-4 animate-spin" />
            {t('common.loading')}
          </div>
        )}
      </div>
    );
  }

  const filteredEmpty = !reportEmpty && scopedRows.length === 0 && !partialHistory;
  const historyOnlyUnknown = partialHistory && !scopedHasModelRow;
  const costOnlyUnknown = partialHistory && scopedRows.length === 0;
  const priced = reportIsPriced(report);
  const blank = t('settings.models.usage.blank') as string;
  const noPrice = noPriceText(report, t);
  const tableSubtitle = activePinnedKey === null
    ? t('settings.models.usage.table.range')
    : t('settings.models.usage.table.bucket', { bucket: formatBucketLabel(pinnedBucket!, i18n.language) });

  return (
    <div className="model-hub-usage-analytics">
      <UsageHeading report={report} windowKey={windowKey} onWindowChange={onWindowChange} />
      {regionFailed(usageRead) && <FailureState onRetry={onRetry} />}
      <div className="model-hub-usage-filter-bar">
        <Filter aria-hidden className="size-3.5 text-muted" />
        <MultiFilter
          label={t('settings.models.usage.filters.source') as string}
          allLabel={t('settings.models.usage.filters.allSources') as string}
          searchLabel={t('settings.models.usage.filters.searchSources') as string}
          icon={SOURCE_FILTER_ICON}
          options={sourceOptions}
          selected={selection.sourceIds}
          onChange={setSourceIds}
        />
        <MultiFilter
          label={t('settings.models.usage.filters.model') as string}
          allLabel={t('settings.models.usage.filters.allModels') as string}
          searchLabel={t('settings.models.usage.filters.searchModels') as string}
          icon={MODEL_FILTER_ICON}
          options={modelOptions}
          selected={selection.modelKeys}
          onChange={setModelKeys}
        />
        <div className="model-hub-usage-select">
          <Zap aria-hidden className="size-3.5" />
          <select
            aria-label={t('settings.models.usage.metric.label') as string}
            value={metric}
            onChange={(event) => {
              const next = event.target.value as UsageMetric;
              setMetric(next);
              if (unsplitMetric(next) && group === 'type') setGroup('total');
            }}
          >
            {metricKeysFor(report).map((key) => <option value={key} key={key}>{metricLabel(key, t)}</option>)}
          </select>
          <ChevronDown aria-hidden className="size-3" />
        </div>
        {(selection.sourceIds.length > 0 || selection.modelKeys.length > 0 || metric !== 'tokens') && (
          <Button
            type="button"
            variant="ghost"
            size="sm"
            className="model-hub-usage-reset"
            onClick={handleResetAllFilters}
          >
            <X aria-hidden className="size-3" />
            {t('settings.models.usage.filters.reset')}
          </Button>
        )}
        <span className="model-hub-usage-filter-context">
          {selection.sourceIds.length > 0 ? t('settings.models.usage.filters.sourceCount', { count: selection.sourceIds.length }) : t('settings.models.usage.filters.allSources')}
          <span>·</span>
          {selection.modelKeys.length > 0 ? t('settings.models.usage.filters.modelCount', { count: selection.modelKeys.length }) : t('settings.models.usage.filters.allModels')}
        </span>
      </div>

      {reportEmpty ? (
        <EmptyState kind="report" />
      ) : filteredEmpty ? (
        <EmptyState kind="filter" onReset={handleResetFiltersOnly} />
      ) : (
        <>
          <UsageStatGrid
            totals={totals}
            priced={priced}
            historyOnlyUnknown={historyOnlyUnknown}
            costOnlyUnknown={costOnlyUnknown}
            pricingPending={Boolean(report.pricing?.pending)}
            priceTableDate={report.pricing?.price_table_date}
            noPrice={noPrice}
            blank={blank}
            language={i18n.language}
            count={count}
          />
          {(partialHistory || hasUnknownTokens) && (
            <div className="model-hub-usage-notice" role="status">
              <CircleHelp aria-hidden className="size-3.5 shrink-0" />
              <span>
                {partialHistory && t(report.granularity === 'hour'
                  ? 'settings.models.usage.historicalHourly'
                  : 'settings.models.usage.partialHistory')}
                {partialHistory && hasUnknownTokens && ' '}
                {hasUnknownTokens && t('settings.models.usage.unknownTokens')}
              </span>
            </div>
          )}
          <section className="model-hub-usage-card" aria-labelledby="model-hub-usage-chart-title">
            <div className="model-hub-usage-card-header">
              <div>
                <h3 id="model-hub-usage-chart-title">{t('settings.models.usage.chart.title')} <span>{t(`settings.models.usage.granularity.${report.granularity}`)}</span></h3>
                <p>{t('settings.models.usage.chart.subtitle')}</p>
              </div>
              <div className="model-hub-usage-group-control">
                <span>{t('settings.models.usage.group.label')}</span>
                <div role="group" aria-label={t('settings.models.usage.group.label') as string}>
                  {groupKeys.map((key) => (
                    <button
                      type="button"
                      key={key}
                      aria-pressed={group === key}
                      disabled={key === 'type' && unsplitMetric(metric)}
                      className={cn(group === key && 'is-selected')}
                      onClick={() => setGroup(key)}
                    >
                      {t(`settings.models.usage.group.${key}`)}
                    </button>
                  ))}
                </div>
              </div>
            </div>
            <UsageChart
              report={report}
              filter={filter}
              metric={metric}
              group={group}
              pinnedKey={activePinnedKey}
              scopeKey={scopeKey}
              unpriced={unpriced}
              usageTextValue={usageTextValue}
              onPin={setPinnedKey}
            />
          </section>
          <UsageModelBreakdownSection
            sortedRows={sortedRows}
            tableTotal={tableTotal}
            metric={metric}
            tableGroup={tableGroup}
            sortAscending={sortAscending}
            activePinnedKey={activePinnedKey}
            subtitle={tableSubtitle}
            noPrice={noPrice}
            blank={blank}
            language={i18n.language}
            count={count}
            format={format}
            onClearPin={handleClearPin}
            onTableGroupChange={setTableGroup}
            onToggleSort={handleToggleSort}
            onExportCsv={exportCsv}
            exportError={exportError && t(exportError === 'too_large'
              ? 'apps.fileBrowser.errors.too_large' : 'apps.fileBrowser.errors.saveFailed')}
          />
          {reportHasServices && (
            <UsageServiceBreakdownSection
              serviceRows={serviceRows}
              serviceTotal={serviceTotal}
              priced={priced}
              subtitle={tableSubtitle}
              noPrice={noPrice}
              blank={blank}
              servicePriceDate={report.pricing?.service_price_date}
              language={i18n.language}
              count={count}
            />
          )}
        </>
      )}
    </div>
  );
});

const UsageHeading = React.memo(function UsageHeading({
  report,
  windowKey,
  onWindowChange,
}: {
  report: UsageReport | null;
  windowKey: UsageWindowKey;
  onWindowChange: (window: UsageWindowKey) => void;
}) {
  const { t, i18n } = useUsageTranslation();
  const options = React.useMemo(
    () => USAGE_WINDOW_OPTIONS.map((key) => ({ id: key, label: t(`settings.models.usage.window.${key}`) as string })),
    [t],
  );
  const rangeSubtitle = React.useMemo(
    () => (report
      ? formatBucketRange({ start_at: report.from_at, end_at: report.to_at, key: report.from_at, history_complete: true, rows: [] }, i18n.language, true)
      : t('settings.models.usage.detail')),
    [i18n.language, report, t],
  );

  return (
    <div className="model-hub-usage-heading">
      <div>
        <h2>{t('settings.models.usage.title')}</h2>
        <p>{rangeSubtitle}</p>
      </div>
      <SegmentedRadio
        value={windowKey}
        onChange={onWindowChange}
        options={options}
        ariaLabel={t('settings.models.usage.window.label') as string}
        className="model-hub-usage-window"
      />
    </div>
  );
});

const FailureState = React.memo(function FailureState({ onRetry }: { onRetry?: () => void | Promise<void> }) {
  const { t } = useUsageTranslation();
  return (
    <div className="model-hub-usage-failure" role="alert">
      <span>{t('settings.models.usage.failure')}</span>
      <button type="button" onClick={() => void onRetry?.()}>{t('settings.models.usage.retry')}</button>
    </div>
  );
});

const EmptyState = React.memo(function EmptyState({ kind, onReset }: { kind: 'report' | 'filter'; onReset?: () => void }) {
  const { t } = useUsageTranslation();
  return (
    <div className="model-hub-usage-empty-state">
      <Search aria-hidden className="size-7" />
      <h3>{t(`settings.models.usage.empty.${kind}.title`)}</h3>
      <p>{t(`settings.models.usage.empty.${kind}.body`)}</p>
      {onReset && <Button type="button" variant="outline" onClick={onReset}>{t('settings.models.usage.filters.reset')}</Button>}
    </div>
  );
});
