import { useState } from 'react';
import { I18nextProvider } from 'react-i18next';
import type { i18n } from 'i18next';

import { BackendModelCatalogDialog } from '../../src/components/settings/models/BackendModelCatalogDialog';
import { blankBackendModel } from '../../src/components/settings/models/backendCatalog';
import { createSourceCollectionReadAuthority } from '../../src/components/settings/models/collectionReadAuthority';
import { modelsApi } from '../../src/components/settings/models/modelsApi';
import { readyRegion } from '../../src/components/settings/models/regionRead';
import { RouteChainDialog } from '../../src/components/settings/models/RouteChainDialog';
import { SourceOrderDrawer } from '../../src/components/settings/models/SourceOrderDrawer';
import type { AgentChain, AgentSupply, BackendModel, RouteHop, Source } from '../../src/components/settings/models/types';

const params = new URLSearchParams(location.search);
const surface = params.get('surface') ?? 'route';

const makeSource = (id: string, displayName: string): Source => ({
  id,
  last_discovered_at: null,
  kind: 'api_key',
  vendor: 'anthropic',
  display_name: displayName,
  protocol: 'anthropic',
  supply_channel: 'hub',
  billing: 'metered',
  state: { status: 'active', retry_at: null, detail_key: null },
  models: [{ id: 'claude-opus-5', origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null }],
});

const dragSources: Source[] = [
  makeSource('src_alpha', 'Alpha'),
  makeSource('src_beta', 'Beta'),
  makeSource('src_gamma', 'Gamma'),
];

const initialHops: RouteHop[] = [
  { source_id: 'src_alpha', model_id: 'claude-opus-5' },
  { source_id: 'src_beta', model_id: 'claude-opus-5' },
  { source_id: 'src_gamma', model_id: 'claude-opus-5' },
];

const makeChain = (hops: RouteHop[]): AgentChain => ({
  contract_version: 23,
  backend: 'claude',
  model_id: 'claude-opus-5',
  manual_override: { hops },
  route_origin: 'manual',
  current: hops[0] ?? null,
  supply_state: hops.length ? 'ok' : 'interrupted',
  chain: hops.map((hop) => ({
    ...hop,
    channel: 'hub',
    health: 'healthy',
    runnable: true,
    reason: null,
    retry_at: null,
  })),
});

const initialCatalog: BackendModel[] = [
  { ...blankBackendModel(), id: 'default', display_name: 'Default', locked: true, routeable: false },
  ...Array.from({ length: 10 }, (_, index) => ({
    ...blankBackendModel(),
    id: `model-${index + 1}`,
    display_name: `Model ${index + 1}`,
  })),
];

let savedOrder = dragSources.map((s) => s.id);
let savedCatalog = initialCatalog;
let savedChain = makeChain(initialHops);

const makeSupply = (): AgentSupply => ({
  backend: 'claude',
  cli_present: true,
  mode: 'hub',
  menu_kind: 'fixed',
  sources: {
    order: savedOrder,
    eligibility: dragSources.map((s) => ({ source_id: s.id, eligible: true })),
  },
  catalog_models: savedCatalog,
});

export function installDragFixtureApi(): void {
  modelsApi.listSources = async () => dragSources;
  modelsApi.getAgentChain = async () => savedChain;
  modelsApi.getAgentProvenance = async () => null;
  modelsApi.previewAgentChain = async () => makeChain(initialHops);
  modelsApi.putAgentChain = async (_backend, _model, input) => {
    savedChain = makeChain(input.hops);
    return { chain: savedChain, removed_hops: [], interrupted: [] };
  };
  modelsApi.getAgentSources = async () => makeSupply();
  modelsApi.putAgentSources = async (_backend, input) => {
    savedOrder = input.order;
    return makeSupply();
  };
  modelsApi.putAgentModels = async (_backend, input) => {
    savedCatalog = input.models;
    return makeSupply();
  };
  modelsApi.getAgentModelCandidates = async () => ({ builtin: [], providers: [], in_list: [] });
}

const sourceReads = createSourceCollectionReadAuthority({ listSources: async () => dragSources });
const sourceNames = Object.fromEntries(dragSources.map((s) => [s.id, s.display_name]));

export function DragFixture({ language }: { language: i18n }) {
  const [open, setOpen] = useState(true);
  const supply = makeSupply();

  return (
    <I18nextProvider i18n={language}>
      <div className="min-h-dvh bg-background p-4 text-foreground">
        {surface === 'route' && (
          <RouteChainDialog
            selection={open ? { agent: supply, modelId: 'claude-opus-5', read: readyRegion(savedChain) } : null}
            sources={dragSources}
            onClose={() => setOpen(false)}
            readAgents={async () => ({ value: [supply], install: () => {} })}
            readSources={async () => ({ value: dragSources, install: () => {} })}
          />
        )}
        {surface === 'order' && (
          <SourceOrderDrawer
            open={open}
            agent={supply}
            sources={dragSources}
            onClose={() => setOpen(false)}
            onSaved={() => {}}
            orderWrite={{ pending: false, track: async (work) => work() }}
            sourceReads={sourceReads}
          />
        )}
        {surface === 'catalog' && (
          <BackendModelCatalogDialog
            open={open}
            backend="claude"
            canReadSources
            sourceNames={sourceNames}
            onClose={() => setOpen(false)}
            onSaved={() => {}}
            onObserved={() => {}}
            catalogWrite={{ pending: false, track: async (work) => work() }}
          />
        )}
      </div>
    </I18nextProvider>
  );
}
