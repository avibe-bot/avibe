// @vitest-environment jsdom
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { I18nextProvider } from "react-i18next";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import i18n from "@/i18n";
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { ApiCallError, modelsApi } from "./modelsApi";
import {
  RouteChainDialog,
  type RouteCollectionObservation,
} from "./RouteChainDialog";
import { routeChainMatchesAttempt } from "./routeChainDraft";
import { readyRegion } from "./regionRead";
import type {
  AgentChain,
  AgentChainMutation,
  AgentSupply,
  Source,
} from "./types";

const agent: AgentSupply = {
  backend: "claude",
  cli_present: true,
  mode: "hub",
  menu_kind: "fixed",
};
const sources: Source[] = [
  {
    id: "src_a",
    last_discovered_at: null,
    kind: "api_key",
    vendor: "anthropic",
    display_name: "API key",
    protocol: "anthropic",
    supply_channel: "hub",
    billing: "metered",
    state: { status: "active", retry_at: null, detail_key: null },
    models: [],
  },
  {
    id: "src_b",
    last_discovered_at: null,
    kind: "subscription",
    vendor: "anthropic",
    display_name: "Claude subscription",
    protocol: "anthropic",
    supply_channel: "native_cli",
    billing: "monthly",
    state: { status: "active", retry_at: null, detail_key: null },
    models: [],
  },
];
const chain: AgentChain = { manual_override: {hops:[{source_id:"src_a",model_id:"claude-opus-5"},{source_id:"src_b",model_id:"opus-5"}]}, route_origin: "manual" as const,
  contract_version: 23,
  backend: "claude",
  model_id: "opus-5",
  current: { source_id: "src_b", model_id: "opus-5" },
  chain: [
    {
      source_id: "src_a",
      model_id: "claude-opus-5",
      channel: "hub",
      health: "cooldown",
      runnable: false,
      reason: null,
      retry_at: "2099-01-01T00:00:00Z",
    },
    {
      source_id: "src_b",
      model_id: "opus-5",
      channel: "native_cli",
      health: "healthy",
      runnable: true,
      reason: null,
      retry_at: null,
    },
  ],
  supply_state: "ok",
};
const mutation = (
  next: AgentChain = chain,
  report: Partial<Pick<AgentChainMutation, "removed_hops" | "interrupted">> =
    {},
): AgentChainMutation => ({
  chain: next,
  removed_hops: report.removed_hops ?? [],
  interrupted: report.interrupted ?? [],
});
/** An Agent whose eligible sources actually carry spare models — the only shape
 *  that makes the add-hop selector reachable, since `routeCandidates` excludes
 *  the pairs the draft already holds. */
const stocked = () => ({
  agent: {
    ...agent,
    sources: {
      order: ["src_a", "src_b"],
      eligibility: [
        { source_id: "src_a", eligible: true },
        { source_id: "src_b", eligible: true },
      ],
    },
  } satisfies AgentSupply,
  sources: [
    {
      ...sources[0],
      models: [
        { id: "claude-opus-5", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
        { id: "claude-sonnet-5", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
        { id: "claude-haiku-5", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
      ],
    },
    {
      ...sources[1],
      models: [
        { id: "opus-5", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
        { id: "sonnet-5", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
      ],
    },
  ] satisfies Source[],
});
const mode = (name: 'Follow default routing' | 'Set separately') => screen.getByRole('radio', { name });
const pendingUndo = () => within(document.querySelector<HTMLElement>('.model-hub-route-pending')!).getByRole('button', { name: 'Undo' });
const observation = <T,>(value: T) => ({ value, install: vi.fn() });
const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((accept, decline) => {
    resolve = accept;
    reject = decline;
  });
  return { promise, reject, resolve };
};
const renderStockedDialog = (
  // The inventory the picker draws from. Its kinds decide whether the manual
  // pair is rendered at all, which is why one test supplies its own.
  supplied: (stockedSources: Source[]) => Source[] = (stockedSources) => stockedSources,
) => {
  const fixture = stocked();
  const fixtureSources = supplied(fixture.sources);
  vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(chain);
  render(
    <I18nextProvider i18n={i18n}>
      <RouteChainDialog
        selection={{
          agent: fixture.agent,
          modelId: "opus-5",
          read: readyRegion(chain),
        }}
        sources={fixtureSources}
        onClose={vi.fn()}
        onCommitted={vi.fn()}
        readAgents={vi.fn().mockResolvedValue(observation([fixture.agent]))}
        readSources={vi.fn().mockResolvedValue(observation(fixtureSources))}
      />
    </I18nextProvider>,
  );
};
const renderDialog = (onCommitted = vi.fn(), onClose = vi.fn()) => {
  vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(chain);
  return render(
    <I18nextProvider i18n={i18n}>
      <RouteChainDialog
        selection={{ agent, modelId: "opus-5", read: readyRegion(chain) }}
        sources={sources}
        onClose={onClose}
        onCommitted={onCommitted}
        readAgents={vi.fn().mockResolvedValue(observation([agent]))}
        readSources={vi.fn().mockResolvedValue(observation(sources))}
      />
    </I18nextProvider>,
  );
};

beforeEach(() => {
  vi.spyOn(modelsApi, 'getAgentProvenance').mockResolvedValue(null);
  // cmdk observes its list box and scrolls the active row into view; jsdom
  // implements neither.
  vi.stubGlobal(
    "ResizeObserver",
    class {
      observe() {}
      unobserve() {}
      disconnect() {}
    },
  );
  Element.prototype.scrollIntoView = vi.fn();
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("RouteChainDialog", () => {
  it.each(['manual', 'inherited', 'preview', 'missing', 'stale'] as const)(
    'exposes complete same-prefix source/model identities as wrapping detail text in %s state', async (state) => {
      const user = userEvent.setup();
      const prefix = 'exact-identity-with-a-very-long-shared-prefix-';
      const identities = ['alpha', 'omega'].map((suffix) => ({
        source_id: `${prefix}source-${suffix}`, model_id: `${prefix}model-${suffix}`,
      }));
      const detailedSources = identities.map((hop) => ({ ...sources[0], id: hop.source_id, display_name: hop.source_id }));
      const detailedAgent: AgentSupply = { ...agent, sources: {
        order: [], eligibility: identities.map((hop) => ({ source_id: hop.source_id, eligible: true })),
      } };
      const projection: AgentChain = {
        ...chain,
        route_origin: state === 'inherited' ? 'automatic' : 'manual',
        manual_override: state === 'inherited' ? null : { hops: identities },
        current: identities[0],
        chain: identities.map((hop) => ({
          ...chain.chain[1], ...hop,
          reason: state === 'missing' ? 'source_missing' : null,
          runnable: state !== 'missing',
        })),
      };
      const inherited: AgentChain = { ...projection, manual_override: null, route_origin: 'automatic' };
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(projection);
      vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(inherited);
      render(<I18nextProvider i18n={i18n}><RouteChainDialog
        selection={{ agent: detailedAgent, modelId: 'opus-5', read: readyRegion(projection) }}
        sources={state === 'missing' || state === 'stale' ? [] : detailedSources}
        onClose={vi.fn()} readAgents={vi.fn()} readSources={vi.fn()}
      /></I18nextProvider>);
      await waitFor(() => expect(document.querySelectorAll('.model-hub-route-hop-name')).toHaveLength(2));
      if (state === 'preview') {
        await user.click(mode('Follow default routing'));
        await waitFor(() => expect(document.querySelector('.model-hub-route-pending')?.getAttribute('data-origin')).toBe('automatic'));
      }
      const names = [...document.querySelectorAll('.model-hub-route-hop-name')];
      const models = [...document.querySelectorAll('.model-hub-route-hop-model')];
      identities.forEach((hop, index) => {
        expect(names[index].textContent).toContain(hop.source_id);
        expect(models[index].textContent).toBe(hop.model_id);
        for (const field of [names[index], models[index]]) {
          expect(field.classList.contains('truncate')).toBe(false);
          expect(field.closest('.model-hub-route-hop-copy')?.classList.contains('min-w-0')).toBe(true);
        }
      });
      const footer = within(document.querySelector<HTMLElement>('.model-hub-route-foot')!);
      const labels = ['Cancel changes', 'Save'];
      expect(footer.getAllByRole('button').map((button) => button.textContent)).toEqual(labels);
      for (const label of labels) expect(footer.getByRole('button', { name: label }).hasAttribute('hidden')).toBe(false);
      expect(screen.getByRole('dialog').classList.contains('overflow-hidden')).toBe(true);
    },
  );

  it('hands the model to the catalog from the head, only while the route is unedited', async () => {
    const user = userEvent.setup();
    const catalogRow = { id: 'opus-5', display_name: null, origin: 'manual' as const, models_dev_id: null, context_window: null, max_output_tokens: null, input_modalities: [], output_modalities: [], supports_tools: null, supports_reasoning: null, reasoning_efforts: [], locked: false, routeable: true };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
    const manage = vi.fn();
    render(<I18nextProvider i18n={i18n}><RouteChainDialog
      selection={{ agent: { ...agent, catalog_models: [catalogRow] }, modelId: 'opus-5', read: readyRegion(chain) }}
      sources={sources} onClose={vi.fn()} onManageModel={manage} readAgents={vi.fn()} readSources={vi.fn()}
    /></I18nextProvider>);
    const head = within(document.querySelector<HTMLElement>('.model-hub-route-head')!);
    // Both actions sit in the head itself, one press each: no menu to open first.
    await user.click(await head.findByRole('button', { name: 'Edit model' }));
    await user.click(head.getByRole('button', { name: 'Remove model' }));
    expect(manage.mock.calls).toEqual([['edit'], ['remove']]);
    // An unsaved draft would be dropped by leaving, so the handoff steps aside.
    await user.click(screen.getAllByRole('button', { name: 'Remove hop' })[0]);
    expect(head.queryByRole('button', { name: 'Edit model' })).toBeNull();
    expect(head.queryByRole('button', { name: 'Remove model' })).toBeNull();
  });

  // ui/design: models/routing/route-advanced. The cache duration is a setting
  // few routes need, so it waits under 「Advanced」; a route that already carries
  // one opens with it showing, because a saved value must not be hidden.
  const renderVibeyRoute = (saved: '30m' | null) => {
    const vibey: AgentSupply = { ...agent, backend: 'vibey' };
    const own: AgentChain = { ...chain, backend: 'vibey', manual_override: { ...chain.manual_override!, cache_ttl: saved } };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(own);
    render(<I18nextProvider i18n={i18n}><RouteChainDialog
      selection={{ agent: vibey, modelId: 'opus-5', read: readyRegion(own) }}
      sources={sources} onClose={vi.fn()} readAgents={vi.fn().mockResolvedValue(observation([vibey]))} readSources={vi.fn().mockResolvedValue(observation(sources))}
    /></I18nextProvider>);
  };
  const cacheDuration = () => screen.queryByRole('combobox', { name: 'Cache duration' }) as HTMLSelectElement | null;

  it.each([
    [null, false],
    ['30m', true],
  ] as const)('folds the cache duration under Advanced unless the route already sets it (%s)', async (saved, shown) => {
    const user = userEvent.setup();
    renderVibeyRoute(saved);
    const toggle = await screen.findByRole('button', { name: 'Advanced' });
    expect(toggle.getAttribute('aria-expanded')).toBe(String(shown));
    expect(cacheDuration() !== null).toBe(shown);
    await user.click(toggle);
    expect(cacheDuration() !== null).toBe(!shown);
    if (!shown) expect(cacheDuration()!.value).toBe('');
  });

  it('keeps the cache duration in view when its value goes back to Automatic', async () => {
    const user = userEvent.setup();
    renderVibeyRoute('30m');
    await screen.findByRole('button', { name: 'Advanced' });
    // The fold was opened by the saved value; clearing that value is an edit of
    // the field, not a reason to take the field away from under the hand.
    await user.selectOptions(cacheDuration()!, '');
    expect(cacheDuration()!.value).toBe('');
    expect(document.activeElement).toBe(cacheDuration());
  });

  it('opens Advanced on a refused cache duration and goes to the field', async () => {
    const user = userEvent.setup();
    renderVibeyRoute(null);
    vi.spyOn(modelsApi, 'putAgentChain').mockRejectedValue(new ApiCallError('cache_ttl_unsupported', undefined, true));
    const toggle = await screen.findByRole('button', { name: 'Advanced' });
    await user.click(toggle);
    await user.selectOptions(cacheDuration()!, '12h');
    await user.click(toggle);
    expect(cacheDuration()).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Save' }));
    // Folded when the save was refused: the reason is written beside the field,
    // so the fold opens and focus lands there.
    await waitFor(() => expect(screen.getByRole('alert')).toBeTruthy());
    expect(cacheDuration()!.value).toBe('12h');
    await waitFor(() => expect(document.activeElement).toBe(cacheDuration()));
    // The fold is still the user's to close.
    await user.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
  });

  it('offers no catalog handoff for a locked row', async () => {
    const lockedRow = { id: 'opus-5', display_name: null, origin: 'builtin' as const, models_dev_id: null, context_window: null, max_output_tokens: null, input_modalities: [], output_modalities: [], supports_tools: null, supports_reasoning: null, reasoning_efforts: [], locked: true, routeable: true };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
    render(<I18nextProvider i18n={i18n}><RouteChainDialog
      selection={{ agent: { ...agent, catalog_models: [lockedRow] }, modelId: 'opus-5', read: readyRegion(chain) }}
      sources={sources} onClose={vi.fn()} onManageModel={vi.fn()} readAgents={vi.fn()} readSources={vi.fn()}
    /></I18nextProvider>);
    await screen.findAllByRole('button', { name: 'Remove hop' });
    expect(screen.queryByRole('button', { name: 'Edit model' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Remove model' })).toBeNull();
  });

  it('closes an unchanged inherited editor without creating manual intent', async () => {
    const user = userEvent.setup();
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(inherited);
    const put = vi.spyOn(modelsApi, 'putAgentChain');
    const restore = vi.spyOn(modelsApi, 'restoreAgentChain');
    const close = vi.fn();
    render(<I18nextProvider i18n={i18n}><RouteChainDialog
      selection={{ agent, modelId: 'opus-5', read: readyRegion(inherited) }}
      sources={sources} onClose={close} readAgents={vi.fn()} readSources={vi.fn()}
    /></I18nextProvider>);

    await screen.findAllByText('opus-5');
    expect(screen.queryByRole('button', { name: 'Edit hop' })).toBeNull();
    const footer = within(document.querySelector<HTMLElement>('.model-hub-route-foot')!);
    // The header close is the only dismiss control while there is nothing to discard.
    const dismiss = screen.getByRole('button', { name: 'Close' });
    expect(dismiss.classList.contains('model-hub-route-close')).toBe(true);
    expect(footer.queryByRole('button', { name: 'Close' })).toBeNull();
    expect(footer.queryByRole('button', { name: 'Cancel' })).toBeNull();
    expect(footer.getByRole('button', { name: 'Cancel changes' })).toHaveProperty('disabled', true);
    // Inherited rows are read only; adding a hop starts from the Custom switch.
    expect(screen.queryByRole('button', { name: 'Add a hop' })).toBeNull();
    await user.click(dismiss);
    expect(close).toHaveBeenCalledTimes(1);
    expect(put).not.toHaveBeenCalled();
    expect(restore).not.toHaveBeenCalled();
  });

  it('cancels an explicit pin in place, and switching back from an unsaved pin needs no preview', async () => {
    const user = userEvent.setup();
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(inherited);
    const preview = vi.spyOn(modelsApi, 'previewAgentChain');
    const put = vi.spyOn(modelsApi, 'putAgentChain');
    const restore = vi.spyOn(modelsApi, 'restoreAgentChain');
    const close = vi.fn();
    render(<I18nextProvider i18n={i18n}><RouteChainDialog
      selection={{ agent, modelId: 'opus-5', read: readyRegion(inherited) }}
      sources={sources} onClose={close} readAgents={vi.fn()} readSources={vi.fn()}
    /></I18nextProvider>);

    await screen.findAllByText('opus-5');
    await user.click(mode('Set separately'));
    const footer = within(document.querySelector<HTMLElement>('.model-hub-route-foot')!);
    expect(footer.getByRole('button', { name: 'Cancel changes' })).toHaveProperty('disabled', false);
    expect(footer.queryByRole('button', { name: 'Close' })).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Remove hop' })).toHaveLength(2);

    await user.click(mode('Follow default routing'));
    expect(preview).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: 'Remove hop' })).toBeNull();
    expect(footer.getByRole('button', { name: 'Cancel changes' })).toHaveProperty('disabled', true);

    await user.click(mode('Set separately'));
    await user.click(footer.getByRole('button', { name: 'Cancel changes' }));
    await waitFor(() => expect(mode('Follow default routing').getAttribute('aria-checked')).toBe('true'));
    expect(close).not.toHaveBeenCalled();
    expect(put).not.toHaveBeenCalled();
    expect(restore).not.toHaveBeenCalled();
  });

  describe('manual edit capability from an empty inherited route', () => {
    const inherited: AgentChain = {
      ...chain,
      manual_override: null,
      route_origin: null,
      current: null,
      chain: [],
      supply_state: 'interrupted',
    };
    const alternateSubscription: Source = {
      ...sources[1],
      models: [{ id: 'sonnet-5', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null }],
    };
    const renderEmptyRoute = (nextAgent: AgentSupply, nextSources: Source[], initial = inherited) => {
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(initial);
      render(<I18nextProvider i18n={i18n}><RouteChainDialog
        selection={{ agent: nextAgent, modelId: inherited.model_id, read: readyRegion(initial) }}
        sources={nextSources}
        onClose={vi.fn()}
        onOpenDefaults={vi.fn()}
        readAgents={vi.fn()}
        readSources={vi.fn()}
      /></I18nextProvider>);
    };

    it('selects another known subscription model and saves the exact manual mapping', async () => {
      const user = userEvent.setup();
      const hop = { source_id: alternateSubscription.id, model_id: 'sonnet-5' };
      const put = vi.spyOn(modelsApi, 'putAgentChain').mockResolvedValue(mutation({
        ...chain, manual_override: { hops: [hop] }, current: hop, chain: [{ ...chain.chain[1], ...hop }],
      }));
      renderEmptyRoute({ ...agent, sources: {
        order: [alternateSubscription.id], eligibility: [{ source_id: alternateSubscription.id, eligible: true }],
      } }, [alternateSubscription]);

      await user.click(await screen.findByRole('radio', { name: 'Set separately' }));
      await user.click(screen.getByRole('button', { name: 'Add a hop' }));
      await user.click(screen.getByRole('option', { name: /sonnet-5/ }));
      await user.click(screen.getByRole('button', { name: 'Add' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(put).toHaveBeenCalledWith('claude', 'opus-5', { hops: [hop] }));
    });

    it('allows an eligible API key outside defaults to save an exact unlisted target', async () => {
      const user = userEvent.setup();
      const hop = { source_id: sources[0].id, model_id: 'unlisted-model' };
      const put = vi.spyOn(modelsApi, 'putAgentChain').mockResolvedValue(mutation({
        ...chain, manual_override: { hops: [hop] }, current: hop,
        chain: [{ ...chain.chain[0], ...hop, health: 'healthy', runnable: true, retry_at: null }],
      }));
      renderEmptyRoute({ ...agent, sources: {
        order: [], eligibility: [{ source_id: sources[0].id, eligible: true }],
      } }, [sources[0]]);

      await user.click(await screen.findByRole('radio', { name: 'Set separately' }));
      await user.click(screen.getByRole('button', { name: 'Add a hop' }));
      await user.click(screen.getByRole('button', { name: 'Enter a model ID manually' }));
      await user.type(screen.getByLabelText('Exact model ID'), hop.model_id);
      await user.click(screen.getByRole('button', { name: 'Add' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));

      await waitFor(() => expect(put).toHaveBeenCalledWith('claude', 'opus-5', { hops: [hop] }));
      expect(sources[0].models).toEqual([]);
    });

    it.each([
      { name: 'no sources', available: [], eligible: true },
      { name: 'an eligible subscription with no known models', available: [sources[1]], eligible: true },
      { name: 'an eligible subscription with only retired models', available: [{ ...alternateSubscription, models: alternateSubscription.models.map((model) => ({ ...model, retired: true })) }], eligible: true },
      { name: 'ineligible API-key and subscription sources', available: [sources[0], alternateSubscription], eligible: false },
    ])('keeps the unconfigured view without Edit for $name', async ({ available, eligible }) => {
      renderEmptyRoute({ ...agent, sources: {
        order: [], eligibility: available.map((source) => ({ source_id: source.id, eligible })),
      } }, available);

      await screen.findByRole('button', { name: 'Configure default routing' });
      expect(screen.queryByRole('button', { name: 'Edit route' })).toBeNull();
      expect(screen.getByRole('button', { name: 'Save' })).toHaveProperty('disabled', true);
      expect(screen.queryByRole('button', { name: 'Add a hop' })).toBeNull();
      expect(screen.queryByRole('button', { name: 'Restore automatic' })).toBeNull();
    });

    it('reads legacy empty storage only as server-normalized inheritance with no admissible targets', async () => {
      renderEmptyRoute({ ...agent, sources: { order: [], eligibility: [] } }, []);
      await screen.findByRole('button', { name: 'Configure default routing' });
      expect(mode('Follow default routing').getAttribute('aria-checked')).toBe('true');
      expect(screen.getByText(/No provider in default routing lists this model/)).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Restore automatic' })).toBeNull();
      expect(screen.getByRole('button', { name: 'Save' })).toHaveProperty('disabled', true);
      expect(screen.queryByText(/saved route is empty/)).toBeNull();
    });

    it('cannot save an empty newly opened editor as Manual', async () => {
      renderEmptyRoute({ ...agent, sources: {
        order: [], eligibility: [{ source_id: sources[0].id, eligible: true }],
      } }, [sources[0]]);
      await userEvent.setup().click(await screen.findByRole('radio', { name: 'Set separately' }));
      await screen.findByRole('button', { name: 'Add a hop' });
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
      expect(screen.queryByText(/saved route is empty/)).toBeNull();
    });
  });

  describe('last-hop clear inherits routing', () => {
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    const unconfigured: AgentChain = { ...inherited, route_origin: null, current: null, chain: [], supply_state: 'interrupted' };
    const clear = async (user: ReturnType<typeof userEvent.setup>) => {
      await screen.findAllByRole('button', { name: 'Remove hop' });
      await user.click(screen.getAllByRole('button', { name: 'Remove hop' })[0]);
      await user.click(screen.getByRole('button', { name: 'Remove hop' }));
    };

    it('previews clear from manual, undoes only the previous unsaved draft and cancels without writes', async () => {
      const user = userEvent.setup();
      const preview = vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(inherited);
      const put = vi.spyOn(modelsApi, 'putAgentChain');
      const restore = vi.spyOn(modelsApi, 'restoreAgentChain');
      const close = vi.fn();
      renderDialog(vi.fn(), close);
      await clear(user);
      await screen.findByText('After saving: follows default routing');
      expect(preview).toHaveBeenCalledWith('claude', 'opus-5', { manual_override: null });
      expect(mode('Follow default routing').getAttribute('aria-checked')).toBe('true');
      expect(document.querySelectorAll('.model-hub-route-hop-model')).toHaveLength(2);
      expect(screen.queryByRole('button', { name: 'Remove hop' })).toBeNull();
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
      await user.click(pendingUndo());
      expect(screen.getAllByRole('button', { name: 'Remove hop' })).toHaveLength(1);
      expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
      await user.click(screen.getByRole('button', { name: 'Remove hop' }));
      await screen.findByText('After saving: follows default routing');
      await user.click(within(document.querySelector<HTMLElement>('.model-hub-route-foot')!).getByRole('button', { name: 'Cancel changes' }));
      await screen.findAllByRole('button', { name: 'Remove hop' });
      expect(close).not.toHaveBeenCalled();
      expect(put).not.toHaveBeenCalled();
      expect(restore).not.toHaveBeenCalled();
      expect(chain.manual_override?.hops).toHaveLength(2);
    });

    it('clearing an unsaved pin of inherited routing returns to it locally', async () => {
      const user = userEvent.setup();
      const preview = vi.spyOn(modelsApi, 'previewAgentChain');
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(inherited);
      render(<I18nextProvider i18n={i18n}><RouteChainDialog selection={{ agent, modelId: 'opus-5', read: readyRegion(inherited) }} sources={sources} onClose={vi.fn()} readAgents={vi.fn()} readSources={vi.fn()} /></I18nextProvider>);
      await screen.findAllByText('opus-5');
      await user.click(mode('Set separately'));
      await clear(user);
      expect(preview).not.toHaveBeenCalled();
      expect(mode('Follow default routing').getAttribute('aria-checked')).toBe('true');
      expect(document.querySelectorAll('.model-hub-route-hop-model')).toHaveLength(2);
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
    });

    it('clears to no-key Unconfigured, confirms the exact DELETE guard once and closes after saving', async () => {
      const user = userEvent.setup();
      const gap = { backend: 'claude' as const, model_id: 'opus-5', agents: ['writer'] };
      const hop = { backend: 'claude' as const, menu_model: 'opus-5', ...chain.manual_override!.hops[0], position: 1 };
      vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(unconfigured);
      const restore = vi.spyOn(modelsApi, 'restoreAgentChain')
        .mockRejectedValueOnce(new ApiCallError('source_last_supplier', undefined, true, [gap], [], [hop]))
        .mockResolvedValueOnce(mutation(unconfigured, { removed_hops: [hop], interrupted: [gap] }));
      const put = vi.spyOn(modelsApi, 'putAgentChain');
      const committed = vi.fn();
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
      const close = vi.fn();
      render(<I18nextProvider i18n={i18n}><RouteChainDialog
        selection={{ agent: { ...agent, sources: { order: [], eligibility: [] } }, modelId: 'opus-5', read: readyRegion(chain) }}
        sources={[]} onClose={close} onCommitted={committed} readAgents={vi.fn()} readSources={vi.fn()}
      /></I18nextProvider>);
      await clear(user);
      await screen.findByText('After saving: no provider supplies it');
      expect(restore).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: 'Save' }));
      const guard = within(await screen.findByRole('dialog', { name: 'Save the route chain for opus-5' }));
      expect(guard.getByText('Agents pinned to it: writer')).toBeTruthy();
      await user.click(guard.getByRole('button', { name: 'Save anyway' }));
      await waitFor(() => expect(close).toHaveBeenCalledOnce());
      expect(restore.mock.calls).toEqual([
        ['claude', 'opus-5', undefined],
        ['claude', 'opus-5', { force: true, would_remove_hops: [hop], would_interrupt: [gap] }],
      ]);
      expect(committed).toHaveBeenCalledWith(mutation(unconfigured, { removed_hops: [hop], interrupted: [gap] }));
      expect(screen.queryByRole('dialog', { name: 'Save the route chain for opus-5' })).toBeNull();
      expect(put).not.toHaveBeenCalled();
    });

    it('keeps clear intent and Undo through a failed preview, retries without enabling stale Save', async () => {
      const user = userEvent.setup();
      const pending = deferred<AgentChain>();
      vi.spyOn(modelsApi, 'previewAgentChain').mockRejectedValueOnce(new Error('offline')).mockReturnValueOnce(pending.promise);
      const restore = vi.spyOn(modelsApi, 'restoreAgentChain');
      renderDialog();
      await clear(user);
      await screen.findByRole('alert');
      expect(pendingUndo()).toBeTruthy();
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
      expect(screen.queryByText('Own route', { exact: true })).toBeNull();
      await user.click(screen.getByRole('button', { name: 'Retry' }));
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
      await act(async () => pending.resolve({ ...inherited, route_origin: 'passthrough' }));
      await screen.findByText('After saving: forwarded as is');
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
      expect(restore).not.toHaveBeenCalled();
      await user.click(pendingUndo());
      expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
    });

    it.each(['undo', 'close'] as const)('invalidates a late clear preview after %s', async (action) => {
      const user = userEvent.setup();
      const pending = deferred<AgentChain>();
      vi.spyOn(modelsApi, 'previewAgentChain').mockReturnValue(pending.promise);
      const close = vi.fn();
      renderDialog(vi.fn(), close);
      await clear(user);
      const footer = within(document.querySelector<HTMLElement>('.model-hub-route-foot')!);
      expect((footer.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
      await user.click(action === 'undo'
        ? pendingUndo()
        : screen.getByRole('button', { name: 'Close' }));
      await act(async () => pending.resolve(inherited));
      expect(screen.queryByText('After saving: follows default routing')).toBeNull();
      if (action === 'undo') {
        expect(screen.getAllByRole('button', { name: 'Remove hop' })).toHaveLength(1);
        expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
        expect((footer.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
      } else expect(close).toHaveBeenCalledOnce();
    });

    it('invalidates old clear preview on Default routing navigation and keeps Undo through refresh failure', async () => {
      const user = userEvent.setup();
      const old = deferred<AgentChain>();
      const preview = vi.spyOn(modelsApi, 'previewAgentChain')
        .mockReturnValueOnce(old.promise).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(unconfigured);
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
      const openDefaults = vi.fn();
      const props = { selection: { agent, modelId: 'opus-5', read: readyRegion(chain) }, sources, onClose: vi.fn(), onOpenDefaults: openDefaults, readAgents: vi.fn(), readSources: vi.fn() };
      const view = (covered: boolean) => <I18nextProvider i18n={i18n}><RouteChainDialog {...props} covered={covered} /></I18nextProvider>;
      const { rerender } = render(view(false));
      await clear(user);
      await user.click(screen.getByRole('button', { name: 'Adjust default routing' }));
      expect(openDefaults).toHaveBeenCalledOnce();
      rerender(view(true));
      rerender(view(false));
      await screen.findByRole('alert');
      await act(async () => old.resolve(inherited));
      expect(screen.queryByText('After saving: follows default routing')).toBeNull();
      expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(true);
      await user.click(screen.getByRole('button', { name: 'Retry' }));
      await screen.findByText('After saving: no provider supplies it');
      expect(preview).toHaveBeenCalledTimes(3);
      await user.click(pendingUndo());
      expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
    });

    it.each(['en', 'zh'] as const)('renders inherited preview, failure, Undo and Save copy in %s', async (lng) => {
      const user = userEvent.setup();
      const locale = i18n.cloneInstance({ lng });
      const copy = (lng === 'en' ? en : zh).settings.models;
      const pending = deferred<AgentChain>();
      vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
      vi.spyOn(modelsApi, 'previewAgentChain').mockReturnValueOnce(pending.promise).mockResolvedValue(inherited);
      render(<I18nextProvider i18n={locale}><RouteChainDialog selection={{ agent, modelId: 'opus-5', read: readyRegion(chain) }} sources={sources} onClose={vi.fn()} readAgents={vi.fn()} readSources={vi.fn()} /></I18nextProvider>);
      await screen.findAllByRole('button', { name: copy.routeDialog.removeHop });
      await user.click(screen.getAllByRole('button', { name: copy.routeDialog.removeHop })[0]);
      await user.click(screen.getByRole('button', { name: copy.routeDialog.removeHop }));
      expect(screen.getByText(copy.routing.previewLoading)).toBeTruthy();
      const footer = within(document.querySelector<HTMLElement>('.model-hub-route-foot')!);
      expect(footer.getAllByRole('button').map((button) => button.textContent)).toEqual([copy.routing.cancelChanges, copy.routeDialog.save]);
      const note = within(document.querySelector<HTMLElement>('.model-hub-route-pending')!);
      expect((footer.getByRole('button', { name: copy.routeDialog.save }) as HTMLButtonElement).disabled).toBe(true);
      await act(async () => pending.reject(new Error('offline')));
      expect(screen.getByRole('alert').textContent).toContain(copy.routing.previewFailed);
      await user.click(screen.getByRole('button', { name: copy.routeDialog.retry }));
      await screen.findByText(copy.routing.preview.automatic);
      await user.click(note.getByRole('button', { name: copy.routeDialog.mode.undo }));
      expect(screen.getByText(copy.routing.undoDone)).toBeTruthy();
    });

    it('reconciles an ambiguous DELETE by inherited intent, retries only failed reads and never repeats the write', async () => {
      const user = userEvent.setup();
      const committed = vi.fn();
      vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(inherited);
      const restore = vi.spyOn(modelsApi, 'restoreAgentChain').mockRejectedValue(new Error('lost response'));
      const put = vi.spyOn(modelsApi, 'putAgentChain');
      renderDialog(committed);
      vi.mocked(modelsApi.getAgentChain).mockRejectedValueOnce(new Error('offline')).mockResolvedValue(unconfigured);
      await clear(user);
      await screen.findByText('After saving: follows default routing');
      await user.click(screen.getByRole('button', { name: 'Save' }));
      await user.click(await screen.findByRole('button', { name: 'Retry' }));
      await waitFor(() => expect(modelsApi.getAgentChain).toHaveBeenCalledTimes(2));
      await waitFor(() => expect((screen.getByRole('button', { name: 'Retry' }) as HTMLButtonElement).disabled).toBe(false));
      expect(committed).not.toHaveBeenCalled();
      await user.click(screen.getByRole('button', { name: 'Retry' }));
      await waitFor(() => expect(committed).toHaveBeenCalledWith({ chain: unconfigured, removed_hops: null, interrupted: null }));
      expect(restore).toHaveBeenCalledOnce();
      expect(put).not.toHaveBeenCalled();
    });
  });

  it('refreshes inherited routing after returning from Default routing', async () => {
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    const next: AgentChain = { ...inherited, chain: [chain.chain[1]] };
    const read = vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValueOnce(inherited).mockResolvedValue(next);
    const props = { selection: { agent, modelId: 'opus-5', read: readyRegion(inherited) }, sources, onClose: vi.fn(), readAgents: vi.fn(), readSources: vi.fn() };
    const view = (covered: boolean) => <I18nextProvider i18n={i18n}><RouteChainDialog {...props} covered={covered} /></I18nextProvider>;
    const { rerender } = render(view(false));
    await screen.findByRole('radio', { name: 'Follow default routing' });
    rerender(view(true));
    rerender(view(false));
    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(document.querySelectorAll('.model-hub-route-hop-model')).toHaveLength(1));
    expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
  });

  it('refreshes restore preview without losing the earlier manual draft', async () => {
    const user = userEvent.setup();
    vi.spyOn(modelsApi, 'getAgentChain').mockResolvedValue(chain);
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    const preview = vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValueOnce(inherited).mockResolvedValue({ ...inherited, chain: [chain.chain[0]] });
    const props = { selection: { agent, modelId: 'opus-5', read: readyRegion(chain) }, sources, onClose: vi.fn(), readAgents: vi.fn(), readSources: vi.fn() };
    const view = (covered: boolean) => <I18nextProvider i18n={i18n}><RouteChainDialog {...props} covered={covered} /></I18nextProvider>;
    const { rerender } = render(view(false));
    await screen.findAllByRole('button', { name: 'Remove hop' });
    await user.click(screen.getAllByRole('button', { name: 'Remove hop' })[0]);
    await user.click(mode('Follow default routing'));
    await screen.findByText('After saving: follows default routing');
    rerender(view(true));
    rerender(view(false));
    await waitFor(() => expect(preview).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(document.querySelectorAll('.model-hub-route-hop-model')).toHaveLength(1));
    expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('claude-opus-5');
    await user.click(pendingUndo());
    expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
  });

  it('previews restore, undoes to the unsaved manual draft, and cancels without writing', async () => {
    const user = userEvent.setup();
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'passthrough' };
    const preview = vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(inherited);
    const put = vi.spyOn(modelsApi, 'putAgentChain');
    const restore = vi.spyOn(modelsApi, 'restoreAgentChain');
    const close = vi.fn();
    renderDialog(vi.fn(), close);
    await screen.findAllByRole('button', { name: 'Remove hop' });
    await user.click(screen.getAllByRole('button', { name: 'Remove hop' })[0]);
    await user.click(mode('Follow default routing'));
    await screen.findByText('After saving: forwarded as is');
    expect(preview).toHaveBeenCalledWith('claude', 'opus-5', { manual_override: null });
    expect(document.querySelectorAll('.model-hub-route-hop-model')).toHaveLength(2);
    await user.click(pendingUndo());
    expect(screen.getAllByRole('button', { name: 'Remove hop' })).toHaveLength(1);
    expect(document.querySelector('.model-hub-route-hop-model')?.textContent).toBe('opus-5');
    await user.click(screen.getByRole('button', { name: 'Cancel changes' }));
    await screen.findAllByRole('button', { name: 'Remove hop' });
    expect(close).not.toHaveBeenCalled();
    expect(put).not.toHaveBeenCalled();
    expect(restore).not.toHaveBeenCalled();
  });

  it('saves restored intent with DELETE even when automatic hops equal the manual hops', async () => {
    const user = userEvent.setup();
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    vi.spyOn(modelsApi, 'previewAgentChain').mockResolvedValue(inherited);
    const restore = vi.spyOn(modelsApi, 'restoreAgentChain').mockResolvedValue(mutation(inherited));
    const put = vi.spyOn(modelsApi, 'putAgentChain');
    renderDialog();
    await user.click(await screen.findByRole('radio', { name: 'Follow default routing' }));
    await screen.findByText('After saving: follows default routing');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(restore).toHaveBeenCalledWith('claude', 'opus-5', undefined));
    expect(put).not.toHaveBeenCalled();
  });

  it('saving explicit pinning of identical inherited hops creates manual intent', async () => {
    const user = userEvent.setup();
    const inherited: AgentChain = { ...chain, manual_override: null, route_origin: 'automatic' };
    renderDialog();
    vi.mocked(modelsApi.getAgentChain).mockResolvedValue(inherited);
    // Reopen on a fresh mount so the initial read observes inherited intent.
    cleanup();
    const put = vi.spyOn(modelsApi, 'putAgentChain').mockResolvedValue(mutation(chain));
    render(<I18nextProvider i18n={i18n}><RouteChainDialog selection={{ agent, modelId: 'opus-5', read: readyRegion(inherited) }} sources={[]} onClose={vi.fn()} readAgents={vi.fn()} readSources={vi.fn()} /></I18nextProvider>);
    await user.click(await screen.findByRole('radio', { name: 'Set separately' }));
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(put).toHaveBeenCalledWith('claude', 'opus-5', { hops: chain.manual_override!.hops }));
  });

  it('accepts an exact unlisted API-key target without creating inventory', async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await user.click(await screen.findByRole('button', { name: 'Add a hop' }));
    // The pair is folded away until asked for; the picker opens on the list.
    expect(screen.queryByLabelText('Exact model ID')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Enter a model ID manually' }));
    expect(screen.getByLabelText('Provider').querySelectorAll('option')).toHaveLength(1);
    await user.type(screen.getByLabelText('Exact model ID'), 'unlisted-model');
    await user.click(screen.getByRole('button', { name: 'Add' }));
    expect([...document.querySelectorAll('.model-hub-route-hop-model')].at(-1)?.textContent).toBe('unlisted-model');
    expect((screen.getByRole('button', { name: 'Save' }) as HTMLButtonElement).disabled).toBe(false);
  });
  it("matches a suspended Direct attempt by persisted intent and ordered pairs", () => {
    const attempt = {
      backend: "claude" as const,
      modelId: "opus-5",
      stage: "initial" as const,
      manual_override: { hops: [{ source_id: "src_b", model_id: "opus-5" }, { source_id: "src_a", model_id: "claude-opus-5" }] },
      submitted: [
        { source_id: "src_b", model_id: "opus-5" },
        { source_id: "src_a", model_id: "claude-opus-5" },
      ],
    };
    expect(
      routeChainMatchesAttempt(
        {
          ...chain,
          manual_override: attempt.manual_override,
          chain: [chain.chain[1], chain.chain[0]],
        },
        attempt,
      ),
    ).toBe(true);
    expect(routeChainMatchesAttempt(chain, attempt)).toBe(false);
  });
  it("renders the exact read projection and keeps the current hop identifiable", async () => {
    renderDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });

    expect(screen.getByText("opus-5 · Route chain")).toBeTruthy();
    const current = document.querySelector('[data-current="true"]');
    expect(current?.textContent).toContain("Claude subscription");
    expect(current?.textContent).toContain("opus-5");
    const ordinals = [...document.querySelectorAll(".model-hub-route-ordinal")];
    expect(ordinals[0]?.className).toContain("model-hub-accent-pill--mint");
    expect(ordinals[1]?.className).toContain("model-hub-fill-0a");
    expect(screen.getAllByRole("button", { name: "Remove hop" })).toHaveLength(
      2,
    );
    expect(
      (screen.getByRole("button", { name: "Save" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("saves the changed ordered hop array and consumes the response envelope", async () => {
    const user = userEvent.setup();
    const onCommitted = vi.fn();
    const onClose = vi.fn();
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockResolvedValue(mutation());
    renderDialog(onCommitted, onClose);
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[0]);
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("claude", "opus-5", {
        hops: [{ source_id: "src_b", model_id: "opus-5" }],
      }),
    );
    expect(onCommitted).toHaveBeenCalledWith({
      chain,
      removed_hops: [],
      interrupted: [],
    });
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("MH-ROUTE-EDIT-001 replaces one hop in place and saves the exact order", async () => {
    const user = userEvent.setup();
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockResolvedValue(mutation());
    renderStockedDialog();
    const editButtons = await screen.findAllByRole("button", {
      name: "Edit hop",
    });

    await user.click(editButtons[0]);
    expect(
      [...document.querySelectorAll(".model-hub-route-candidate-model")].map(
        (element) => element.textContent,
      ),
    ).toEqual([
      "claude-haiku-5",
      "claude-opus-5",
      "claude-sonnet-5",
      "sonnet-5",
    ]);
    await user.type(
      screen.getByPlaceholderText("Search providers or models"),
      "claude-sonnet-5",
    );
    await user.click(screen.getByRole("button", { name: "Replace" }));

    await waitFor(() =>
      expect(
        [...document.querySelectorAll(".model-hub-route-hop-model")].map(
          (element) => element.textContent,
        ),
      ).toEqual(["claude-sonnet-5", "opus-5"]),
    );
    await user.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(put).toHaveBeenCalledWith("claude", "opus-5", {
        hops: [
          { source_id: "src_a", model_id: "claude-sonnet-5" },
          { source_id: "src_b", model_id: "opus-5" },
        ],
      }),
    );
  });

  it("closes through the owner after a successful save with impact", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    const removed = {
      backend: "claude" as const,
      menu_model: "opus-5",
      source_id: "src_a",
      model_id: "claude-opus-5",
      position: 1,
    };
    vi.spyOn(modelsApi, "putAgentChain").mockResolvedValue(
      mutation(chain, { removed_hops: [removed] }),
    );
    renderDialog(vi.fn(), onClose);
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[0]);
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("asks once in its own modal over the draft, then echoes the exact refusal plan", async () => {
    const user = userEvent.setup();
    const gap = {
      backend: "claude" as const,
      model_id: "opus-5",
      agents: ["writer"],
    };
    const hop = {
      backend: "claude" as const,
      menu_model: "opus-5",
      source_id: "src_a",
      model_id: "claude-opus-5",
      position: 1,
    };
    const refusal = () =>
      new ApiCallError("source_last_supplier", undefined, true, [gap], [], [hop]);
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockRejectedValueOnce(refusal())
      .mockRejectedValueOnce(refusal())
      .mockResolvedValueOnce(mutation());
    const onClose = vi.fn();
    renderDialog(vi.fn(), onClose);
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[1]);
    await user.click(screen.getByRole("button", { name: "Save" }));
    const dialog = await screen.findByRole("dialog", { name: "Save the route chain for opus-5" });
    const guard = within(dialog);
    expect(guard.getByText("Hops that will be removed")).toBeTruthy();
    expect(guard.getByText("1 hop")).toBeTruthy();
    // The hop names the supplier it went through, in the page's own mapping copy.
    expect(guard.getByText("API key → claude-opus-5 · Order #1")).toBeTruthy();
    expect(guard.getByText("Models that will be left with no provider")).toBeTruthy();
    expect(guard.getByText("Agents pinned to it: writer")).toBeTruthy();
    expect(guard.getByText("Some models will be left with no usable provider.")).toBeTruthy();

    // Cancel returns to the chain exactly as it was left, still saveable.
    await user.click(guard.getAllByRole("button", { name: "Cancel" }).at(-1)!);
    expect(screen.queryByRole("dialog", { name: "Save the route chain for opus-5" })).toBeNull();
    expect(screen.getAllByRole("button", { name: "Remove hop" })).toHaveLength(1);
    expect(put).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Save the route chain for opus-5" }))
        .getByRole("button", { name: "Save anyway" }),
    );

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(put).toHaveBeenLastCalledWith("claude", "opus-5", {
      hops: [{ source_id: "src_a", model_id: "claude-opus-5" }],
      force: true,
      would_remove_hops: [hop],
      would_interrupt: [gap],
    });
  });

  it("resends a confirmed save with the recomputed plan instead of asking again", async () => {
    const user = userEvent.setup();
    const gap = { backend: "claude" as const, model_id: "opus-5", agents: ["writer"] };
    const firstHop = {
      backend: "claude" as const,
      menu_model: "opus-5",
      source_id: "src_a",
      model_id: "claude-opus-5",
      position: 1,
    };
    const nextHop = { ...firstHop, position: 2 };
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockRejectedValueOnce(new ApiCallError("source_last_supplier", undefined, true, [gap], [], [firstHop]))
      .mockRejectedValueOnce(new ApiCallError("source_last_supplier", undefined, true, [gap], [], [nextHop]))
      .mockResolvedValueOnce(mutation());
    const onClose = vi.fn();
    renderDialog(vi.fn(), onClose);
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[1]);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(
      within(await screen.findByRole("dialog", { name: "Save the route chain for opus-5" }))
        .getByRole("button", { name: "Save anyway" }),
    );

    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(put).toHaveBeenCalledTimes(3);
    expect(put.mock.calls[1][2]).toMatchObject({ force: true, would_remove_hops: [firstHop] });
    expect(put.mock.calls[2][2]).toMatchObject({ force: true, would_remove_hops: [nextHop] });
    expect(screen.queryByRole("dialog", { name: "Save the route chain for opus-5" })).toBeNull();
  });

  it("re-reads the exact chain after an unconfirmed write and never retries the PUT", async () => {
    const user = userEvent.setup();
    const committedChain: AgentChain = {
      ...chain,
      manual_override: { hops: [{ source_id: "src_b", model_id: "opus-5" }] },
      current: { source_id: "src_b", model_id: "opus-5" },
      chain: [chain.chain[1]],
    };
    const read = vi
      .spyOn(modelsApi, "getAgentChain")
      .mockResolvedValueOnce(chain)
      .mockResolvedValueOnce(committedChain);
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockRejectedValueOnce(new TypeError("response lost"));
    const onClose = vi.fn();
    renderDialog(vi.fn(), onClose);
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[0]);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    await waitFor(() => expect(read).toHaveBeenCalledWith("claude", "opus-5"));
    expect(put).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
  });

  it("installs a nonmatching D-36 observation without treating it as a retryable write", async () => {
    const user = userEvent.setup();
    const observed: AgentChain = {
      ...chain,
      manual_override: { hops: [{ source_id: "src_a", model_id: "claude-opus-5" }] },
      chain: [chain.chain[0]],
      current: null,
      supply_state: "interrupted",
    };
    const read = vi
      .spyOn(modelsApi, "getAgentChain")
      .mockResolvedValueOnce(chain)
      .mockResolvedValueOnce(observed);
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockRejectedValueOnce(new TypeError("response lost"));
    const onObserved = vi.fn();
    render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog
          selection={{ agent, modelId: "opus-5", read: readyRegion(chain) }}
          sources={sources}
          onClose={vi.fn()}
          onObserved={onObserved}
          readAgents={vi.fn().mockResolvedValue(observation([agent]))}
          readSources={vi.fn().mockResolvedValue(observation(sources))}
        />
      </I18nextProvider>,
    );
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[0]);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Retry" }));

    await waitFor(() => expect(read).toHaveBeenCalledTimes(2));
    expect(put).toHaveBeenCalledTimes(1);
    expect(onObserved).toHaveBeenCalledWith(observed);
    expect(screen.getByText("The save outcome is not confirmed")).toBeTruthy();
  });

  it("runs D-36 Agents-first and retries only a failed Source member", async () => {
    const user = userEvent.setup();
    const nonmatching: AgentChain = {
      ...chain,
      manual_override: { hops: [{ source_id: "src_a", model_id: "claude-opus-5" }] },
      chain: [chain.chain[0]],
      current: null,
      supply_state: "interrupted",
    };
    const agentRead = deferred<RouteCollectionObservation<AgentSupply[]>>();
    const readAgents = vi.fn().mockReturnValue(agentRead.promise);
    const readSources = vi
      .fn()
      .mockRejectedValueOnce(new Error("sources unread"))
      .mockResolvedValueOnce(observation(sources));
    const readChain = vi
      .spyOn(modelsApi, "getAgentChain")
      .mockResolvedValueOnce(chain)
      .mockResolvedValueOnce(nonmatching)
      .mockResolvedValueOnce(nonmatching);
    const put = vi
      .spyOn(modelsApi, "putAgentChain")
      .mockRejectedValueOnce(new TypeError("response lost"));
    render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog
          selection={{ agent, modelId: "opus-5", read: readyRegion(chain) }}
          sources={sources}
          onClose={vi.fn()}
          readAgents={readAgents}
          readSources={readSources}
        />
      </I18nextProvider>,
    );
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getAllByRole("button", { name: "Remove hop" })[0]);
    await user.click(screen.getByRole("button", { name: "Save" }));
    await user.click(await screen.findByRole("button", { name: "Retry" }));
    expect(readChain).toHaveBeenCalledTimes(1);
    expect(readSources).not.toHaveBeenCalled();

    agentRead.resolve(observation([agent]));
    expect(
      await screen.findByText("The route could not be read right now"),
    ).toBeTruthy();
    expect(readChain).toHaveBeenCalledTimes(2);
    expect(readSources).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(readSources).toHaveBeenCalledTimes(2));
    expect(readChain).toHaveBeenCalledTimes(2);
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(readChain).toHaveBeenCalledTimes(3));
    expect(readSources).toHaveBeenCalledTimes(2);
    expect(put).toHaveBeenCalledTimes(1);
  });

  it("returns an invalidated pending draft to editing after a named rejection", async () => {
    const user = userEvent.setup();
    const pending = deferred<AgentChainMutation>();
    const { agent: editableAgent, sources: editableSources } = stocked();
    vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(chain);
    vi.spyOn(modelsApi, "putAgentChain").mockReturnValue(pending.promise);
    const props = {
      selection: {
        agent: editableAgent,
        modelId: "opus-5",
        read: readyRegion(chain),
      },
      onClose: vi.fn(),
      readAgents: vi.fn().mockResolvedValue(observation([editableAgent])),
      readSources: vi.fn().mockResolvedValue(observation(editableSources)),
    };
    const page = render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog {...props} sources={editableSources} />
      </I18nextProvider>,
    );
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));
    await user.click(screen.getByRole("button", { name: "Add" }));
    await user.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findAllByText("Saving route chain…")).toHaveLength(2);

    const refreshedSources = editableSources.map((source) =>
      source.id === "src_a"
        ? { ...source, models: source.models.map((model, index) => index === 0 ? model : { ...model, retired: true }) }
        : source,
    );
    page.rerender(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog {...props} sources={refreshedSources} />
      </I18nextProvider>,
    );
    await act(async () => {
      pending.reject(new ApiCallError("invalid_route"));
      await pending.promise.catch(() => undefined);
    });

    expect(
      await screen.findAllByText(
        "This edited hop is unavailable after the refresh. Replace or remove it before saving.",
      ),
    ).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Remove hop" })).toHaveLength(3);
    expect(
      (screen.getByRole("button", { name: "Save" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("names both candidate columns and prints each source once per group", async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });

    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    expect(screen.getAllByText("Provider").length).toBeGreaterThan(0);
    expect(screen.getByText("Model")).toBeTruthy();
    // Both halves of a candidate are legible: the model id AND which source
    // supplies it. The source column is what a sizing rework once dropped, so
    // the assertion is over the rendered groups, not over the mere presence of
    // the name somewhere in the panel. It is named once per group and on the
    // group itself — a name drawn into the first row leaves the column blank
    // for every row after it, and blank again for all of them once that row has
    // scrolled away.
    const groups = [...document.querySelectorAll(".model-hub-route-selector-group")];
    expect(
      groups.map((group) => [
        group.querySelector("[cmdk-group-heading]")?.textContent,
        [...group.querySelectorAll(".model-hub-route-candidate-model")].map((cell) => cell.textContent),
      ]),
    ).toEqual([
      ["API key", ["claude-haiku-5", "claude-sonnet-5"]],
      ["Claude subscription", ["sonnet-5"]],
    ]);
    // And the name is not also duplicated into a row, which is what would put
    // it back on the list's scroll.
    expect(document.querySelector(".model-hub-route-candidate-source")).toBeNull();
  });

  it("narrows the candidates to what was typed without claiming none exist", async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    await user.type(
      screen.getByPlaceholderText("Search providers or models"),
      "subscription",
    );

    expect(
      [...document.querySelectorAll(".model-hub-route-candidate-model")].map(
        (cell) => cell.textContent,
      ),
    ).toEqual(["sonnet-5"]);

    await user.clear(screen.getByPlaceholderText("Search providers or models"));
    await user.type(
      screen.getByPlaceholderText("Search providers or models"),
      "gpt",
    );

    expect(screen.getByText("No provider or model matches that")).toBeTruthy();
    expect(
      (screen.getByRole("button", { name: "Add" }) as HTMLButtonElement)
        .disabled,
    ).toBe(true);
  });

  it("keeps the candidate list scrollable while the dialog locks the page", async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    // The dialog locks page scrolling through `react-remove-scroll`, which
    // cancels wheel events outside its own lock and shards. The selector is
    // portalled to `document.body`, so it is outside both unless it owns a lock
    // of its own — and when it does not, the panel keeps its `overflow-y: auto`
    // and its overflowing content while the wheel silently does nothing. Only
    // the event outcome can see that, so it is measured here rather than
    // inferred from the CSS. jsdom has no layout, so the scrollability the
    // browser gets from that CSS is stated explicitly.
    const list = document.querySelector<HTMLElement>(
      ".model-hub-route-selector-list",
    );
    expect(list).not.toBeNull();
    (list as HTMLElement).style.overflowY = "auto";
    Object.defineProperty(list, "scrollHeight", {
      value: 1000,
      configurable: true,
    });
    Object.defineProperty(list, "clientHeight", {
      value: 200,
      configurable: true,
    });
    const wheelPrevented = (node: Element) => {
      const event = new WheelEvent("wheel", {
        bubbles: true,
        cancelable: true,
        deltaY: 240,
      });
      node.dispatchEvent(event);
      return event.defaultPrevented;
    };

    expect(
      wheelPrevented(document.querySelector(".model-hub-route-candidate")!),
    ).toBe(false);
    expect(
      wheelPrevented(document.body.appendChild(document.createElement("div"))),
    ).toBe(true);
  });

  // The panel is one flexible list plus bands that cannot shrink, so whatever a
  // new band takes, it takes from the list — which is how the manual
  // source/model pair once squeezed it to a sliver. `modelHubSurface.css` now
  // carries a term per band in `--model-hub-route-selector-min`, and the style
  // policy checks that arithmetic; what arithmetic cannot see is a band nobody
  // wrote a term for. This is that half: every in-flow child of the column is
  // either the list or a band the budget already pays for.
  it("leaves no band in the add-hop panel outside the height budget", async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    // Each band the column draws, in order, against the term that pays for it.
    const budgeted: Array<[string, string]> = [
      ["[cmdk-input-wrapper]", "--model-hub-route-selector-search-height"],
      [".model-hub-route-selector-head", "--model-hub-route-selector-head-height"],
      [".model-hub-route-selector-list", "--model-hub-route-selector-list-min"],
      [".model-hub-route-selector-manual", "--model-hub-route-selector-manual-height"],
      [".model-hub-route-selector-foot", "--model-hub-route-selector-foot-height"],
    ];
    const census = (root: string, bands: Array<[string, string]>) => {
      const parent = document.querySelector<HTMLElement>(root);
      expect(parent, `${root} is not rendered`).not.toBeNull();
      const inFlow = [...parent!.children].filter(
        // cmdk's own accessible label is absolutely positioned, so it costs the
        // column nothing and needs no term.
        (child) => getComputedStyle(child).position !== "absolute",
      );
      expect(inFlow.map((child) => (
        bands.find(([selector]) => child.matches(selector))?.[1] ?? `unbudgeted: ${child.outerHTML.slice(0, 80)}`
      ))).toEqual(bands.map(([, term]) => term));
    };
    census(".model-hub-route-selector-command", budgeted);

    // The rare path is folded, so its fields are a band only once opened — and
    // then they are one too, not free space taken out of the list.
    await user.click(screen.getByRole("button", { name: "Enter a model ID manually" }));
    census(".model-hub-route-selector-manual", [
      [".model-hub-route-selector-manual-toggle", "--model-hub-route-selector-manual-height"],
      [".model-hub-route-custom", "--model-hub-route-selector-manual-fields-height"],
    ]);

    // ...and those are the budget's own terms, not a list this test agrees with
    // itself about: the fixed bands are what the list's floor is measured
    // against, and the remaining term is that floor.
    const css = readFileSync(join(__dirname, "modelHubSurface.css"), "utf8");
    const budget = css.match(/--model-hub-route-selector-bands:([^;]*);/)?.[1] ?? "";
    for (const [selector, term] of [...budgeted, ["", "--model-hub-route-selector-manual-fields-height"] as const]) {
      expect(selector === ".model-hub-route-selector-list" ? css : budget).toContain(`var(${term})`);
    }
  });

  // A subscription-only inventory has no model ID to type by hand, so the
  // disclosure is not rendered — and must not be budgeted either. A term held
  // for a row that is not on screen is 30px the panel refuses to give back, and
  // it comes out of the bottom of the screen where the confirm button is.
  it("drops the manual band from the budget where nothing can be typed", async () => {
    const user = userEvent.setup();
    renderStockedDialog((stockedSources) =>
      stockedSources.map((source) => ({ ...source, kind: "subscription" as const })));
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    const panel = document.querySelector<HTMLElement>(".model-hub-route-selector");
    expect(panel).not.toBeNull();
    expect(panel!.querySelector(".model-hub-route-selector-manual")).toBeNull();
    expect(panel!.className).not.toContain("model-hub-route-selector--manual");
    // ...and the candidates are still there: this is a shorter panel, not an
    // empty one.
    expect(document.querySelectorAll(".model-hub-route-candidate").length).toBeGreaterThan(0);
  });

  // cmdk answers Enter on its own root: it selects the highlighted candidate and
  // prevents the default, which for a focused button is that button's own
  // activation. A disclosure inside the command column has to keep the key it is
  // focused for, or the rare path is reachable by pointer only.
  it("opens the manual pair from the keyboard, where cmdk owns Enter", async () => {
    const user = userEvent.setup();
    renderStockedDialog();
    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    const toggle = screen.getByRole("button", { name: "Enter a model ID manually" });
    toggle.focus();
    await user.keyboard("{Enter}");
    expect(screen.queryByLabelText("Exact model ID")).not.toBeNull();

    // And the same key folds it again, rather than reaching the list below.
    await user.keyboard("{Enter}");
    expect(screen.queryByLabelText("Exact model ID")).toBeNull();
  });

  it("announces the one-based position of the hop focused after removal", async () => {
    const user = userEvent.setup();
    const threeHopChain: AgentChain = {
      ...chain,
      chain: [
        chain.chain[0],
        chain.chain[1],
        {
          ...chain.chain[0],
          source_id: "src_c",
          model_id: "claude-haiku-5",
        },
      ],
    };
    vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(threeHopChain);
    render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog
          selection={{ agent, modelId: "opus-5", read: readyRegion(threeHopChain) }}
          sources={sources}
          onClose={vi.fn()}
          readAgents={vi.fn().mockResolvedValue(observation([agent]))}
          readSources={vi.fn().mockResolvedValue(observation(sources))}
        />
      </I18nextProvider>,
    );
    const removeButtons = await screen.findAllByRole("button", {
      name: "Remove hop",
    });

    await user.click(removeButtons[1]);

    expect(screen.getByText("Moved to hop 2.")).toBeTruthy();
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getAllByRole("button", { name: "Reorder this hop" })[1],
      ),
    );
  });

  it("cancels only the active grab and preserves the earlier unsaved draft", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderDialog(vi.fn(), onClose);
    const grips = await screen.findAllByRole("button", {
      name: "Reorder this hop",
    });

    await user.click(grips[0]);
    await user.keyboard("{Space}");
    await user.keyboard("{ArrowDown}");
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getAllByRole("button", { name: "Reorder this hop" })[1],
      ),
    );
    await user.keyboard("{Space}");
    expect(
      screen.getAllByRole("button", { name: "Reorder this hop" })[1]
        .getAttribute("aria-grabbed"),
    ).toBe("false");
    const unsavedOrder = ["Claude subscription", "API key"];
    expect(
      [...document.querySelectorAll(".model-hub-route-hop-name")].map(
        (node) => node.textContent,
      ),
    ).toEqual(unsavedOrder);
    expect(
      (screen.getByRole("button", { name: "Save" }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);

    await user.keyboard("{Space}");
    expect(
      screen.getAllByRole("button", { name: "Reorder this hop" })[1]
        .getAttribute("aria-grabbed"),
    ).toBe("true");
    await user.keyboard("{ArrowUp}");
    expect(screen.getByText("Moved to hop 1.")).toBeTruthy();
    await waitFor(() =>
      expect(document.activeElement).toBe(
        screen.getAllByRole("button", { name: "Reorder this hop" })[0],
      ),
    );
    await user.keyboard("{Escape}");
    expect(onClose).not.toHaveBeenCalled();
    expect(
      screen.getByText("Reorder cancelled. Restored to hop 2."),
    ).toBeTruthy();
    expect(
      [...document.querySelectorAll(".model-hub-route-hop-name")].map(
        (node) => node.textContent,
      ),
    ).toEqual(unsavedOrder);
    const restoredGrips = screen.getAllByRole("button", {
      name: "Reorder this hop",
    });
    expect(restoredGrips[1].getAttribute("aria-grabbed")).toBe("false");
    await waitFor(() => expect(document.activeElement).toBe(restoredGrips[1]));
    expect(
      (screen.getByRole("button", { name: "Save" }) as HTMLButtonElement)
        .disabled,
    ).toBe(false);
  });

  it("keeps the native Escape dismissal when no hop is grabbed", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderDialog(vi.fn(), onClose);
    await screen.findAllByRole("button", { name: "Reorder this hop" });

    await user.keyboard("{Escape}");

    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("offers and saves exact transport members from test_models instead of grouped source.models display rows", async () => {
    const user = userEvent.setup();
    const groupedSource: Source = {
      ...sources[0],
      id: "src_gemini",
      kind: "subscription",
      vendor: "gemini",
      display_name: "Gemini",
      protocol: "openai_chat",
      models: [
        {
          id: "gemini-4-hydrogen",
          display_name: "Gemini 4 Hydrogen",
          origin: "discovered",
          reasoning_efforts: ["low", "medium", "high", "xhigh"],
          reasoning_efforts_source: "upstream",
        },
      ],
      test_models: [
        { id: "opaque-member-x7", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
        { id: "opaque-member-y9", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null },
        { id: "opaque-member-retired", origin: "discovered", reasoning_efforts: [], reasoning_efforts_source: null, retired: true },
      ],
    };
    const geminiAgent: AgentSupply = {
      ...agent,
      sources: {
        order: ["src_gemini"],
        eligibility: [{ source_id: "src_gemini", eligible: true }],
      },
    };
    const savedExactChain: AgentChain = {
      ...chain,
      model_id: "gemini-4-hydrogen",
      route_origin: "manual",
      manual_override: { hops: [{ source_id: "src_gemini", model_id: "opaque-member-x7" }] },
      chain: [
        {
          ...chain.chain[0],
          source_id: "src_gemini",
          model_id: "opaque-member-x7",
        },
      ],
      current: { source_id: "src_gemini", model_id: "opaque-member-x7" },
    };
    const updatedChain: AgentChain = {
      ...savedExactChain,
      manual_override: {
        hops: [
          { source_id: "src_gemini", model_id: "opaque-member-x7" },
          { source_id: "src_gemini", model_id: "opaque-member-y9" },
        ],
      },
      chain: [
        savedExactChain.chain[0],
        { ...savedExactChain.chain[0], model_id: "opaque-member-y9" },
      ],
    };
    vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(savedExactChain);
    const save = vi.spyOn(modelsApi, "putAgentChain").mockResolvedValue({
      chain: updatedChain,
      removed_hops: [],
      interrupted: [],
    });

    render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog
          selection={{ agent: geminiAgent, modelId: "gemini-4-hydrogen", read: readyRegion(savedExactChain) }}
          sources={[groupedSource]}
          onClose={vi.fn()}
          readAgents={vi.fn().mockResolvedValue(observation([geminiAgent]))}
          readSources={vi.fn().mockResolvedValue(observation([groupedSource]))}
        />
      </I18nextProvider>,
    );

    await screen.findAllByRole("button", { name: "Remove hop" });
    await user.click(screen.getByRole("button", { name: "Add a hop" }));

    // Picker offers the exact transport member, never the grouped display row or retired member.
    expect(screen.getByRole("option", { name: "opaque-member-y9" })).toBeTruthy();
    expect(screen.queryByRole("option", { name: "gemini-4-hydrogen" })).toBeNull();
    expect(screen.queryByRole("option", { name: "opaque-member-retired" })).toBeNull();

    await user.click(screen.getByRole("option", { name: "opaque-member-y9" }));
    await user.click(screen.getByRole("button", { name: "Add" }));
    await user.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save).toHaveBeenCalledWith(
      "claude",
      "gemini-4-hydrogen",
      {
        hops: [
          { source_id: "src_gemini", model_id: "opaque-member-x7" },
          { source_id: "src_gemini", model_id: "opaque-member-y9" },
        ],
      },
    );
  });

  it("offers no selectable targets when a grouped subscription Source has empty test_models", async () => {
    const user = userEvent.setup();
    const emptyTransportSource: Source = {
      ...sources[0],
      id: "src_gemini",
      kind: "subscription",
      vendor: "gemini",
      display_name: "Gemini",
      protocol: "openai_chat",
      models: [
        {
          id: "gemini-4-hydrogen",
          display_name: "Gemini 4 Hydrogen",
          origin: "discovered",
          reasoning_efforts: ["low", "medium", "high", "xhigh"],
          reasoning_efforts_source: "upstream",
        },
      ],
      test_models: [],
    };
    const geminiAgent: AgentSupply = {
      ...agent,
      sources: {
        order: ["src_gemini"],
        eligibility: [{ source_id: "src_gemini", eligible: true }],
      },
    };
    const savedExactChain: AgentChain = {
      ...chain,
      model_id: "gemini-4-hydrogen",
      route_origin: "manual",
      manual_override: { hops: [{ source_id: "src_gemini", model_id: "opaque-member-x7" }] },
      chain: [
        {
          ...chain.chain[0],
          source_id: "src_gemini",
          model_id: "opaque-member-x7",
        },
      ],
      current: { source_id: "src_gemini", model_id: "opaque-member-x7" },
    };
    vi.spyOn(modelsApi, "getAgentChain").mockResolvedValue(savedExactChain);

    render(
      <I18nextProvider i18n={i18n}>
        <RouteChainDialog
          selection={{ agent: geminiAgent, modelId: "gemini-4-hydrogen", read: readyRegion(savedExactChain) }}
          sources={[emptyTransportSource]}
          onClose={vi.fn()}
          readAgents={vi.fn().mockResolvedValue(observation([geminiAgent]))}
          readSources={vi.fn().mockResolvedValue(observation([emptyTransportSource]))}
        />
      </I18nextProvider>,
    );

    await screen.findAllByRole("button", { name: "Remove hop" });
    const addButton = screen.getByRole("button", { name: "Add a hop" });
    expect(addButton.getAttribute("aria-describedby")).toBe("model-hub-route-add-none");
    expect(document.getElementById("model-hub-route-add-none")?.textContent).toBeTruthy();

    await user.click(addButton);
    expect(screen.queryAllByRole("option")).toEqual([]);
    expect(screen.queryByRole("option", { name: "gemini-4-hydrogen" })).toBeNull();
    expect((screen.getByRole("button", { name: "Add" }) as HTMLButtonElement).disabled).toBe(true);
  });
});
