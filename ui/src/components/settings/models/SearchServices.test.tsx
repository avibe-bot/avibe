// @vitest-environment jsdom
// Search service UI boundaries: active reads expose the service controls; mixed
// order and Source settings must write only the intended field; the shared add
// dialog must use read membership (not a vendor-name guess) and Source create
// settlement. Released Tools/Source tests only cover model executors.
import * as React from 'react';
import { cleanup, render, screen, within, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { ToastProvider } from '@/context/ToastProvider';
import { AddSearchServiceDialog } from './AddSearchServiceDialog';
import { createSourceCollectionReadAuthority } from './collectionReadAuthority';
import { ApiCallError, modelsApi } from './modelsApi';
import type { SourceMutationSettlement, TrackSourceMutation } from './mutationSettlement';
import { readyRegion } from './regionRead';
import { formatSmallUsd } from './format';
import { builtinSearchSource, keylessEndpoint, keylessExaSource, serviceDefaultEnabled } from './searchServices';
import { ACTIVE_SEARCH, KEYLESS_ACTIVE_SEARCH, SEARCH_SOURCES } from './searchServices.fixtures';
import { SourceDetailPanel } from './SourceDetailPanel';
import { SourcesCard } from './SourcesCard';
import { ToolsTab } from './ToolsTab';
import type { HostedSearchServiceVendor, HostedServiceExecutorCandidate, HostedWebSearchToolStatus, Source, UsageReport } from './types';

const wrap = (element: React.ReactElement, lng = 'en') => <I18nextProvider i18n={i18n.cloneInstance({ lng })}><ToastProvider>{element}</ToastProvider></I18nextProvider>;
const tab = (tool = ACTIVE_SEARCH, save = vi.fn()) => {
  const onSave = save;
  const onOpenService = vi.fn();
  const onRetryService = vi.fn();
  const onAddService = vi.fn();
  const view = render(wrap(<ToolsTab read={readyRegion({ tools: [tool] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={onSave} onClear={vi.fn()} onRetry={vi.fn()} onOpenService={onOpenService} onAddService={onAddService} onRetryService={onRetryService} />));
  return { ...view, onSave, onOpenService, onRetryService, onAddService };
};
// A daily report whose host month (`to_day`) holds one Exa day; the previous month's last day stays out.
const MONTH_REPORT: UsageReport = {
  window_days: 60, from_day: '2026-08-23', to_day: '2026-10-21', window_key: '60d', granularity: 'day',
  from_at: '2026-08-23T00:00:00+08:00', to_at: '2026-10-21T12:00:00+08:00',
  totals: { requests: 0, token_reports: 0, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0 },
  sources: [], services: [], days: [], pricing: { currency: 'USD', price_table_date: '2026-10-19', service_price_date: '2026-10-19' },
  buckets: ['2026-09-30', '2026-10-05'].map((key) => ({
    key, start_at: `${key}T00:00:00+08:00`, end_at: `${key}T23:59:59+08:00`, history_complete: true,
    rows: [{
      kind: 'service', source_id: 'src_exa000001', service_id: 'exa/search', requests: 3, billable_requests: 2, uncertain_requests: 1,
      reported_requests: 2, reported_usd: 0.0135, api_cost_usd: 0.014, api_cost_lower_bound: true,
    }],
  })),
};
const detail = (source: Source, tool = ACTIVE_SEARCH, serviceView = true, report = MONTH_REPORT) => {
  const onSaveSearch = vi.fn();
  const onRetryService = vi.fn();
  const onOpenUsage = vi.fn();
  const readUsage = vi.spyOn(modelsApi, 'getUsageSummary').mockResolvedValue(report);
  const settle: SourceMutationSettlement = {
    source: vi.fn().mockResolvedValue(null), gone: vi.fn().mockResolvedValue(null), unread: vi.fn().mockResolvedValue(null), release: vi.fn(),
    readInventory: vi.fn().mockResolvedValue({ snapshot: 1, sources: [source] }),
  };
  const trackMutation: TrackSourceMutation = (work) => work(source, settle);
  const view = render(wrap(<SourceDetailPanel source={source} hostedTools={readyRegion({ tools: [tool] })} onSaveSearch={onSaveSearch} onRetryService={onRetryService} serviceView={serviceView} onManageSource={vi.fn()} onOpenUsage={onOpenUsage} trackMutation={trackMutation} onReauth={vi.fn()} onMutationCommitted={async (commit) => { await commit.settle(); }} />));
  return { ...view, onSaveSearch, onRetryService, onOpenUsage, readUsage, settle };
};
const addDialog = (tool = ACTIVE_SEARCH, lng = 'en') => {
  const onAdded = vi.fn();
  const onOpenSource = vi.fn();
  const onViewOrder = vi.fn();
  const onEnableService = vi.fn();
  render(wrap(<AddSearchServiceDialog onEnableService={onEnableService} tool={tool} pending={false} sourceReads={createSourceCollectionReadAuthority(modelsApi)} onClose={vi.fn()} onAdded={onAdded} onOpenSource={onOpenSource} onViewOrder={onViewOrder} />, lng));
  return { onAdded, onOpenSource, onViewOrder, onEnableService };
};
const newVendors = (): HostedWebSearchToolStatus => ({
  ...ACTIVE_SEARCH, services: {}, executor_candidates: [],
  service_vendors: ACTIVE_SEARCH.service_vendors!.map((vendor) => ({ ...vendor, source_ids: [] })),
});

// Local noon keeps the displayed cooldown on December 1 in every time zone.
const COOLDOWN_UNTIL = new Date(2026, 11, 1, 12).toISOString();

afterEach(() => { cleanup(); vi.useRealTimers(); vi.restoreAllMocks(); localStorage.clear(); });

describe('search service activation and mixed order', () => {
  it.each(['en', 'zh'])('exposes service order, native preference and add entry points on the active read in %s', async (lng) => {
    const locale = i18n.cloneInstance({ lng });
    const view = render(wrap(<>
      <ToolsTab read={readyRegion({ tools: [ACTIVE_SEARCH] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={vi.fn()} onClear={vi.fn()} onRetry={vi.fn()} />
      <SourcesCard read={readyRegion(SEARCH_SOURCES)} onRetry={vi.fn()} onOpenSource={vi.fn()} onAddApiKey={vi.fn()} onAddSubscription={vi.fn()} searchTool={ACTIVE_SEARCH} />
    </>, lng));
    expect(screen.getByText(locale.t('settings.models.searchServices.subtitle'))).toBeTruthy();
    expect(screen.getAllByRole('switch')).toHaveLength(2 + ACTIVE_SEARCH.executor_candidates.filter((candidate) => candidate.kind === 'service').length);
    expect(screen.getByRole('heading', { name: locale.t('settings.models.searchServices.order') })).toBeTruthy();
    // Sources adds models only: search services are added from the Tools tab.
    expect(screen.getByRole('button', { name: locale.t('settings.models.upstream.addApiKey') })).toBeTruthy();
    expect(screen.queryByRole('button', { name: lng === 'zh' ? '添加供应商' : 'Add provider' })).toBeNull();
    expect(screen.getByRole('button', { name: locale.t('settings.models.searchServices.add') })).toBeTruthy();
    await userEvent.click(screen.getByRole('button', { name: new RegExp(`^${locale.t('settings.models.tools.advanced.label')}`) }));
    expect(screen.getAllByRole('list', { name: locale.t('settings.models.searchServices.order') })).toHaveLength(1);
    expect(view.container.querySelectorAll('[data-executor]')).toHaveLength(4);
  });

  it('shows mixed rows above Advanced, disables opted-out reordering, and saves preference/order independently', async () => {
    const { onSave, onOpenService, onAddService } = tab({ ...ACTIVE_SEARCH, executor_order: ['src_tavily001', 'src_exa000001', 'src_claude001'] });
    const order = screen.getByRole('list', { name: 'Search order' });
    const rows = within(order).getAllByRole('listitem');
    expect(rows.map((row) => row.getAttribute('data-executor'))).toEqual(['src_tavily001', 'src_exa000001', 'src_claude001', 'src_deepseek1']);
    expect(rows[0].textContent).toContain('skipped');
    expect(rows[0].textContent).toContain('$8.00 / 1k searches');
    expect(rows[1].textContent).toContain('Saved');
    expect(rows[2].textContent).toContain('Model executor');
    expect(rows[2].textContent).toContain('OK · 10-19');
    expect(rows[3].textContent).toContain('Not used for search');
    expect((within(rows[3]).getByRole('button', { name: 'Move DeepSeek up' }) as HTMLButtonElement).disabled).toBe(true);
    expect((within(rows[2]).getByRole('button', { name: 'Move Anthropic API key down' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull();
    await userEvent.click(screen.getByRole('switch', { name: "Prefer the model's own search" }));
    await userEvent.click(screen.getByRole('button', { name: 'Move Exa up' }));
    await userEvent.click(screen.getByRole('button', { name: 'Reset to automatic' }));
    expect(onSave.mock.calls).toEqual([
      ['web_search', { prefer_native: false }],
      ['web_search', { executor_order: ['src_exa000001', 'src_tavily001', 'src_claude001'] }],
      ['web_search', { executor_order: null }],
    ]);
    const opener = screen.getByRole('button', { name: 'Tavily' });
    await userEvent.click(opener);
    expect(onOpenService).toHaveBeenCalledWith('src_tavily001', opener);
    await userEvent.click(screen.getByRole('button', { name: 'Add search service' }));
    expect(onAddService).toHaveBeenCalledOnce();
    await userEvent.click(screen.getByRole('button', { name: /^Advanced/ }));
    expect(screen.getAllByRole('list', { name: 'Search order' })).toHaveLength(1);
    expect(screen.getByRole('heading', { name: 'Status by provider' })).toBeTruthy();
  });

  it.each(['en', 'zh'])('keeps the built-in row visible when overall web search is off in %s', (lng) => {
    const tool = { ...KEYLESS_ACTIVE_SEARCH, enabled: false };
    render(wrap(<ToolsTab read={readyRegion({ tools: [tool] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={vi.fn()} onClear={vi.fn()} onRetry={vi.fn()} />, lng));
    const row = document.querySelector('[data-executor="src_exakeyless"]') as HTMLElement;
    expect(row).toBeTruthy();
    expect(within(row).getByRole('switch', { name: i18n.cloneInstance({ lng }).t('settings.models.searchServices.use') as string })).toBeTruthy();
  });

  it.each(['en', 'zh'])('renders the built-in keyless Exa row as free and non-addable in %s', async (lng) => {
    const locale = i18n.cloneInstance({ lng });
    render(wrap(<ToolsTab read={readyRegion({ tools: [KEYLESS_ACTIVE_SEARCH] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={vi.fn()} onClear={vi.fn()} onRetry={vi.fn()} />, lng));
    expect(screen.getByText(locale.t('settings.models.searchServices.vendorName.exa-mcp'))).toBeTruthy();
    expect(screen.getByText(locale.t('settings.models.searchServices.keylessResults', { count: 5 }))).toBeTruthy();
    const keylessRow = document.querySelector('[data-executor="src_exakeyless"]') as HTMLElement;
    // The price says free; that it needs no key is its tooltip, not a second pill.
    expect(within(keylessRow).getByText(locale.t('settings.models.searchServices.free')).getAttribute('title')).toBe(locale.t('settings.models.searchServices.noKey'));
    expect(within(keylessRow).queryByText(locale.t('settings.models.searchServices.keylessReady'))).toBeNull();
    // The switch is labelled for assistive tech, with no visible caption beside it.
    expect(within(keylessRow).getByRole('switch', { name: locale.t('settings.models.searchServices.use') })).toBeTruthy();
    expect(within(keylessRow).queryByText(locale.t('settings.models.searchServices.use'))).toBeNull();
    expect(keylessRow.textContent).not.toMatch(/使用供应商|Uses .* key|invalid key|Replace key|密钥无效/i);
    cleanup();
    const { onViewOrder } = addDialog(KEYLESS_ACTIVE_SEARCH, lng);
    expect(screen.getByText(locale.t('settings.models.searchServices.freeTier'))).toBeTruthy();
    expect(screen.queryByRole('button', { name: locale.t('settings.models.searchServices.addVendor', { vendor: locale.t('settings.models.searchServices.vendorName.exa-mcp') }) })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: locale.t('settings.models.searchServices.viewOrder') }));
    expect(onViewOrder).toHaveBeenCalledOnce();
  });

  it.each(['en', 'zh'])('labels a zero price as built in, never as a dated API list price, in %s', (lng) => {
    const locale = i18n.cloneInstance({ lng });
    const listPrice = (date: string) => locale.t('settings.models.searchServices.priceDate', { date }) as string;
    render(wrap(<ToolsTab read={readyRegion({ tools: [KEYLESS_ACTIVE_SEARCH] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={vi.fn()} onClear={vi.fn()} onRetry={vi.fn()} />, lng));
    const keylessRow = document.querySelector('[data-executor="src_exakeyless"]') as HTMLElement;
    const keylessPrice = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.source_id === 'src_exakeyless')!.price!;
    const free = within(keylessRow).getByText(locale.t('settings.models.searchServices.free') as string);
    expect(free.getAttribute('title')).not.toContain(listPrice(keylessPrice.as_of));
    expect(within(keylessRow).queryByRole('link')).toBeNull();
    // A paid service's price links its vendor's dated list price.
    const paid = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.kind === 'service' && (row.price?.usd_per_1k ?? 0) > 0)!;
    const paidRow = document.querySelector(`[data-executor="${paid.source_id}"]`) as HTMLElement;
    const link = within(paidRow).getByRole('link', { name: locale.t('settings.models.searchServices.price', { usd: formatSmallUsd(paid.price!.usd_per_1k) }) as string });
    expect(link.getAttribute('title')).toBe(listPrice(paid.price!.as_of));
    cleanup();
    addDialog(KEYLESS_ACTIVE_SEARCH, lng);
    const builtInCard = screen.getByRole('region', { name: locale.t('settings.models.searchServices.vendorName.exa-mcp') as string });
    expect(within(builtInCard).getByText(locale.t('settings.models.searchServices.builtInPrice') as string)).toBeTruthy();
    expect(builtInCard.textContent).not.toContain(listPrice(keylessPrice.as_of));
  });

  it('saves the built-in keyless Exa row switch without opening credential actions', async () => {
    const onSave = vi.fn();
    tab(KEYLESS_ACTIVE_SEARCH, onSave);
    await userEvent.click(within(document.querySelector('[data-executor="src_exakeyless"]') as HTMLElement).getByRole('switch', { name: 'Use for web search' }));
    expect(onSave).toHaveBeenCalledWith('web_search', { services: { src_exakeyless: { enabled: false } } });
  });

  it('switches a web-search model executor off and on, and a switched-off one ends the order without moves', async () => {
    const model = ACTIVE_SEARCH.executor_candidates.find((row) => row.kind === 'model')!;
    const onSave = vi.fn();
    // A server with the switch (contract v23) sends it on each web-search model executor.
    tab({ ...ACTIVE_SEARCH, executor_candidates: ACTIVE_SEARCH.executor_candidates.map((row) => (row.kind === 'model' ? { ...row, settings: { enabled: true } } : row)) }, onSave);
    const row = () => document.querySelector(`[data-executor="${model.source_id}"]`) as HTMLElement;
    await userEvent.click(within(row()).getByRole('switch', { name: 'Use for web search' }));
    expect(onSave).toHaveBeenCalledWith('web_search', { executors: { [model.source_id]: { enabled: false } } });
    cleanup();

    const off = { ...model, settings: { enabled: false } };
    const save = vi.fn();
    tab({
      ...ACTIVE_SEARCH,
      effective_order: [...ACTIVE_SEARCH.effective_order.filter((id) => id !== model.source_id), model.source_id],
      executor_candidates: [...ACTIVE_SEARCH.executor_candidates.filter((row) => row !== model), off],
    }, save);
    expect(within(row()).getByText('—')).toBeTruthy();
    expect(within(row()).getByText('Not used for search')).toBeTruthy();
    for (const button of within(row()).getAllByRole('button', { name: /^Move / })) expect((button as HTMLButtonElement).disabled).toBe(true);
    await userEvent.click(within(row()).getByRole('switch', { name: 'Use for web search' }));
    expect(save).toHaveBeenCalledWith('web_search', { executors: { [model.source_id]: { enabled: true } } });
  });

  it('shows no switch on a model executor from a server without one', () => {
    tab();
    const model = ACTIVE_SEARCH.executor_candidates.find((row) => row.kind === 'model')!;
    expect(within(document.querySelector(`[data-executor="${model.source_id}"]`) as HTMLElement).queryByRole('switch')).toBeNull();
  });

  it('opens the built-in keyless detail without key or removal actions', () => {
    const candidate = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.source_id === 'src_exakeyless');
    const vendor = KEYLESS_ACTIVE_SEARCH.service_vendors?.find((row) => row.id === 'exa-mcp');
    detail(keylessExaSource(candidate, vendor), KEYLESS_ACTIVE_SEARCH);
    expect(screen.getByText('mcp.exa.ai')).toBeTruthy();
    expect(screen.getByText('Free')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Replace key' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull();
  });

  it('renders known zero keyless usage as free, not a paid zero', async () => {
    const candidate = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.source_id === 'src_exakeyless');
    const vendor = KEYLESS_ACTIVE_SEARCH.service_vendors?.find((row) => row.id === 'exa-mcp');
    detail(keylessExaSource(candidate, vendor), KEYLESS_ACTIVE_SEARCH);
    const line = await screen.findByText('This month');
    expect(line.closest('p')?.textContent).toContain('Free');
    expect(line.closest('p')?.textContent).not.toContain('$0');
  });

  it.each([
    { name: 'known zero after actual requests', usd: 0, lower: false, partial: false, free: true },
    { name: 'paid total', usd: 0.01, lower: false, partial: false, free: false },
    { name: 'unknown price', usd: undefined, lower: false, partial: false, free: false },
    { name: 'zero lower bound', usd: 0, lower: true, partial: false, free: false },
    { name: 'partial history', usd: 0, lower: false, partial: true, free: false },
  ])('keeps keyless monthly cost truthful: $name', async ({ usd, lower, partial, free }) => {
    const candidate = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.source_id === 'src_exakeyless');
    const vendor = KEYLESS_ACTIVE_SEARCH.service_vendors?.find((row) => row.id === 'exa-mcp');
    const report: UsageReport = {
      ...MONTH_REPORT,
      buckets: MONTH_REPORT.buckets.map((bucket) => ({
        ...bucket, history_complete: !partial,
        rows: [{ kind: 'service', source_id: 'src_exakeyless', service_id: 'exa/mcp', requests: 3,
          billable_requests: 0, uncertain_requests: 0, reported_requests: 0,
          ...(usd === undefined ? {} : { api_cost_usd: usd }), api_cost_lower_bound: lower }],
      })),
    };
    detail(keylessExaSource(candidate, vendor), KEYLESS_ACTIVE_SEARCH, true, report);
    const line = (await screen.findByText('This month')).closest('p')?.textContent;
    expect(line?.includes('Free')).toBe(free);
    expect(line).toContain('3');
    if (free) expect(line).not.toMatch(/\$0|included/i);
  });

  it('shows keyless cooldown and retries through the built-in route without credential wording', async () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(2026, 10, 28, 12) });
    const candidate = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row) => row.source_id === 'src_exakeyless')!;
    const tool = { ...KEYLESS_ACTIVE_SEARCH, executor_candidates: KEYLESS_ACTIVE_SEARCH.executor_candidates.map((row) => row.source_id === candidate.source_id ? { ...row, cooldown_until: COOLDOWN_UNTIL } : row) };
    const view = tab(tool);
    const row = document.querySelector('[data-executor="src_exakeyless"]') as HTMLElement;
    expect(row.textContent).toContain('Rate-limited · retry later');
    expect(row.textContent).toMatch(/Paused until 12-01/);
    expect(row.textContent).toContain('5 results · IP rate-limited');
    expect(row.textContent).not.toMatch(/invalid key|replacement key|API key/i);
    await userEvent.click(within(row).getByRole('button', { name: 'Retry now' }));
    expect(view.onRetryService).toHaveBeenCalledWith('src_exakeyless');
  });
  it('keeps keyboard focus on a usable arrow when the last movable row is followed by disabled Sources', async () => {
    const view = tab();
    await userEvent.click(screen.getByRole('button', { name: 'Move Exa down' }));
    const reordered = { ...ACTIVE_SEARCH, executor_candidates: [ACTIVE_SEARCH.executor_candidates[0], ACTIVE_SEARCH.executor_candidates[2], ACTIVE_SEARCH.executor_candidates[1], ACTIVE_SEARCH.executor_candidates[3]] };
    view.rerender(wrap(<ToolsTab read={readyRegion({ tools: [reordered] })} sources={SEARCH_SOURCES} pending={new Set()} onSave={view.onSave} onClear={vi.fn()} onRetry={vi.fn()} />));
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Move Exa up' })));
  });

  it.each([true, false])('explains the native preference %s, and leaves the automatic order to the heading\'s hint', async (prefer_native) => {
    tab({ ...newVendors(), prefer_native });
    expect(screen.getByText(prefer_native ? /When Claude, GPT or Grok/ : /Every model uses the search order below/)).toBeTruthy();
    expect(screen.queryByText(/full page|page content|\$1/)).toBeNull();
    expect(screen.queryByText(/Automatic:/)).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'About the search order' }));
    expect(screen.getByText(/Automatic:/)).toBeTruthy();
  });

  it('opens the API Key form straight from Sources, and renders search Sources without model claims', async () => {
    const onAddApiKey = vi.fn();
    render(wrap(<SourcesCard read={readyRegion(SEARCH_SOURCES)} onRetry={vi.fn()} onOpenSource={vi.fn()} onAddApiKey={onAddApiKey} onAddSubscription={vi.fn()} searchTool={ACTIVE_SEARCH} />));
    const row = screen.getByRole('button', { name: /^Tavily/ });
    expect(row.textContent).toContain('does not provide models');
    expect(row.textContent).toContain('skipped');
    const trigger = screen.getByRole('button', { name: 'Add API key' });
    await userEvent.click(trigger);
    expect(screen.queryByRole('menuitem')).toBeNull();
    expect(onAddApiKey).toHaveBeenCalledWith(trigger);
  });
});

describe('search Source detail', () => {
  it.each([false, true])('edits only the changed service setting with model Source serviceView=%s, preserving its models', async (serviceView) => {
    const { onSaveSearch } = detail(SEARCH_SOURCES[3], ACTIVE_SEARCH, serviceView);
    const toggle = screen.getByRole('switch', { name: 'Use for web search' });
    expect(toggle.getAttribute('aria-checked')).toBe('false');
    await userEvent.click(toggle);
    await userEvent.selectOptions(screen.getByRole('combobox', { name: 'Results per search' }), '10');
    expect(onSaveSearch.mock.calls).toEqual([
      [{ services: { src_deepseek1: { enabled: true } } }],
      [{ services: { src_deepseek1: { results: 10 } } }],
    ]);
    if (serviceView) {
      expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Manage DeepSeek' })).toBeNull();
      await userEvent.click(screen.getByRole('button', { name: 'Manage provider key' }));
      expect(screen.getByRole('dialog', { name: 'Replace the API key for “DeepSeek”' })).toBeTruthy();
    } else expect(screen.getByText('deepseek-chat')).toBeTruthy();
    expect(SEARCH_SOURCES[3].models.map((model) => model.id)).toEqual(['deepseek-chat']);
  });

  it('offers key replacement and removal, never model controls, for an active tool-only detail', async () => {
    detail(SEARCH_SOURCES[0]);
    expect(screen.getByText('Search service · does not provide models')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /Refetch|Test|Add model|Re-enable/ })).toBeNull();
    expect(screen.queryByText(/page content|full page/i)).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Replace key' }));
    expect(screen.getByRole('dialog', { name: 'Replace the API key for “Tavily”' })).toBeTruthy();
    await userEvent.click(within(screen.getByRole('dialog')).getAllByRole('button', { name: 'Cancel' }).at(-1)!);
    const remove = vi.spyOn(modelsApi, 'deleteSource').mockResolvedValue({ removed_hops: [], interrupted: [] });
    await userEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await userEvent.click(screen.getByRole('button', { name: 'Remove provider' }));
    await waitFor(() => expect(remove).toHaveBeenCalledWith('src_tavily001', undefined));
  });

  it.each([
    ['listed', ACTIVE_SEARCH, true],
    ['unlisted', { ...ACTIVE_SEARCH, executor_candidates: ACTIVE_SEARCH.executor_candidates.filter((row) => row.source_id !== 'src_exa000001') }, false],
  ] as const)('MH-USAGE-038: reads this month only for a %s search service, apart from the Usage tab', async (_, tool, listed) => {
    const { readUsage, onOpenUsage } = detail(SEARCH_SOURCES[1], tool);
    if (!listed) {
      await waitFor(() => expect(screen.getByRole('heading', { name: 'Exa' })).toBeTruthy());
      expect(readUsage).not.toHaveBeenCalled();
      expect(screen.queryByText('This month')).toBeNull();
      return;
    }
    // Its own daily read, never the tab's window; the vendors' figure stands beside the list estimate.
    expect(readUsage.mock.calls).toEqual([['60d']]);
    const line = (await screen.findByText('This month')).closest('p')!;
    expect(line.textContent).toBe('This month3 requests · API list-price estimate ≥ $0.01 · vendor-reported $0.01View usage');
    await userEvent.click(within(line).getByRole('button', { name: 'View usage' }));
    expect(onOpenUsage).toHaveBeenCalledOnce();
  });

  it.each([null, COOLDOWN_UNTIL])('offers retry exactly when cooldown_until=%s on both row and detail', async (cooldown_until) => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(2026, 10, 28, 12) });
    const candidate: HostedServiceExecutorCandidate = { ...(ACTIVE_SEARCH.executor_candidates[1] as HostedServiceExecutorCandidate), cooldown_until };
    const tool = { ...ACTIVE_SEARCH, executor_candidates: [candidate] };
    const view = tab(tool);
    if (cooldown_until === null) expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull();
    else {
      expect(screen.getByText(/Paused until 12-01/)).toBeTruthy();
      await userEvent.click(screen.getByRole('button', { name: 'Retry now' }));
      expect(view.onRetryService).toHaveBeenCalledWith('src_exa000001');
    }
    view.unmount();
    const panel = detail(SEARCH_SOURCES[1], tool);
    if (cooldown_until === null) expect(screen.queryByRole('button', { name: 'Retry now' })).toBeNull();
    else {
      expect(screen.getByText(/Paused until 12-01/)).toBeTruthy();
      await userEvent.click(screen.getByRole('button', { name: 'Retry now' }));
      expect(panel.onRetryService).toHaveBeenCalledWith('src_exa000001');
    }
  });
});

describe('search service add dialog', () => {
  it.each([false, true])('uses read membership for Added and DeepSeek search enabled=%s', async (enabled) => {
    const tool = { ...ACTIVE_SEARCH, executor_candidates: ACTIVE_SEARCH.executor_candidates.map((row) => row.source_id === 'src_deepseek1' && row.kind === 'service' ? { ...row, settings: { ...row.settings, enabled } } : row) };
    const { onOpenSource } = addDialog(tool);
    expect(within(screen.getByRole('region', { name: 'Tavily' })).getByText('Added')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'DeepSeek' })).getByText(enabled ? 'Already in search order' : 'Added · not used for search')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Add DeepSeek' })).toBeNull();
    await userEvent.click(screen.getByRole('button', { name: 'Manage DeepSeek' }));
    expect(onOpenSource).toHaveBeenCalledWith('src_deepseek1');
  });

  it.each([
    ['tavily', 'pass'], ['tavily', 'balance'], ['tavily', 'limit'], ['tavily', 'unknown'],
    ['tavily', 'invalid'], ['exa', 'no_check'], ['deepseek', 'pass'], ['deepseek', 'balance'], ['deepseek', 'invalid'],
  ] as const)('creates %s through Source create and preserves the %s free-check outcome', async (vendor, outcome) => {
    // The UI consumes the Source envelope, not an invented free-check response.
    const base = SEARCH_SOURCES.find((source) => source.vendor === vendor)!;
    const saved: Source = { ...base, state: outcome === 'balance' || outcome === 'limit'
      ? { status: 'needs_action', detail_key: outcome === 'balance' ? 'models.source.needs_action.balance_exhausted' : 'models.source.needs_action.spend_limit_reached' }
      : { status: 'standby' }, verification_pending: outcome === 'unknown' || outcome === 'no_check' ? 'vp_fixture' : null };
    const create = vi.spyOn(modelsApi, 'createApiKeySource');
    const observe = vi.spyOn(modelsApi, 'observeApiKeySource');
    const answer = { source: saved, added_to: [], adopted_by: [] };
    if (outcome === 'invalid') create.mockRejectedValue(new ApiCallError('discovery_failed', 'modelHub.errors.authentication_failed', true, undefined, undefined, undefined, 422));
    else create.mockResolvedValue(answer);
    const tool = newVendors(); // Also the read for a relay-only DeepSeek user: no official Source ids.
    const { onAdded } = addDialog(tool);
    const label = { tavily: 'Tavily', exa: 'Exa', deepseek: 'DeepSeek' }[vendor];
    await userEvent.click(screen.getByRole('button', { name: `Add ${label}` }));
    if (vendor === 'deepseek') expect(screen.getByText(/Creates an ordinary DeepSeek provider on its official endpoint/)).toBeTruthy();
    expect(screen.queryByRole('textbox', { name: 'Base URL' })).toBeNull();
    await userEvent.type(screen.getByLabelText('API key', { exact: true }), 'fixture-key');
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    const expected = vendor === 'deepseek'
      ? { kind: 'api_key', vendor: 'deepseek', key: 'fixture-key', protocol: 'openai_chat', save_unverified: true, client_nonce: expect.stringMatching(/^scn_/) }
      : { kind: 'api_key', vendor, key: 'fixture-key', protocol: 'search', client_nonce: expect.stringMatching(/^scn_/) };
    expect(create).toHaveBeenCalledWith(expected);
    expect(observe).not.toHaveBeenCalled();
    if (outcome === 'invalid') {
      expect(onAdded).not.toHaveBeenCalled();
      expect(await screen.findByText('API key invalid or lacks permission. Check or replace it.')).toBeTruthy();
    } else await waitFor(() => expect(onAdded).toHaveBeenCalledWith(answer));
  });

  it('reconciles a lost search create response by nonce before any retry', async () => {
    let nonce = '';
    const create = vi.spyOn(modelsApi, 'createApiKeySource').mockImplementation(async (body) => { nonce = body.client_nonce!; throw new ApiCallError('bad_response', undefined, false); });
    const list = vi.spyOn(modelsApi, 'listSources').mockImplementation(async () => [{ ...SEARCH_SOURCES[1], client_nonce: nonce }]);
    const { onAdded } = addDialog(newVendors());
    await userEvent.click(screen.getByRole('button', { name: 'Add Exa' }));
    await userEvent.type(screen.getByLabelText('API key', { exact: true }), 'fixture-key');
    await userEvent.click(screen.getByRole('button', { name: 'Save' }));
    await userEvent.click(await screen.findByRole('button', { name: 'Retry' }));
    expect(list).toHaveBeenCalled();
    expect(create).toHaveBeenCalledOnce();
    expect(onAdded).toHaveBeenCalledWith(expect.objectContaining({ source: expect.objectContaining({ id: 'src_exa000001', client_nonce: nonce }) }));
  });
});


// A second keyless built-in is catalog data only: the read supplies its identity,
// endpoint and default, and the UI carries no vendor-specific branch for it.
const optInKeyless = (base: HostedSearchServiceVendor): HostedSearchServiceVendor => ({
  ...base, id: 'acme-mcp', name: 'Acme (free)', source_ids: ['src_acmekeyless'], endpoint: 'https://mcp.acme.example/mcp',
  facts: { ...base.facts, default_enabled: false },
});

// MH-SEARCH-SERVICES-001: existing add tests cover credential setup, not a
// disabled built-in provider's explicit election. This is a synthetic read.
it('elects an opt-in keyless service only after the user chooses Use for web search', async () => {
  const base = KEYLESS_ACTIVE_SEARCH.service_vendors!.find((row) => row.id === 'exa-mcp')!;
  const tool: HostedWebSearchToolStatus = {
    ...KEYLESS_ACTIVE_SEARCH,
    service_vendors: [...KEYLESS_ACTIVE_SEARCH.service_vendors!, optInKeyless(base)],
  };
  const { onEnableService, onViewOrder } = addDialog(tool);
  const row = screen.getByRole('region', { name: 'Acme (free)' });
  expect(row.textContent).toContain('mcp.acme.example');
  expect(onEnableService).not.toHaveBeenCalled();
  await userEvent.click(within(row).getByRole('button', { name: 'Use for web search' }));
  expect(onEnableService).toHaveBeenCalledExactlyOnceWith('src_acmekeyless');
  expect(onViewOrder).not.toHaveBeenCalled();
  expect(screen.queryByLabelText('API key')).toBeNull();
});

// MH-SEARCH-SERVICES-001: a direct detail route must not present an unelected
// service as enabled; the add-dialog election test cannot see that switch.
it('shows an unelected keyless service disabled in its service detail', () => {
  const base = KEYLESS_ACTIVE_SEARCH.service_vendors!.find((row) => row.id === 'exa-mcp')!;
  const tool: HostedWebSearchToolStatus = {
    ...KEYLESS_ACTIVE_SEARCH,
    service_vendors: [...KEYLESS_ACTIVE_SEARCH.service_vendors!, optInKeyless(base)],
  };
  detail(builtinSearchSource('src_acmekeyless', tool)!, tool);
  expect(screen.getByRole('heading', { name: 'Acme (free)' })).toBeTruthy();
  expect(screen.getAllByText('mcp.acme.example').length).toBeGreaterThan(0);
  expect(screen.getByRole('switch', { name: 'Use for web search' }).getAttribute('aria-checked')).toBe('false');
  expect(screen.queryByLabelText('API key')).toBeNull();
});

// MH-SEARCH-SERVICES-001: the order hint describes the selected route, while
// provider-specific destinations belong to the cards where a user opts in.
it.each(['en', 'zh'])('does not present Exa as the destination for a different keyless service search in %s', async (lng) => {
  const locale = i18n.cloneInstance({ lng });
  const exa = KEYLESS_ACTIVE_SEARCH.service_vendors!.find((v) => v.id === 'exa-mcp')!;
  const base = KEYLESS_ACTIVE_SEARCH.executor_candidates.find((row): row is HostedServiceExecutorCandidate => row.kind === 'service' && row.source_id === 'src_exakeyless')!;
  const acme = optInKeyless(exa);
  const tool: HostedWebSearchToolStatus = {
    ...KEYLESS_ACTIVE_SEARCH, prefer_native: false, service_vendors: [exa, acme],
    services: { src_exakeyless: { enabled: false }, src_acmekeyless: { enabled: true } },
    effective_order: ['src_acmekeyless'],
    executor_candidates: [
      { ...base, source_id: 'src_acmekeyless', model_id: 'acme/mcp' },
      { ...base, settings: { ...base.settings, enabled: false } },
    ],
  };
  render(wrap(<ToolsTab read={readyRegion({ tools: [tool] })} sources={[]} pending={new Set()} onSave={vi.fn()} onClear={vi.fn()} onRetry={vi.fn()} />, lng));
  await userEvent.click(screen.getByRole('button', { name: locale.t('settings.models.searchServices.orderAbout') }));
  expect(screen.queryByText(/mcp\.exa\.ai/)).toBeNull();
  expect(screen.getByText(locale.t('settings.models.searchServices.queryDestination'))).toBeTruthy();
  cleanup();
  addDialog(tool, lng);
  const exaCard = screen.getByRole('region', { name: locale.t('settings.models.searchServices.vendorName.exa-mcp') });
  expect(within(exaCard).getByText(/mcp\.exa\.ai/)).toBeTruthy();
  expect(within(screen.getByRole('region', { name: acme.name })).getByText(/mcp\.acme\.example/)).toBeTruthy();
  expect(screen.getByText(locale.t('settings.models.searchServices.queryDestination'))).toBeTruthy();
});

// An older read has neither `default_enabled` nor `endpoint`: Exa keeps its identity and endpoint,
// and enrollment facts still decide the default.
it('keeps a legacy read resolving keyless Exa without the new catalog facts', () => {
  const legacy: HostedWebSearchToolStatus = {
    ...KEYLESS_ACTIVE_SEARCH,
    service_vendors: KEYLESS_ACTIVE_SEARCH.service_vendors!.map(({ endpoint: _endpoint, facts: { default_enabled: _default, ...facts }, ...vendor }) => ({ ...vendor, facts })),
  };
  expect(builtinSearchSource('src_exakeyless')?.vendor).toBe('exa-mcp');
  expect(builtinSearchSource('src_exakeyless', legacy)?.vendor).toBe('exa-mcp');
  expect(builtinSearchSource('src_unknownkeyless', legacy)).toBeNull();
  const vendor = legacy.service_vendors!.find((row) => row.id === 'exa-mcp')!;
  expect(keylessEndpoint(vendor, 'src_exakeyless')).toBe('mcp.exa.ai');
  expect(serviceDefaultEnabled(vendor)).toBe(true);
  expect(serviceDefaultEnabled(optInKeyless(vendor))).toBe(false);
});

// A persisted Source may share a catalog keyless id. The panel must keep the general
// credential, repair and removal controls for it; only the exact synthetic row is keyless.
describe('keyless identity is the synthetic row, not a source id', () => {
  const withCatalog = (): HostedWebSearchToolStatus => ({
    ...KEYLESS_ACTIVE_SEARCH,
    service_vendors: [...KEYLESS_ACTIVE_SEARCH.service_vendors!, optInKeyless(KEYLESS_ACTIVE_SEARCH.service_vendors!.find((row) => row.id === 'exa-mcp')!)],
  });
  const persisted = (id: string, vendor: string): Source => ({
    ...SEARCH_SOURCES[0], id, vendor, display_name: 'My search key', credential_ref: 'cred_real', masked_credential: 'sk-…4321',
    state: { status: 'needs_action', detail_key: 'models.source.needs_action.credential_revoked' },
  });

  it.each([
    ['a catalog id (src_acmekeyless)', 'src_acmekeyless', 'tavily'],
    ['the legacy Exa id', 'src_exakeyless', 'tavily'],
    ['a catalog id under the catalog vendor', 'src_acmekeyless', 'acme-mcp'],
  ])('keeps credential, repair and removal controls for a persisted Source with %s', (_name, id, vendor) => {
    detail(persisted(id, vendor), withCatalog());
    expect(screen.getByRole('button', { name: 'Replace key' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Remove' })).toBeTruthy();
    expect(screen.getByText('sk-…4321')).toBeTruthy();
    expect(screen.queryByText('No key or setup required')).toBeNull();
    expect(screen.queryByText('mcp.acme.example')).toBeNull();
    expect(screen.getByRole('heading', { name: 'My search key' })).toBeTruthy();
    expect(document.body.textContent).toMatch(/revoked|Reconnect|Re-?auth|key/i);
  });

  it('keeps the general detail when a read lacks the catalog and a persisted Source holds the legacy Exa id', () => {
    detail(persisted('src_exakeyless', 'tavily'), ACTIVE_SEARCH);
    expect(screen.getByRole('button', { name: 'Replace key' })).toBeTruthy();
    expect(screen.queryByText('mcp.exa.ai')).toBeNull();
  });

  it('still treats the exact synthetic row as keyless', () => {
    const tool = withCatalog();
    detail(builtinSearchSource('src_acmekeyless', tool)!, tool);
    expect(screen.queryByRole('button', { name: 'Replace key' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull();
  });
});

describe('catalog-declared vendor privacy disclosure', () => {
  const keenablePrivacy = { provider: 'Keenable', url: 'https://docs.keenable.ai/data-privacy' };
  const keenableVendors = (): HostedSearchServiceVendor[] => [
    {
      id: 'keenable', name: 'Keenable', results_max: 50,
      price: { unit: 'search', usd_per_1k: 4, extra: [], as_of: '2026-11-28', url: 'https://docs.keenable.ai/pricing' },
      free_tier: null, source_ids: [], privacy: keenablePrivacy,
      facts: { tool_only: true, auto_enroll: false, free_check: false },
    },
    {
      id: 'keenable-public', name: 'Keenable (free)', results_max: 50,
      price: { unit: 'search', usd_per_1k: 0, extra: [], as_of: '2026-11-28', url: 'https://docs.keenable.ai/api-reference/search' },
      free_tier: 'Free; IP rate-limited', source_ids: ['src_keenablekeyless'],
      endpoint: 'https://api.keenable.ai/v1/search/public', privacy: keenablePrivacy,
      facts: { tool_only: true, auto_enroll: false, free_check: false, built_in: true, requires_setup: false, default_enabled: false },
    },
  ];
  const toolWithKeenable = (keyedSourceIds: string[] = []): HostedWebSearchToolStatus => ({
    ...KEYLESS_ACTIVE_SEARCH,
    service_vendors: [
      ...KEYLESS_ACTIVE_SEARCH.service_vendors!,
      ...keenableVendors().map((vendor) => (vendor.id === 'keenable' ? { ...vendor, source_ids: keyedSourceIds } : vendor)),
    ],
  });

  it.each(['en', 'zh'] as const)('shows the quiet privacy line and link in Add search service and Service detail, not repeated in Add API key (%s)', async (lng) => {
    const locale = i18n.cloneInstance({ lng });
    const note = locale.t('settings.models.searchServices.privacyNote', { provider: 'Keenable' }) as string;
    const linkLabel = locale.t('settings.models.searchServices.privacyPolicy') as string;
    const tool = toolWithKeenable();

    const { onEnableService } = addDialog(tool, lng);
    for (const regionName of ['Keenable', locale.t('settings.models.searchServices.vendorName.keenable-public') as string]) {
      const card = screen.getByRole('region', { name: regionName });
      expect(within(card).getByText(note)).toBeTruthy();
      const link = within(card).getByRole('link', { name: linkLabel });
      expect(link.getAttribute('href')).toBe(keenablePrivacy.url);
    }
    const freeCard = screen.getByRole('region', { name: locale.t('settings.models.searchServices.vendorName.keenable-public') as string });
    expect(freeCard.textContent).toContain('api.keenable.ai');
    await userEvent.click(within(freeCard).getByRole('button', { name: locale.t('settings.models.searchServices.use') as string }));
    expect(onEnableService).toHaveBeenCalledExactlyOnceWith('src_keenablekeyless');

    // Opening Add API key for keyed Keenable does not repeat the privacy line.
    await userEvent.click(screen.getByRole('button', { name: locale.t('settings.models.searchServices.addVendor', { vendor: 'Keenable' }) as string }));
    expect(screen.queryByText(note)).toBeNull();
    expect(screen.getByText(locale.t('settings.models.searchServices.noFreeCheck') as string)).toBeTruthy();
    cleanup();

    // Service detail shows the privacy line and link for both built-in keyless and keyed Keenable.
    render(wrap(<SourceDetailPanel source={builtinSearchSource('src_keenablekeyless', tool)!} hostedTools={readyRegion({ tools: [tool] })} onSaveSearch={vi.fn()} onRetryService={vi.fn()} serviceView trackMutation={(work) => work(builtinSearchSource('src_keenablekeyless', tool)!, { source: vi.fn().mockResolvedValue(null), gone: vi.fn().mockResolvedValue(null), unread: vi.fn().mockResolvedValue(null), release: vi.fn(), readInventory: vi.fn().mockResolvedValue({ snapshot: 1, sources: [] }) })} onReauth={vi.fn()} onMutationCommitted={async (commit) => { await commit.settle(); }} />, lng));
    expect(screen.getByText(note)).toBeTruthy();
    expect(screen.getByRole('link', { name: linkLabel }).getAttribute('href')).toBe(keenablePrivacy.url);
    cleanup();

    const keyedSource: Source = { ...SEARCH_SOURCES[1], id: 'src_keenable1', vendor: 'keenable', display_name: 'Keenable' };
    const keyedTool = toolWithKeenable([keyedSource.id]);
    render(wrap(<SourceDetailPanel source={keyedSource} hostedTools={readyRegion({ tools: [keyedTool] })} onSaveSearch={vi.fn()} onRetryService={vi.fn()} serviceView trackMutation={(work) => work(keyedSource, { source: vi.fn().mockResolvedValue(null), gone: vi.fn().mockResolvedValue(null), unread: vi.fn().mockResolvedValue(null), release: vi.fn(), readInventory: vi.fn().mockResolvedValue({ snapshot: 1, sources: [keyedSource] }) })} onReauth={vi.fn()} onMutationCommitted={async (commit) => { await commit.settle(); }} />, lng));
    expect(screen.getByText(note)).toBeTruthy();
    expect(screen.getByRole('link', { name: linkLabel }).getAttribute('href')).toBe(keenablePrivacy.url);
  });

  it('ignores non-https privacy URLs instead of rendering an unsafe link', () => {
    const tool: HostedWebSearchToolStatus = {
      ...KEYLESS_ACTIVE_SEARCH,
      service_vendors: [{
        ...keenableVendors()[0],
        privacy: { provider: 'Unsafe', url: 'javascript:alert(1)' },
      }],
    };
    addDialog(tool);
    expect(screen.queryByRole('link', { name: 'Data & privacy' })).toBeNull();
  });
});
