/* @vitest-environment jsdom */

import { useState } from 'react';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { MemoryRouter, useLocation } from 'react-router-dom';

import type { VibeAgentBrief } from '../../context/ApiContext';
import { BotsContext, type BotsState } from '../../context/BotsContext';
import type { AgentBotSummary, Bot } from '../../lib/bots';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { capabilitiesFor } from '../../lib/testing/instanceRoleCapabilities';
import type { InstanceRole } from '../../lib/sessionInfo';
import { ToastContext } from '../../context/ToastContext';
import { ApiCallError, modelsApi } from '../settings/models/modelsApi';
import type { AgentSupply, BackendModel, ModelCandidate, PickerAgentCatalog } from '../settings/models/types';
import { AgentRoutePicker } from './AgentRoutePicker';
import type { AgentRoutePatch, AgentRouteValue } from './AgentRoutePicker';

// The Add model dialog and Vibey hint helpers load on demand; have their code here before a case opens them.
beforeAll(async () => {
  await Promise.all([
    import('../settings/models/AddModelsDialog'),
    import('../settings/models/vibeyModelHint'),
  ]);
});

vi.mock('react-i18next', () => ({
  // The key, plus the Source names a hint interpolates, so a test can read both.
  useTranslation: () => ({
    t: (key: string, options?: { sources?: string }) => (options?.sources ? `${key}:${options.sources}` : key),
  }),
}));

// What the Sources read answers: names by id, or null when the role may not read them.
let sourceNames: Record<string, string> | null = null;
vi.mock('../../lib/useSourceNames', () => ({ useSourceNames: () => sourceNames }));

// One client for every render, as the real context provides: the picker's
// catalog read keys on it, so a fresh object per render would re-read on its own.
// The Hub read answers per test; `useAddModelPath` owns what it means.
let hubMode: 'hub' | 'direct' = 'direct';
// Whether the next catalog read finds Model Hub unreadable (the native list, marked unread).
let hubUnread = false;
// When set, the test drives the real direct assistant_trial catalog reader end to end.
// `undefined` uses the default stub; `null` simulates a transient unread catalog response.
let directTrialPayload: PickerAgentCatalog | null | undefined = undefined;
const updateHomePreferences = vi.fn().mockResolvedValue({
  setup_later_on: null,
  setup_not_needed: [],
  tip_hidden_on: null,
  tips_enabled: true,
});
const API = {
  readModelHubAgentCatalogForModelPicker: (backend: string) =>
    Promise.resolve(directTrialPayload !== undefined ? directTrialPayload : { backend, mode: hubMode }),
  updateHomePreferences,
};
vi.mock('../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ApiContext')>()),
  useApi: () => API,
}));

// What the catalog answers for this render. A Hub catalog states one entry per
// model, so a test can say "this model has no efforts" the same way the server
// does — and an empty default keeps the backend fallback in play.
let catalogModels: string[] | null = null;
let catalogReasoning: Record<string, { value: string; label: string }[]> = {};
let catalogMenus: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }> = {};
let catalogLabels: Record<string, string> = {};
// The models a Hub catalog asks for their vendor's fast tier on, and those whose
// last fast response did not confirm it ran.
let catalogFast: string[] = [];
let catalogFastUnconfirmed: string[] = [];
// How many catalog reads were made, and whether the next ones wait to be answered.
let catalogReads = 0;
let deferReads = false;
const pendingReads: (() => void)[] = [];

// The model column is fetched per backend; serve it synchronously so the test is
// about the route state, not about the catalog request.
vi.mock('../../lib/backendModels', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../lib/backendModels')>();
  return {
    ...actual,
    loadBackendModelsWithRefresh: (
      api: unknown,
      backend: string,
      onLoaded: (payload: {
        models: string[];
        modelLabels?: Record<string, string>;
        reasoningOptions?: Record<string, { value: string; label: string }[]>;
        effortMenus?: Record<string, { omitted: string[]; not_on: Record<string, string[]>; aliases?: Record<string, string> }>;
        fastModels?: string[];
        fastUnconfirmed?: string[];
        hubUnread?: true;
        catalogSource?: 'assistant_trial';
        catalogRefreshPending?: boolean;
      }) => void,
      onInitialError?: () => void,
    ) => {
      catalogReads += 1;
      if (directTrialPayload !== undefined) {
        return actual.loadBackendModelsWithRefresh(
          api as Parameters<typeof actual.loadBackendModelsWithRefresh>[0],
          backend,
          onLoaded,
          onInitialError,
        );
      }
      const answer = () => onLoaded({
        models: catalogModels ?? ['sonnet', 'opus'],
        modelLabels: catalogLabels,
        reasoningOptions: catalogReasoning,
        // As the real loader answers: only a Hub catalog carries effort menus.
        ...(hubUnread
          ? { hubUnread: true as const }
          : hubMode === 'hub'
            ? { effortMenus: catalogMenus, fastModels: catalogFast, fastUnconfirmed: catalogFastUnconfirmed }
            : {}),
        catalogRefreshPending: false,
      });
      if (deferReads) pendingReads.push(answer);
      else answer();
      return () => {};
    },
  };
});

/** The open menu's effort column: the trigger also names the current effort. */
const effortColumn = () => within(screen.getByText('chat.picker.effort').parentElement as HTMLElement);

const agent = (over: Partial<VibeAgentBrief> = {}): VibeAgentBrief =>
  ({
    id: 'agt-claude',
    name: 'claude',
    display_name: 'claude',
    description: null,
    backend: 'claude',
    model: 'sonnet',
    reasoning_effort: null,
    enabled: true,
    archived: false,
    archived_at: null,
    source: 'builtin',
    updated_at: '2026-08-19T00:00:00Z',
    ...over,
  }) as VibeAgentBrief;

const AGENTS = [agent(), agent({ id: 'agt-codex', name: 'codex', display_name: 'codex', backend: 'codex', model: 'gpt' })];

const CLAUDE_ROUTE: AgentRouteValue = {
  agent_name: 'claude',
  agent_id: 'agt-claude',
  agent_backend: 'claude',
  agent_variant: 'claude',
  model: 'sonnet',
  reasoning_effort: 'low',
};

// The picker holds no selection of its own, so its highlight is whatever the
// owner passes back as `value`. This stands in for an owner whose write is
// async: the pick lands in local state within the click and `saving` stays on
// until the test releases it — exactly what the two workbench owners now do.
const OptimisticOwner: React.FC<{
  initial?: AgentRouteValue;
  isDefaultRoute?: boolean;
  defaultRoute?: AgentRouteValue;
  defaultLabel?: string;
  presentation?: 'columns' | 'compact';
  agentLocked?: boolean;
  onWrite: (patch: AgentRoutePatch) => void;
}> = ({ initial = CLAUDE_ROUTE, isDefaultRoute, defaultRoute, defaultLabel, presentation, agentLocked, onWrite }) => {
  const [route, setRoute] = useState<AgentRouteValue>(initial);
  const [saving, setSaving] = useState(false);
  return (
    <MemoryRouter>
      <AgentRoutePicker
        value={route}
        agents={AGENTS}
        saving={saving}
        isDefaultRoute={isDefaultRoute}
        defaultRoute={defaultRoute}
        defaultLabel={defaultLabel}
        presentation={presentation}
        agentLocked={agentLocked}
        onChange={(patch) => {
          setRoute((prev) => ({ ...prev, ...patch }));
          setSaving(true);
          onWrite(patch);
        }}
      />
    </MemoryRouter>
  );
};

// The highlight IS the checkmark in this menu: the active row carries the cyan
// wash from `RouteItem`.
const highlighted = (label: string) => {
  const item = screen.getByRole('button', { name: label });
  return item.className.includes('bg-cyan/[0.10]');
};

const openMenu = async (user: ReturnType<typeof userEvent.setup>) => {
  await user.click(screen.getByRole('button', { name: /claude/i }));
  await screen.findByText('chat.picker.model');
};

const LocationProbe = () => {
  const location = useLocation();
  return <output data-testid="location">{`${location.pathname}${location.search}`}</output>;
};

// A picker on a surface Settings can cover, seen by a viewer holding `role`.
const HubPicker: React.FC<{
  role: InstanceRole;
  surfaceActive?: boolean;
  onNavigateAway?: () => void;
  onChange?: (value: AgentRouteValue) => void;
  presentation?: 'columns' | 'compact';
}> = ({ role, surfaceActive = true, onNavigateAway, onChange = () => {}, presentation }) => (
  <InstanceAuthorizationContext.Provider
    value={{ remote: false, instanceKind: null, instanceRole: role, capabilities: capabilitiesFor(role) }}
  >
    <RouteSurfaceActiveContext.Provider value={surfaceActive}>
      <MemoryRouter>
        <AgentRoutePicker
          value={CLAUDE_ROUTE}
          agents={AGENTS}
          onChange={onChange}
          onNavigateAway={onNavigateAway}
          presentation={presentation}
        />
        <LocationProbe />
      </MemoryRouter>
    </RouteSurfaceActiveContext.Provider>
  </InstanceAuthorizationContext.Provider>
);

describe('AgentRoutePicker', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanup();
    catalogModels = null;
    catalogReasoning = {};
    catalogMenus = {};
    catalogLabels = {};
    window.localStorage.clear();
    sourceNames = null;
    hubMode = 'direct';
    hubUnread = false;
    directTrialPayload = undefined;
    catalogReads = 0;
    deferReads = false;
    pendingReads.length = 0;
  });

  it("ends a Hub backend's model list with Add model, which adds in place and picks what was added", async () => {
    hubMode = 'hub';
    const user = userEvent.setup();
    const onNavigateAway = vi.fn();
    const onChange = vi.fn();
    const supply = { backend: 'claude', mode: 'hub', menu_kind: 'fixed', cli_present: true, catalog_models: [] };
    // The list the add leaves: the new model takes `high` only, so the route's `low` cannot stay.
    const added = { ...supply, catalog_models: [{
      id: 'opus-x', display_name: null, origin: 'provider', models_dev_id: null, context_window: null, max_output_tokens: null,
      input_modalities: ['text'], output_modalities: ['text'], supports_tools: true, supports_reasoning: true,
      reasoning_efforts: ['high'], locked: false, routeable: true,
    }] };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [], in_list: [],
      providers: [{ id: 'opus-x', display_name: null, reasoning_efforts: [], origin: 'provider', suppliers: [{ source_id: 'src_a', source_name: 'Relay', model_id: 'opus-x' }] }],
    });
    vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
    let land!: (value: unknown) => void;
    const write = vi.spyOn(modelsApi, 'putAgentModels').mockReturnValue(new Promise((resolve) => { land = resolve; }) as never);
    render(<ToastContext.Provider value={{ showToast: vi.fn() }}><HubPicker role="owner" onNavigateAway={onNavigateAway} onChange={onChange} /></ToastContext.Provider>);
    await openMenu(user);

    const addModel = await screen.findByRole('button', { name: 'chat.picker.addModel' });
    const lastModel = screen.getByRole('button', { name: 'opus' });
    expect(lastModel.compareDocumentPosition(addModel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    await user.click(addModel);
    // The add dialog over the chat, not a trip to Settings.
    const dialog = within(await screen.findByRole('dialog', { name: 'settings.models.gateway.picker.title' }));
    expect(screen.queryByText('chat.picker.model')).toBeNull();
    await user.click(await dialog.findByRole('checkbox', { name: /opus-x/ }));
    await user.click(dialog.getByRole('button', { name: 'settings.models.gateway.picker.confirm' }));
    // While the write is out the dialog cannot be walked away from: its answer would
    // otherwise pick a model for a route the user has since moved on from.
    await vi.waitFor(() => expect((dialog.getByRole('button', { name: 'settings.models.gateway.catalog.cancel' }) as HTMLButtonElement).disabled).toBe(true));
    await act(async () => land(added));

    // Saved at once, with the suppliers the row showed, then picked — judged by
    // the efforts the new row states, not the list from before the add.
    await vi.waitFor(() => expect(onChange).toHaveBeenCalledWith({ model: 'opus-x', reasoning_effort: null }));
    expect(write).toHaveBeenCalledWith('claude', expect.objectContaining({
      expected_suppliers: { 'opus-x': [{ source_id: 'src_a', model_id: 'opus-x' }] },
    }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByTestId('location').textContent).toBe('/');
    expect(onNavigateAway).not.toHaveBeenCalled();
  });

  it('reads the model list again once Settings stops covering the surface', async () => {
    const user = userEvent.setup();
    const { rerender } = render(<HubPicker role="owner" />);
    await openMenu(user);
    await user.keyboard('{Escape}');
    await openMenu(user);
    await user.keyboard('{Escape}');
    // Reopening alone serves the list already read.
    expect(catalogReads).toBe(1);

    rerender(<HubPicker role="owner" surfaceActive={false} />);
    rerender(<HubPicker role="owner" />);
    await openMenu(user);

    // The Model Hub may have changed the list while it was covered.
    expect(catalogReads).toBe(2);
  });

  it('offers no row read before a Settings visit while the read after it is in flight', async () => {
    // The visit may have switched the backend to Direct, where a Hub-only row
    // is a route that cannot run.
    const user = userEvent.setup();
    const { rerender } = render(<HubPicker role="owner" />);
    await openMenu(user);
    expect(screen.getByRole('button', { name: 'opus' })).toBeTruthy();

    deferReads = true;
    rerender(<HubPicker role="owner" surfaceActive={false} />);
    rerender(<HubPicker role="owner" />);

    expect(screen.queryByRole('button', { name: 'opus' })).toBeNull();
    expect(screen.getByText('common.loading')).toBeTruthy();
    // Nor an effort: without the catalog the backend's fallback ladder could
    // offer one the current model rejects.
    expect(screen.queryByText('chat.picker.effort')).toBeNull();
    act(() => pendingReads.shift()!());
    expect(screen.getByRole('button', { name: 'opus' })).toBeTruthy();
    expect(screen.getByText('chat.picker.effort')).toBeTruthy();
  });

  it('MH-EFFORT-MENU-002: names the Sources that refuse an effort, and says some do when it cannot read them', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: [], not_on: { high: ['src_relaygpt1'] } } };
    sourceNames = { src_relaygpt1: 'relay-gpt' };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);

    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.high/ }).textContent)
      .toContain('chat.picker.effortNotOn:relay-gpt');
    // An effort every hop serves carries no hint.
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.low/ }).textContent)
      .toBe('chat.picker.effortOptions.low');
    cleanup();

    // A role that may not read Sources still learns that some refuse it.
    sourceNames = null;
    render(<HubPicker role="owner" />);
    await openMenu(user);
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.high/ }).textContent)
      .toContain('chat.picker.effortNotOnSome');
  });

  it('MH-EFFORT-MENU-003: keeps a saved effort routing now refuses everywhere visible as itself, and says so', async () => {
    // The route holds `low`; Model Hub now leaves it out because every hop refuses it.
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: {} } };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);

    const saved = effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.low/ });
    expect(saved.textContent).toContain('chat.picker.effortRefused');
    expect(saved.className).toContain('text-cyan-ink');
    // What routing serves is still offered, without the mark.
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.high/ }).textContent)
      .toBe('chat.picker.effortOptions.high');
  });

  it('keeps the effort column in its own grid column when the refused saved effort is its only item', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: {} } };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);

    const column = screen.getByText('chat.picker.effort').parentElement as HTMLElement;
    expect((column.parentElement as HTMLElement).className).toContain('sm:grid-cols-[1fr_1.35fr_0.7fr]');
  });

  it('reads a refusal only from the effort\'s own entry, never one an effort name inherits', async () => {
    // Efforts are free-form: one named like an Object property has no entry of its own.
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'constructor', label: 'constructor' }, { value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: [], not_on: { high: ['src_relaygpt1'] } } };
    sourceNames = { src_relaygpt1: 'relay-gpt' };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);

    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.constructor/ }).textContent)
      .toBe('chat.picker.effortOptions.constructor');
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.high/ }).textContent)
      .toContain('chat.picker.effortNotOn:relay-gpt');
  });

  it('reopens the Antigravity menu with the choices learned during the last session', async () => {
    const user = userEvent.setup();
    const agy = agent({ id: 'agt-agy', name: 'antigravity', display_name: 'Antigravity', backend: 'antigravity', model: 'gemini-4-neon' });
    catalogModels = ['gemini-4-neon', 'gemini-3.8-flash'];
    render(
      <MemoryRouter>
        <AgentRoutePicker
          value={{ agent_name: agy.name, agent_backend: agy.backend, model: agy.model }}
          agents={[agy]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    const trigger = () => screen.getByRole('button', { name: /antigravity/i });
    await user.click(trigger());
    expect(await screen.findByRole('button', { name: 'gemini-3.8-flash' })).toBeTruthy();
    await user.keyboard('{Escape}');

    catalogModels = ['gemini-4-neon', 'gemini-4-carbon'];
    await user.click(trigger());
    expect(await screen.findByRole('button', { name: 'gemini-4-carbon' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'gemini-3.8-flash' })).toBeNull();
  });

  it('reads a Hub catalog again on every open, since its effort menu follows evidence any turn can change', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }] };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);
    expect(catalogReads).toBe(1);
    await user.keyboard('{Escape}');

    // A turn recorded that every hop refuses `high`.
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }] };
    catalogMenus = { sonnet: { omitted: ['high'], not_on: {} } };
    await openMenu(user);
    expect(catalogReads).toBe(2);
    expect(effortColumn().queryByRole('button', { name: /chat\.picker\.effortOptions\.high/ })).toBeNull();
  });

  it('MH-EFFORT-MENU-004: holds the efforts and models of the last answer while the reopened menu reads again', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }] };
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(<HubPicker role="owner" onChange={onChange} />);
    await openMenu(user);
    await user.keyboard('{Escape}');

    // A turn recorded that every hop refuses `high`, and the reopened menu's read is still out.
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }] };
    catalogMenus = { sonnet: { omitted: ['high'], not_on: {} } };
    deferReads = true;
    await openMenu(user);
    const high = effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.high/ }) as HTMLButtonElement;
    expect(high.disabled).toBe(true);
    await user.click(high);
    // A model choice keeps or clears the effort, so it waits for the answer too.
    const opus = screen.getByRole('button', { name: 'opus' }) as HTMLButtonElement;
    expect(opus.disabled).toBe(true);
    await user.click(opus);
    expect(onChange).not.toHaveBeenCalled();

    act(() => pendingReads.shift()!());
    expect(effortColumn().queryByRole('button', { name: /chat\.picker\.effortOptions\.high/ })).toBeNull();
  });

  it('keeps the last Hub answer, and reads Hub again, when one open falls back to the native list', async () => {
    // Hub: every hop refuses the route's `low`.
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: {} } };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);
    await user.keyboard('{Escape}');

    // This open's Hub read failed over to the native ladder, which offers `low` and
    // says nothing about Hub routing: the Hub answer stands.
    hubUnread = true;
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }] };
    await openMenu(user);
    expect(catalogReads).toBe(2);
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.low/ }).textContent)
      .toContain('chat.picker.effortRefused');
    await user.keyboard('{Escape}');

    // Hub answers again, and the next open still asks it.
    hubUnread = false;
    await openMenu(user);
    expect(catalogReads).toBe(3);
  });

  it('takes a confirmed Direct answer over an earlier Hub one', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: {} } };
    const user = userEvent.setup();
    render(<HubPicker role="owner" />);
    await openMenu(user);
    await user.keyboard('{Escape}');

    // Another tab switched the backend to Direct: its native list is the answer now.
    hubMode = 'direct';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'high', label: 'high' }] };
    await openMenu(user);
    expect(effortColumn().getByRole('button', { name: /chat\.picker\.effortOptions\.low/ }).textContent)
      .toBe('chat.picker.effortOptions.low');
    await user.keyboard('{Escape}');

    // And it is cached like any Direct list again: reopening reads nothing (a native
    // read may start a CLI).
    const reads = catalogReads;
    await openMenu(user);
    expect(catalogReads).toBe(reads);
  });

  it('keeps a refused saved effort when the current model is chosen again', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: {} } };
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(<HubPicker role="owner" onChange={onChange} />);
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'sonnet' }));
    // Nothing changed, so nothing clears the effort the route holds.
    expect(onChange.mock.calls.map(([value]) => value.reasoning_effort)).not.toContain(null);
  });

  it('reads the list again for a menu left open while Settings covered it', async () => {
    const user = userEvent.setup();
    const { rerender } = render(<HubPicker role="owner" />);
    await openMenu(user);
    expect(catalogReads).toBe(1);

    // A Settings command opens over the surface without dismissing the menu.
    rerender(<HubPicker role="owner" surfaceActive={false} />);
    rerender(<HubPicker role="owner" />);

    expect(screen.getByText('chat.picker.model')).toBeTruthy();
    expect(catalogReads).toBe(2);
  });

  it('names the model on the closed trigger by the label the catalog gave it', async () => {
    catalogLabels = { sonnet: 'Sonnet 5.5' };
    const user = userEvent.setup();
    render(<OptimisticOwner onWrite={vi.fn()} />);
    await openMenu(user);
    await user.keyboard('{Escape}');

    const name = within(screen.getByRole('button', { name: /claude/ })).getByText('Sonnet 5.5');
    // The stored id stays one hover away.
    expect(name.getAttribute('title')).toBe('sonnet');
  });

  it('highlights the pick while the owner write is still in flight', async () => {
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner onWrite={onWrite} />);
    await openMenu(user);
    expect(highlighted('sonnet')).toBe(true);

    await user.click(screen.getByRole('button', { name: 'opus' }));

    // The write has not resolved — nothing here ever resolves it — and the
    // highlight has already moved.
    expect(onWrite).toHaveBeenCalledExactlyOnceWith({ model: 'opus' });
    expect(highlighted('opus')).toBe(true);
    expect(highlighted('sonnet')).toBe(false);
  });

  it('selects declared Off without changing the model or leaking it to another model', async () => {
    catalogReasoning = {
      sonnet: [{ value: 'low', label: 'Low' }, { value: 'none', label: 'Off' }],
      opus: [{ value: 'low', label: 'Low' }],
    };
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner onWrite={onWrite} />);
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'chat.picker.effortOptions.none' }));
    expect(onWrite).toHaveBeenCalledExactlyOnceWith({ reasoning_effort: 'none' });
    expect(highlighted('chat.picker.effortOptions.none')).toBe(true);

    await user.click(screen.getByRole('button', { name: 'opus' }));
    expect(onWrite).toHaveBeenLastCalledWith({ model: 'opus', reasoning_effort: null });
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.none' })).toBeNull();
  });

  it('keeps the menu clickable while a write is in flight, so the next pick is not lost', async () => {
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner onWrite={onWrite} />);
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'opus' }));
    const effort = screen.getByRole('button', { name: 'chat.picker.effortOptions.high' });
    // A disabled row would fire no click at all, which is how the previous
    // greyed-out panel dropped the effort a user picked right after a model.
    expect((effort as HTMLButtonElement).disabled).toBe(false);
    await user.click(effort);

    expect(onWrite).toHaveBeenNthCalledWith(2, { reasoning_effort: 'high' });
    expect(highlighted('opus')).toBe(true);
    expect(highlighted('chat.picker.effortOptions.high')).toBe(true);
  });

  it('shows the in-flight indicator on the trigger instead of greying the panel', async () => {
    const user = userEvent.setup();
    render(<OptimisticOwner onWrite={vi.fn()} />);
    expect(screen.queryByLabelText('common.saving')).toBeNull();

    await openMenu(user);
    await user.click(screen.getByRole('button', { name: 'opus' }));

    expect(screen.getByLabelText('common.saving')).toBeTruthy();
  });

  it('clears the effort when the catalog says the picked model has none', async () => {
    // "No efforts" is an answer the catalog gives, not a gap: the effort column
    // empties, so the route must stop carrying one instead of dispatching an
    // effort this model cannot run.
    catalogReasoning = { opus: [], sonnet: [{ value: 'low', label: 'Low' }] };
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner onWrite={onWrite} />);
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'opus' }));

    expect(onWrite).toHaveBeenCalledExactlyOnceWith({ model: 'opus', reasoning_effort: null });
    expect(screen.queryByRole('button', { name: 'chat.picker.effortOptions.low' })).toBeNull();
    // Two-column cascade: a heading with nothing under it would look like a
    // list that failed to load rather than a model that has no efforts.
    expect(screen.queryByText('chat.picker.effort')).toBeNull();
  });

  it('keeps the effort column for a model the catalog gives efforts', async () => {
    catalogReasoning = { opus: [{ value: 'low', label: 'Low' }] };
    const user = userEvent.setup();
    render(<OptimisticOwner onWrite={vi.fn()} />);
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'opus' }));

    expect(screen.getByText('chat.picker.effort')).toBeTruthy();
    expect(screen.getByRole('button', { name: 'chat.picker.effortOptions.low' })).toBeTruthy();
  });

  it('pins the whole inherited route when a model is picked on a default route', async () => {
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(
      <OptimisticOwner
        initial={{}}
        isDefaultRoute
        defaultRoute={CLAUDE_ROUTE}
        defaultLabel="default"
        onWrite={onWrite}
      />,
    );
    await openMenu(user);

    await user.click(screen.getByRole('button', { name: 'opus' }));

    // A bare {model} would leave the owner storing a model against no Agent.
    expect(onWrite).toHaveBeenCalledExactlyOnceWith({
      agent_name: 'claude',
      agent_id: 'agt-claude',
      agent_backend: 'claude',
      agent_variant: 'claude',
      model: 'opus',
      reasoning_effort: 'low',
    });
  });

  // A Bot's Agent is internal to its Bot (docs/plans/bots.md D1). The rows are a
  // snapshot from before `writer` became a Bot and `cso` stopped being one: a list
  // the server returned decides, while a read that failed leaves the rows' word.
  // The main Bot's `main` is never offered, and a route on it still names it.
  it.each([
    { live: { loaded: true, listed: true }, offered: ['claudesonnet', 'codexgpt', 'csom'] },
    { live: { loaded: true, listed: false }, offered: ['claudesonnet', 'codexgpt', 'writerm'] },
  ])('offers no Bot\'s Agent (Bot list read: $live.listed)', async ({ live, offered }) => {
    const user = userEvent.setup();
    const vibey = (name: string, bot: AgentBotSummary | null = null) =>
      agent({ id: `agt-${name}`, name, display_name: name, backend: 'vibey', model: 'm', bot });
    const agents = [
      ...AGENTS,
      vibey('main', { handle: 'main', display_name: '', builtin: true }),
      vibey('writer'),
      vibey('cso', { handle: 'cso', display_name: 'CSO', builtin: false }),
    ];
    const bots = live.listed ? ['main', 'writer'].map((name) => ({ agent_name: name, handle: name }) as Bot) : [];
    render(
      <BotsContext.Provider value={{ ...live, bots } as unknown as BotsState}>
        <MemoryRouter>
          <AgentRoutePicker
            value={{ agent_name: 'main', agent_id: 'agt-main', agent_backend: 'vibey', model: 'm' }}
            agents={agents}
            onChange={vi.fn()}
          />
        </MemoryRouter>
      </BotsContext.Provider>,
    );

    await user.click(screen.getByRole('button', { name: /main/ }));
    await screen.findByText('chat.picker.model');
    const options = within(screen.getByText('chat.picker.agent').parentElement as HTMLElement)
      .getAllByRole('button')
      .map((option) => option.textContent);
    expect(options).toEqual([...offered, 'chat.picker.newAgent']);
  });
});

// The chat composer's presentation: the same route state and writes, laid out
// model-first — models and an effort radio group up front, the Agent list one
// level down — so the picks most made mid-conversation take one tap.
describe('AgentRoutePicker compact presentation', () => {
  afterEach(() => {
    cleanup();
    catalogModels = null;
    catalogReasoning = {};
    catalogMenus = {};
    catalogFast = [];
    catalogFastUnconfirmed = [];
    window.localStorage.clear();
    sourceNames = null;
    hubMode = 'direct';
  });

  // An owner of both the route and its speed, applying each pick at once.
  const FastOwner: React.FC<{
    initial: AgentRouteValue;
    initialSpeed?: 'fast' | null;
    onSpeed: (speed: 'fast' | null) => void;
  }> = ({ initial, initialSpeed = null, onSpeed }) => {
    const [route, setRoute] = useState<AgentRouteValue>(initial);
    const [speed, setSpeed] = useState<'fast' | null>(initialSpeed);
    return (
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={route}
          agents={AGENTS}
          onChange={(patch) => setRoute((prev) => ({ ...prev, ...patch }))}
          speed={speed}
          onSpeedChange={(next) => {
            setSpeed(next);
            onSpeed(next);
          }}
        />
      </MemoryRouter>
    );
  };

  it('keeps Fast switchable where the last fast response did not confirm it, and marks it hollow with a note', async () => {
    // Opus's hop is asked for the fast tier, but a relay answered at the standard one.
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }], opus: [{ value: 'low', label: 'low' }] };
    catalogFastUnconfirmed = ['opus'];
    const user = userEvent.setup();
    const onSpeed = vi.fn();
    render(<FastOwner initial={{ ...CLAUDE_ROUTE, model: 'opus' }} initialSpeed="fast" onSpeed={onSpeed} />);
    const solid = () => screen.queryByLabelText('chat.picker.fastOn');
    const hollow = () => screen.queryByLabelText('chat.picker.fastOnUnconfirmed');

    await openMenu(user);
    // The trigger says Fast is on but not confirmed: a hollow bolt, never the filled one.
    expect(hollow()?.getAttribute('data-fast-mark')).toBe('unconfirmed');
    expect(solid()).toBeNull();
    const toggle = () => screen.getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement;
    expect(toggle().disabled).toBe(false);
    expect(toggle().getAttribute('aria-pressed')).toBe('true');
    expect(screen.getByRole('tooltip').textContent).toContain('chat.picker.fastUnconfirmed');
    // Every device reads why, not only a touch screen.
    expect(screen.getByText('chat.picker.fastUnconfirmedNote')).not.toBeNull();

    // The user can stop paying for it, and try it again.
    await user.click(toggle());
    expect(onSpeed).toHaveBeenLastCalledWith(null);
    expect(hollow()).toBeNull();
    expect(screen.queryByText('chat.picker.fastUnconfirmedNote')).toBeNull();
    await user.click(toggle());
    expect(onSpeed).toHaveBeenLastCalledWith('fast');
    expect(hollow()).not.toBeNull();
  });

  it("judges Fast on the Agent's model for a route that names none", async () => {
    // A Session that materialized its Agent at the first turn keeps no model of its own.
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }], opus: [{ value: 'low', label: 'low' }] };
    catalogFast = ['sonnet'];
    const user = userEvent.setup();
    render(<FastOwner initial={{ ...CLAUDE_ROUTE, model: null }} initialSpeed="fast" onSpeed={vi.fn()} />);
    await openMenu(user);
    // The claude Agent's default model is sonnet, which runs fast.
    expect((screen.getByRole('button', { name: 'chat.picker.fast' }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByLabelText('chat.picker.fastOn')).not.toBeNull();
  });

  it('offers Fast only where the model runs fast, marks the trigger while it does, and keeps the choice across a model without it', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }], opus: [{ value: 'low', label: 'low' }] };
    catalogFast = ['opus'];
    const user = userEvent.setup();
    const onSpeed = vi.fn();
    render(<FastOwner initial={{ ...CLAUDE_ROUTE, model: 'opus' }} onSpeed={onSpeed} />);
    const mark = () => screen.queryByLabelText('chat.picker.fastOn');
    expect(mark()).toBeNull();

    await openMenu(user);
    const toggle = () => screen.getByRole('button', { name: 'chat.picker.fast' });
    expect(toggle().getAttribute('aria-pressed')).toBe('false');
    // Hover or focus explains what it does.
    expect(screen.getByRole('tooltip').textContent).toContain('chat.picker.fastDescription');
    await user.click(toggle());
    expect(onSpeed).toHaveBeenLastCalledWith('fast');
    expect(toggle().getAttribute('aria-pressed')).toBe('true');
    expect(mark()).not.toBeNull();

    // A model without a fast tier keeps the choice but neither runs fast nor offers the toggle.
    await user.click(screen.getByRole('button', { name: /^sonnet/ }));
    expect(mark()).toBeNull();
    expect(toggle().getAttribute('aria-pressed')).toBe('true');
    expect((toggle() as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByRole('tooltip').textContent).toContain('chat.picker.fastUnavailable');

    // Back on a model with one, the remembered choice runs fast again.
    await user.click(screen.getByRole('button', { name: /^opus/ }));
    expect(mark()).not.toBeNull();
    await user.click(toggle());
    expect(onSpeed).toHaveBeenLastCalledWith(null);
    expect(mark()).toBeNull();
  });

  const effortGroup = () => within(screen.getByRole('radiogroup', { name: 'chat.picker.effort' }));

  it('writes models and efforts from the first page and keeps Agents one level down', async () => {
    catalogReasoning = {
      sonnet: [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }],
      opus: [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }],
    };
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner presentation="compact" onWrite={onWrite} />);
    await openMenu(user);

    // Agents are not on the first page; the route's Agent is named on its row.
    expect(screen.queryByRole('button', { name: /codex/ })).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.picker.newAgent' })).toBeNull();
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.low' }).getAttribute('aria-checked')).toBe('true');

    await user.click(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }));
    expect(onWrite).toHaveBeenLastCalledWith({ reasoning_effort: 'high' });
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }).getAttribute('aria-checked')).toBe('true');
    // No effort set is a state the menu marks too: the model's own default runs.
    const byDefault = () => effortGroup().getByRole('radio', { name: 'chat.picker.effortDefault' });
    expect(byDefault().getAttribute('aria-checked')).toBe('false');
    await user.click(byDefault());
    expect(onWrite).toHaveBeenLastCalledWith({ reasoning_effort: null });
    expect(byDefault().getAttribute('aria-checked')).toBe('true');
    expect(effortGroup().getAllByRole('radio').filter((radio) => radio.getAttribute('aria-checked') === 'true')).toHaveLength(1);

    await user.click(screen.getByRole('button', { name: /^opus/ }));
    expect(onWrite).toHaveBeenLastCalledWith({ model: 'opus' });

    await user.click(screen.getByRole('button', { name: /chat\.picker\.agent/ }));
    await user.click(screen.getByRole('button', { name: /^codex/ }));
    // An Agent pick is the whole route, exactly as the cascade writes it, and
    // the menu returns to its model page.
    expect(onWrite).toHaveBeenLastCalledWith({
      agent_name: 'codex',
      agent_id: 'agt-codex',
      agent_backend: 'codex',
      agent_variant: 'codex',
      model: 'gpt',
      reasoning_effort: null,
    });
    expect(screen.getByText('chat.picker.model')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'chat.picker.newAgent' })).toBeNull();
  });

  it("names the Agent's effort as the Default a route without one runs on", async () => {
    catalogReasoning = { sonnet: [{ value: 'low', label: 'Low' }, { value: 'high', label: 'High' }] };
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{ ...CLAUDE_ROUTE, reasoning_effort: null }}
          agents={[agent({ reasoning_effort: 'high' }), AGENTS[1]]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );
    await openMenu(user);
    // Dispatch falls back to the Agent's effort, so that is what Default runs and says.
    const byDefault = effortGroup().getByRole('radio', { name: 'chat.picker.effortDefaultNamed' });
    expect(byDefault.getAttribute('aria-checked')).toBe('true');
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }).getAttribute('aria-checked')).toBe('false');
  });

  // A Bot's conversation (docs/plans/bots.md D5): its Agent is internal to the Bot,
  // and the server refuses any Agent write on a Bot's Session, so the picker shows
  // and offers only the model and effort: no Agent name, no Agent level.
  it('shows a locked route by its model and effort alone, and offers no Agent level', async () => {
    const user = userEvent.setup();
    const onWrite = vi.fn();
    render(<OptimisticOwner presentation="compact" agentLocked onWrite={onWrite} />);

    const trigger = screen.getByRole('button', { name: /sonnet/ });
    expect(trigger.textContent).not.toContain('claude');
    await user.click(trigger);
    await screen.findByText('chat.picker.model');

    expect(screen.queryByText('chat.picker.agent')).toBeNull();
    expect(screen.queryByRole('button', { name: /^codex/ })).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.picker.newAgent' })).toBeNull();

    await user.click(screen.getByRole('button', { name: /^opus/ }));
    expect(onWrite.mock.calls).toEqual([[{ model: 'opus' }]]);
    expect(screen.queryByText('chat.picker.agent')).toBeNull();
  });

  it('names an inherited route by its Agent on the trigger and says Default only in the menu', async () => {
    const user = userEvent.setup();
    render(
      <OptimisticOwner
        presentation="compact"
        initial={{}}
        isDefaultRoute
        defaultRoute={CLAUDE_ROUTE}
        defaultLabel="Default · claude"
        onWrite={vi.fn()}
      />,
    );

    const trigger = screen.getByRole('button', { name: /claude/ });
    expect(trigger.textContent).not.toContain('Default');
    expect(trigger.textContent).toContain('claude');

    await user.click(trigger);
    await screen.findByText('chat.picker.model');
    expect(screen.getByRole('button', { name: /chat\.picker\.agent/ }).textContent).toContain('Default · claude');
  });

  it('still names refusing Sources and a refused saved effort, as the cascade does', async () => {
    hubMode = 'hub';
    catalogReasoning = { sonnet: [{ value: 'medium', label: 'medium' }, { value: 'high', label: 'high' }] };
    catalogMenus = { sonnet: { omitted: ['low'], not_on: { high: ['src_relaygpt1'] } } };
    sourceNames = { src_relaygpt1: 'relay-gpt' };
    const user = userEvent.setup();
    render(<HubPicker role="owner" presentation="compact" />);
    await openMenu(user);

    // The saved `low` every hop now refuses stays checked as itself, with the reason.
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.low' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('chat.picker.effortRefused')).toBeTruthy();
    // A Source that refuses an offered effort is named under the group and on the option.
    const hint = screen.getByText('chat.picker.effortNotOn:relay-gpt', { selector: 'p > span' });
    expect(hint.parentElement?.textContent).toBe('chat.picker.effortOptions.highchat.picker.effortNotOn:relay-gpt');
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }).getAttribute('title'))
      .toBe('chat.picker.effortNotOn:relay-gpt');
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.medium' }).getAttribute('title')).toBeNull();
  });

  it('shows one active choice for an aliased saved effort without refusal, across compact, columns, and inherited routes', async () => {
    hubMode = 'hub';
    catalogReasoning = {
      sonnet: [
        { value: 'low', label: 'low' },
        { value: 'medium', label: 'medium' },
        { value: 'high', label: 'high' },
      ],
    };
    catalogMenus = { sonnet: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } } };
    const onChange = vi.fn();
    const user = userEvent.setup();

    // 1. Explicit route holding saved `xhigh` (compact): only `high` is active, no duplicate `xhigh`, no refusal.
    // Both closed/opened trigger and menu display canonical `high` once the menu is known.
    const { unmount } = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{ agent_name: 'claude', agent_backend: 'claude', model: 'sonnet', reasoning_effort: 'xhigh' }}
          agents={[agent({ model: 'sonnet', reasoning_effort: 'xhigh' })]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );
    await openMenu(user);
    expect(document.querySelector('[data-route-detail="effort"]')?.textContent).toBe('chat.picker.effortOptions.high');
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }).getAttribute('aria-checked')).toBe('true');
    expect(effortGroup().queryByRole('radio', { name: /xhigh/ })).toBeNull();
    expect(screen.queryByText('chat.picker.effortRefused')).toBeNull();
    // Clicking the current model again preserves raw `xhigh` without clearing or rewriting.
    await user.click(screen.getByRole('button', { name: 'sonnet' }));
    expect(onChange).toHaveBeenCalledWith({ model: 'sonnet' });
    // Closing keeps canonical `high` on the closed trigger; re-opening after the route gains
    // distinct `xhigh` restores `xhigh` on both trigger and menu because raw state was never mutated.
    await user.keyboard('{Escape}');
    expect(document.querySelector('[data-route-detail="effort"]')?.textContent).toBe('chat.picker.effortOptions.high');
    catalogReasoning = {
      sonnet: [
        { value: 'low', label: 'low' },
        { value: 'medium', label: 'medium' },
        { value: 'high', label: 'high' },
        { value: 'xhigh', label: 'xhigh' },
      ],
    };
    catalogMenus = { sonnet: { omitted: [], not_on: {} } };
    await openMenu(user);
    expect(document.querySelector('[data-route-detail="effort"]')?.textContent).toBe('chat.picker.effortOptions.xhigh');
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.xhigh' }).getAttribute('aria-checked')).toBe('true');
    unmount();

    // Restore aliased Carbon-like menu for subsequent assertions.
    catalogReasoning = {
      sonnet: [
        { value: 'low', label: 'low' },
        { value: 'medium', label: 'medium' },
        { value: 'high', label: 'high' },
      ],
    };
    catalogMenus = { sonnet: { omitted: [], not_on: {}, aliases: { xhigh: 'high' } } };

    // 2. Inherited global-default route (columns): `defaultRoute` carries `xhigh` -> highlights `high`, no refusal.
    const onDefaultChange = vi.fn();
    const { unmount: unmountCols } = render(
      <MemoryRouter>
        <AgentRoutePicker
          value={{}}
          defaultLabel="Default · claude"
          defaultRoute={{ agent_name: 'claude', agent_backend: 'claude', model: 'sonnet', reasoning_effort: 'xhigh' }}
          isDefaultRoute
          agents={[agent({ model: 'sonnet', reasoning_effort: 'xhigh' })]}
          onChange={onDefaultChange}
        />
      </MemoryRouter>,
    );
    await openMenu(user);
    expect(effortColumn().getByRole('button', { name: 'chat.picker.effortOptions.high' }).className).toContain('text-cyan-ink');
    expect(effortColumn().queryByRole('button', { name: /xhigh/ })).toBeNull();
    expect(screen.queryByText('chat.picker.effortRefused')).toBeNull();
    expect(onDefaultChange).not.toHaveBeenCalled();
    unmountCols();

    // 3. Explicit-agent session with null effort inheriting Agent `xhigh` -> Default names canonical `high`.
    const { unmount: unmountInherited } = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{ agent_name: 'claude', agent_backend: 'claude', model: 'sonnet', reasoning_effort: null }}
          agents={[agent({ model: 'sonnet', reasoning_effort: 'xhigh' })]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    await openMenu(user);
    expect(
      effortGroup().getByRole('radio', { name: 'chat.picker.effortDefaultNamed' }).getAttribute('aria-checked'),
    ).toBe('true');
    expect(screen.queryByText('chat.picker.effortRefused')).toBeNull();
    unmountInherited();

    // 4. True refusal on both alias and target still renders the gold refusal treatment.
    catalogReasoning = { sonnet: [{ value: 'low', label: 'low' }, { value: 'medium', label: 'medium' }] };
    catalogMenus = { sonnet: { omitted: ['high', 'xhigh'], not_on: {}, aliases: { xhigh: 'high' } } };
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{ agent_name: 'claude', agent_backend: 'claude', model: 'sonnet', reasoning_effort: 'xhigh' }}
          agents={[agent({ model: 'sonnet', reasoning_effort: 'xhigh' })]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    await openMenu(user);
    expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.xhigh' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('chat.picker.effortRefused')).toBeTruthy();
  });

  it('preserves raw xhigh across GPT -> Carbon -> GPT pointer round-trip and clears only on incompatible models', async () => {
    try {
      hubMode = 'hub';
      catalogModels = ['gpt-6-astra', 'gemini-4-carbon', 'gemini-basic'];
      catalogReasoning = {
        'gpt-6-astra': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
          { value: 'xhigh', label: 'xhigh' },
        ],
        'gemini-4-carbon': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
          { value: 'high', label: 'high' },
        ],
        'gemini-basic': [
          { value: 'low', label: 'low' },
          { value: 'medium', label: 'medium' },
        ],
      };
      catalogMenus = {
        'gpt-6-astra': { omitted: [], not_on: {} },
        'gemini-4-carbon': { omitted: [], not_on: {}, aliases: { xhigh: 'high' } },
        'gemini-basic': { omitted: [], not_on: {} },
      };
      const patches: AgentRoutePatch[] = [];
      const StatefulPicker = () => {
        const [route, setRoute] = useState<AgentRouteValue>({
          agent_name: 'claude',
          agent_backend: 'claude',
          model: 'gpt-6-astra',
          reasoning_effort: 'xhigh',
        });
        return (
          <MemoryRouter>
            <AgentRoutePicker
              presentation="compact"
              value={route}
              agents={[agent({ model: 'gpt-6-astra', reasoning_effort: 'xhigh' })]}
              onChange={(patch) => {
                patches.push(patch);
                setRoute((prev) => ({ ...prev, ...patch }));
              }}
            />
          </MemoryRouter>
        );
      };
      const user = userEvent.setup();
      render(<StatefulPicker />);

      await openMenu(user);
      expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.xhigh' }).getAttribute('aria-checked')).toBe('true');

      // Switch GPT -> Carbon: preserves raw `xhigh` (no reasoning_effort rewrite) while displaying canonical `high`.
      await user.click(screen.getByRole('button', { name: 'gemini-4-carbon' }));
      expect(patches.at(-1)).toEqual({ model: 'gemini-4-carbon' });
      expect(document.querySelector('[data-route-detail="effort"]')?.textContent).toBe('chat.picker.effortOptions.high');
      expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.high' }).getAttribute('aria-checked')).toBe('true');

      // Switch Carbon -> GPT: raw `xhigh` is still intact and highlights `xhigh` again.
      await user.click(screen.getByRole('button', { name: 'gpt-6-astra' }));
      expect(patches.at(-1)).toEqual({ model: 'gpt-6-astra' });
      expect(document.querySelector('[data-route-detail="effort"]')?.textContent).toBe('chat.picker.effortOptions.xhigh');
      expect(effortGroup().getByRole('radio', { name: 'chat.picker.effortOptions.xhigh' }).getAttribute('aria-checked')).toBe('true');

      // Switching to an incompatible model without an alias still clears reasoning_effort.
      await user.click(screen.getByRole('button', { name: 'gemini-basic' }));
      expect(patches.at(-1)).toEqual({ model: 'gemini-basic', reasoning_effort: null });
    } finally {
      catalogModels = null;
    }
  });
});

describe('AgentRoutePicker Vibey new-model hint', () => {
  const VIBEY_AGENTS = [
    agent({ id: 'agt-vibey', name: 'vibey', display_name: 'vibey', backend: 'vibey', model: 'gpt-6-astra' }),
    ...AGENTS,
  ];
  const VIBEY_ROUTE: AgentRouteValue = {
    agent_name: 'vibey',
    agent_id: 'agt-vibey',
    agent_backend: 'vibey',
    agent_variant: 'vibey',
    model: 'sonnet',
    reasoning_effort: 'high',
  };
  const candidate = (id: string, display_name: string, source_id: string, source_name: string, efforts: string[] = ['high']): ModelCandidate => ({
    id,
    display_name,
    reasoning_efforts: efforts,
    suppliers: [{ source_id, source_name, model_id: id }],
    origin: 'provider',
  });
  const savedRow = (id: string, display_name: string, efforts: string[] = ['high']): BackendModel => ({
    id,
    display_name,
    origin: 'provider',
    models_dev_id: null,
    context_window: null,
    max_output_tokens: null,
    input_modalities: [],
    output_modalities: [],
    supports_tools: null,
    supports_reasoning: true,
    reasoning_efforts: efforts,
    locked: false,
    routeable: true,
  });
  const vibeySupply = (models: BackendModel[]): AgentSupply => ({
    backend: 'vibey',
    cli_present: false,
    mode: 'hub',
    menu_kind: 'open',
    catalog_models: models,
  });

  const VibeyOwner: React.FC<{
    role?: InstanceRole;
    initial?: AgentRouteValue;
    presentation?: 'columns' | 'compact';
    onWrite?: (patch: AgentRoutePatch) => void;
    showToast?: (message: string, type?: 'success' | 'error' | 'warning') => void;
  }> = ({ role = 'owner', initial = VIBEY_ROUTE, presentation = 'compact', onWrite = () => {}, showToast = () => {} }) => {
    const [route, setRoute] = useState<AgentRouteValue>(initial);
    return (
      <ToastContext.Provider value={{ showToast }}>
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: role, capabilities: capabilitiesFor(role) }}
        >
          <RouteSurfaceActiveContext.Provider value={true}>
            <MemoryRouter>
              <AgentRoutePicker
                presentation={presentation}
                value={route}
                agents={VIBEY_AGENTS}
                onChange={(patch) => {
                  setRoute((prev) => ({ ...prev, ...patch }));
                  onWrite(patch);
                }}
              />
            </MemoryRouter>
          </RouteSurfaceActiveContext.Provider>
        </InstanceAuthorizationContext.Provider>
      </ToastContext.Provider>
    );
  };

  afterEach(() => {
    vi.restoreAllMocks();
    cleanup();
    updateHomePreferences.mockClear();
    hubMode = 'direct';
    hubUnread = false;
    catalogModels = null;
    catalogReasoning = {};
    catalogMenus = {};
    catalogLabels = {};
  });

  it('names a single new Vibey model, records one view per opening, and stays visible on that opening', async () => {
    hubMode = 'hub';
    const opus55 = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API', ['low', 'medium', 'high', 'max']);
    const getCandidates = vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [opus55],
      in_list: [],
      new_model_ids: ['claude-opus-5-5', 'unjoined-id'],
    });
    const user = userEvent.setup();
    render(<VibeyOwner />);

    // Closed menu fetches nothing (no badge, no background read).
    expect(getCandidates).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    const row = await screen.findByRole('button', { name: /Claude Opus 5\.5/ });
    expect(row.textContent).toContain('chat.picker.newModel');
    expect(row.textContent).toContain('chat.picker.newModelAdd');

    // View is recorded once on open, and the row stays visible until the menu closes.
    await vi.waitFor(() => {
      expect(updateHomePreferences).toHaveBeenCalledTimes(1);
      expect(updateHomePreferences).toHaveBeenCalledWith({ vibey_hint_viewed: ['claude-opus-5-5'] });
    });
    expect(screen.getByRole('button', { name: /Claude Opus 5\.5/ })).toBeTruthy();

    // Closing and reopening after the server suppresses the hint shows nothing and writes no view.
    getCandidates.mockResolvedValue({ builtin: [], providers: [opus55], in_list: [], new_model_ids: [] });
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: /vibey/i }));
    await screen.findByText('chat.picker.model');
    expect(screen.queryByRole('button', { name: /Claude Opus 5\.5/ })).toBeNull();
    expect(updateHomePreferences).toHaveBeenCalledTimes(1);
  });

  it('expands multiple hints without recounting, adds with expected_suppliers, picks the model, and shrinks to empty', async () => {
    hubMode = 'hub';
    const opus55 = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API', ['low', 'max']);
    const terra = candidate('gpt-6.1-terra', 'GPT-6.1 Terra', 'src_gpt', 'ChatGPT Pro', ['low', 'high']);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [opus55, terra],
      in_list: [],
      new_model_ids: ['claude-opus-5-5', 'gpt-6.1-terra'],
    });
    const initialCatalog = [savedRow('sonnet', 'Sonnet'), savedRow('opus', 'Opus')];
    const afterFirst = [...initialCatalog, savedRow('claude-opus-5-5', 'Claude Opus 5.5', ['low', 'max'])];
    const afterSecond = [...afterFirst, savedRow('gpt-6.1-terra', 'GPT-6.1 Terra', ['low', 'high'])];
    vi.spyOn(modelsApi, 'getAgentSources')
      .mockResolvedValueOnce(vibeySupply(initialCatalog))
      .mockResolvedValueOnce(vibeySupply(afterFirst));
    const putModels = vi.spyOn(modelsApi, 'putAgentModels')
      .mockResolvedValueOnce(vibeySupply(afterFirst))
      .mockResolvedValueOnce(vibeySupply(afterSecond));
    const onWrite = vi.fn();
    const user = userEvent.setup();
    render(<VibeyOwner onWrite={onWrite} />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    const countButton = await screen.findByRole('button', { name: /chat\.picker\.newModelsAvailable/ });
    expect(countButton.getAttribute('aria-expanded')).toBe('false');
    await vi.waitFor(() => {
      expect(updateHomePreferences).toHaveBeenCalledTimes(1);
      expect(updateHomePreferences).toHaveBeenCalledWith({ vibey_hint_viewed: ['claude-opus-5-5', 'gpt-6.1-terra'] });
    });

    // Opening the count row reveals both models without recording a second view.
    await user.click(countButton);
    expect(updateHomePreferences).toHaveBeenCalledTimes(1);
    const opusRow = await screen.findByRole('button', { name: /Claude Opus 5\.5/ });
    expect(screen.getByRole('button', { name: /GPT-6\.1 Terra/ })).toBeTruthy();

    // Tapping Add writes expected_suppliers, picks the model (clearing unsupported effort `high`), and shrinks the hint to the remaining one.
    await user.click(opusRow);
    await screen.findByRole('button', { name: /chat\.picker\.newModel.*GPT-6\.1 Terra/ });
    expect(putModels).toHaveBeenNthCalledWith(1, 'vibey', expect.objectContaining({
      expected_suppliers: { 'claude-opus-5-5': [{ source_id: 'src_claude', model_id: 'claude-opus-5-5' }] },
    }));
    expect(onWrite).toHaveBeenNthCalledWith(1, { model: 'claude-opus-5-5', reasoning_effort: null });

    // Tapping the last remaining model removes the hint row altogether.
    await user.click(screen.getByRole('button', { name: /GPT-6\.1 Terra/ }));
    expect(await screen.findByRole('button', { name: /^GPT-6\.1 Terra/ })).toBeTruthy();
    expect(document.querySelector('[data-new-models]')).toBeNull();
    expect(onWrite).toHaveBeenNthCalledWith(2, { model: 'gpt-6.1-terra' });
  });

  it('dismisses the hint on × and writes vibey_hint_dismissed', async () => {
    hubMode = 'hub';
    const opus55 = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API');
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [opus55],
      in_list: [],
      new_model_ids: ['claude-opus-5-5'],
    });
    const user = userEvent.setup();
    render(<VibeyOwner />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    const closeButton = await screen.findByRole('button', { name: 'chat.picker.newModelsDismiss' });
    await user.click(closeButton);

    expect(document.querySelector('[data-new-models]')).toBeNull();
    expect(updateHomePreferences).toHaveBeenLastCalledWith({ vibey_hint_dismissed: ['claude-opus-5-5'] });
  });

  it('keeps the stale-supplier guard on one-tap add and refreshes hints on 409 even when server new_model_ids is now suppressed', async () => {
    hubMode = 'hub';
    const staleOpus = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_old', 'Old Relay');
    const freshOpus = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_new', 'New Relay');
    vi.spyOn(modelsApi, 'getAgentModelCandidates')
      .mockResolvedValueOnce({ builtin: [], providers: [staleOpus], in_list: [], new_model_ids: ['claude-opus-5-5'] })
      // On the 3rd opening, the view written on open already suppressed `new_model_ids` server-side.
      .mockResolvedValueOnce({ builtin: [], providers: [freshOpus], in_list: [], new_model_ids: [] });
    const initialCatalog = [savedRow('sonnet', 'Sonnet')];
    const afterAdd = [...initialCatalog, savedRow('claude-opus-5-5', 'Claude Opus 5.5')];
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(vibeySupply(initialCatalog));
    const putModels = vi.spyOn(modelsApi, 'putAgentModels')
      .mockRejectedValueOnce(new ApiCallError('candidate_suppliers_changed', 'modelHub.errors.candidate_suppliers_changed', true))
      .mockResolvedValueOnce(vibeySupply(afterAdd));
    const showToast = vi.fn();
    const onWrite = vi.fn();
    const user = userEvent.setup();
    render(<VibeyOwner onWrite={onWrite} showToast={showToast} />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    await user.click(await screen.findByRole('button', { name: /Claude Opus 5\.5/ }));

    expect(showToast).toHaveBeenCalledWith('settings.models.gateway.catalog.saveSuppliersChanged', 'error');
    expect(onWrite).not.toHaveBeenCalled();

    // The row stays visible with refreshed suppliers; retrying sends `src_new`.
    await user.click(await screen.findByRole('button', { name: /Claude Opus 5\.5/ }));
    expect(putModels).toHaveBeenNthCalledWith(2, 'vibey', expect.objectContaining({
      expected_suppliers: { 'claude-opus-5-5': [{ source_id: 'src_new', model_id: 'claude-opus-5-5' }] },
    }));
    expect(onWrite).toHaveBeenCalledWith({ model: 'claude-opus-5-5' });
  });

  it('records only one view when browsing to another Agent and back to Vibey within the same opening', async () => {
    hubMode = 'hub';
    const opus55 = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API');
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [opus55],
      in_list: [],
      new_model_ids: ['claude-opus-5-5'],
    });
    const user = userEvent.setup();
    render(<VibeyOwner presentation="columns" />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    await screen.findByRole('button', { name: /Claude Opus 5\.5/ });
    await vi.waitFor(() => {
      expect(updateHomePreferences).toHaveBeenCalledTimes(1);
    });

    // Switch to Claude and back to Vibey without closing the popover.
    await user.click(screen.getByRole('button', { name: /^claude/i }));
    expect(document.querySelector('[data-new-models]')).toBeNull();
    await user.click(screen.getByRole('button', { name: /^vibey/i }));
    await screen.findByRole('button', { name: /Claude Opus 5\.5/ });
    expect(updateHomePreferences).toHaveBeenCalledTimes(1);
  });

  it('preserves a newer route pick made while a hinted-model add is still in flight', async () => {
    hubMode = 'hub';
    const opus55 = candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API');
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [opus55],
      in_list: [],
      new_model_ids: ['claude-opus-5-5'],
    });
    const initialCatalog = [savedRow('sonnet', 'Sonnet'), savedRow('opus', 'Opus')];
    const afterAdd = [...initialCatalog, savedRow('claude-opus-5-5', 'Claude Opus 5.5')];
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(vibeySupply(initialCatalog));
    let finishPut!: (agent: AgentSupply) => void;
    vi.spyOn(modelsApi, 'putAgentModels').mockReturnValue(new Promise<AgentSupply>((resolve) => { finishPut = resolve; }));
    const onWrite = vi.fn();
    const user = userEvent.setup();
    render(<VibeyOwner onWrite={onWrite} />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    await user.click(await screen.findByRole('button', { name: /Claude Opus 5\.5/ }));

    // Before the save resolves, the user explicitly picks `opus`.
    await user.click(screen.getByRole('button', { name: /^opus$/ }));
    expect(onWrite).toHaveBeenCalledTimes(1);
    expect(onWrite).toHaveBeenLastCalledWith({ model: 'opus' });

    await act(async () => {
      finishPut(vibeySupply(afterAdd));
    });

    // The newly added model is in the list and the hint is gone, but `opus` stays selected.
    expect(await screen.findByRole('button', { name: /^Claude Opus 5\.5/ })).toBeTruthy();
    expect(document.querySelector('[data-new-models]')).toBeNull();
    expect(onWrite).toHaveBeenCalledTimes(1);
  });

  it('never fetches or shows Vibey hints for viewers without add permission or non-Vibey backends', async () => {
    hubMode = 'hub';
    const getCandidates = vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      providers: [candidate('claude-opus-5-5', 'Claude Opus 5.5', 'src_claude', 'Claude API')],
      in_list: [],
      new_model_ids: ['claude-opus-5-5'],
    });
    const user = userEvent.setup();
    render(<VibeyOwner role="viewer" />);

    await user.click(screen.getByRole('button', { name: /vibey/i }));
    await screen.findByText('chat.picker.model');
    expect(getCandidates).not.toHaveBeenCalled();
    expect(document.querySelector('[data-new-models]')).toBeNull();
    expect(updateHomePreferences).not.toHaveBeenCalled();

    cleanup();
    render(<VibeyOwner role="owner" initial={CLAUDE_ROUTE} />);
    await user.click(screen.getByRole('button', { name: /claude/i }));
    await screen.findByText('chat.picker.model');
    expect(getCandidates).not.toHaveBeenCalled();
    expect(document.querySelector('[data-new-models]')).toBeNull();
    expect(updateHomePreferences).not.toHaveBeenCalled();
  });

  it('uses saved backend_display_name without uppercasing and skips model fetch when offers_models is false', async () => {
    const customAgent = {
      id: 'agt_acp_kimi',
      name: 'acp_kimi',
      display_name: 'acp_kimi',
      description: null,
      backend: 'acp_kimi',
      backend_display_name: 'Kimi',
      backend_capabilities: { can_resume: false, offers_models: false },
      model: null,
      reasoning_effort: null,
      enabled: true,
      archived: false,
      archived_at: null,
      source: 'builtin',
      updated_at: '2026-12-01T00:00:00Z',
    };
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{ agent_name: 'acp_kimi', agent_backend: 'acp_kimi', model: null, reasoning_effort: null }}
          agents={[customAgent]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole('button', { name: /Kimi/ }));
    expect(await screen.findByText('settings.backends.addAssistant.capModelFallback')).toBeTruthy();
    expect(screen.getByText('settings.backends.addAssistant.capResumeFallback')).toBeTruthy();

    // Open Agent list page: section heading uses saved name ("Kimi") without uppercase class.
    await user.click(screen.getByRole('button', { name: /chat\.picker\.agent/ }));
    const headings = screen.getAllByText('Kimi');
    const sectionHeading = headings.find((el) => el.tagName === 'DIV');
    expect(sectionHeading).toBeTruthy();
    expect(sectionHeading?.className).not.toContain('uppercase');
    expect(screen.queryByText('acp_kimi')).toBeNull();
  });
});

describe('AgentRoutePicker direct assistant_trial catalog', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    cleanup();
    directTrialPayload = undefined;
    catalogReads = 0;
  });

  it('renders a direct assistant_trial catalog with labels and per-model efforts and no Hub exits', async () => {
    directTrialPayload = {
      backend: 'acp_kimi',
      mode: 'direct',
      source: 'assistant_trial',
      catalog_models: [
        { id: 'kimi-k2', display_name: 'Kimi K2', reasoning_efforts: ['low', 'high'], routeable: true },
        { id: 'kimi-lite', display_name: 'Kimi Lite', reasoning_efforts: [], routeable: true },
      ],
    };
    const customAgent = agent({
      id: 'agt_acp_kimi',
      name: 'acp_kimi',
      display_name: 'acp_kimi',
      backend: 'acp_kimi',
      backend_display_name: 'Kimi',
      backend_capabilities: { can_resume: true, offers_models: true },
      model: 'kimi-k2',
      reasoning_effort: null,
    });
    const onWrite = vi.fn();
    const DirectOwner: React.FC = () => {
      const [route, setRoute] = useState<AgentRouteValue>({
        agent_name: 'acp_kimi',
        agent_id: 'agt_acp_kimi',
        agent_backend: 'acp_kimi',
        agent_variant: 'acp_kimi',
        model: 'kimi-k2',
        reasoning_effort: 'high',
      });
      return (
        <InstanceAuthorizationContext.Provider
          value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: capabilitiesFor('owner') }}
        >
          <MemoryRouter>
            <AgentRoutePicker
              presentation="compact"
              value={route}
              agents={[customAgent]}
              onChange={(patch) => {
                setRoute((prev) => ({ ...prev, ...patch }));
                onWrite(patch);
              }}
            />
          </MemoryRouter>
        </InstanceAuthorizationContext.Provider>
      );
    };
    const user = userEvent.setup();
    render(<DirectOwner />);

    // Closed trigger resolves the persisted display_name from the direct trial catalog.
    expect(await screen.findByText('Kimi K2')).toBeTruthy();

    await user.click(screen.getByRole('button', { name: /Kimi/ }));
    const dialog = await screen.findByRole('dialog');
    const kimiK2Button = await within(dialog).findByRole('button', { name: /Kimi K2/ });
    const kimiLiteButton = within(dialog).getByRole('button', { name: /Kimi Lite/ });
    expect(within(kimiK2Button).getByText('Kimi K2')).toBeTruthy();
    expect(within(kimiK2Button).getByText('kimi-k2')).toBeTruthy();
    expect(within(kimiLiteButton).getByText('Kimi Lite')).toBeTruthy();
    expect(within(kimiLiteButton).getByText('kimi-lite')).toBeTruthy();
    // Direct trial catalogs never offer the Model Hub "Add model" exit.
    expect(within(dialog).queryByRole('button', { name: 'chat.picker.addModel' })).toBeNull();

    // Per-model efforts reflect kimi-k2's declared reasoning_efforts (low, high) and omit medium.
    expect(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.low' })).toBeTruthy();
    expect(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.high' })).toBeTruthy();
    expect(within(dialog).queryByRole('radio', { name: 'chat.picker.effortOptions.medium' })).toBeNull();

    // Switching to kimi-lite (reasoning_efforts: []) clears the unsupported effort and hides efforts.
    await user.click(kimiLiteButton);
    expect(onWrite).toHaveBeenLastCalledWith({ model: 'kimi-lite', reasoning_effort: null });
    expect(within(dialog).queryByRole('radiogroup', { name: 'chat.picker.effort' })).toBeNull();
  });

  it('renders an authoritative empty direct assistant_trial catalog with the assistant-owned fallback and no efforts', async () => {
    directTrialPayload = {
      backend: 'acp_goose',
      mode: 'direct',
      source: 'assistant_trial',
      catalog_models: [],
    };
    const customAgent = agent({
      id: 'agt_acp_goose',
      name: 'acp_goose',
      display_name: 'acp_goose',
      backend: 'acp_goose',
      backend_display_name: 'Goose',
      backend_capabilities: { can_resume: true, offers_models: true },
      model: null,
      reasoning_effort: null,
    });
    const user = userEvent.setup();
    render(
      <InstanceAuthorizationContext.Provider
        value={{ remote: false, instanceKind: null, instanceRole: 'owner', capabilities: capabilitiesFor('owner') }}
      >
        <MemoryRouter>
          <AgentRoutePicker
            presentation="compact"
            value={{
              agent_name: 'acp_goose',
              agent_id: 'agt_acp_goose',
              agent_backend: 'acp_goose',
              agent_variant: 'acp_goose',
              model: null,
              reasoning_effort: null,
            }}
            agents={[customAgent]}
            onChange={vi.fn()}
          />
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await user.click(screen.getByRole('button', { name: /Goose/ }));
    expect(await screen.findByText('settings.backends.addAssistant.capModelFallback')).toBeTruthy();
    expect(screen.queryByText('chat.picker.noModels')).toBeNull();
    expect(screen.queryByRole('radiogroup', { name: 'chat.picker.effort' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'chat.picker.addModel' })).toBeNull();
  });

  it('resolves direct assistant_trial efforts against the inherited Agent model when session model is unset', async () => {
    directTrialPayload = {
      backend: 'acp_kimi',
      mode: 'direct',
      source: 'assistant_trial',
      catalog_models: [
        { id: 'kimi-k2', display_name: 'Kimi K2', reasoning_efforts: ['low', 'high'], routeable: true },
        { id: 'kimi-lite', display_name: 'Kimi Lite', reasoning_efforts: [], routeable: true },
      ],
    };
    const customAgent = agent({
      id: 'agt_acp_kimi',
      name: 'acp_kimi',
      display_name: 'acp_kimi',
      backend: 'acp_kimi',
      backend_display_name: 'Kimi',
      backend_capabilities: { can_resume: true, offers_models: true },
      model: 'kimi-k2',
      reasoning_effort: null,
    });
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          agentLocked
          value={{
            agent_name: 'acp_kimi',
            agent_id: 'agt_acp_kimi',
            agent_backend: 'acp_kimi',
            agent_variant: 'acp_kimi',
            model: null,
            reasoning_effort: null,
          }}
          agents={[customAgent]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );

    await user.click(await screen.findByRole('button', { name: /Kimi K2/ }));
    const dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByRole('radio', { name: 'chat.picker.effortOptions.low' })).toBeTruthy();
    expect(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.high' })).toBeTruthy();
    expect(within(dialog).queryByRole('radio', { name: 'chat.picker.effortOptions.medium' })).toBeNull();

    await user.click(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.low' }));
    expect(onChange).toHaveBeenCalledWith({ reasoning_effort: 'low' });
  });

  it('preserves the last direct assistant_trial catalog on a transient unread failure and retries on next open', async () => {
    const initialCatalog: PickerAgentCatalog = {
      backend: 'acp_kimi',
      mode: 'direct',
      source: 'assistant_trial',
      catalog_models: [
        { id: 'kimi-k2', display_name: 'Kimi K2', reasoning_efforts: ['low', 'high'], routeable: true },
      ],
    };
    directTrialPayload = initialCatalog;
    const customAgent = agent({
      id: 'agt_acp_kimi',
      name: 'acp_kimi',
      display_name: 'acp_kimi',
      backend: 'acp_kimi',
      backend_display_name: 'Kimi',
      backend_capabilities: { can_resume: true, offers_models: true },
      model: 'kimi-k2',
      reasoning_effort: null,
    });
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          value={{
            agent_name: 'acp_kimi',
            agent_id: 'agt_acp_kimi',
            agent_backend: 'acp_kimi',
            agent_variant: 'acp_kimi',
            model: 'kimi-k2',
            reasoning_effort: null,
          }}
          agents={[customAgent]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );

    // First open loads the persisted direct trial catalog.
    await user.click(await screen.findByRole('button', { name: /Kimi/ }));
    let dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByRole('button', { name: /Kimi K2/ })).toBeTruthy();
    expect(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.high' })).toBeTruthy();
    await user.keyboard('{Escape}');

    // Second open encounters a transient read failure (agent === null -> hubUnread).
    directTrialPayload = null;
    await user.click(screen.getByRole('button', { name: /Kimi/ }));
    dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByRole('button', { name: /Kimi K2/ })).toBeTruthy();
    expect(within(dialog).getByRole('radio', { name: 'chat.picker.effortOptions.high' })).toBeTruthy();
    expect(within(dialog).queryByRole('radio', { name: 'chat.picker.effortOptions.medium' })).toBeNull();
    await user.keyboard('{Escape}');

    // Third open retries and picks up an updated persisted catalog.
    directTrialPayload = {
      backend: 'acp_kimi',
      mode: 'direct',
      source: 'assistant_trial',
      catalog_models: [
        { id: 'kimi-k2', display_name: 'Kimi K2', reasoning_efforts: ['low', 'high'], routeable: true },
        { id: 'kimi-k3', display_name: 'Kimi K3', reasoning_efforts: ['xhigh'], routeable: true },
      ],
    };
    await user.click(screen.getByRole('button', { name: /Kimi/ }));
    dialog = await screen.findByRole('dialog');
    expect(await within(dialog).findByRole('button', { name: /Kimi K3/ })).toBeTruthy();
  });

  it('uses configured display_name, preserved session snapshot, or removed fallback on the closed trigger', () => {
    const rawId = 'assistant-0123456789abcdef';
    const configured = agent({
      id: rawId,
      name: rawId,
      display_name: 'Kimi 编程助手',
      backend: rawId,
      backend_display_name: 'Kimi 编程助手',
      source: 'configured',
      model: null,
      reasoning_effort: null,
    });
    const baseValue = {
      agent_name: rawId,
      agent_id: rawId,
      agent_backend: rawId,
      agent_variant: rawId,
      model: null,
      reasoning_effort: null,
    };

    const activeView = render(
      <MemoryRouter>
        <AgentRoutePicker presentation="default" value={baseValue} agents={[configured]} onChange={vi.fn()} />
      </MemoryRouter>,
    );
    expect(activeView.container.textContent).toContain('Kimi 编程助手');
    expect(activeView.container.textContent).not.toContain(rawId);
    // Do not repeat identical name twice side by side (backend badge omitted when equal to triggerLabel).
    expect(activeView.container.textContent?.match(/Kimi 编程助手/g)?.length).toBe(1);
    activeView.unmount();

    // Archived direct configured catalog row must prefer the session's preserved binding snapshot,
    // or fall back to localized removed when no snapshot exists — never the deletion-time name.
    const archivedConfigured = agent({
      ...configured,
      display_name: '删除前最后名称',
      backend_display_name: null,
      archived: true,
      archived_at: '2026-12-05T00:00:00Z',
    });
    const archivedSnapshotView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ ...baseValue, agent_display_name: '旧版代码助手' }}
          agents={[archivedConfigured]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(archivedSnapshotView.container.textContent).toContain('旧版代码助手');
    expect(archivedSnapshotView.container.textContent).not.toContain('删除前最后名称');
    expect(archivedSnapshotView.container.textContent).not.toContain(rawId);
    archivedSnapshotView.unmount();

    const archivedNoSnapshotView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ ...baseValue, agent_display_name: null }}
          agents={[archivedConfigured]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(archivedNoSnapshotView.container.textContent).toContain('common.removedAssistant');
    expect(archivedNoSnapshotView.container.textContent).not.toContain('删除前最后名称');
    expect(archivedNoSnapshotView.container.textContent).not.toContain(rawId);
    archivedNoSnapshotView.unmount();

    // Archived named custom Agent backed by a configured assistant keeps its own archived display_name ("worker"),
    // never exposing its tombstoned routing name ("_worker-ab12").
    const archivedNamedWorker = agent({
      id: 'agt_worker',
      name: '_worker-ab12',
      display_name: 'worker',
      backend: rawId,
      backend_display_name: null,
      source: 'custom',
      archived: true,
      archived_at: '2026-12-05T00:00:00Z',
      model: null,
      reasoning_effort: null,
    });
    const archivedWorkerView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ agent_name: '_worker-ab12', agent_id: 'agt_worker', agent_backend: rawId, model: null, reasoning_effort: null }}
          agents={[archivedNamedWorker]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(archivedWorkerView.container.textContent).toContain('worker');
    expect(archivedWorkerView.container.textContent).not.toContain('_worker-ab12');
    archivedWorkerView.unmount();

    // Built-in claude Agent keeps its uppercase backend brand badge ("Claude Code"), not lowercase "claude".
    const builtinClaude = agent({
      id: 'agt_claude',
      name: 'claude',
      display_name: 'claude',
      backend: 'claude',
      backend_display_name: null,
      source: 'builtin',
      model: null,
      reasoning_effort: null,
    });
    const claudeView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ agent_name: 'claude', agent_id: 'agt_claude', agent_backend: 'claude', model: null, reasoning_effort: null }}
          agents={[builtinClaude]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    const claudeBadge = claudeView.getByText('Claude Code');
    expect(claudeBadge).toBeTruthy();
    expect(claudeBadge.parentElement?.className).toContain('uppercase');
    claudeView.unmount();

    const snapshotView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ ...baseValue, agent_display_name: '旧版代码助手' }}
          agents={[]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(snapshotView.container.textContent).toContain('旧版代码助手');
    expect(snapshotView.container.textContent).not.toContain(rawId);
    snapshotView.unmount();

    const fallbackView = render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="default"
          value={{ ...baseValue, agent_display_name: null }}
          agents={[]}
          onChange={vi.fn()}
        />
      </MemoryRouter>,
    );
    expect(fallbackView.container.textContent).toContain('common.removedAssistant');
    expect(fallbackView.container.textContent).not.toContain(rawId);
  });
});

describe('AgentRoutePicker stale unrouteable selected model', () => {
  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    hubMode = 'direct';
    hubUnread = false;
    directTrialPayload = undefined;
    catalogModels = null;
    catalogReasoning = {};
    catalogMenus = {};
    catalogLabels = {};
    catalogFast = [];
    catalogFastUnconfirmed = [];
    catalogReads = 0;
    deferReads = false;
    pendingReads.length = 0;
  });

  const STALE_ROUTE: AgentRouteValue = {
    agent_name: 'claude',
    agent_id: 'agt-claude',
    agent_backend: 'claude',
    agent_variant: 'claude',
    model: 'gemini-3.8-flash-high',
    reasoning_effort: 'high',
  };
  const hubCatalog = (models: PickerAgentCatalog['catalog_models']): PickerAgentCatalog => ({
    backend: 'claude',
    mode: 'hub',
    catalog_models: models,
  });

  it.each(['compact', 'columns'] as const)(
    'keeps an already selected stale model visible to change in %s mode without silently replacing it',
    async (presentation) => {
      hubMode = 'hub';
      directTrialPayload = hubCatalog([
        { id: 'gemini-3.8-flash-high', display_name: 'Gemini 3.8 Flash High', reasoning_efforts: ['low', 'high'], routeable: false },
        { id: 'gemini-3.8-flash-tiered', display_name: 'Gemini 3.8 Flash Tiered', reasoning_efforts: ['low', 'high'], routeable: true },
      ]);
      const onWrite = vi.fn();
      const user = userEvent.setup();
      render(<OptimisticOwner presentation={presentation} initial={STALE_ROUTE} onWrite={onWrite} />);

      // Closed trigger keeps the stale model; nothing is silently replaced on load.
      expect(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ })).toBeTruthy();
      expect(onWrite).not.toHaveBeenCalled();

      await user.click(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ }));
      const modelHeading = await screen.findByText('chat.picker.model');
      const modelScope = within(modelHeading.parentElement as HTMLElement);

      // The already-selected stale choice stays shown as the active row, alongside only routeable options.
      const staleRow = await modelScope.findByRole('button', { name: 'gemini-3.8-flash-high' });
      const routeableRow = modelScope.getByRole('button', { name: /Gemini 3\.8 Flash Tiered/ });
      expect(staleRow.className).toContain('text-cyan-ink');
      expect(routeableRow.className).not.toContain('text-cyan-ink');
      expect(staleRow.compareDocumentPosition(routeableRow) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

      // Clicking the stale row itself closes without mutating the route.
      await user.click(staleRow);
      expect(onWrite).not.toHaveBeenCalled();
      expect(screen.queryByText('chat.picker.model')).toBeNull();
      expect(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ })).toBeTruthy();

      // Reopen and switch to the routeable model; the stale model is no longer offered afterward.
      await user.click(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ }));
      const reopenedScope = within((await screen.findByText('chat.picker.model')).parentElement as HTMLElement);
      await user.click(await reopenedScope.findByRole('button', { name: /Gemini 3\.8 Flash Tiered/ }));
      expect(onWrite).toHaveBeenCalledWith({ model: 'gemini-3.8-flash-tiered' });

      await user.keyboard('{Escape}');
      await user.click(screen.getByRole('button', { name: /Gemini 3\.8 Flash Tiered|gemini-3\.8-flash-tiered/ }));
      const afterSwitchScope = within((await screen.findByText('chat.picker.model')).parentElement as HTMLElement);
      expect(await afterSwitchScope.findByRole('button', { name: /Gemini 3\.8 Flash Tiered/ })).toBeTruthy();
      expect(afterSwitchScope.queryByRole('button', { name: /gemini-3\.8-flash-high/ })).toBeNull();
    },
  );

  it('keeps an already selected stale model visible even when no routeable models remain', async () => {
    hubMode = 'hub';
    directTrialPayload = hubCatalog([
      { id: 'gemini-3.8-flash-high', display_name: 'Gemini 3.8 Flash High', reasoning_efforts: ['high'], routeable: false },
    ]);
    const onWrite = vi.fn();
    const user = userEvent.setup();
    render(<OptimisticOwner presentation="compact" initial={STALE_ROUTE} onWrite={onWrite} />);

    await user.click(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ }));
    const modelScope = within((await screen.findByText('chat.picker.model')).parentElement as HTMLElement);
    const staleRow = await modelScope.findByRole('button', { name: 'gemini-3.8-flash-high' });
    expect(staleRow.className).toContain('text-cyan-ink');
    expect(modelScope.queryByText('chat.picker.noModels')).toBeNull();

    await user.click(staleRow);
    expect(onWrite).not.toHaveBeenCalled();
  });

  it('keeps an agent-locked stale inherited model visible without mutating on click', async () => {
    hubMode = 'hub';
    directTrialPayload = hubCatalog([
      { id: 'gemini-3.8-flash-high', display_name: 'Gemini 3.8 Flash High', reasoning_efforts: ['low'], routeable: false },
      { id: 'gemini-3.8-flash-tiered', display_name: 'Gemini 3.8 Flash Tiered', reasoning_efforts: ['low'], routeable: true },
    ]);
    const staleAgent = agent({
      id: 'agt-bot',
      name: 'bot-agent',
      display_name: 'Bot',
      backend: 'claude',
      model: 'gemini-3.8-flash-high',
      reasoning_effort: null,
    });
    const onChange = vi.fn();
    const user = userEvent.setup();
    render(
      <MemoryRouter>
        <AgentRoutePicker
          presentation="compact"
          agentLocked
          value={{
            agent_name: 'bot-agent',
            agent_id: 'agt-bot',
            agent_backend: 'claude',
            agent_variant: 'claude',
            model: null,
            reasoning_effort: null,
          }}
          agents={[staleAgent]}
          onChange={onChange}
        />
      </MemoryRouter>,
    );

    await user.click(screen.getByRole('button', { name: /gemini-3\.8-flash-high/ }));
    const modelScope = within((await screen.findByText('chat.picker.model')).parentElement as HTMLElement);
    const staleRow = await modelScope.findByRole('button', { name: 'gemini-3.8-flash-high' });
    expect(staleRow.className).toContain('text-cyan-ink');
    await user.click(staleRow);
    expect(onChange).not.toHaveBeenCalled();
  });

  it('does not auto-select a newly added model when Hub echoes it as unrouteable', async () => {
    hubMode = 'hub';
    const user = userEvent.setup();
    const onChange = vi.fn();
    const supply = { backend: 'claude', mode: 'hub', menu_kind: 'fixed', cli_present: true, catalog_models: [] };
    const addedUnrouteable = {
      ...supply,
      catalog_models: [{
        id: 'gemini-3.8-flash-high',
        display_name: null,
        origin: 'provider',
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: false,
      }],
    };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
      builtin: [],
      in_list: [],
      providers: [{
        id: 'gemini-3.8-flash-high',
        display_name: null,
        reasoning_efforts: [],
        origin: 'provider',
        suppliers: [{ source_id: 'src_a', source_name: 'Relay', model_id: 'gemini-3.8-flash-high' }],
      }],
    });
    vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
    vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue(addedUnrouteable as never);

    render(
      <ToastContext.Provider value={{ showToast: vi.fn() }}>
        <HubPicker role="owner" onChange={onChange} />
      </ToastContext.Provider>,
    );
    await openMenu(user);
    await user.click(await screen.findByRole('button', { name: 'chat.picker.addModel' }));

    const dialog = within(await screen.findByRole('dialog', { name: 'settings.models.gateway.picker.title' }));
    await user.click(await dialog.findByRole('checkbox', { name: /gemini-3\.8-flash-high/ }));
    await user.click(dialog.getByRole('button', { name: 'settings.models.gateway.picker.confirm' }));
    await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    expect(onChange).not.toHaveBeenCalled();
  });

  it('selects a newly hand-added offered row from the projected PUT response while keeping a hidden sibling excluded', async () => {
    const clipboardWrite = vi.fn().mockResolvedValue(undefined);
    const originalClipboard = navigator.clipboard;
    const originalExecCommand = document.execCommand;
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: clipboardWrite } });
    document.execCommand = vi.fn(() => false);
    try {
      hubMode = 'hub';
      const user = userEvent.setup();
      const onChange = vi.fn();
      const hiddenSibling = {
        id: 'gemini-3.8-flash-high',
        display_name: 'Gemini 3.8 Flash High',
        origin: 'provider' as const,
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: false,
      };
      const handAdded = {
        id: 'my-finetune',
        display_name: null,
        origin: 'manual' as const,
        models_dev_id: null,
        context_window: null,
        max_output_tokens: null,
        input_modalities: ['text'],
        output_modalities: ['text'],
        supports_tools: true,
        supports_reasoning: true,
        reasoning_efforts: ['high'],
        locked: false,
        routeable: true,
      };
      const supply = {
        backend: 'claude',
        mode: 'hub',
        menu_kind: 'fixed',
        cli_present: true,
        catalog_models: [hiddenSibling],
      };
      const projectedPut = { ...supply, catalog_models: [hiddenSibling, handAdded] };
      vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(supply as never);
      vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue({
        builtin: [],
        in_list: [],
        providers: [],
      });
      vi.spyOn(modelsApi, 'searchModelsDev').mockResolvedValue([]);
      const write = vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue(projectedPut as never);

      render(
        <ToastContext.Provider value={{ showToast: vi.fn() }}>
          <HubPicker role="owner" onChange={onChange} />
        </ToastContext.Provider>,
      );
      await openMenu(user);
      await user.click(await screen.findByRole('button', { name: 'chat.picker.addModel' }));

      const dialog = within(await screen.findByRole('dialog', { name: 'settings.models.gateway.picker.title' }));
      await vi.waitFor(() => expect((dialog.getByLabelText('settings.models.gateway.picker.search') as HTMLInputElement).disabled).toBe(false));
      await user.type(dialog.getByLabelText('settings.models.gateway.picker.search'), 'my-finetune');
      await user.click(await dialog.findByRole('button', { name: /settings\.models\.gateway\.picker\.customFromQuery/ }));
      await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

      // Exactly one PUT, preserving the hidden sibling in baseline/models and adding the manual row.
      expect(write).toHaveBeenCalledTimes(1);
      expect(write).toHaveBeenCalledWith('claude', expect.objectContaining({
        baseline: [hiddenSibling],
        models: [hiddenSibling, expect.objectContaining({ id: 'my-finetune', origin: 'manual' })],
      }));
      // The projected hand-added row is selected (effort cleared because `low` is unsupported on `my-finetune`).
      expect(onChange).toHaveBeenCalledWith({ model: 'my-finetune', reasoning_effort: null });

      // Reopen while the next catalog read is still in flight: the catalog published
      // from the projected PUT response offers `my-finetune` and keeps `gemini-3.8-flash-high` hidden.
      deferReads = true;
      await openMenu(user);
      const modelScope = within((await screen.findByText('chat.picker.model')).parentElement as HTMLElement);
      expect(modelScope.getByRole('button', { name: 'my-finetune' })).toBeTruthy();
      expect(modelScope.queryByRole('button', { name: /gemini-3\.8-flash-high|Gemini 3\.8 Flash High/ })).toBeNull();
      expect(clipboardWrite).not.toHaveBeenCalled();
    } finally {
      Object.defineProperty(navigator, 'clipboard', { configurable: true, value: originalClipboard });
      document.execCommand = originalExecCommand;
    }
  });
});
