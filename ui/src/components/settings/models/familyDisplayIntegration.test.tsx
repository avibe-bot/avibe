// @vitest-environment jsdom
// End-to-end UI contract tests for display-only model family metadata
// (Product decision 774a7fffb27d):
// - Action values (add, select, probe, edit, remove, refusal clear) ALWAYS use
//   the exact registered member `id`, never `family_id`.
// - Read-only metadata (`family_id`, `family_efforts`, `family_default`,
//   `selectable`) is never written back on PUT.
// - Single family rows show display name + plain `family_id` + declared efforts;
//   multiple saved/actionable siblings show exact IDs on line 2 and act
//   independently.
// - Locked/inherited Bot/Session effort-only changes never materialize `model`.
// - Refresh reorder keeps saved exact members stable.
// - Absent declarations render identically to master.
import * as React from 'react';
import { cleanup, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { I18nextProvider } from 'react-i18next';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import { ToastProvider } from '@/context/ToastProvider';
import { BotsContext, type BotsState } from '@/context/BotsContext';
import { Combobox } from '@/components/ui/combobox';
import { AgentRoutePicker, type AgentRoutePatch } from '@/components/workbench/AgentRoutePicker';
import { backendModelComboboxOptions, hubCatalogModels } from '@/lib/backendModels';
import { AddModelsDialog } from './AddModelsDialog';
import { BackendModelCatalogDialog } from './BackendModelCatalogDialog';
import { BackendModelPickerDialog } from './BackendModelPickerDialog';
import { SourceDetailPanel } from './SourceDetailPanel';
import { SourceTestDialog } from './SourceTestDialog';
import { collapseSourceModels } from './familyDisplay';
import { modelsApi } from './modelsApi';
import type { SourceMutationLanding, SourceMutationLandingReads, SourceMutationSettlement, TrackSourceMutation } from './mutationSettlement';
import { readyRegion, unreadRegion } from './regionRead';
import type {
  AgentSupply,
  BackendModel,
  BackendModelCandidates,
  HostedToolsStatus,
  ModelCandidate,
  PickerAgentCatalog,
  Source,
  SuppliedModel,
} from './types';

if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
}
if (typeof Element !== 'undefined' && !Element.prototype.scrollIntoView) {
  Element.prototype.scrollIntoView = () => {};
}

const AT = '2026-12-10T10:00:00Z';
const HYDROGEN_EFFORTS = ['low', 'medium', 'high', 'xhigh'];

const supplied = (id: string, extra: Partial<SuppliedModel> = {}): SuppliedModel => ({
  id,
  display_name: null,
  origin: 'discovered',
  reasoning_efforts: [],
  reasoning_efforts_source: null,
  discovered_at: AT,
  ...extra,
});

const savedBackendModel = (id: string, extra: Partial<BackendModel> = {}): BackendModel => ({
  id,
  display_name: null,
  origin: 'provider',
  models_dev_id: null,
  context_window: null,
  max_output_tokens: null,
  input_modalities: [],
  output_modalities: [],
  supports_tools: null,
  supports_reasoning: null,
  reasoning_efforts: [],
  locked: false,
  routeable: true,
  ...extra,
});

const baseSource = (models: SuppliedModel[], extra: Partial<Source> = {}): Source => ({
  id: 'src_gemini_syn',
  last_discovered_at: AT,
  kind: 'subscription',
  vendor: 'gemini',
  display_name: 'Gemini',
  protocol: 'openai_chat',
  base_url: null,
  supply_channel: 'hub',
  billing: 'monthly',
  state: { status: 'active', retry_at: null, detail_key: null },
  account_label: null,
  credential_ref: null,
  models,
  ...extra,
});

let mockPickerCatalog: PickerAgentCatalog | null = null;
const mockApi = {
  readModelHubAgentCatalogForModelPicker: vi.fn(async () => mockPickerCatalog),
  getModelHubAgents: vi.fn(async () => ({ ok: true, agents: [] })),
};
vi.mock('@/context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/context/ApiContext')>()),
  useApi: () => mockApi,
}));

const mutationLanding = (): SourceMutationLanding => ({} as SourceMutationLandingReads);
const settlement = (overrides: Partial<SourceMutationSettlement> = {}): SourceMutationSettlement => ({
  source: vi.fn().mockResolvedValue(mutationLanding()),
  gone: vi.fn().mockResolvedValue(mutationLanding()),
  unread: vi.fn().mockResolvedValue(mutationLanding()),
  release: vi.fn(),
  readInventory: vi.fn(async () => ({ snapshot: 1, sources: [] })),
  ...overrides,
});

const emptyTools: HostedToolsStatus = { tools: [] };

const stubBotsContext: BotsState = {
  enabled: true,
  canManage: true,
  bots: [],
  loaded: true,
  listed: true,
  mainBot: null,
  limit: null,
  atLimit: false,
  statusBySession: {},
  botForSession: () => undefined,
  botForAgent: () => undefined,
  botForHandle: () => undefined,
  displayName: (bot) => bot.display_name || bot.handle,
  afterWrite: async () => undefined,
  holdOrder: () => () => undefined,
  setHideDetails: async () => false,
  openProfile: () => undefined,
  profileRequest: null,
  closeProfile: () => undefined,
};

const wrap = (node: React.ReactNode) => (
  <I18nextProvider i18n={i18n}>
    <ToastProvider>{node}</ToastProvider>
  </I18nextProvider>
);

describe('Display-only model family metadata integration', () => {
  let writeTextStub: ReturnType<typeof vi.fn>;
  let execCommandStub: ReturnType<typeof vi.fn>;
  let originalClipboard: PropertyDescriptor | undefined;
  let originalExecCommand: PropertyDescriptor | undefined;

  beforeEach(() => {
    // Isolate both native and fallback clipboard paths on the Mac.
    writeTextStub = vi.fn().mockResolvedValue(undefined);
    execCommandStub = vi.fn().mockReturnValue(true);
    originalClipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard');
    originalExecCommand = Object.getOwnPropertyDescriptor(document, 'execCommand');
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: writeTextStub } });
    Object.defineProperty(document, 'execCommand', { configurable: true, value: execCommandStub });
  });

  afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
    if (originalClipboard) Object.defineProperty(navigator, 'clipboard', originalClipboard);
    else Reflect.deleteProperty(navigator, 'clipboard');
    if (originalExecCommand) Object.defineProperty(document, 'execCommand', originalExecCommand);
    else Reflect.deleteProperty(document, 'execCommand');
    expect(writeTextStub).not.toHaveBeenCalled();
    expect(execCommandStub).not.toHaveBeenCalled();
  });

  it('Add Model displays plain family_id + effort chips but PUTs the exact registered member ID with zero read-only metadata', async () => {
    const candidate: ModelCandidate = {
      id: 'opaque-hydrogen-default',
      display_name: 'Gemini 4 Hydrogen',
      family_id: 'gemini-4-hydrogen',
      family_efforts: HYDROGEN_EFFORTS,
      family_default: true,
      reasoning_efforts: HYDROGEN_EFFORTS,
      suppliers: [{ source_id: 'src_gemini_syn', source_name: 'Gemini', model_id: 'opaque-hydrogen-default' }],
      origin: 'provider',
    };
    const candidatesResponse: BackendModelCandidates = {
      builtin: [],
      providers: [candidate],
      in_list: [],
    };
    const baselineAgent: AgentSupply = {
      backend: 'vibey',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'open',
      sources: { order: ['src_gemini_syn'] },
      catalog_models: [
        savedBackendModel('existing-family-member', {
          display_name: 'Existing Family',
          family_id: 'existing-family',
          family_efforts: ['low', 'high'],
          reasoning_efforts: ['low', 'high'],
        }),
      ],
    };

    vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue(candidatesResponse);
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(baselineAgent);
    const putSpy = vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue({
      ...baselineAgent,
      catalog_models: [...(baselineAgent.catalog_models ?? []), savedBackendModel('opaque-hydrogen-default')],
    });
    const onAdded = vi.fn();

    render(wrap(
      <AddModelsDialog
        open
        backend="vibey"
        onClose={vi.fn()}
        onAdded={onAdded}
      />,
    ));

    const row = await screen.findByRole('checkbox', { name: /Gemini 4 Hydrogen/i });
    expect(row.getAttribute('data-candidate-id')).toBe('opaque-hydrogen-default');
    expect(within(row).getByText('gemini-4-hydrogen')).toBeTruthy();
    expect(within(row).queryByText('opaque-hydrogen-default')).toBeNull();
    expect(within(row).getAllByText(/Low|Medium|High|Extra High|低|中|高|超高/i).length).toBeGreaterThanOrEqual(4);

    await userEvent.click(row);
    await userEvent.click(screen.getByRole('button', { name: /Add 1 model|添加 1 个模型/i }));

    await waitFor(() => expect(putSpy).toHaveBeenCalledTimes(1));
    const [backendArg, putBody] = putSpy.mock.calls[0];
    expect(backendArg).toBe('vibey');
    expect(putBody.models.map((m) => m.id)).toEqual(['existing-family-member', 'opaque-hydrogen-default']);
    expect(putBody.expected_suppliers).toEqual({
      'opaque-hydrogen-default': [{ source_id: 'src_gemini_syn', model_id: 'opaque-hydrogen-default' }],
    });
    // Zero read-only display fields echoed on PUT (baseline or models).
    for (const entry of [...putBody.baseline, ...putBody.models]) {
      expect('family_id' in entry).toBe(false);
      expect('family_efforts' in entry).toBe(false);
      expect('family_default' in entry).toBe(false);
      expect('selectable' in entry).toBe(false);
    }
    await waitFor(() => expect(onAdded).toHaveBeenCalledWith(['opaque-hydrogen-default'], expect.anything()));
  });

  it('Add Model in_list shows plain family_id for one saved member and exact IDs on line 2 for multiple saved siblings', async () => {
    const oneSaved: BackendModelCandidates = {
      builtin: [],
      providers: [],
      in_list: [
        {
          id: 'gemini-4-hydrogen-low',
          display_name: 'Gemini 4 Hydrogen',
          family_id: 'gemini-4-hydrogen',
          family_efforts: HYDROGEN_EFFORTS,
          reasoning_efforts: HYDROGEN_EFFORTS,
          suppliers: [{ source_id: 'src_gemini_syn', source_name: 'Gemini', model_id: 'gemini-4-hydrogen-low' }],
          origin: 'provider',
        },
      ],
    };
    const candidatesSpy = vi.spyOn(modelsApi, 'getAgentModelCandidates').mockResolvedValue(oneSaved);

    render(wrap(
      <BackendModelPickerDialog
        open
        backend="vibey"
        listedIds={new Set(['gemini-4-hydrogen-low'])}
        initialQuery="hydrogen"
        onCancel={vi.fn()}
        onAdd={vi.fn()}
      />,
    ));

    const singleRow = await screen.findByRole('checkbox', { name: /Gemini 4 Hydrogen/i });
    expect(singleRow.getAttribute('data-candidate-id')).toBe('gemini-4-hydrogen-low');
    expect(within(singleRow).getByText('gemini-4-hydrogen')).toBeTruthy();
    expect(within(singleRow).queryByText('gemini-4-hydrogen-low')).toBeNull();
    cleanup();

    const twoSaved: BackendModelCandidates = {
      builtin: [],
      providers: [],
      in_list: [
        {
          id: 'gemini-4-hydrogen-low',
          display_name: 'Gemini 4 Hydrogen',
          family_id: 'gemini-4-hydrogen',
          family_efforts: HYDROGEN_EFFORTS,
          reasoning_efforts: HYDROGEN_EFFORTS,
          suppliers: [{ source_id: 'src_gemini_syn', source_name: 'Gemini', model_id: 'gemini-4-hydrogen-low' }],
          origin: 'provider',
        },
        {
          id: 'gemini-4-hydrogen-high',
          display_name: 'Gemini 4 Hydrogen',
          family_id: 'gemini-4-hydrogen',
          family_efforts: HYDROGEN_EFFORTS,
          reasoning_efforts: HYDROGEN_EFFORTS,
          suppliers: [{ source_id: 'src_gemini_syn', source_name: 'Gemini', model_id: 'gemini-4-hydrogen-high' }],
          origin: 'provider',
        },
      ],
    };
    candidatesSpy.mockResolvedValue(twoSaved);

    render(wrap(
      <BackendModelPickerDialog
        open
        backend="vibey"
        listedIds={new Set(['gemini-4-hydrogen-low', 'gemini-4-hydrogen-high'])}
        initialQuery="hydrogen"
        onCancel={vi.fn()}
        onAdd={vi.fn()}
      />,
    ));

    await waitFor(() => expect(screen.getAllByRole('checkbox', { name: /Gemini 4 Hydrogen/i })).toHaveLength(2));
    expect(screen.getByText('gemini-4-hydrogen-low')).toBeTruthy();
    expect(screen.getByText('gemini-4-hydrogen-high')).toBeTruthy();
  });

  it('SourceTestDialog defaults to selectable family_default and probes exact registered member IDs (never family_id)', async () => {
    const src = baseSource([
      supplied('gemini-4-hydrogen-tiered-high', { selectable: 'no', display_name: 'Gemini 4 Hydrogen' }),
      supplied('gemini-4-hydrogen-low', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS }),
      supplied('gemini-4-hydrogen-high', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS, family_default: true }),
    ]);
    const probeSpy = vi.spyOn(modelsApi, 'probeSource').mockResolvedValue({
      source_id: src.id,
      reachable: true,
      model_id: 'gemini-4-hydrogen-high',
      protocol: 'openai_chat',
      latency_ms: 12,
      error: null,
      provider_response: {
        reached: true,
        stage: 'success',
        http_status: 200,
        error_type: null,
        error_message: null,
        reply_excerpt: 'ok',
        local_error: null,
        elapsed_ms: 12,
      },
    });
    const track: TrackSourceMutation = async (work) => work(src, {
      ...settlement(),
      unread: async () => ({
        sources: readyRegion([src]),
        supply: readyRegion([]),
        runtime: unreadRegion(),
        chains: readyRegion({}),
      }),
    });

    render(wrap(<SourceTestDialog source={src} trackMutation={track} onClose={vi.fn()} />));

    const combo = screen.getByRole('combobox');
    expect(combo.textContent).toContain('gemini-4-hydrogen-high');

    await userEvent.click(screen.getByRole('button', { name: /^Run test$|^运行测试$/i }));
    await waitFor(() => expect(probeSpy).toHaveBeenCalledWith(src.id, 'gemini-4-hydrogen-high'));
  });

  it('SourceDetailPanel collapses automatic offers deterministically, preserves saved member across refresh reorder, and clears/removes multiple siblings independently', async () => {
    // 1) Purely automatic collapse with code-point tie-break (no family_default).
    const orderA = [
      supplied('opaque-z9', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS }),
      supplied('opaque-a1', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS }),
      supplied('opaque-m5', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS }),
      supplied('gemini-4-hydrogen-tiered-high', { selectable: 'no', display_name: 'Gemini 4 Hydrogen' }),
      supplied('gemini-4-hydrogen-sonar', { selectable: 'no' }),
    ];
    const orderB = [...orderA].reverse();
    expect(collapseSourceModels(orderA, () => false).models.map((m) => m.id)).toEqual(['opaque-a1']);
    expect(collapseSourceModels(orderB, () => false).models.map((m) => m.id)).toEqual(['opaque-a1']);

    // 2) Single saved member shows as family and stays unchanged when refresh reorders siblings.
    const savedBefore = baseSource(
      [
        supplied('gemini-4-hydrogen-high', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS, family_default: true }),
        supplied('gemini-4-hydrogen-low', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS }),
        supplied('gemini-4-hydrogen-tiered-high', { selectable: 'no', display_name: 'Gemini 4 Hydrogen' }),
      ],
      { adopted_by: [{ backend: 'vibey', menu_model: 'gemini-4-hydrogen-low' }] },
    );
    const savedAfterReorder: Source = {
      ...savedBefore,
      models: [...savedBefore.models].reverse(),
    };
    vi.spyOn(modelsApi, 'refreshSource').mockResolvedValue({
      source: savedAfterReorder,
      removed_hops: [],
      interrupted: [],
    });

    const RefreshPanel: React.FC = () => {
      const [current, setCurrent] = React.useState(savedBefore);
      const track: TrackSourceMutation = async (work) => {
        const base = settlement();
        return work(current, {
          ...base,
          source: async (next, scope) => {
            setCurrent(next);
            return base.source(next, scope);
          },
        });
      };
      return (
        <SourceDetailPanel
          source={current}
          hostedTools={readyRegion(emptyTools)}
          trackMutation={track}
          onReauth={vi.fn()}
          onMutationCommitted={vi.fn()}
        />
      );
    };

    render(wrap(<RefreshPanel />));
    let rows = document.querySelectorAll('.model-hub-source-table-row');
    expect(rows).toHaveLength(1);
    expect(rows[0].getAttribute('data-model-id')).toBe('gemini-4-hydrogen-low');
    expect(within(rows[0] as HTMLElement).getByText('gemini-4-hydrogen')).toBeTruthy();

    await userEvent.click(screen.getByRole('button', { name: /Refetch|重新拉取/i }));
    await waitFor(() => {
      rows = document.querySelectorAll('.model-hub-source-table-row');
      expect(rows).toHaveLength(1);
      expect(rows[0].getAttribute('data-model-id')).toBe('gemini-4-hydrogen-low');
    });
    cleanup();

    // 3) Multiple saved/manual/refused siblings show exact IDs on line 2 and Clear/Remove act on each member only.
    const xhighRefusal = { effort: 'xhigh', basis: 'observed' as const, observed_at: AT, detail: '400 unsupported_effort' };
    const multiSource = baseSource(
      [
        supplied('gemini-4-hydrogen-low', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS, refused_efforts: [xhighRefusal] }),
        supplied('gemini-4-hydrogen-high', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS, family_default: true, refused_efforts: [xhighRefusal] }),
        supplied('gemini-4-hydrogen-medium', { family_id: 'gemini-4-hydrogen', display_name: 'Gemini 4 Hydrogen', family_efforts: HYDROGEN_EFFORTS, origin: 'manual' }),
      ],
      {
        kind: 'api_key',
        adopted_by: [
          { backend: 'vibey', menu_model: 'gemini-4-hydrogen-low' },
          { backend: 'vibey', menu_model: 'gemini-4-hydrogen-high' },
        ],
      },
    );
    const multiTools: HostedToolsStatus = {
      tools: [
        {
          name: 'web_search',
          prefer_native: true,
          services: {},
          service_order: [],
          enabled: true,
          status: {
            latest_ok: null,
            verified: [],
            refused: [
              { source_id: multiSource.id, model_id: 'gemini-4-hydrogen-low', aspect: 'call', at: AT, reason: '400 no_search' },
              { source_id: multiSource.id, model_id: 'gemini-4-hydrogen-high', aspect: 'call', at: AT, reason: '400 no_search' },
            ],
          },
          executor_order: null,
          effective_order: [],
          executor_candidates: [],
        },
      ],
    };
    const onClearTool = vi.fn();
    const afterClearLowEffort: Source = {
      ...multiSource,
      models: multiSource.models.map((m) => (m.id === 'gemini-4-hydrogen-low' ? { ...m, refused_efforts: [] } : m)),
    };
    const clearEffortSpy = vi.spyOn(modelsApi, 'clearRefusedEffort').mockResolvedValue(afterClearLowEffort);
    const removeModelSpy = vi.spyOn(modelsApi, 'deleteCustomModel').mockResolvedValue({
      ...afterClearLowEffort,
      models: afterClearLowEffort.models.filter((m) => m.id !== 'gemini-4-hydrogen-medium'),
    });

    const MultiPanel: React.FC = () => {
      const [current, setCurrent] = React.useState(multiSource);
      const track: TrackSourceMutation = async (work) => {
        const base = settlement();
        return work(current, {
          ...base,
          source: async (next, scope) => {
            setCurrent(next);
            return base.source(next, scope);
          },
        });
      };
      return (
        <SourceDetailPanel
          source={current}
          hostedTools={readyRegion(multiTools)}
          onClearHostedRefusal={onClearTool}
          trackMutation={track}
          onReauth={vi.fn()}
          onMutationCommitted={vi.fn()}
        />
      );
    };

    render(wrap(<MultiPanel />));
    const lowRow = document.querySelector('[data-model-id="gemini-4-hydrogen-low"]') as HTMLElement;
    const highRow = document.querySelector('[data-model-id="gemini-4-hydrogen-high"]') as HTMLElement;
    const manualRow = document.querySelector('[data-model-id="gemini-4-hydrogen-medium"]') as HTMLElement;
    expect(within(lowRow).getByText('gemini-4-hydrogen-low')).toBeTruthy();
    expect(within(highRow).getByText('gemini-4-hydrogen-high')).toBeTruthy();
    expect(within(manualRow).getByText('gemini-4-hydrogen-medium')).toBeTruthy();

    // Clear web_search on low only.
    await userEvent.click(within(lowRow).getByRole('button', { name: /Clear the web search refusal of gemini-4-hydrogen-low|清除 gemini-4-hydrogen-low 的网页搜索拒绝记录/i }));
    expect(onClearTool).toHaveBeenCalledWith('web_search', 'gemini-4-hydrogen-low');

    // Clear xhigh effort on low only; high's effort chip stays.
    await userEvent.click(within(lowRow).getByRole('button', { name: /Clear the Extra High refusal of gemini-4-hydrogen-low|清除 gemini-4-hydrogen-low 的 .+ 拒绝记录/i }));
    expect(clearEffortSpy).toHaveBeenCalledWith(multiSource.id, 'gemini-4-hydrogen-low', 'xhigh');
    await waitFor(() => expect(lowRow.querySelector('[data-capability="effort:xhigh"]')).toBeNull());
    expect(highRow.querySelector('[data-capability="effort:xhigh"]')).not.toBeNull();

    // Remove manual sibling only.
    await userEvent.click(within(manualRow).getByRole('button', { name: /More actions|更多操作|gemini-4-hydrogen-medium/i }));
    await userEvent.click(await screen.findByRole('menuitem', { name: /Remove|移除/i }));
    await waitFor(() => expect(removeModelSpy).toHaveBeenCalledWith(multiSource.id, 'gemini-4-hydrogen-medium', undefined));
  });

  it('BackendModelCatalogDialog shows exact IDs for multiple saved siblings, edits/removes one without touching the other, and strips read-only fields on PUT', async () => {
    const lowModel = savedBackendModel('gemini-4-hydrogen-low', {
      display_name: 'Gemini 4 Hydrogen',
      reasoning_efforts: ['low'],
      family_id: 'gemini-4-hydrogen',
      family_efforts: HYDROGEN_EFFORTS,
    });
    const highModel = savedBackendModel('gemini-4-hydrogen-high', {
      display_name: 'Gemini 4 Hydrogen',
      reasoning_efforts: ['high'],
      family_id: 'gemini-4-hydrogen',
      family_efforts: HYDROGEN_EFFORTS,
      family_default: true,
    });
    const baselineAgent: AgentSupply = {
      backend: 'vibey',
      cli_present: true,
      mode: 'hub',
      menu_kind: 'open',
      sources: { order: ['src_gemini_syn'] },
      catalog_models: [lowModel, highModel],
    };
    vi.spyOn(modelsApi, 'getAgentSources').mockResolvedValue(baselineAgent);
    const putSpy = vi.spyOn(modelsApi, 'putAgentModels').mockResolvedValue({
      ...baselineAgent,
      catalog_models: [highModel],
    });

    render(wrap(
      <BackendModelCatalogDialog
        open
        backend="vibey"
        canReadSources
        sourceNames={{ src_gemini_syn: 'Gemini' }}
        catalogWrite={{ pending: false, track: (work) => work() }}
        onClose={vi.fn()}
        onSaved={vi.fn()}
        onObserved={vi.fn()}
      />,
    ));

    await waitFor(() => expect(screen.getByText('gemini-4-hydrogen-low')).toBeTruthy());
    expect(screen.getByText('gemini-4-hydrogen-high')).toBeTruthy();

    // Edit ONLY gemini-4-hydrogen-high's display_name, and remove ONLY gemini-4-hydrogen-low.
    await userEvent.click(screen.getByRole('button', { name: /Edit gemini-4-hydrogen-high|编辑 gemini-4-hydrogen-high/i }));
    const nameInput = await screen.findByLabelText(/Display name|显示名称/i);
    await userEvent.clear(nameInput);
    await userEvent.type(nameInput, 'Hydrogen Custom High');
    await userEvent.click(screen.getByRole('button', { name: /Save model|保存模型|Apply|应用/i }));

    await userEvent.click(screen.getByRole('button', { name: /Remove gemini-4-hydrogen-low|移除 gemini-4-hydrogen-low/i }));
    await userEvent.click(screen.getByRole('button', { name: /^Save$|^保存$/i }));

    await waitFor(() => expect(putSpy).toHaveBeenCalledTimes(1));
    const [, body] = putSpy.mock.calls[0];
    expect(body.models.map((m) => m.id)).toEqual(['gemini-4-hydrogen-high']);
    expect(body.models[0].display_name).toBe('Hydrogen Custom High');
    expect(body.models[0].reasoning_efforts).toEqual(['high']);
    expect(body.baseline.map((m) => m.id)).toEqual(['gemini-4-hydrogen-low', 'gemini-4-hydrogen-high']);
    for (const row of [...body.baseline, ...body.models]) {
      expect('family_id' in row).toBe(false);
      expect('family_efforts' in row).toBe(false);
      expect('family_default' in row).toBe(false);
      expect('selectable' in row).toBe(false);
    }
  });

  it('AgentRoutePicker and Combobox show plain family_id for single saved member, exact IDs for multiple siblings, emit exact IDs, and keep locked inherited model untouched on effort-only change', async () => {
    // 1) Single saved member with legacy persisted reasoning_efforts=['low'] gets full family_efforts minus exact-route omitted=['xhigh'].
    const singleCatalog: PickerAgentCatalog = {
      backend: 'vibey',
      mode: 'hub',
      catalog_models: [
        {
          ...savedBackendModel('gemini-4-hydrogen-low', {
            display_name: 'Gemini 4 Hydrogen',
            reasoning_efforts: ['low'],
            family_id: 'gemini-4-hydrogen',
            family_efforts: HYDROGEN_EFFORTS,
          }),
          effort_menu: { omitted: ['xhigh'], not_on: {} },
        },
        {
          ...savedBackendModel('opaque-nameless-x7', {
            display_name: null,
            reasoning_efforts: [],
            family_id: 'nameless-family',
            family_efforts: ['low', 'high'],
          }),
          effort_menu: { omitted: [], not_on: {} },
        },
      ],
    };
    const projectedSingle = hubCatalogModels(singleCatalog, 'vibey')!;
    expect(projectedSingle.modelLabels).toEqual({
      'gemini-4-hydrogen-low': 'Gemini 4 Hydrogen',
      'opaque-nameless-x7': 'nameless-family',
    });
    expect(projectedSingle.modelDisplayIds).toEqual({
      'gemini-4-hydrogen-low': 'gemini-4-hydrogen',
      'opaque-nameless-x7': 'nameless-family',
    });
    expect(projectedSingle.reasoningOptions?.['gemini-4-hydrogen-low']?.map((o) => o.value)).toEqual(['low', 'medium', 'high']);

    // Verify Combobox (used by AgentsPage & NewAgentDialog) displays family_id and selects exact member ID.
    const onComboChange = vi.fn();
    render(wrap(
      <Combobox
        options={backendModelComboboxOptions(projectedSingle)}
        value=""
        onValueChange={onComboChange}
      />,
    ));
    await userEvent.click(screen.getByRole('combobox'));
    expect(await screen.findByText('gemini-4-hydrogen')).toBeTruthy();
    expect(screen.queryByText('gemini-4-hydrogen-low')).toBeNull();
    await userEvent.click(screen.getByText('Gemini 4 Hydrogen'));
    expect(onComboChange).toHaveBeenCalledWith('gemini-4-hydrogen-low');
    cleanup();

    // 2) Locked Bot / inherited Session: model=null inherits agent.model='gemini-4-hydrogen-low'.
    // Effort-only change to High emits ONLY { reasoning_effort: 'high' } — never materializes `model`!
    mockPickerCatalog = singleCatalog;
    const onLockedChange = vi.fn<(patch: AgentRoutePatch) => void>();

    render(wrap(
      <MemoryRouter>
        <BotsContext.Provider value={stubBotsContext}>
          <AgentRoutePicker
            presentation="compact"
            agentLocked
            value={{
              agent_name: 'main',
              agent_backend: 'vibey',
              model: null,
              reasoning_effort: 'low',
            }}
            agents={[
              {
                id: 'agent_main',
                name: 'main',
                display_name: 'Main Bot',
                description: null,
                backend: 'vibey',
                model: 'gemini-4-hydrogen-low',
                reasoning_effort: 'low',
                enabled: true,
                archived: false,
                archived_at: null,
                source: 'user',
                updated_at: AT,
              },
            ]}
            onChange={onLockedChange}
          />
        </BotsContext.Provider>
      </MemoryRouter>,
    ));

    await userEvent.click(screen.getByRole('button', { name: /Switch model|切换模型|Gemini 4 Hydrogen|gemini-4-hydrogen-low/i }));
    const surface = await waitFor(() => {
      const el = document.querySelector('[data-model-picker-surface]') as HTMLElement | null;
      expect(el).not.toBeNull();
      return el as HTMLElement;
    });
    const modelBtn = await within(surface).findByRole('button', { name: /Gemini 4 Hydrogen/i });
    expect(modelBtn.getAttribute('data-model')).toBe('gemini-4-hydrogen-low');
    expect(within(modelBtn).getByText('gemini-4-hydrogen')).toBeTruthy();
    expect(within(modelBtn).queryByText('gemini-4-hydrogen-low')).toBeNull();

    // Effort chips show declared family_efforts minus exact-route omitted (`xhigh`).
    const effortGroup = screen.getByRole('radiogroup');
    expect(within(effortGroup).getByRole('radio', { name: /^High$|^高$/i })).toBeTruthy();
    expect(within(effortGroup).queryByRole('radio', { name: /^Extra High$|^超高$/i })).toBeNull();

    // Click High -> emits ONLY { reasoning_effort: 'high' }, never materializes `model`.
    await userEvent.click(within(effortGroup).getByRole('radio', { name: /^High$|^高$/i }));
    expect(onLockedChange).toHaveBeenCalledTimes(1);
    const patch = onLockedChange.mock.calls[0][0];
    expect(patch).toEqual({ reasoning_effort: 'high' });
    expect('model' in patch).toBe(false);
    cleanup();

    // 3) Multiple saved siblings in AgentRoutePicker show exact IDs on line 2 and select each exact member.
    const multiCatalog: PickerAgentCatalog = {
      backend: 'vibey',
      mode: 'hub',
      catalog_models: [
        {
          ...savedBackendModel('gemini-4-hydrogen-low', {
            display_name: 'Gemini 4 Hydrogen',
            family_id: 'gemini-4-hydrogen',
            family_efforts: HYDROGEN_EFFORTS,
          }),
          effort_menu: { omitted: [], not_on: {} },
        },
        {
          ...savedBackendModel('gemini-4-hydrogen-high', {
            display_name: 'Gemini 4 Hydrogen',
            family_id: 'gemini-4-hydrogen',
            family_efforts: HYDROGEN_EFFORTS,
          }),
          effort_menu: { omitted: [], not_on: {} },
        },
      ],
    };
    mockPickerCatalog = multiCatalog;
    const onMultiChange = vi.fn<(patch: AgentRoutePatch) => void>();

    render(wrap(
      <MemoryRouter>
        <BotsContext.Provider value={stubBotsContext}>
          <AgentRoutePicker
            presentation="compact"
            value={{
              agent_name: 'vibey',
              agent_backend: 'vibey',
              model: 'gemini-4-hydrogen-low',
              reasoning_effort: 'low',
            }}
            agents={[
              {
                id: 'agent_vibey',
                name: 'vibey',
                display_name: 'Vibey',
                description: null,
                backend: 'vibey',
                model: 'gemini-4-hydrogen-low',
                reasoning_effort: 'low',
                enabled: true,
                archived: false,
                archived_at: null,
                source: 'user',
                updated_at: AT,
              },
            ]}
            onChange={onMultiChange}
          />
        </BotsContext.Provider>
      </MemoryRouter>,
    ));

    await userEvent.click(screen.getByRole('button', { name: /Vibey/i }));
    await waitFor(() => expect(screen.getByText('gemini-4-hydrogen-low')).toBeTruthy());
    expect(screen.getByText('gemini-4-hydrogen-high')).toBeTruthy();
    const highBtn = document.querySelector('[data-model="gemini-4-hydrogen-high"]') as HTMLButtonElement;
    await userEvent.click(highBtn);
    expect(onMultiChange).toHaveBeenCalledWith({ model: 'gemini-4-hydrogen-high' });
  });

  it('Absent declarations keep byte-for-byte master rendering across SourceDetailPanel, BackendModelPickerDialog, and hubCatalogModels', async () => {
    const absentModels = [
      supplied('gemini-4-hydrogen-low', { display_name: 'Gemini 4 Hydrogen', reasoning_efforts: HYDROGEN_EFFORTS }),
      supplied('gemini-4-hydrogen-high', { display_name: 'Gemini 4 Hydrogen', reasoning_efforts: HYDROGEN_EFFORTS }),
    ];
    expect(collapseSourceModels(absentModels, () => false).models).toEqual(absentModels);

    render(wrap(
      <SourceDetailPanel
        source={baseSource(absentModels)}
        hostedTools={readyRegion(emptyTools)}
        trackMutation={async (work) => work(baseSource(absentModels), settlement())}
        onReauth={vi.fn()}
        onMutationCommitted={vi.fn()}
      />,
    ));

    // Master behavior: no efforts column, raw Model ID rows verbatim (no grouping by name/spelling).
    expect(document.querySelector('.model-hub-source-table--efforts')).toBeNull();
    expect(document.querySelectorAll('.model-hub-source-table-row')).toHaveLength(2);
    expect(screen.getByTitle('gemini-4-hydrogen-low')).toBeTruthy();
    expect(screen.getByTitle('gemini-4-hydrogen-high')).toBeTruthy();
    cleanup();

    const absentCatalog: PickerAgentCatalog = {
      backend: 'vibey',
      mode: 'hub',
      catalog_models: [
        { ...savedBackendModel('gemini-4-hydrogen-low', { display_name: 'Gemini 4 Hydrogen', reasoning_efforts: ['low'] }), effort_menu: { omitted: [], not_on: {} } },
      ],
    };
    const projectedAbsent = hubCatalogModels(absentCatalog, 'vibey')!;
    expect(projectedAbsent.modelDisplayIds).toBeUndefined();
    expect(projectedAbsent.modelFamilyIds).toBeUndefined();
    expect(projectedAbsent.reasoningOptions?.['gemini-4-hydrogen-low']?.map((o) => o.value)).toEqual(['low']);
  });
});
