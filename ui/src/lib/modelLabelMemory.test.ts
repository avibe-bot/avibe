/* @vitest-environment jsdom */

// A closed picker names its model ("Opus 5.5") instead of the stored id. The
// cost contract: a label this browser has seen costs no request, a miss costs
// one read per backend per load of what is already on disk, and OpenCode's live
// list — which may start OpenCode — is never read for a label.

import { createElement, type ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = {
  readModelHubAgentCatalogForModelPicker: vi.fn(),
  claudeModels: vi.fn(),
  codexModels: vi.fn(),
  readOpencodeOptionsForModelPicker: vi.fn(),
};
vi.mock('../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../context/ApiContext')>()),
  useApi: () => api,
}));

const STORAGE_KEY = 'avibe.model-labels.v1';

// The memory is page-load state: each case loads a fresh module, as a reload would.
const freshMemory = async () => {
  vi.resetModules();
  return import('./modelLabelMemory');
};

beforeEach(() => {
  window.localStorage.clear();
  for (const fn of Object.values(api)) fn.mockReset();
  api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(null);
  api.claudeModels.mockResolvedValue({
    ok: true,
    models: ['claude-opus-5-5', 'claude-sonnet-5-5'],
    model_labels: { 'claude-opus-5-5': 'Opus 5.5', 'claude-sonnet-5-5': 'Sonnet 5.5' },
  });
});

describe('remembered model labels', () => {
  it('names a model seen in an earlier load from the first render, without a request', async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify({ claude: { 'claude-opus-5-5': 'Opus 5.5' } }));
    const { useRememberedModelLabel } = await freshMemory();

    const { result } = renderHook(() => useRememberedModelLabel('claude', 'claude-opus-5-5'));

    expect(result.current).toBe('Opus 5.5');
    expect(api.readModelHubAgentCatalogForModelPicker).not.toHaveBeenCalled();
    expect(api.claudeModels).not.toHaveBeenCalled();
  });

  it('wakes no reader when the same names are answered again', async () => {
    const { rememberModelLabels, useRememberedModelLabels } = await freshMemory();
    rememberModelLabels('vibey', { m1: 'One', m2: 'Two' });
    let draws = 0;
    const { result } = renderHook(() => { draws += 1; return useRememberedModelLabels('vibey', ['m1']); });
    const before = draws;
    act(() => rememberModelLabels('vibey', { m2: 'Two', m1: 'One' }));
    expect(draws).toBe(before);
    // Fewer names, or another one, is news.
    act(() => rememberModelLabels('vibey', { m1: 'One' }));
    expect(result.current).toEqual({ m1: 'One' });
    act(() => rememberModelLabels('vibey', { m1: 'First' }));
    expect(result.current).toEqual({ m1: 'First' });
  });

  it('reads a backend once per load on a miss, then names every model of it', async () => {
    const { useRememberedModelLabel } = await freshMemory();

    const opus = renderHook(() => useRememberedModelLabel('claude', 'claude-opus-5-5'));
    const sonnet = renderHook(() => useRememberedModelLabel('claude', 'claude-sonnet-5-5'));
    // A model the catalog has no label for keeps its id, and asks nothing more.
    const custom = renderHook(() => useRememberedModelLabel('claude', 'my-custom-model'));

    await waitFor(() => expect(opus.result.current).toBe('Opus 5.5'));
    expect(sonnet.result.current).toBe('Sonnet 5.5');
    expect(custom.result.current).toBeNull();
    expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(1);
    expect(api.claudeModels).toHaveBeenCalledTimes(1);
    // ...and the next load names them without asking.
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? '{}').claude['claude-opus-5-5']).toBe('Opus 5.5');
  });

  it('takes a Model Hub catalog\'s display names, and never reads OpenCode\'s live list', async () => {
    api.readModelHubAgentCatalogForModelPicker.mockImplementation(async (backend: string) =>
      backend === 'codex'
        ? {
          backend: 'codex',
          mode: 'hub',
          catalog_models: [{ id: 'gpt-6.1', display_name: 'GPT-6.1', routeable: true, reasoning_efforts: [], supports_reasoning: true }],
        }
        : null,
    );
    const { useRememberedModelLabel } = await freshMemory();

    const codex = renderHook(() => useRememberedModelLabel('codex', 'gpt-6.1'));
    const opencode = renderHook(() => useRememberedModelLabel('opencode', 'anthropic/claude-opus-5-5'));

    await waitFor(() => expect(codex.result.current).toBe('GPT-6.1'));
    await waitFor(() => expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledWith('opencode'));
    expect(opencode.result.current).toBeNull();
    expect(api.codexModels).not.toHaveBeenCalled();
    expect(api.readOpencodeOptionsForModelPicker).not.toHaveBeenCalled();
  });
});

describe('remembered fast-tier models', () => {
  const hubCatalog = (fast: string[], unconfirmed: string[] = []) => ({
    backend: 'claude',
    mode: 'hub',
    catalog_models: ['claude-opus-5-5', 'claude-sonnet-5-5'].map((id) => ({
      id, origin: 'builtin', display_name: null, models_dev_id: null, context_window: null, max_output_tokens: null,
      input_modalities: [], output_modalities: [], supports_tools: null, supports_reasoning: null, reasoning_efforts: [],
      locked: false, routeable: true,
      fast_mode: fast.includes(id) || unconfirmed.includes(id),
      fast_mode_confirmed: unconfirmed.includes(id) ? false : null,
    })),
  });
  const STORED = 'avibe.fast-models.v2';

  it('paints from a stored answer, then reads it again once per load since routing may have moved', async () => {
    // Stored while the route went through a Source without the tier.
    window.localStorage.setItem(STORED, JSON.stringify({ claude: { offered: [], unconfirmed: [] } }));
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(hubCatalog(['claude-opus-5-5']));
    const { useRememberedFastModel } = await freshMemory();

    const { result, rerender } = renderHook(({ wanted }) => useRememberedFastModel('claude', 'claude-opus-5-5', wanted), {
      initialProps: { wanted: false },
    });
    expect(result.current).toBeNull();
    expect(api.readModelHubAgentCatalogForModelPicker).not.toHaveBeenCalled();

    rerender({ wanted: true });
    await waitFor(() => expect(result.current).toBe('offered'));
    rerender({ wanted: true });
    expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(1);
  });

  it('follows what the last fast response said, read again when a fast turn ends', async () => {
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(hubCatalog(['claude-opus-5-5']));
    const { useRememberedFastModel, refreshFastModels } = await freshMemory();
    const { result } = renderHook(() => useRememberedFastModel('claude', 'claude-opus-5-5', true));
    await waitFor(() => expect(result.current).toBe('offered'));

    // The turn ran through a relay that answered at the standard tier.
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(hubCatalog([], ['claude-opus-5-5']));
    refreshFastModels(api as never, 'claude');
    await waitFor(() => expect(result.current).toBe('unconfirmed'));
    expect(JSON.parse(window.localStorage.getItem(STORED) ?? '{}')).toEqual({
      claude: { offered: [], unconfirmed: ['claude-opus-5-5'] },
    });

    // A later fast turn there ran fast.
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue(hubCatalog(['claude-opus-5-5']));
    refreshFastModels(api as never, 'claude');
    await waitFor(() => expect(result.current).toBe('offered'));
  });
});

describe('remembered effort menus', () => {
  it('coalesces closed-trigger label and effort-menu reads into one request and keeps passive reads fetch-free', async () => {
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValue({
      backend: 'vibey',
      mode: 'hub',
      catalog_models: [{
        id: 'gemini-4-carbon',
        display_name: 'Gemini 4 Carbon',
        routeable: true,
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
        effort_menu: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      }],
    });
    const {
      rememberEffortMenus,
      useAllKnownEffortMenus,
      useKnownEffortMenus,
      useRememberedEffortMenus,
      useRememberedModelLabel,
    } = await freshMemory();
    const { scopeRouteSummary } = await import('./scopeRouteSummary');

    // Passive readers never fetch on their own.
    const passive = renderHook(() => useKnownEffortMenus('vibey'));
    const allPassive = renderHook(() => useAllKnownEffortMenus());
    expect(passive.result.current).toBeUndefined();
    expect(api.readModelHubAgentCatalogForModelPicker).not.toHaveBeenCalled();

    // Closed trigger reading both label and effort menu makes ONE shared request.
    const combined = renderHook(() => ({
      label: useRememberedModelLabel('vibey', 'gemini-4-carbon'),
      menus: useRememberedEffortMenus('vibey', true),
    }));
    await waitFor(() => expect(combined.result.current.label).toBe('Gemini 4 Carbon'));
    expect(combined.result.current.menus?.['gemini-4-carbon']).toEqual({
      omitted: [],
      not_on: {},
      aliases: { xhigh: 'high' },
    });
    expect(passive.result.current?.['gemini-4-carbon']?.aliases).toEqual({ xhigh: 'high' });
    expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(1);

    // Passive scope summary reflects the known alias without fetching.
    const t = ((key: string) => key) as unknown as Parameters<typeof scopeRouteSummary>[3];
    expect(
      scopeRouteSummary(
        { agent_name: 'vibey', model: 'gemini-4-carbon', reasoning_effort: 'xhigh' },
        { vibey: { name: 'vibey', backend: 'vibey', model: 'gemini-4-carbon', reasoning_effort: 'xhigh' } },
        'vibey',
        t,
        allPassive.result.current,
      ),
    ).toBe('vibey/gemini-4-carbon · chat.picker.effortOptions.high');

    // When a route update drops the alias (e.g. a non-key source with distinct xhigh), passive readers update immediately.
    rememberEffortMenus('vibey', { 'gemini-4-carbon': { omitted: [], not_on: {} } });
    await waitFor(() => expect(passive.result.current?.['gemini-4-carbon']?.aliases).toBeUndefined());
    expect(
      scopeRouteSummary(
        { agent_name: 'vibey', model: 'gemini-4-carbon', reasoning_effort: 'xhigh' },
        { vibey: { name: 'vibey', backend: 'vibey', model: 'gemini-4-carbon', reasoning_effort: 'xhigh' } },
        'vibey',
        t,
        allPassive.result.current,
      ),
    ).toBe('vibey/gemini-4-carbon · chat.picker.effortOptions.xhigh');
  });

  it('invalidates remembered effort menus across a Settings visit, drops stale in-flight writes, and avoids refetch loops', async () => {
    let resolveStale!: (value: unknown) => void;
    const stalePromise = new Promise((resolve) => { resolveStale = resolve; });
    api.readModelHubAgentCatalogForModelPicker
      .mockReturnValueOnce(stalePromise)
      .mockResolvedValueOnce({
        backend: 'vibey',
        mode: 'hub',
        catalog_models: [{
          id: 'gemini-4-carbon',
          display_name: 'Gemini 4 Carbon',
          routeable: true,
          supports_reasoning: true,
          reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
          effort_menu: { omitted: [], not_on: {} },
        }],
      })
      .mockResolvedValueOnce(null);

    const { useKnownEffortMenus, useRememberedEffortMenus } = await freshMemory();
    const { RouteSurfaceActiveContext } = await import('./routeSurfaceActivity');

    let surfaceActive = true;
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(RouteSurfaceActiveContext.Provider, { value: surfaceActive }, children);

    // Two active triggers on the same backend share one in-flight read; passive rows make zero reads.
    const passive = renderHook(() => useKnownEffortMenus('vibey'));
    const first = renderHook(() => useRememberedEffortMenus('vibey', true), { wrapper });
    const second = renderHook(() => useRememberedEffortMenus('vibey', true), { wrapper });
    await waitFor(() => expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(1));

    // Settings covers the surface while the first read is still in flight.
    surfaceActive = false;
    first.rerender();
    second.rerender();

    // The stale pre-Settings answer arrives after Settings opened and is dropped.
    resolveStale({
      backend: 'vibey',
      mode: 'hub',
      catalog_models: [{
        id: 'gemini-4-carbon',
        display_name: 'Gemini 4 Carbon',
        routeable: true,
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
        effort_menu: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
      }],
    });
    await Promise.resolve();
    await Promise.resolve();
    expect(passive.result.current).toBeUndefined();

    // Returning from Settings reads once (coalesced across both triggers) and publishes the fresh route.
    surfaceActive = true;
    first.rerender();
    second.rerender();
    await waitFor(() => expect(first.result.current?.['gemini-4-carbon']).toEqual({ omitted: [], not_on: {} }));
    expect(passive.result.current?.['gemini-4-carbon']).toEqual({ omitted: [], not_on: {} });
    expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(2);

    // Another Settings visit clears the pre-visit menus; an unreadable null return does not restore stale menus or loop.
    surfaceActive = false;
    first.rerender();
    second.rerender();
    await waitFor(() => expect(passive.result.current).toBeUndefined());

    surfaceActive = true;
    first.rerender();
    second.rerender();
    await waitFor(() => expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(3));
    await Promise.resolve();
    await Promise.resolve();
    expect(passive.result.current).toBeUndefined();
    expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledTimes(3);
  });

  it('keeps a remembered fast-tier answer intact when Model Hub returns null', async () => {
    const { rememberFastModels, refreshFastModels, useRememberedFastModel, useFastModelsKnown } = await freshMemory();
    rememberFastModels('vibey', { offered: ['claude-opus-5-5'], unconfirmed: [] });
    api.readModelHubAgentCatalogForModelPicker.mockResolvedValueOnce(null);

    const state = renderHook(() => useRememberedFastModel('vibey', 'claude-opus-5-5', false));
    const known = renderHook(() => useFastModelsKnown('vibey'));
    expect(state.result.current).toBe('offered');
    expect(known.result.current).toBe(true);

    refreshFastModels(api as never, 'vibey');
    await waitFor(() => expect(api.readModelHubAgentCatalogForModelPicker).toHaveBeenCalledWith('vibey'));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(state.result.current).toBe('offered');
    expect(known.result.current).toBe(true);
  });
});
