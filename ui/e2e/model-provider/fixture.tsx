import { useState } from 'react';
import { createRoot } from 'react-dom/client';
import { createInstance } from 'i18next';
import { I18nextProvider } from 'react-i18next';
import en from '../../src/i18n/en.json';
import zh from '../../src/i18n/zh.json';
import '../../src/index.css';
import '../../src/components/settings/models/modelHubSurface.css';
import { Button } from '../../src/components/ui/button';
import { ToastProvider } from '../../src/context/ToastProvider';
import { AddApiKeyDialog } from '../../src/components/settings/models/AddApiKeyDialog';
import { SourceDetailPanel } from '../../src/components/settings/models/SourceDetailPanel';
import { SourcesCard } from '../../src/components/settings/models/SourcesCard';
import { readyRegion } from '../../src/components/settings/models/regionRead';
import { createSourceCollectionReadAuthority } from '../../src/components/settings/models/collectionReadAuthority';
import { modelsApi } from '../../src/components/settings/models/modelsApi';
import { readSurfaceLanding, type TrackSourceMutation } from '../../src/components/settings/models/mutationSettlement';
import { CONTRACT_VERSION, type Source } from '../../src/components/settings/models/types';
import { DragFixture } from './dragFixture';

const params = new URLSearchParams(location.search);
const language = createInstance();
await language.init({ lng: params.get('lang') ?? 'en', resources: { en: { translation: en }, zh: { translation: zh } }, interpolation: { escapeValue: false } });
document.documentElement.dataset.theme = params.get('theme') ?? 'dark';
let saved: Source = {
  id: 'src_fixture001', vendor: 'custom', kind: 'api_key', display_name: 'Example relay',
  base_url: 'https://relay.example/v1', protocol: 'openai_chat', billing: 'metered', supply_channel: 'hub',
  state: { status: 'standby', retry_at: null, detail_key: null }, credential_ref: 'cred_fixture001',
  verification_pending: 'vp_fixture', last_discovered_at: '2026-09-08T00:00:00Z',
  models: ['upstream-first-model', 'gpt-5.6-luna', 'claude-sonnet-5'].map((id) => ({
    id, display_name: null, origin: 'discovered', reasoning_efforts: ['low', 'medium', 'high'], reasoning_efforts_source: 'catalog',
  })),
};
const calls: string[] = [];
if (params.get('view') !== 'drag') {
  modelsApi.listSources = async () => [saved];
  // Detection may start; it never answers here, and saving must not wait for it.
  modelsApi.observeApiKeySource = () => new Promise(() => undefined);
  modelsApi.createApiKeySource = async (draft) => {
    calls.push('save');
    if (!draft.save_unverified) throw new Error('Save must not require detection');
    saved = { ...saved, client_nonce: draft.client_nonce, protocol: draft.protocol ?? saved.protocol };
    return { source: saved, added_to: [], adopted_by: [] };
  };
  modelsApi.probeSource = async (id, model) => {
    calls.push('test:' + id + '/' + model);
    saved = { ...saved, verification_pending: null };
    // A probe tests a model; a search service Source has none to test.
    const protocol = saved.protocol;
    if (protocol === 'search') throw new Error('Search services are not model-probed');
    return { source_id: id, model_id: model, protocol, reachable: true, latency_ms: 123, error: null };
  };
  modelsApi.refreshSource = async () => { calls.push('refetch'); return { source: saved, removed_hops: [], interrupted: [] }; };
  modelsApi.addCustomModel = async (_id, draft) => {
    calls.push('manual');
    saved = { ...saved, models: [...saved.models, {
      id: draft.model_id, display_name: null, origin: 'manual', reasoning_efforts: [], reasoning_efforts_source: null,
    }] };
    return saved;
  };
}
const sourceReads = createSourceCollectionReadAuthority(modelsApi);

export function Fixture() {
  const [open, setOpen] = useState(false);
  const [source, setSource] = useState(saved);
  const [callLog, setCallLog] = useState<string[]>([]);
  const reconcile = async () => {
    const reads = await readSurfaceLanding({
      sources: async () => {
        if (params.get('reconcile') === 'failed') throw new Error('Fixture Source read unavailable');
        return modelsApi.listSources();
      },
      supply: async () => [],
      runtime: async () => ({
        contract_version: CONTRACT_VERSION,
        manifest: { name: 'cliproxyapi', resolution: 'unresolved', assets: [] },
        status: { verified: false, health: 'not_started' },
      }),
      chains: async () => ({}),
    }, []);
    if (reads.sources.kind === 'ready') setSource(saved);
    return reads;
  };
  const trackMutation: TrackSourceMutation = async (work) => {
    try {
      return await work(saved, {
        source: async (next) => { setSource(next); return reconcile(); },
        unread: reconcile,
        gone: async () => null,
        readInventory: async () => ({ sources: [saved], snapshot: 1 }),
        release: () => {},
      });
    } finally {
      setCallLog([...calls]);
    }
  };
  return <I18nextProvider i18n={language}>
    <main className="mx-auto flex h-dvh w-full max-w-[720px] flex-col bg-surface">
      <Button onClick={() => setOpen(true)}>Add provider fixture</Button>
      <SourceDetailPanel source={source} trackMutation={trackMutation} onReauth={() => {}}
        onMutationCommitted={async (commit) => { await commit.settle(); }} />
      <AddApiKeyDialog open={open} sourceReads={sourceReads} onClose={() => setOpen(false)}
        onAdded={(created) => setSource(created.source)} />
      <output hidden data-testid="calls">{JSON.stringify(callLog)}</output>
    </main>
  </I18nextProvider>;
}
const identitySources: Source[] = [
  {
    ...saved, id: 'src_identity001', display_name: 'OpenAI', vendor: 'openai', kind: 'subscription',
    protocol: 'openai_responses', base_url: null, billing: 'monthly', account_label: 'first@example.com',
    verification_pending: null, adopted_by: [{ backend: 'codex', menu_model: 'gpt-5.6-luna' }],
  },
  {
    ...saved, id: 'src_identity002', display_name: 'OpenAI 2', vendor: 'openai', kind: 'subscription',
    protocol: 'openai_responses', base_url: null, billing: 'monthly',
    account_label: 'long-account-name-for-overflow-check@example.com', verification_pending: null,
  },
  { ...saved, masked_credential: 'sk-…1234' },
];

function IdentityFixture() {
  const [selected, setSelected] = useState(identitySources[0]);
  return <I18nextProvider i18n={language}>
    <main className="mx-auto flex min-h-dvh max-w-[1100px] flex-col gap-5 bg-surface p-3 md:flex-row">
      <section data-testid="identity-cards" className="w-full shrink-0 self-start md:w-[400px]">
        <SourcesCard read={readyRegion(identitySources)} onOpenSource={setSelected}
          onRetry={() => {}} onAddApiKey={() => {}} onAddSubscription={() => {}} />
      </section>
      <section className="min-w-0 flex-1" data-testid="identity-detail">
        <SourceDetailPanel source={selected} trackMutation={async () => { throw new Error('Read-only fixture'); }}
          onReauth={() => {}} onMutationCommitted={async () => {}} />
      </section>
    </main>
  </I18nextProvider>;
}

createRoot(document.getElementById('root')!).render(
  <ToastProvider>
    {params.get('view') === 'drag'
      ? <DragFixture language={language} />
      : params.has('identity')
        ? <IdentityFixture />
        : <Fixture />}
  </ToastProvider>,
);
