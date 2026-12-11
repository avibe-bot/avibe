// @vitest-environment jsdom
import * as React from 'react';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import en from '../../../i18n/en.json';
import { readyRegion } from './regionRead';
import type { UsageBucket, UsageBucketRow, UsageCounters, UsageReport } from './types';
import * as usageProjection from './usageProjection';

const renderCounts = vi.hoisted(() => ({
  breakdownSection: 0,
  statGrid: 0,
}));

vi.mock('./UsageTabRows', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./UsageTabRows')>();
  const ActualBreakdown = actual.UsageModelBreakdownSection;
  const ActualStatGrid = actual.UsageStatGrid;
  return {
    ...actual,
    UsageModelBreakdownSection: React.memo(function InstrumentedBreakdown(props: React.ComponentProps<typeof ActualBreakdown>) {
      renderCounts.breakdownSection += 1;
      return React.createElement(ActualBreakdown, props);
    }),
    UsageStatGrid: React.memo(function InstrumentedUsageStatGrid(props: React.ComponentProps<typeof ActualStatGrid>) {
      renderCounts.statGrid += 1;
      return React.createElement(ActualStatGrid, props);
    }),
  };
});

import { UsageTab } from './UsageTab';

const i18n = createInstance();
void i18n.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

function buildLargeReport(bucketCount: number, modelCount: number): UsageReport {
  const sources = Array.from({ length: 4 }, (_, s) => ({
    source_id: `src-${s}`,
    label: `Provider ${s + 1}`,
    last_metered_at: '2026-10-30T12:00:00Z',
    requests: bucketCount * (modelCount / 4),
    token_reports: bucketCount * (modelCount / 4),
    input_tokens: 10000,
    cached_input_tokens: 2000,
    output_tokens: 4000,
    models: Array.from({ length: modelCount / 4 }, (__, m) => ({
      model_id: `model-${s}-${m}`,
      label: `Model ${s}-${m}`,
      requests: bucketCount,
      token_reports: bucketCount,
      input_tokens: 1000,
      cached_input_tokens: 200,
      output_tokens: 400,
    })),
  }));

  const buckets: UsageBucket[] = Array.from({ length: bucketCount }, (_, dayIndex) => {
    const day = new Date(Date.UTC(2026, 8, 1 + dayIndex));
    const nextDay = new Date(Date.UTC(2026, 8, 2 + dayIndex));
    const key = day.toISOString().slice(0, 10);
    const rows: UsageBucketRow[] = [];
    for (let s = 0; s < 4; s += 1) {
      for (let m = 0; m < modelCount / 4; m += 1) {
        const counters: UsageCounters = {
          requests: 2 + ((dayIndex + m) % 5),
          token_reports: 2 + ((dayIndex + m) % 5),
          input_tokens: 500 + dayIndex * 10 + m * 3,
          cached_input_tokens: 100 + m,
          output_tokens: 200 + dayIndex * 4,
        };
        rows.push({
          ...counters,
          source_id: `src-${s}`,
          model_id: `model-${s}-${m}`,
        });
      }
    }
    return {
      key,
      start_at: `${key}T00:00:00Z`,
      end_at: `${nextDay.toISOString().slice(0, 10)}T00:00:00Z`,
      history_complete: true,
      rows,
    };
  });

  return {
    window_days: bucketCount,
    from_day: buckets[0].key,
    to_day: buckets[buckets.length - 1].key,
    totals: {
      requests: bucketCount * modelCount * 3,
      token_reports: bucketCount * modelCount * 3,
      input_tokens: bucketCount * modelCount * 600,
      cached_input_tokens: bucketCount * modelCount * 110,
      output_tokens: bucketCount * modelCount * 240,
    },
    sources,
    services: [],
    days: [],
    window_key: '60d',
    granularity: 'day',
    from_at: buckets[0].start_at,
    to_at: buckets[buckets.length - 1].end_at,
    buckets,
  };
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  renderCounts.breakdownSection = 0;
  renderCounts.statGrid = 0;
});

describe('UsageTab render & computation performance', () => {
  it('skips table breakdown and stat-grid re-renders and avoids re-aggregating when switching chart grouping', () => {
    const largeReport = buildLargeReport(60, 40);
    const aggSpy = vi.spyOn(usageProjection, 'aggregateCounters');
    const filterSpy = vi.spyOn(usageProjection, 'filteredRows');

    render(
      <I18nextProvider i18n={i18n}>
        <UsageTab usage={readyRegion(largeReport)} windowKey="60d" onWindowChange={() => {}} />
      </I18nextProvider>,
    );

    expect(renderCounts.breakdownSection).toBe(1);
    expect(renderCounts.statGrid).toBe(1);

    renderCounts.breakdownSection = 0;
    renderCounts.statGrid = 0;
    aggSpy.mockClear();
    filterSpy.mockClear();

    const groupControl = screen.getByRole('group', { name: en.settings.models.usage.group.label });
    fireEvent.click(within(groupControl).getByRole('button', { name: en.settings.models.usage.group.model }));
    fireEvent.click(within(groupControl).getByRole('button', { name: en.settings.models.usage.group.source }));
    fireEvent.click(within(groupControl).getByRole('button', { name: en.settings.models.usage.group.total }));

    // Before optimization: 3 chart-group clicks × 40 model rows = 120 row renders + 3 full re-aggregations.
    // After optimization: breakdown section (all 40 rows), stat grid, and filtered row aggregations are completely skipped.
    expect(renderCounts.breakdownSection).toBe(0);
    expect(renderCounts.statGrid).toBe(0);
    expect(aggSpy).toHaveBeenCalledTimes(0);
    expect(filterSpy).toHaveBeenCalledTimes(0);
  });

  it('skips chart series recomputation and stat-grid re-renders when sorting or switching table grouping', () => {
    const largeReport = buildLargeReport(60, 40);
    const seriesSpy = vi.spyOn(usageProjection, 'seriesFor');

    render(
      <I18nextProvider i18n={i18n}>
        <UsageTab usage={readyRegion(largeReport)} windowKey="60d" onWindowChange={() => {}} />
      </I18nextProvider>,
    );

    expect(seriesSpy).toHaveBeenCalledTimes(1);
    seriesSpy.mockClear();
    renderCounts.statGrid = 0;

    const tableGroup = screen.getByRole('group', { name: en.settings.models.usage.table.group });
    fireEvent.click(within(tableGroup).getByRole('button', { name: en.settings.models.usage.table.bySource }));
    fireEvent.click(within(tableGroup).getByRole('button', { name: en.settings.models.usage.table.byModel }));
    fireEvent.click(screen.getByRole('button', { name: /sort/i }));

    expect(seriesSpy).toHaveBeenCalledTimes(0);
    expect(renderCounts.statGrid).toBe(0);
  });

  it('does not re-format all 60 accessible bucket ranges when hovering across buckets', () => {
    const largeReport = buildLargeReport(60, 20);
    const formatRangeSpy = vi.spyOn(usageProjection, 'formatBucketRange');

    render(
      <I18nextProvider i18n={i18n}>
        <UsageTab usage={readyRegion(largeReport)} windowKey="60d" onWindowChange={() => {}} />
      </I18nextProvider>,
    );

    const accessibleGroup = screen.getByRole('group', { name: en.settings.models.usage.chart.detail });
    const bucketButtons = within(accessibleGroup).getAllByRole('button');
    expect(bucketButtons).toHaveLength(60);

    formatRangeSpy.mockClear();
    renderCounts.breakdownSection = 0;

    for (let i = 0; i < 10; i += 1) {
      fireEvent.pointerEnter(bucketButtons[i]);
    }

    // Before optimization: 10 hovers × (60 × 2 accessible + 1 tooltip) = 1,210 formatBucketRange calls.
    // After optimization: only 1 tooltip accessible range format per hovered bucket (10 calls = 121x fewer).
    expect(formatRangeSpy.mock.calls.length).toBeLessThanOrEqual(10);
    expect(renderCounts.breakdownSection).toBe(0);
  });
});
