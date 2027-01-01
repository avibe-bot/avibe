// @vitest-environment jsdom
//
// The screen as a whole, against a fake server rather than a queue of canned
// replies: the stage, the sentence, the capsule and the footer action are four
// readings of one machine, and a fixture that answers them in a fixed order would
// decide which of them saw what. Everything underneath is the real thing — the
// real collection authority, the real lifecycle helper, the real takeover dialog —
// because the failures worth catching here are the ones where this screen wires
// two correct pieces together wrongly.
//
// What each case pins is a way the four readings could quietly stop agreeing: a
// connected card that changes under a selection, a footer that offers a batch the
// dialog would refuse, an engine that installs twice, a dismissed capsule that
// moves the button.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import * as React from 'react';
import { I18nextProvider } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import i18n from '@/i18n';
import {
  beginRegionRead,
  loadingRegion,
  readyRegion,
  unreadRegion,
  type RegionRead,
} from '@/components/settings/models/regionRead';
import { providerBrandLabel } from '@/components/settings/providers/providerIdentity';
import { isMigrationDismissed, writeMigrationDismissed } from '@/lib/modelHubMigrationDismiss';
import type {
  NativeCliBackend,
  AgentSupply,
  MigrationItem,
  MigrationScan,
  RuntimeDependency,
  RuntimeHealth,
  Source,
} from '@/components/settings/models/types';

const showToast = vi.hoisted(() => vi.fn());

vi.mock('@/context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
// The capsule's own capability probe. Hosted here, it decides nothing about the
// offer — the screen's scan does — but the hook would still fire a request.
vi.mock('@/components/settings/models/useModelHubCapability', () => ({
  useModelHubCapability: () => true,
}));

import { ApiCallError, modelsApi } from '@/components/settings/models/modelsApi';
import {
  INITIAL_SETUP_FLOW_STATE,
  type SetupAction,
  type SetupCapability,
  type SetupFlowState,
  type SetupScreenHandle,
  type SetupScreenId,
} from '../setupFlow';
import { ProvidersScreen } from './ProvidersScreen';

// ── Fixtures ──────────────────────────────────────────────────────────────

const source = (over: Partial<Source> & { id: string; vendor: string }): Source => ({
  last_discovered_at: null,
  kind: 'api_key',
  display_name: over.vendor,
  protocol: 'openai_chat',
  supply_channel: 'hub',
  billing: 'metered',
  state: { status: 'active' },
  models: [],
  ...over,
});

const modelOf = (id: string): Source['models'][number] => ({
  id, origin: 'discovered', reasoning_efforts: [], reasoning_efforts_source: null,
});

/** What the server answers when the provider refused the key while listing. */
const rejectedListing = (status: number) => new ApiCallError(
  'discovery_failed', 'modelHub.errors.authentication_failed', true, [], [], [], 502, undefined, {}, status,
);

/** A key the wizard just saved: stored, and nothing has asked the provider yet. */
const savedKey = (id: string, vendor: string, over: Partial<Source> = {}) => source({
  id,
  vendor,
  state: { status: 'standby' },
  verification_pending: `vp_${id}`,
  credential_generation: `gen_${id}`,
  masked_credential: 'sk-ant-…0000',
  ...over,
});

const supply = (over: Partial<AgentSupply> & { backend: AgentSupply['backend'] }): AgentSupply => ({
  cli_present: true,
  mode: 'direct',
  menu_kind: 'native' as AgentSupply['menu_kind'],
  ...over,
});

const runtimeOf = (health: RuntimeHealth, over: Partial<RuntimeDependency> = {}): RuntimeDependency => ({
  contract_version: 23,
  manifest: { name: 'cliproxyapi', resolution: 'resolved', version: '1.0.0', source_sha: 'sha', assets: [] },
  status: { verified: true, health },
  ...over,
});

const UNSUPPORTED = runtimeOf('not_installed', {
  manifest: { name: 'cliproxyapi', resolution: 'unsupported', version: '1.0.0', source_sha: 'sha', assets: [] },
});

// The same host with an engine already up on it. Health and install admission are
// separate facts on purpose: the manifest has no asset for this platform, and the
// runtime running here arrived some other way. Reads and writes to it are fine; only
// something that would install one is not.
const UNSUPPORTED_RUNNING = runtimeOf('ok', {
  manifest: { name: 'cliproxyapi', resolution: 'unsupported', version: '1.0.0', source_sha: 'sha', assets: [] },
});

const CODEX_KEY: MigrationItem = {
  id: 'mig_codex_key',
  backend: 'codex',
  kind: 'api_key',
  masked_detail: 'sk-…9f21 · Codex configuration',
  masked_credential: 'sk-…9f21',
  proposed_action: 'import',
  selected: true,
  notes_key: null,
  vendor: 'openai',
  display_name: 'OpenAI',
};

const OPENCODE_KEY: MigrationItem = {
  id: 'mig_opencode_key',
  backend: 'opencode',
  kind: 'opencode_provider',
  masked_detail: 'google · sk-…3456',
  masked_credential: 'sk-…3456',
  proposed_action: 'import',
  selected: true,
  notes_key: null,
  // The scan's spelling, not the catalog's: resolving the two to one id is what
  // stops the same provider occupying two slots.
  vendor: 'google',
  display_name: 'google',
};

// A subscription sign-in. Its presence blocks its whole backend group, which is
// what keeps a Claude card off the stage.
const CLAUDE_SUBSCRIPTION: MigrationItem = {
  id: 'mig_claude_oauth',
  backend: 'claude',
  kind: 'oauth_native',
  masked_detail: 'Claude account (OAuth)',
  proposed_action: 'keep_native',
  selected: true,
  notes_key: null,
  vendor: 'anthropic',
  display_name: 'Anthropic',
};

// The API key in the same store as the sign-in above. The server migrates a
// backend whole, so this key cannot be taken without the subscription beside it —
// and setup's copy offers keys only. Found, and not this screen's to take.
const CLAUDE_KEY: MigrationItem = {
  id: 'mig_claude_key',
  backend: 'claude',
  kind: 'api_key',
  masked_detail: 'sk-…dd3c',
  masked_credential: 'sk-…dd3c',
  proposed_action: 'import',
  selected: true,
  notes_key: null,
  vendor: 'anthropic',
  display_name: 'Anthropic',
};

// No presentation metadata at all: an older server, or a provider nothing names.
const OPENCODE_LEGACY: MigrationItem = {
  id: 'mig_opencode_legacy',
  backend: 'opencode',
  kind: 'opencode_provider',
  masked_detail: 'Self-hosted relay · sk-…abcd',
  proposed_action: 'import',
  selected: true,
  notes_key: null,
};

/** The one sentence the migration feature has for a row it cannot take. */
// Setup takes API keys only, so an importable sign-in beside a key sends that
// backend to Settings; a row the Hub cannot carry is never shown at all.
const CLAUDE_IMPORTABLE_SUBSCRIPTION: MigrationItem = { ...CLAUDE_SUBSCRIPTION, proposed_action: 'import' };

const BLOCKED_SENTENCE = 'This credential can be migrated, but not from here.';

// ── The fake server ───────────────────────────────────────────────────────

type Server = {
  sources: Source[];
  agents: AgentSupply[];
  scan: MigrationItem[];
  runtime: RuntimeDependency;
  /** What a model listing answers for a source: the models it lists, or the error
   *  it fails with. Absent lists the models the source already holds. */
  listing: Record<string, string[] | Error>;
};

let server: Server;
const applied: string[][] = [];

const serve = (over: Partial<Server> = {}) => {
  server = {
    sources: [],
    agents: [supply({ backend: 'codex' }), supply({ backend: 'opencode' })],
    scan: [],
    runtime: runtimeOf('ok'),
    listing: {},
    ...over,
  };
  // The free check is a listing, and a listing rewrites the source's state the way
  // the server does: standby when it answers, error when it fails.
  vi.spyOn(modelsApi, 'refreshSource').mockImplementation(async (id) => {
    const row = server.sources.find((item) => item.id === id);
    if (!row) throw new ApiCallError('source_not_found', undefined, true, [], [], [], 404);
    const listed = server.listing[id];
    if (listed instanceof Error) {
      row.state = { status: 'error', detail_key: 'models.source.error.unclassified' };
      throw listed;
    }
    row.state = { status: 'standby' };
    if (listed) row.models = listed.map((model) => modelOf(model));
    return { source: { ...row }, removed_hops: [], interrupted: [] };
  });
  vi.spyOn(modelsApi, 'listSources').mockImplementation(async () => server.sources.map((row) => ({ ...row })));
  vi.spyOn(modelsApi, 'listAgents').mockImplementation(async () => server.agents.map((row) => ({ ...row })));
  vi.spyOn(modelsApi, 'refreshAgentPresence')
    .mockImplementation(async () => server.agents.map((row) => ({ ...row })));
  vi.spyOn(modelsApi, 'scanMigration').mockImplementation(async () => ({
    items: server.scan.map((row) => ({ ...row })),
  }));
  vi.spyOn(modelsApi, 'applyMigration').mockImplementation(async (ids) => {
    applied.push([...ids]);
    const taken = server.scan.filter((row) => ids.includes(row.id));
    server.scan = server.scan.filter((row) => !ids.includes(row.id));
    // A landed take-over is a source that now exists. Saying so is what makes the
    // post-import readings an answer from the machine instead of arithmetic.
    server.sources = [
      ...server.sources,
      ...taken.map((row) => source({ id: `src_${row.id}`, vendor: row.vendor ?? 'custom' })),
    ];
    return { applied: taken.length, sources: [] };
  });
  vi.spyOn(modelsApi, 'getRuntimeStatus').mockImplementation(async () => ({ ...server.runtime }));
  vi.spyOn(modelsApi, 'installRuntime').mockImplementation(async () => {
    server.runtime = { ...server.runtime, status: { ...server.runtime.status, health: 'not_started' } };
    return { ...server.runtime };
  });
  vi.spyOn(modelsApi, 'startRuntime').mockImplementation(async () => {
    server.runtime = { ...server.runtime, status: { ...server.runtime.status, health: 'ok' } };
    return { ...server.runtime };
  });
};

const deferred = <T,>() => {
  let resolve!: (value: T) => void;
  let reject!: (error: unknown) => void;
  const promise = new Promise<T>((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};

// ── The shell's half of the contract ──────────────────────────────────────

const actions: SetupAction[] = [];
const navigated: SetupScreenId[] = [];
const retrySetup = vi.fn();

type ScreenOptions = {
  active?: boolean;
  capability?: SetupCapability;
  gatewayEnabled?: boolean | null;
  runtimeRead?: RegionRead<RuntimeDependency>;
  onRuntimeObserved?: (runtime: RuntimeDependency) => void;
  onLater?: () => void;
  flow?: Partial<SetupFlowState>;
};

const Harness: React.FC<ScreenOptions & { handle: React.RefObject<SetupScreenHandle | null> }> = ({
  handle,
  active = true,
  capability = 'enabled',
  gatewayEnabled = true,
  runtimeRead = readyRegion(runtimeOf('ok')),
  onRuntimeObserved,
  onLater,
  flow,
}) => {
  // The shell owns the flow state, so the test does too: a screen that kept its
  // own copy would pass every assertion here and lose the selection on re-entry.
  const [flowState, setFlowState] = React.useState<SetupFlowState>({ ...INITIAL_SETUP_FLOW_STATE, ...flow });
  return (
    <I18nextProvider i18n={i18n}>
      {/* The shell's half of the anchor, not decoration: what is ancillary to the
          pair is portaled into this slot, so a host without it sees none of it. */}
      <div className="onboarding-step">
      <ProvidersScreen
        ref={handle}
        active={active}
        handoff={false}
        capability={capability}
        gatewayEnabled={gatewayEnabled}
        runtimeRead={runtimeRead}
        onRetrySetup={retrySetup}
        onRuntimeObserved={onRuntimeObserved}
        onLater={onLater}
        flowState={flowState}
        setFlowState={setFlowState}
        onActionChange={(action) => { actions.push(action); }}
        onNavigate={(screen) => { navigated.push(screen); }}
      />
      <div className="onboarding-action-aside" data-setup-action-aside="" />
      </div>
    </I18nextProvider>
  );
};

const renderScreen = (options: ScreenOptions = {}) => {
  const handle = React.createRef<SetupScreenHandle | null>();
  const view = render(<Harness handle={handle} {...options} />);
  /** Change the shell's half of the contract without remounting: the wizard hiding
   *  this screen, or handing down a runtime read that moved. */
  const show = async (next: ScreenOptions) => {
    await act(async () => { view.rerender(<Harness handle={handle} {...options} {...next} />); });
  };
  return { ...view, handle, show };
};

const cards = () => [...document.querySelectorAll<HTMLElement>('.setup-provider-card')];
const cardFor = (vendor: string) => {
  const card = document.querySelector<HTMLElement>(`.setup-provider-card[data-provider="${vendor}"]`);
  if (!card) throw new Error(`no card for ${vendor}`);
  return card;
};
const gatewayCard = () => {
  const card = document.querySelector<HTMLElement>('.setup-gateway');
  if (!card) throw new Error('no gateway card');
  return card;
};
const summary = () => document.querySelector<HTMLElement>('.setup-provider-summary');
const lastAction = () => actions[actions.length - 1];
const activate = async (handle: React.RefObject<SetupScreenHandle | null>) => {
  await act(async () => { handle.current?.activate(); });
};

/** The stage has settled once the one scan every reading derives from has landed. */
const settled = async () => {
  await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalled());
  await waitFor(() => expect(lastAction()).toBeTruthy());
};

beforeEach(async () => {
  applied.length = 0;
  actions.length = 0;
  navigated.length = 0;
  retrySetup.mockReset();
  window.localStorage.clear();
  vi.stubGlobal('ResizeObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
  await i18n.changeLanguage('en');
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  showToast.mockReset();
});

describe('ProvidersScreen — the stage', () => {
  it.each(['active', 'standby'] as const)('AUTH-SETUP-126: native %s subscriptions cannot supply the Hub setup step', async (status) => {
    serve({ sources: [source({ id: 'src_native', vendor: 'anthropic', kind: 'subscription',
      supply_channel: 'native_cli', state: { status } })] });
    const { handle } = renderScreen();
    await settled();
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false });
    expect(cardFor('anthropic').dataset.state).toBe('empty');
    await activate(handle);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(navigated).toEqual([]);
  });

  it('opens on the shortlist and always offers a third way in', async () => {
    serve();
    renderScreen();
    await settled();

    // Two brand slots and the add-more card, whatever the two brand slots hold.
    expect(cards()).toHaveLength(3);
    expect(cards().map((card) => card.dataset.provider)).toEqual(['openai', 'anthropic', undefined]);
    expect(cards().slice(0, 2).every((card) => card.dataset.state === 'empty')).toBe(true);
    expect(cards()[2].dataset.state).toBe('add');
  });

  it('draws what exists ahead of what was only found, and never captions a card', async () => {
    serve({
      sources: [source({ id: 'src_zhipu', vendor: 'zhipuai' })],
      scan: [CODEX_KEY],
    });
    renderScreen();
    await settled();

    await waitFor(() => expect(cards()[0].dataset.state).toBe('connected'));
    expect(cards().map((card) => card.dataset.provider)).toEqual(['zhipuai', 'openai', undefined]);
    expect(cards()[1].dataset.state).toBe('detected');
    // The check states the decision; the reference draws no word beside it, and
    // the add dialog's 「Added」 tag belongs to that list, not to the stage.
    expect(cardFor('zhipuai').querySelector('.setup-provider-check')).toBeTruthy();
    expect(within(cardFor('zhipuai')).queryByText('Added')).toBeNull();
  });

  it('resolves one provider to one card however the two readings spell it', async () => {
    serve({
      // `google` from the scan, `gemini` from the catalog: one card, not two.
      sources: [source({ id: 'src_gemini', vendor: 'gemini' })],
      scan: [OPENCODE_KEY],
    });
    renderScreen();
    await settled();

    await waitFor(() => expect(cards()[0].dataset.state).toBe('connected'));
    expect(cards().filter((card) => card.dataset.provider === 'gemini')).toHaveLength(1);
  });

  it('a selection toggle never changes a connected card', async () => {
    serve({
      sources: [source({ id: 'src_zhipu', vendor: 'zhipuai' })],
      scan: [CODEX_KEY],
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cards()[0].dataset.state).toBe('connected'));

    const connected = cardFor('zhipuai');
    const detected = cardFor('openai');
    // A fact is not a toggle: no pressed state to announce. Pressing it opens its key.
    expect(connected.getAttribute('aria-pressed')).toBeNull();
    expect((connected as HTMLButtonElement).disabled).toBe(false);
    // The server proposed this row, so the card opens on that proposal.
    expect(detected.getAttribute('aria-pressed')).toBe('true');

    await user.click(detected);
    await waitFor(() => expect(cardFor('openai').getAttribute('aria-pressed')).toBe('false'));
    expect(cardFor('openai').querySelector('.setup-provider-check')).toBeNull();
    expect(cardFor('zhipuai').dataset.state).toBe('connected');
    expect(cardFor('zhipuai').querySelector('.setup-provider-check')).toBeTruthy();

    await user.click(cardFor('openai'));
    await waitFor(() => expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true'));
    expect(cardFor('openai').querySelector('.setup-provider-check')).toBeTruthy();
    expect(cardFor('zhipuai').querySelector('.setup-provider-check')).toBeTruthy();
  });

  it('opens on the rows the server proposed, and leaves the ones it did not', async () => {
    // The shipped takeover opens ticked on exactly these rows. A screen that ignored
    // them would show the same scan with a different answer, and someone who trusted
    // the cards would import less than the dialog behind them offered.
    serve({ scan: [CODEX_KEY, { ...OPENCODE_KEY, selected: false }] });
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true'));
    expect(cardFor('gemini').getAttribute('aria-pressed')).toBe('false');
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionImport', labelArgs: { count: 1 } });
  });

  it('AUTH-SETUP-164 checks a saved key and writes the answer on its card, checking then connected with its count', async () => {
    const listing = deferred<{ source: Source; removed_hops: []; interrupted: [] }>();
    serve({ sources: [savedKey('src_good', 'anthropic')] });
    // Held open, so the checking state is observable rather than a frame.
    const answered = vi.mocked(modelsApi.refreshSource).getMockImplementation()!;
    vi.mocked(modelsApi.refreshSource).mockImplementationOnce(() => listing.promise);
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('checking'));
    expect(within(cardFor('anthropic')).getByText('API Key sk-ant-…0000 · Checking…')).toBeTruthy();
    expect(cardFor('anthropic').querySelector('.lucide-check')).toBeNull();
    // Continuing now would leave the answer to the next screen.
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionChecking', busy: true });
    expect(modelsApi.refreshSource).toHaveBeenCalledWith('src_good', undefined);

    server.listing.src_good = Array.from({ length: 12 }, (_, index) => `claude-${index}`);
    await act(async () => { listing.resolve(await answered('src_good') as never); });

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));
    expect(within(cardFor('anthropic')).getByText('Connected · 12 models')).toBeTruthy();
    expect(cardFor('anthropic').querySelector('.setup-provider-check')).toBeTruthy();
    expect(cardFor('anthropic').getAttribute('aria-label')).toBe('Change or remove Anthropic · Connected · 12 models');
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false }));
    expect(summary()?.textContent).toBe('1 provider added: Anthropic');
    // One question per key: the re-read the answer triggers does not ask again.
    expect(modelsApi.refreshSource).toHaveBeenCalledTimes(1);
  });

  it('AUTH-SETUP-164 names a rejected key on its card, keeps it pressable, and says nothing passed beside Continue', async () => {
    serve({
      sources: [savedKey('src_wrong', 'anthropic')],
      listing: { src_wrong: rejectedListing(401) },
    });
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('rejected'));
    // Still the person's key, after the server marked it failed: the card stays, so
    // the fix is where the failure is, rather than an empty offer to add another.
    expect(cardFor('anthropic').dataset.state).toBe('connected');
    expect(within(cardFor('anthropic')).getByText('Key rejected (401) · re-enter')).toBeTruthy();
    expect(cardFor('anthropic').querySelector('.setup-provider-check')).toBeNull();
    expect((cardFor('anthropic') as HTMLButtonElement).disabled).toBe(false);
    await waitFor(() => expect(summary()?.textContent).toBe('No provider passed the check, so assistants have no model yet.'));
    expect(summary()?.dataset.tone).toBe('error');
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
  });

  it('AUTH-SETUP-164 says nothing passed in Chinese, and stays quiet once any key passes', async () => {
    await i18n.changeLanguage('zh');
    serve({
      sources: [savedKey('src_wrong', 'anthropic'), savedKey('src_good', 'openai', { masked_credential: 'sk-…1111' })],
      listing: { src_wrong: rejectedListing(403), src_good: ['gpt-5'] },
    });
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('rejected'));
    expect(within(cardFor('anthropic')).getByText('Key 被拒绝（403）· 重新填写')).toBeTruthy();
    await waitFor(() => expect(cardFor('openai').dataset.check).toBe('connected'));
    expect(within(cardFor('openai')).getByText('已连接 · 1 个模型')).toBeTruthy();
    expect(summary()?.textContent).not.toContain('通过检查');
    expect(summary()?.dataset.tone).toBeUndefined();

    cleanup();
    serve({ sources: [savedKey('src_wrong', 'anthropic')], listing: { src_wrong: rejectedListing(401) } });
    renderScreen();
    await settled();
    await waitFor(() => expect(summary()?.textContent).toBe('还没有供应商通过检查，助手暂时没有可用的模型'));
  });

  it('AUTH-SETUP-164 replaces a rejected key from its card, and the card reports the key that passed', async () => {
    serve({
      sources: [savedKey('src_wrong', 'anthropic')],
      listing: { src_wrong: rejectedListing(401) },
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('rejected'));

    const replace = vi.spyOn(modelsApi, 'replaceCredential')
      .mockRejectedValueOnce(rejectedListing(401))
      .mockImplementationOnce(async (id) => {
        const row = server.sources.find((item) => item.id === id)!;
        Object.assign(row, {
          state: { status: 'standby' },
          credential_generation: 'gen_replaced',
          masked_credential: 'sk-ant-…9999',
          models: [modelOf('claude-opus'), modelOf('claude-sonnet')],
        });
        return { source: { ...row }, removed_hops: [], interrupted: [] };
      });

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('sk-ant-…0000 · Key rejected (401) · re-enter')).toBeTruthy();

    // Refused again: the dialog says so, and the card keeps the key it had.
    await user.type(within(dialog).getByLabelText('New API Key'), 'still-wrong');
    await user.click(within(dialog).getByRole('button', { name: 'Save and check' }));
    expect(await within(dialog).findByText('API key invalid or lacks permission (401). Check or replace it.')).toBeTruthy();

    await user.clear(within(dialog).getByLabelText('New API Key'));
    await user.type(within(dialog).getByLabelText('New API Key'), 'right-key');
    await user.click(within(dialog).getByRole('button', { name: 'Save and check' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    expect(replace).toHaveBeenLastCalledWith('src_wrong', { key: 'right-key' });
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));
    expect(within(cardFor('anthropic')).getByText('Connected · 2 models')).toBeTruthy();
    // The replacement already listed the models; the card does not ask again.
    expect(modelsApi.refreshSource).toHaveBeenCalledTimes(1);
    expect(summary()?.textContent).toBe('1 provider added: Anthropic');
  });

  it('AUTH-SETUP-164 asks before a replacement key that would leave assistants without a model', async () => {
    serve({ sources: [savedKey('src_used', 'anthropic')], listing: { src_used: ['claude-opus', 'claude-sonnet'] } });
    const hop = { backend: 'vibey', menu_model: 'claude-opus', source_id: 'src_used', model_id: 'claude-opus', position: 1 };
    const gap = { backend: 'vibey', model_id: 'claude-opus', agents: ['main'] };
    const replace = vi.spyOn(modelsApi, 'replaceCredential').mockImplementation(async (id, body) => {
      if (!('force' in body)) {
        throw new ApiCallError('source_in_route_chain', undefined, true, [gap] as never, [], [hop] as never, 409);
      }
      const row = server.sources.find((item) => item.id === id)!;
      Object.assign(row, { credential_generation: 'gen_narrow', models: [modelOf('claude-sonnet')] });
      return { source: { ...row }, removed_hops: [hop] as never, interrupted: [gap] as never };
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    await user.type(within(dialog).getByLabelText('New API Key'), 'narrow-key');
    await user.click(within(dialog).getByRole('button', { name: 'Save and check' }));
    expect(await within(dialog).findByText(/The new key lists fewer models/)).toBeTruthy();
    expect(replace).toHaveBeenCalledTimes(1);

    await user.click(within(dialog).getByRole('button', { name: 'Save and check' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(replace).toHaveBeenLastCalledWith('src_used', {
      key: 'narrow-key', force: true, would_remove_hops: [hop], would_interrupt: [gap],
    });
    await waitFor(() => expect(within(cardFor('anthropic')).getByText('Connected · 1 model')).toBeTruthy());
  });

  it('AUTH-SETUP-164 asks before a check that would drop routed models, and still counts the working key', async () => {
    serve({
      sources: [savedKey('src_narrow', 'anthropic', { models: [modelOf('claude-opus'), modelOf('claude-sonnet')] })],
    });
    const hop = { backend: 'vibey', menu_model: 'claude-opus', source_id: 'src_narrow', model_id: 'claude-opus', position: 1 };
    const gap = { backend: 'vibey', model_id: 'claude-opus', agents: ['main'] };
    const listing = vi.mocked(modelsApi.refreshSource);
    listing.mockImplementation(async (id, confirmation) => {
      const row = server.sources.find((item) => item.id === id)!;
      if (!confirmation) {
        throw new ApiCallError('source_in_route_chain', undefined, true, [gap] as never, [], [hop] as never, 409);
      }
      Object.assign(row, { state: { status: 'standby' }, models: [modelOf('claude-sonnet')] });
      return { source: { ...row }, removed_hops: [hop] as never, interrupted: [gap] as never };
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();

    // The key works, but the cached two models are not what it supplies now.
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('changed'));
    expect(within(cardFor('anthropic')).getByText('Model list changed · review')).toBeTruthy();
    // The key works and its current list still supplies the assistants.
    expect(summary()?.textContent).toBe('1 provider added: Anthropic');
    expect(summary()?.dataset.tone).toBeUndefined();

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText(/no longer lists some models your assistants use/)).toBeTruthy();
    await user.click(within(dialog).getByRole('button', { name: 'Update list' }));

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));
    expect(listing).toHaveBeenLastCalledWith('src_narrow', { force: true, would_remove_hops: [hop], would_interrupt: [gap] });
    expect(within(cardFor('anthropic')).getByText('Connected · 1 model')).toBeTruthy();
  });

  it('AUTH-SETUP-164 does not check again once setup may no longer write to the Hub', async () => {
    serve({ sources: [savedKey('src_flaky', 'anthropic')], listing: { src_flaky: new ApiCallError('engine_down', undefined, true, [], [], [], 503) } });
    const { show } = renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('failed'));

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    expect((within(dialog).getByRole('button', { name: 'Check again' }) as HTMLButtonElement).disabled).toBe(false);
    await show({ gatewayEnabled: false });
    expect((within(dialog).getByRole('button', { name: 'Check again' }) as HTMLButtonElement).disabled).toBe(true);
    expect(modelsApi.refreshSource).toHaveBeenCalledTimes(1);
  });

  it('AUTH-SETUP-164 settles the inventory when a check readback supersedes a read in flight', async () => {
    const listing = deferred<{ source: Source; removed_hops: []; interrupted: [] }>();
    serve({ sources: [savedKey('src_good', 'anthropic')] });
    const answered = vi.mocked(modelsApi.refreshSource).getMockImplementation()!;
    vi.mocked(modelsApi.refreshSource).mockImplementationOnce(() => listing.promise);
    const { show } = renderScreen();
    await settled();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('checking'));

    // Leave and come back while the check is out: the screen re-reads its inventory,
    // and that read is still out when the check's own readback replaces it.
    await show({ active: false });
    const reentry = deferred<Source[]>();
    vi.mocked(modelsApi.listSources).mockImplementationOnce(() => reentry.promise);
    await show({ active: true });
    server.listing.src_good = ['claude-opus'];
    await act(async () => { listing.resolve(await answered('src_good') as never); });
    await act(async () => { reentry.resolve(server.sources.map((row) => ({ ...row }))); });

    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false }));
  });

  it('AUTH-SETUP-164 opens the key that failed when a provider holds two keys', async () => {
    serve({
      sources: [
        source({ id: 'src_works', vendor: 'openai', masked_credential: 'sk-…1111' }),
        savedKey('src_second', 'openai', { masked_credential: 'sk-…2222' }),
      ],
      listing: { src_second: rejectedListing(401) },
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(cardFor('openai').dataset.check).toBe('rejected'));
    await user.click(cardFor('openai'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('sk-…2222 · Key rejected (401) · re-enter')).toBeTruthy();
    // The working key still supplies models, so nothing here says nothing passed.
    expect(summary()?.textContent).toBe('1 provider added: OpenAI');
  });

  it('AUTH-SETUP-164 removes a key from its card after a confirmation', async () => {
    serve({
      sources: [savedKey('src_wrong', 'anthropic')],
      listing: { src_wrong: rejectedListing(401) },
    });
    const remove = vi.spyOn(modelsApi, 'deleteSource').mockImplementation(async (id) => {
      server.sources = server.sources.filter((item) => item.id !== id);
      return { removed_hops: [], interrupted: [] };
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('rejected'));

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }));
    expect(within(dialog).getByText('Remove this key from Model Hub?')).toBeTruthy();
    expect(remove).not.toHaveBeenCalled();
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(remove).toHaveBeenCalledWith('src_wrong', undefined);
    await waitFor(() => expect(cardFor('anthropic').dataset.state).toBe('empty'));
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd' });
  });

  it('AUTH-SETUP-164 asks once more before removing a key assistants still route to', async () => {
    serve({ sources: [savedKey('src_used', 'anthropic')], listing: { src_used: ['claude-opus'] } });
    const hop = { backend: 'vibey', menu_model: 'claude-opus', source_id: 'src_used', model_id: 'claude-opus', position: 1 };
    const gap = { backend: 'vibey', model_id: 'claude-opus', agents: ['main'] };
    const remove = vi.spyOn(modelsApi, 'deleteSource').mockImplementation(async (id, confirmation) => {
      if (!confirmation) {
        throw new ApiCallError('source_in_route_chain', undefined, true, [gap] as never, [], [hop] as never, 409);
      }
      server.sources = server.sources.filter((item) => item.id !== id);
      return { removed_hops: [hop] as never, interrupted: [gap] as never };
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();
    await waitFor(() => expect(cardFor('anthropic').dataset.check).toBe('connected'));

    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }));
    // The guard named an Agent the removal leaves without a model: asked, not forced.
    expect(await within(dialog).findByText(/Assistants using this key will have no model/)).toBeTruthy();
    expect(remove).toHaveBeenCalledTimes(1);

    await user.click(within(dialog).getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(remove).toHaveBeenLastCalledWith('src_used', { force: true, would_remove_hops: [hop], would_interrupt: [gap] });
    await waitFor(() => expect(cardFor('anthropic').dataset.state).toBe('empty'));
  });

  it('names a subscription by its sign-in, not by a mask it cannot have', async () => {
    // A subscription has no key to mask by construction. A card describing itself by
    // its mask alone would fall through to the offer an empty card makes and invite
    // a key for a provider that is already connected — and the card is disabled, so
    // that invitation is to press something that does nothing. What it says instead
    // is what Settings says about the same source.
    serve({
      sources: [source({
        id: 'src_claude',
        vendor: 'anthropic',
        kind: 'subscription',
        account_label: 'max@example.com',
      })],
    });
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('anthropic').dataset.state).toBe('connected'));
    expect(within(cardFor('anthropic')).getByText('Subscription · max@example.com · In Model Hub')).toBeTruthy();
    expect(within(cardFor('anthropic')).queryByText(/Add a .* API Key/)).toBeNull();
  });

  it('names a connected API key by its kind when the server sent no mask', async () => {
    serve({ sources: [source({ id: 'src_key', vendor: 'openai' })] });
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('openai').dataset.state).toBe('connected'));
    // No account either: the line is the kind, then the word that says it is already
    // supplying models — no stray separator where the account would have been.
    expect(within(cardFor('openai')).getByText('API key · In Model Hub')).toBeTruthy();
  });

  it('says a source was written even when the read that would show it fails', async () => {
    serve();
    renderScreen();
    await settled();
    const user = userEvent.setup();

    vi.spyOn(modelsApi, 'createApiKeySource').mockResolvedValue({
      source: source({ id: 'src_new', vendor: 'custom' }),
      added_to: [],
      adopted_by: [],
    });
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));

    await user.click(cards()[2]);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'API Key' }));
    await user.type(within(dialog).getByLabelText('Base URL'), 'https://api.example/v1');
    await user.type(within(dialog).getByLabelText('API key'), 'sk-live-1');
    await user.click(within(dialog).getByRole('button', { name: 'Add' }));

    // The write landed; the read that would show it did not. Keeping the old list
    // silently would report a provider that exists as one that does not.
    await waitFor(() => expect(summary()?.dataset.tone).toBe('error'));
  });

  it('counts only the sources added through Add more that are still there', async () => {
    serve({ sources: [source({ id: 'src_kept', vendor: 'zhipu' })] });
    // `src_gone` was added here and has since been removed elsewhere. The badge
    // describes what exists now.
    renderScreen({ flow: { addedThroughMore: ['src_kept', 'src_gone'] } });
    await settled();

    await waitFor(() => expect(within(cards()[2]).queryByText('1 added')).toBeTruthy());
  });

  it('names what is there rather than counting it', async () => {
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipuai', display_name: 'zhipuai' })] });
    renderScreen();
    await settled();

    await waitFor(() => expect(summary()?.textContent)
      .toContain(`1 provider added: ${providerBrandLabel('zhipuai')}`));
    expect(summary()?.dataset.tone).toBeUndefined();
  });

  it('offers a way back when the machine cannot be read, and asks again only for the read that failed', async () => {
    serve();
    vi.mocked(modelsApi.scanMigration).mockRejectedValue(new Error('offline'));
    renderScreen();

    await waitFor(() => expect(summary()?.dataset.tone).toBe('error'));
    const failed = summary();
    if (!failed) throw new Error('no summary');
    await userEvent.setup().click(within(failed).getByRole('button', { name: 'Retry' }));

    // What broke the sentence is a read, so a read is what this asks for again. The
    // engine is not what failed: asking the shell to resume its bootstrap, or arming an
    // install or a start from here, would be a mutation nobody asked for.
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalledTimes(2));
    expect(retrySetup).not.toHaveBeenCalled();
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
    expect(modelsApi.startRuntime).not.toHaveBeenCalled();
  });

  it('re-reads supply for a new observation, and not for the same one re-reported', async () => {
    // The shell owns the runtime region and hands one down on every render it makes.
    // What this screen takes its inventory against is the machine that answers it, not
    // the object that described the machine — a refresh that confirmed nothing changed,
    // or a parent that rebuilt its props, is the same observation said twice. Reading
    // again for one of those does not merely waste a request: every answer publishes
    // selection state, which is another render, which is another carrier.
    serve();
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('ok')) });
    await settled();
    expect(modelsApi.scanMigration).toHaveBeenCalledTimes(1);

    await show({ runtimeRead: readyRegion(runtimeOf('ok')) });
    expect(modelsApi.scanMigration).toHaveBeenCalledTimes(1);

    // A genuinely different machine is the other half, and the half that matters: the
    // engine that could not answer the first read is why it failed, and the sequence
    // that fixes one publishes into the shell's region rather than into this screen.
    await show({
      runtimeRead: readyRegion(runtimeOf('ok', {
        status: { verified: true, health: 'ok', installed_version: '2.0.0' },
      })),
    });
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalledTimes(2));
    // A read is all it is. Nothing here authorizes a mutation of the engine.
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
    expect(modelsApi.startRuntime).not.toHaveBeenCalled();
  });

  it('keeps the sources that did arrive when the scan beside them fails', async () => {
    // Two reads, two questions. A scan that fails says nothing about the sources,
    // and throwing away a list that did arrive would report providers that exist as
    // providers that do not — leaving the action offering 「添加」 on a machine that
    // already has credentials.
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipuai' })] });
    vi.mocked(modelsApi.scanMigration).mockRejectedValue(new Error('offline'));
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('zhipuai').dataset.state).toBe('connected'));
    // Said, not hidden: half the machine could not be read.
    expect(summary()?.dataset.tone).toBe('error');
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
  });

  it('keeps the scan that did arrive when the source read beside it fails', async () => {
    serve({ scan: [CODEX_KEY] });
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));
    renderScreen();
    await settled();

    await waitFor(() => expect(cardFor('openai').dataset.state).toBe('detected'));
    expect(summary()?.dataset.tone).toBe('error');
  });

  it('says it is still looking before the first inventory read lands', async () => {
    // Not 「添加」. An empty list and a list nobody has read yet are the same
    // `Source[]`, and the difference is the whole question the button is answering.
    serve();
    const read = deferred<Source[]>();
    vi.mocked(modelsApi.listSources).mockReturnValue(read.promise);
    renderScreen();

    await waitFor(() => expect(lastAction()).toBeTruthy());
    expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionChecking',
      disabled: true,
      busy: true,
    });

    await act(async () => { read.resolve([]); });
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
  });

  it('offers to ask again, not to add, when the inventory could not be read', async () => {
    // 「添加」 against an unread inventory is the same button on a machine that
    // already holds the credential as on one that holds nothing — which is how a
    // second copy of an existing key gets written.
    serve();
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));
    const { handle } = renderScreen();
    await settled();

    await waitFor(() => expect(lastAction().labelKey).toBe('common.retry'));
    expect(lastAction()).toMatchObject({ disabled: false, busy: false, icon: 'none' });

    vi.mocked(modelsApi.listSources)
      .mockImplementation(async () => [source({ id: 'src_zhipu', vendor: 'zhipuai' })]);
    await activate(handle);

    // Asking again is the whole action, and the answer it gets is what the screen
    // then offers. No dialog: nothing was added here.
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
    expect(screen.queryByRole('dialog')).toBeNull();
    await waitFor(() => expect(cardFor('zhipuai').dataset.state).toBe('connected'));
  });

  it('keeps a detected key reachable behind the connected card of the same brand', async () => {
    // The stage draws one OpenAI card, and it draws the fact: a source exists. The
    // native store beside it still holds a DIFFERENT key — the scan never reads the
    // Hub's inventory, so it cannot be a duplicate of the connected one — and the
    // capsule counts it. A row the capsule counts and no pane can act on is the
    // contradiction this pins: Add more is where it stays reachable.
    serve({
      sources: [source({ id: 'src_openai', vendor: 'openai', masked_credential: 'sk-…1111' })],
      scan: [CODEX_KEY],
    });
    renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(cardFor('openai').dataset.state).toBe('connected'));
    expect(cards().filter((card) => card.dataset.state === 'detected')).toHaveLength(0);

    const addMore = cards().find((card) => card.dataset.state === 'add');
    await user.click(addMore as HTMLElement);
    const dialog = await screen.findByRole('dialog');

    // Listed, under its own masked credential, and pressable — not marked 「已添加」
    // because a brand it shares with a source is not the key that source holds.
    const row = within(dialog).getByRole('button', { name: /Select existing OpenAI/ });
    expect(row.dataset.state).toBe('detected');
    expect((row as HTMLButtonElement).disabled).toBe(false);
    expect(within(row).getByText(/sk-…9f21/)).toBeTruthy();
  });

  it('still offers a take-over the scan found while the inventory beside it is unread', async () => {
    // Two reads, two questions. Taking over a key the scan found does not depend on
    // knowing what else is already there.
    serve({ scan: [CODEX_KEY] });
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));
    renderScreen();
    await settled();

    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    expect(lastAction().labelArgs).toEqual({ count: 1 });
  });
});

// A scan answers two different questions: what is on this machine, and what this
// entry may take over. They are two projections of one grouping, not two rules —
// and every case here is a way a screen that conflated them would lie. Hiding a
// found key behind an empty 「add Anthropic」 invitation is the loud version; a
// capsule counting a key its own review would refuse is the quiet one.
describe('ProvidersScreen — what it found but may not take', () => {
  it('keeps a blocked credential on the stage, with its reason and no way to consent', async () => {
    serve({ scan: [CLAUDE_KEY, CLAUDE_IMPORTABLE_SUBSCRIPTION] });
    renderScreen();
    await settled();
    const user = userEvent.setup();

    const card = cardFor('anthropic');
    expect(card.dataset.state).toBe('detected');
    expect(card.dataset.blocked).toBe('true');
    expect(within(card).getByText(new RegExp(BLOCKED_SENTENCE))).toBeTruthy();
    // Not a toggle that happens to be off, and not an invitation to add a key for a
    // provider whose key is right there on the card.
    expect((card as HTMLButtonElement).disabled).toBe(true);
    expect(card.getAttribute('aria-pressed')).toBeNull();
    // Still the found key, said in the card and in what a screen reader reads: the
    // mask is the evidence that this is a detection and not an offer.
    expect(card.getAttribute('aria-label')).toContain('sk-…dd3c');

    await user.click(card);
    expect(screen.queryByRole('dialog')).toBeNull();
    // Nothing to import, so the footer asks for a provider instead of offering a batch.
    expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd');
  });

  it('counts the takeable group beside it, and only that one', async () => {
    serve({ scan: [CLAUDE_KEY, CLAUDE_IMPORTABLE_SUBSCRIPTION, CODEX_KEY] });
    renderScreen();
    await settled();
    const user = userEvent.setup();

    // What can be done comes first, and both stay on the stage. The second slot has
    // to be the Claude key that was found — an empty 「add Anthropic」 card would fill
    // the same position from the shortlist and read as if nothing had been found.
    await waitFor(() => expect(cards().map((card) => [card.dataset.provider, card.dataset.state]))
      .toEqual([['openai', 'detected'], ['anthropic', 'detected'], [undefined, 'add']]));
    expect(cardFor('anthropic').dataset.blocked).toBe('true');
    expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');

    // One number, two readings: the card that is ticked and the footer.
    expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionImport',
      labelArgs: { count: 1 },
    });

    // Pressing the blocked card cannot borrow the consent of the one beside it, and
    // does not open the add dialog an empty card in that slot would have opened.
    await user.click(cardFor('anthropic'));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(cardFor('anthropic').getAttribute('aria-pressed')).toBeNull();
    expect(lastAction().labelArgs).toEqual({ count: 1 });
  });

  it('MH-MIG-004: submits the batch it counted, and keeps the blocked card after the rescan', async () => {
    serve({ scan: [CLAUDE_KEY, CLAUDE_IMPORTABLE_SUBSCRIPTION, CODEX_KEY] });
    const { handle } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(lastAction().labelArgs).toEqual({ count: 1 }));
    await activate(handle);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: /Start migration/ }));

    // No half group and no sign-in: one row, from the one group that consented.
    await waitFor(() => expect(applied).toHaveLength(1));
    expect(applied[0]).toEqual([CODEX_KEY.id]);

    // The rescan still finds the Claude store, so the card is still there, still
    // saying why. Settings is where it is resolved; forgetting it is not.
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(cardFor('anthropic').dataset.blocked).toBe('true'));
    expect(within(cardFor('anthropic')).getByText(new RegExp(BLOCKED_SENTENCE))).toBeTruthy();
    // And nothing left to take over: the footer stops offering a batch.
    await waitFor(() => expect(lastAction().labelKey).not.toBe('onboarding.providers.actionImport'));
  });

  it('names a credential the server did not name, rather than guessing a brand', async () => {
    serve({ scan: [OPENCODE_LEGACY] });
    renderScreen();
    await settled();

    // Its own slot, keyed by the row: a card named 「OpenCode」 would name the file
    // it was found in, and a brand mark would name a provider nobody identified.
    const card = cardFor(OPENCODE_LEGACY.id);
    expect(card.dataset.state).toBe('detected');
    expect(within(card).getByText('Self-hosted relay · sk-…abcd')).toBeTruthy();
    expect(card.querySelector('.setup-provider-logo svg')).toBeTruthy();
    // Unnamed is not blocked: it is still a key this entry may take over.
    expect(card.getAttribute('aria-pressed')).toBe('true');
    expect(card.dataset.blocked).toBeUndefined();
  });
});

describe('ProvidersScreen — the action the shell renders', () => {
  it('offers to add when there is nothing yet, and opens the add dialog when pressed', async () => {
    serve();
    const { handle } = renderScreen();
    await settled();

    expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionAdd',
      disabled: false,
      busy: false,
      icon: 'none',
    });
    expect(lastAction().labelArgs).toBeUndefined();
    expect(screen.queryByRole('button', { name: 'Continue to assistants' })).toBeNull();

    await activate(handle);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Add more model providers')).toBeTruthy();
    expect(navigated).toEqual([]);
  });

  it('continues once something is really there to continue with', async () => {
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipu' })] });
    const { handle } = renderScreen();
    await settled();

    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
    await activate(handle);

    expect(navigated).toEqual(['assistants']);
  });

  it('offers the pending batch ahead of continuing, counted the way the dialog counts it', async () => {
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipu' })], scan: [CODEX_KEY, OPENCODE_KEY] });
    const { handle } = renderScreen();
    await settled();
    const user = userEvent.setup();

    // A source already holds the first slot, so the stage has room to draw one of
    // the two proposed groups. The count is the batch the dialog would submit, not
    // the number of cards that fit.
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    expect(lastAction().labelArgs).toEqual({ count: 2 });
    expect(cards().filter((card) => card.dataset.state === 'detected')).toHaveLength(1);

    // Dropping the group that is drawn leaves the one that is not: still a batch,
    // one row smaller.
    await user.click(cardFor('openai'));
    await waitFor(() => expect(lastAction().labelArgs).toEqual({ count: 1 }));
    expect(lastAction().labelKey).toBe('onboarding.providers.actionImport');
    await activate(handle);

    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('Migrate to Model Hub')).toBeTruthy();
    // Opening the takeover is not continuing: the report of what landed would be
    // lost behind a navigation.
    expect(navigated).toEqual([]);
  });

  // The invariant rather than the symptom: the shell draws the action this screen
  // published, and a press is made against the one drawn. So an action that became
  // pressable may only stop being pressable because something new arrived — someone
  // asking for a read again, a write going out, an engine going down. A retraction
  // nobody caused is a press that reaches nothing: `activate` sees the state the
  // screen is really in and drops it, and the person is given no reason to press a
  // second time.
  //
  // Judged over the published SEQUENCE, not over a rendered frame, because the frame
  // a retraction leaves behind is identical to the settled one — the action comes
  // back to exactly what it was a commit later. Only the order the shell was told
  // about tells the two apart.
  it('never takes a pressable action back on its own once a new observation lands', async () => {
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipu' })] });
    // Arriving before the runtime read has landed is the ordinary way in: the supply
    // read answers first, so the action already names the way on while the engine is
    // still unknown — stated, and not yet pressable.
    const { show } = renderScreen({ runtimeRead: loadingRegion<RuntimeDependency>() });
    await settled();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
    expect(lastAction().disabled).toBe(true);

    // The only new input in this case, and the last one: the engine is observed
    // serving. It admits the press AND is a new observation for the supply read, which
    // is exactly why the retraction it used to cause was invisible — the same input
    // produced both halves.
    await show({ runtimeRead: readyRegion(runtimeOf('ok')) });
    await waitFor(() => expect(lastAction().disabled).toBe(false));
    // The refresh that observation starts has to have been made and settled before the
    // sequence means anything; otherwise this passes on a read that never happened.
    await waitFor(() => expect(modelsApi.listSources).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(cards()[0].dataset.state).toBe('connected'));

    const pressable = actions.findIndex((action) => !action.disabled && !action.busy);
    expect(pressable).toBeGreaterThanOrEqual(0);
    expect(actions.slice(pressable).every((action) => !action.disabled && !action.busy)).toBe(true);
  });
});

describe('ProvidersScreen — source required before continuing', () => {
  it('offers migration without a bypass when a key is detected but not yet imported', async () => {
    serve({ scan: [CLAUDE_KEY] });
    const { handle } = renderScreen();
    await settled();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    expect(screen.queryByRole('button', { name: 'Continue to assistants' })).toBeNull();
    await activate(handle);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(navigated).toEqual([]);
    expect(server.sources).toEqual([]);
    expect(modelsApi.applyMigration).not.toHaveBeenCalled();
  });

  it.each(['needs_action', 'cooldown'] as const)('cannot continue with only a %s source', async (status) => {
    serve({ sources: [source({ id: 'src_unusable', vendor: 'openai', state: { status } })] });
    const { handle } = renderScreen();
    await settled();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
    await activate(handle);
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(navigated).toEqual([]);
  });

  it('retries an unread inventory without offering or performing navigation', async () => {
    serve();
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));
    const { handle } = renderScreen();
    await settled();
    await waitFor(() => expect(lastAction().labelKey).toBe('common.retry'));
    expect(screen.queryByRole('button', { name: 'Continue to assistants' })).toBeNull();
    await activate(handle);
    await waitFor(() => expect(modelsApi.listSources).toHaveBeenCalledTimes(2));
    expect(navigated).toEqual([]);
  });
});

describe('ProvidersScreen — what an import leaves behind', () => {
  it('submits one batch, reports what landed and re-reads the machine', async () => {
    serve({ scan: [CODEX_KEY, OPENCODE_KEY, CLAUDE_SUBSCRIPTION] });
    const { handle } = renderScreen();
    await settled();
    const user = userEvent.setup();

    // Both proposed groups arrive consented to; the third is blocked and cannot be.
    await waitFor(() => expect(lastAction().labelArgs).toEqual({ count: 2 }));

    await activate(handle);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: /Start migration/ }));

    // One atomic batch, holding exactly the rows the count promised.
    await waitFor(() => expect(applied).toHaveLength(1));
    expect(applied[0]).toEqual([CODEX_KEY.id, OPENCODE_KEY.id]);
    expect(await screen.findByText('Migrated 2 configuration items')).toBeTruthy();
    // The batch is spent in the tick it landed, not a round trip later: until the
    // rescan answers, the old scan still names rows that are now imported.
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
    expect(modelsApi.listSources).toHaveBeenCalledTimes(2);
  });

  it('never re-offers a spent batch while the rescan is still in flight', async () => {
    serve({ scan: [CODEX_KEY] });
    const { handle } = renderScreen();
    await settled();
    const user = userEvent.setup();

    // Hold the rescan open, so the window between the apply and its answer is the
    // whole of what this case observes.
    const rescan = deferred<{ items: MigrationItem[] }>();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    vi.mocked(modelsApi.scanMigration).mockReturnValueOnce(rescan.promise);

    await activate(handle);
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /Start migration/ }));

    await waitFor(() => expect(applied).toHaveLength(1));
    // The capsule, the cards and the action all read the same emptied scan.
    await waitFor(() => expect(lastAction().labelKey).not.toBe('onboarding.providers.actionImport'));
    expect(screen.queryByText(/API key to import/)).toBeNull();

    await act(async () => { rescan.resolve({ items: [] }); });
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
  });

  it('spends a terminally rejected batch before the rescan, so a failed reread cannot resubmit it', async () => {
    serve({ scan: [CODEX_KEY] });
    const { handle } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    expect(lastAction().labelArgs).toEqual({ count: 1 });

    vi.mocked(modelsApi.applyMigration)
      .mockRejectedValueOnce(new ApiCallError('migration_credentials_invalid', 'refused'));
    vi.mocked(modelsApi.scanMigration).mockRejectedValue(new Error('offline'));

    await activate(handle);
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /Start migration/ }));

    // Spent in the same tick as the rejection: the refused ids are gone before the
    // rescan answers, the count does not move because nothing landed, and a failed
    // reread has nothing left to revive.
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => {
      expect(lastAction().labelKey).not.toBe('onboarding.providers.actionImport');
      expect(lastAction().labelKey).not.toBe('onboarding.providers.actionRetryImport');
    });
    expect(lastAction().labelArgs).toBeUndefined();
    expect(cardFor('openai').dataset.state).toBe('empty');
    expect(screen.queryByText(/Migrated/)).toBeNull();
    expect(screen.queryByText(/API key to import/)).toBeNull();
    expect(vi.mocked(modelsApi.applyMigration).mock.calls[0][0]).toEqual([CODEX_KEY.id]);

    await activate(handle);
    const dialog = screen.queryByRole('dialog');
    if (dialog) {
      expect(within(dialog).queryByRole('button', { name: /Start migration/ })).toBeNull();
    }
    expect(modelsApi.applyMigration).toHaveBeenCalledTimes(1);
  });

  it('refuses a batch the engine behind it can no longer take, without taking the review away', async () => {
    // A take-over migrates keys INTO the Hub. An engine that stopped being readable
    // while the review was open has nothing to migrate them into — and this is a write
    // like any other, so it is refused at the submit and not only at the door.
    serve({ scan: [CODEX_KEY] });
    const { handle, show } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    await activate(handle);
    await screen.findByRole('dialog');

    await show({ runtimeRead: unreadRegion<RuntimeDependency>() });
    const start = () => within(screen.getByRole('dialog')).getByRole<HTMLButtonElement>(
      'button', { name: /Start migration/ },
    );
    expect(start().disabled).toBe(true);
    await user.click(start());
    expect(modelsApi.applyMigration).not.toHaveBeenCalled();

    // What the person was reading is still there, still says what it found, and can
    // still be left. Closing it for them would be a different answer than refusing
    // the write, and would lose the one place the offer is spelled out.
    expect(within(screen.getByRole('dialog')).getByText(CODEX_KEY.masked_detail!)).toBeTruthy();
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    // Declining leaves the native key untouched and still requires a Hub source.
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
    expect(modelsApi.applyMigration).not.toHaveBeenCalled();
  });

  it('remembers Not now across reloads and offers newly discovered keys', async () => {
    serve({ scan: [CODEX_KEY] });
    const first = renderScreen();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    await activate(first.handle);
    await userEvent.setup().click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
    first.unmount();

    const again = renderScreen();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
    again.unmount();

    server.scan = [CODEX_KEY, OPENCODE_KEY];
    renderScreen();
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionImport', labelArgs: { count: 1 } }));
  });

  it('keeps a declined key dismissed when a different newly found key is selected', async () => {
    serve({ scan: [CODEX_KEY] });
    const first = renderScreen();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    await activate(first.handle);
    await userEvent.setup().click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
    first.unmount();

    server.scan = [CODEX_KEY, { ...OPENCODE_KEY, selected: false }];
    const second = renderScreen();
    await settled();
    expect(cardFor('openai').getAttribute('aria-pressed')).not.toBe('true');
    await waitFor(() => expect(cardFor('gemini').dataset.state).toBe('detected'));
    await userEvent.setup().click(cardFor('gemini'));
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionImport', labelArgs: { count: 1 } }));
    second.unmount();

    server.scan = [CODEX_KEY];
    renderScreen();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionAdd'));
  });

  it('keeps A dismissed when the review unchecks A and migrates only B', async () => {
    serve({ scan: [CODEX_KEY, OPENCODE_KEY] });
    writeMigrationDismissed([CODEX_KEY]);
    const { handle } = renderScreen({ flow: {
      providerSelection: { scan: { items: [CODEX_KEY, OPENCODE_KEY] }, selectedBackends: ['codex', 'opencode'] },
    } });
    await settled();
    await activate(handle);
    const dialog = await screen.findByRole('dialog');
    const [a, b] = within(dialog).getAllByRole('checkbox');
    expect(a.getAttribute('aria-checked')).toBe('true');
    expect(b.getAttribute('aria-checked')).toBe('true');
    await userEvent.setup().click(a);
    expect(a.getAttribute('aria-checked')).toBe('false');
    expect(b.getAttribute('aria-checked')).toBe('true');
    await userEvent.setup().click(within(dialog).getByRole('button', { name: /Start migration/ }));
    await waitFor(() => expect(applied).toEqual([[OPENCODE_KEY.id]]));
    expect(isMigrationDismissed([CODEX_KEY])).toBe(true);
    cleanup();

    renderScreen();
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionContinue'));
    expect(isMigrationDismissed([CODEX_KEY])).toBe(true);
  });

  it('clears only the identities in a linked group when its card is explicitly selected', async () => {
    const linkedA = { ...CODEX_KEY, required_backends: ['codex', 'opencode'] as NativeCliBackend[] };
    const linkedB = { ...OPENCODE_KEY, required_backends: ['codex', 'opencode'] as NativeCliBackend[] };
    serve({ scan: [linkedA, linkedB] });
    writeMigrationDismissed([linkedA, linkedB]);
    renderScreen();
    await settled();
    expect(cardFor('openai').getAttribute('aria-pressed')).toBe('false');
    await userEvent.setup().click(cardFor('openai'));
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionImport', labelArgs: { count: 2 } }));
    expect(isMigrationDismissed([linkedA])).toBe(false);
    expect(isMigrationDismissed([linkedB])).toBe(false);
  });

  it('refuses a take-over the host cannot install an engine for, and still writes a key', async () => {
    // A running engine on a host with no published runtime asset for its platform.
    // The take-over is the one write on this screen with an install still waiting
    // behind it: `apply_native_migration` ensures the runtime dependency before it
    // touches a credential, and that ensure refuses an unsupported platform ahead of
    // the branch that would have reused the engine already up — so the batch comes
    // back 422 however healthy the engine is.
    serve({ runtime: UNSUPPORTED_RUNNING, scan: [CODEX_KEY] });
    const { handle } = renderScreen({ runtimeRead: readyRegion(UNSUPPORTED_RUNNING) });
    await settled();
    const user = userEvent.setup();

    // The offer is still made and the review still opens. What the scan found is
    // worth reading, and Settings is where it can be acted on.
    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    await activate(handle);
    const review = await screen.findByRole('dialog');
    expect(within(review).getByText(CODEX_KEY.masked_detail!)).toBeTruthy();
    const start = within(review).getByRole<HTMLButtonElement>('button', { name: /Start migration/ });
    expect(start.disabled).toBe(true);
    await user.click(start);
    expect(modelsApi.applyMigration).not.toHaveBeenCalled();
    await user.click(within(review).getByRole('button', { name: 'Not now' }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // And nothing else is narrowed. A key is a write to an engine that is up, which
    // this one is; refusing it because a fresh install would fail would strand a
    // working machine on a boundary that is not about writing.
    vi.spyOn(modelsApi, 'createApiKeySource').mockResolvedValue({
      source: source({ id: 'src_new', vendor: 'custom' }),
      added_to: [],
      adopted_by: [],
    });
    await user.click(cards()[2]);
    const add = await screen.findByRole('dialog');
    await user.click(within(add).getByRole('button', { name: 'API Key' }));
    await user.type(within(add).getByLabelText('Base URL'), 'https://api.example/v1');
    await user.type(within(add).getByLabelText('API key'), 'sk-live-1');
    await user.click(within(add).getByRole('button', { name: 'Add' }));

    await waitFor(() => expect(modelsApi.createApiKeySource).toHaveBeenCalledTimes(1));
  });

  it('settles a batch it had already sent, whatever the screen admits by the time it answers', async () => {
    serve({ scan: [CODEX_KEY] });
    const gate = deferred<void>();
    // The server's own behaviour, held open at the wire: the batch is on its way and
    // the answer is what this case gets to choose the moment for.
    vi.mocked(modelsApi.applyMigration).mockImplementationOnce(async (ids) => {
      applied.push([...ids]);
      await gate.promise;
      server.scan = server.scan.filter((row) => !ids.includes(row.id));
      server.sources = [...server.sources, source({ id: 'src_mig_codex', vendor: 'openai' })];
      return { applied: ids.length, sources: [] };
    });
    const { handle, show } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await waitFor(() => expect(lastAction().labelKey).toBe('onboarding.providers.actionImport'));
    await activate(handle);
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: /Start migration/ }));
    await waitFor(() => expect(applied).toHaveLength(1));

    // The engine goes unreadable while that batch is in flight. It is already on the
    // server's side of the wire: permission governs the next write, never the delivery
    // of one that happened, and dropping the report would leave keys migrated with
    // nothing on screen saying so.
    await show({ runtimeRead: unreadRegion<RuntimeDependency>() });
    await act(async () => { gate.resolve(); });

    expect(await screen.findByText('Migrated 1 configuration item')).toBeTruthy();
    expect(modelsApi.applyMigration).toHaveBeenCalledTimes(1);
    // Reported once, counted once — and a screen that no longer admits a write does
    // not offer the spent batch again either.
    await waitFor(() => expect(lastAction().labelKey).not.toBe('onboarding.providers.actionImport'));
  });
});

describe('ProvidersScreen — the engine', () => {
  it('resumes the install the first recovery left undone, once', async () => {
    serve({ runtime: runtimeOf('not_installed') });
    const install = deferred<RuntimeDependency>();
    vi.mocked(modelsApi.installRuntime).mockReturnValue(install.promise);
    const { handle } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_installed')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    // Nothing else is possible while the engine is coming up, and the shell is
    // told so rather than left to infer it.
    expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionDownloading',
      disabled: true,
      busy: true,
      icon: 'spinner',
    });
    // A press that arrives anyway does nothing at all.
    await activate(handle);
    expect(navigated).toEqual([]);
    expect(screen.queryByRole('dialog')).toBeNull();

    await act(async () => { install.resolve(runtimeOf('not_started')); });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(gatewayCard().dataset.state).not.toBe('installing'));
    expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1);
    // An engine that just came up can answer reads that failed before it did.
    await waitFor(() => expect(modelsApi.listSources).toHaveBeenCalledTimes(2));
  });

  it('starts an installed engine even where installing one is unsupported', async () => {
    const stopped = { ...UNSUPPORTED, status: { ...UNSUPPORTED.status, health: 'not_started' as const } };
    serve({ runtime: stopped });
    renderScreen({ runtimeRead: readyRegion(stopped) });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    // Refusing to start a working engine on an installation technicality would
    // strand it.
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
  });

  it('says installation is not possible here rather than attempting it', async () => {
    serve({ runtime: UNSUPPORTED });
    renderScreen({ runtimeRead: readyRegion(UNSUPPORTED) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('unsupported'));
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
    expect(modelsApi.startRuntime).not.toHaveBeenCalled();
    expect(within(gatewayCard()).getByRole('button', { name: 'Retry' })).toBeTruthy();
    // On its own a recheck is a button that will keep saying no. The guide is the
    // other half of the answer: what would have to change for it to say yes — so it
    // is the installation page the contract names, not the docs root, which leaves
    // someone to find that page themselves from the one screen they cannot get past.
    const guide = within(gatewayCard()).getByRole('link', { name: 'View installation guide' });
    expect(guide.getAttribute('href'))
      .toBe('https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI.md');
    expect(guide.getAttribute('rel')).toContain('noopener');
  });

  it('sends a Chinese reader to the guide that is written in Chinese', async () => {
    // The guide ships a translated counterpart. Handing someone reading Chinese the
    // English file is a worse answer than the one above.
    serve({ runtime: UNSUPPORTED });
    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      renderScreen({ runtimeRead: readyRegion(UNSUPPORTED) });
      await settled();

      await waitFor(() => expect(gatewayCard().dataset.state).toBe('unsupported'));
      const guide = within(gatewayCard()).getByRole('link', { name: '查看安装指南' });
      expect(guide.getAttribute('href'))
        .toBe('https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI_ZH.md');
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }
  });

  it('offers no guide for a failure a guide would not explain', async () => {
    serve({ runtime: runtimeOf('not_started') });
    vi.mocked(modelsApi.startRuntime).mockRejectedValue(new ApiCallError('engine_down', 'down'));
    renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    // The engine is installable here; it did not start. Pointing at installation
    // instructions would send someone to fix something that is not broken.
    expect(within(gatewayCard()).queryByRole('link')).toBeNull();
    expect(within(gatewayCard()).getByRole('button', { name: 'Retry' })).toBeTruthy();
  });

  it('reports a failed step on the card it is about, and retries it on the read that answers', async () => {
    serve({ runtime: runtimeOf('not_started') });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(new ApiCallError('engine_down', 'down'));
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(gatewayCard().dataset.failedStep).toBe('start');
    // A failed start moved supervisor health too. The shell's read still describes
    // the health the engine had before the attempt, so it is asked again here.
    await waitFor(() => expect(retrySetup).toHaveBeenCalledTimes(1));

    await userEvent.setup().click(within(gatewayCard()).getByRole('button', { name: 'Retry' }));

    // The press asks the shell for the read and stops there. Starting a second attempt
    // now would run it against the only read a press can see — the one the failure was
    // read from — so the failure stays on the card until something actually changes.
    expect(retrySetup).toHaveBeenCalledTimes(2);
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
    expect(gatewayCard().dataset.state).toBe('failed');

    // The shell's read STARTS. This is what it really hands down first: the previous
    // value degraded to 「refreshing」, and a configuration back to unknown while it is
    // re-read. None of it is an answer, and a request spent here is a request lost —
    // the read lands a moment later saying the engine is stopped, and nothing starts it.
    await show({
      capability: 'pending',
      gatewayEnabled: null,
      runtimeRead: beginRegionRead(readyRegion(runtimeOf('not_started'))),
    });
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
    expect(gatewayCard().dataset.state).toBe('failed');

    // The shell answers. The answer is what re-arms the attempt.
    await show({
      capability: 'enabled',
      gatewayEnabled: true,
      runtimeRead: readyRegion(runtimeOf('not_started')),
    });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(2));
    // The first was the screen's own doing. Only his press tries an engine again that took Avibe down.
    expect(vi.mocked(modelsApi.startRuntime).mock.calls).toEqual([[{ automatic: true }], [{ automatic: false }]]);
    await waitFor(() => expect(gatewayCard().dataset.state).not.toBe('failed'));
    // Three reads, not two: the press asked for one, and the engine moving asked for
    // another. That last one is the only thing that turns the card and the footer
    // around — the attempt's own success is not the machine answering.
    await waitFor(() => expect(retrySetup).toHaveBeenCalledTimes(3));
  });

  it('stays retryable when the answer still calls for a resume after a spent attempt', async () => {
    // The local attempt succeeded — the engine started, there was nothing to adopt —
    // and the read that followed it still says stopped. That read is the authority
    // here, and 「my attempt did not fail」 is not evidence against it. With the
    // attempt already spent for this demand, an idle card leaves nothing on the
    // screen that could start the engine while Continue stays blocked for a reason
    // the card does not give.
    serve({ runtime: runtimeOf('not_started') });
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    // The attempt asks the shell for the read that would turn the card around.
    await waitFor(() => expect(retrySetup).toHaveBeenCalledTimes(1));

    // And the shell's answer is 「still stopped」.
    await show({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    // Retryable, not retried: a demand this screen has already attempted once must
    // not re-arm itself, or a machine the engine keeps dying on becomes a loop of
    // installs nobody asked for.
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
    // No step is named, because nothing failed. What the card reports is that the
    // engine is not ready and that asking again is possible.
    expect(gatewayCard().dataset.failedStep).toBeUndefined();

    await userEvent.setup().click(within(gatewayCard()).getByRole('button', { name: 'Retry' }));

    // Same rule as a failed attempt: the press asks for a read, and only the answer
    // arms anything.
    expect(retrySetup).toHaveBeenCalledTimes(2);
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);

    // And the card the press was made on is still there while that read is in
    // flight. This is the state the shell really hands down first — the previous
    // value degraded to 「refreshing」 — and a verdict recomputed from it would take
    // the Retry away from under the person who just pressed it and replace it with
    // an idle card claiming the engine is fine.
    await show({ runtimeRead: beginRegionRead(readyRegion(runtimeOf('not_started'))) });
    expect(gatewayCard().dataset.state).toBe('failed');
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);

    await show({ runtimeRead: readyRegion(runtimeOf('not_started')) });
    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(2));
  });

  it('admits one engine mutation at a time, whatever else on the screen has failed', async () => {
    serve({ runtime: runtimeOf('not_installed') });
    const install = deferred<RuntimeDependency>();
    vi.mocked(modelsApi.installRuntime).mockReturnValue(install.promise);
    vi.mocked(modelsApi.scanMigration).mockRejectedValue(new Error('offline'));
    renderScreen({ runtimeRead: readyRegion(runtimeOf('not_installed')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    await waitFor(() => expect(summary()?.dataset.tone).toBe('error'));
    const user = userEvent.setup();
    const retry = () => within(summary()!).getByRole('button', { name: 'Retry' });
    await user.click(retry());
    await user.click(retry());

    // The install is unsettled and still owns the engine. The broken sentence has its
    // own recovery, and pressing it — twice — reaches the reads and nothing else: a
    // second install over one the server is still performing is not a retry.
    await waitFor(() => expect(modelsApi.scanMigration).toHaveBeenCalledTimes(3));
    expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1);
    expect(modelsApi.startRuntime).not.toHaveBeenCalled();

    // Nor can a write start around the side of the footer: every add control obeys the
    // same admission the footer publishes.
    await user.click(cards()[cards().length - 1]);
    expect(screen.queryByRole('dialog')).toBeNull();

    await act(async () => { install.resolve(runtimeOf('not_started')); });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1);
  });

  it('cannot resume a gateway the answer says is off', async () => {
    serve({ runtime: runtimeOf('not_started') });
    vi.mocked(modelsApi.startRuntime).mockRejectedValue(new ApiCallError('engine_down', 'down'));
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    await userEvent.setup().click(within(gatewayCard()).getByRole('button', { name: 'Retry' }));

    // The answer comes back with the Hub turned off. A retry asks for the current
    // configuration; it carries no authorization of its own, and a stopped intent is
    // not something this screen may start around.
    await show({ gatewayEnabled: false, runtimeRead: readyRegion(runtimeOf('not_started')) });
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
    expect(gatewayCard().dataset.state).toBe('failed');

    // Enabled again later is a new answer, not a queued press.
    await show({ gatewayEnabled: true, runtimeRead: readyRegion(runtimeOf('not_started')) });
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
  });

  it('refuses a write against an engine nobody can read, however much else is known', async () => {
    serve();
    const { handle, show } = renderScreen();
    await settled();
    // Awaited, not read once: the scan and the inventory are two reads, and the action
    // this case starts from is the one published after both have answered.
    await waitFor(() => expect(lastAction())
      .toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false }));

    // The inventory is still an answer and the stage still draws it. What stopped
    // being known is the engine the add would be written to — and a write needs that,
    // not just an idle screen and a source list.
    await show({ runtimeRead: unreadRegion<RuntimeDependency>() });
    expect(cards()).toHaveLength(3);
    await waitFor(() => expect(lastAction())
      .toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: true }));

    // Not through the card, and not through the footer either: one admission, wherever
    // the control is drawn.
    await userEvent.setup().click(cards()[2]);
    expect(screen.queryByRole('dialog')).toBeNull();
    await activate(handle);
    expect(screen.queryByRole('dialog')).toBeNull();
    // And the recovery is where the failure is, on the card that can do something.
    expect(within(gatewayCard()).getByRole('button', { name: 'Retry' })).toBeTruthy();
  });

  it('still asks again for the read that failed while the engine is unknown too', async () => {
    // Two unknowns, two different answers. Asking again is a read: it writes nothing,
    // so an unreadable engine is no reason to withhold it. What it may not do is turn
    // into a write once the inventory answers.
    serve();
    vi.mocked(modelsApi.listSources).mockRejectedValue(new Error('offline'));
    const { handle } = renderScreen({ runtimeRead: unreadRegion<RuntimeDependency>() });
    await settled();
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'common.retry', disabled: false }));

    const before = vi.mocked(modelsApi.listSources).mock.calls.length;
    vi.mocked(modelsApi.listSources)
      .mockImplementation(async () => [source({ id: 'src_zhipu', vendor: 'zhipuai' })]);
    await activate(handle);

    await waitFor(() => expect(modelsApi.listSources).toHaveBeenCalledTimes(before + 1));
    await waitFor(() => expect(cardFor('zhipuai').dataset.state).toBe('connected'));
    expect(screen.queryByRole('dialog')).toBeNull();
    // The inventory answered; the engine still has not. So the screen names what is
    // next and goes on refusing it.
    await waitFor(() => expect(lastAction())
      .toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true }));
  });

  it('refuses the write an open dialog was for when the answer beneath it changes', async () => {
    serve();
    vi.spyOn(modelsApi, 'createApiKeySource').mockResolvedValue({
      source: source({ id: 'src_new', vendor: 'custom' }),
      added_to: [],
      adopted_by: [],
    });
    const { show } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await user.click(cards()[2]);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'API Key' }));
    await user.type(within(dialog).getByLabelText('Base URL'), 'https://api.example/v1');
    await user.type(within(dialog).getByLabelText('API key'), 'sk-live-1');
    const add = () => within(screen.getByRole('dialog')).getByRole<HTMLButtonElement>(
      'button', { name: 'Add' },
    );
    expect(add().disabled).toBe(false);

    // The engine stopped being readable while the form was being filled. Admission is
    // not only a door: the dialog stays, because what is typed in it is the person's
    // and the read behind it may come back — and the write is what stops.
    await show({ runtimeRead: unreadRegion<RuntimeDependency>() });
    expect(screen.queryByRole('dialog')).not.toBeNull();
    expect(add().disabled).toBe(true);
    await user.click(add());
    expect(modelsApi.createApiKeySource).not.toHaveBeenCalled();

    // The read comes back and says the engine is serving. Nothing was lost.
    await show({ runtimeRead: readyRegion(runtimeOf('ok')) });
    expect(add().disabled).toBe(false);
    await user.click(add());
    await waitFor(() => expect(modelsApi.createApiKeySource).toHaveBeenCalledTimes(1));
  });

  it('refuses the write of a dialog the wizard has hidden, and takes it back on return', async () => {
    serve();
    const create = vi.spyOn(modelsApi, 'createApiKeySource').mockResolvedValue({
      source: source({ id: 'src_new', vendor: 'custom' }),
      added_to: [],
      adopted_by: [],
    });
    const { show } = renderScreen();
    await settled();
    const user = userEvent.setup();

    await user.click(cards()[2]);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'API Key' }));
    await user.type(within(dialog).getByLabelText('Base URL'), 'https://api.example/v1');
    await user.type(within(dialog).getByLabelText('API key'), 'sk-live-1');
    const add = () => within(screen.getByRole('dialog')).getByRole<HTMLButtonElement>(
      'button', { name: 'Add' },
    );

    // The wizard moved somewhere else with this open. A screen nobody is looking at
    // does not act — and a write is the strongest thing it could do, so it is the
    // first thing that stops. What was typed is still the person's.
    await show({ active: false });
    expect(add().disabled).toBe(true);
    await user.click(add());
    expect(create).not.toHaveBeenCalled();

    await show({ active: true });
    expect(add().disabled).toBe(false);
    await user.click(add());
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1));
  });

  it('AUTH-SETUP-126: a write settled while hidden cannot answer the next visit', async () => {
    serve();
    const created = source({ id: 'src_new', vendor: 'custom' });
    vi.spyOn(modelsApi, 'createApiKeySource').mockResolvedValue({
      source: created, added_to: [], adopted_by: [],
    });
    const { handle, show } = renderScreen();
    await settled();
    const user = userEvent.setup();
    await activate(handle);
    const dialog = await screen.findByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'API Key' }));
    await user.type(within(dialog).getByLabelText('Base URL'), 'https://api.example/v1');
    await user.type(within(dialog).getByLabelText('API key'), 'sk-fixture-only');

    const receipt = deferred<Source[]>();
    vi.mocked(modelsApi.listSources).mockReturnValue(receipt.promise);
    await user.click(within(dialog).getByRole('button', { name: 'Add' }));
    await waitFor(() => expect(modelsApi.listSources).toHaveBeenCalledTimes(2));
    await show({ active: false });
    await act(async () => receipt.resolve([created]));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    const current = deferred<Source[]>();
    vi.mocked(modelsApi.listSources).mockReturnValue(current.promise);
    await show({ active: true });
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionChecking', disabled: true });
    await activate(handle);
    expect(navigated).toEqual([]);
    await act(async () => current.resolve([]));
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false }));
  });

  it('refuses a write the configuration does not admit, however healthy the engine is', async () => {
    serve();
    const { handle, show } = renderScreen();
    await settled();
    const user = userEvent.setup();

    // The runtime is up and the card goes on saying so, truthfully: health is a fact
    // about the machine, not a permission. What is gone is the configuration that
    // admits this flow to the Hub — and every write here is a write to the Hub.
    await show({ gatewayEnabled: false, runtimeRead: readyRegion(runtimeOf('ok')) });
    await waitFor(() => expect(lastAction())
      .toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: true }));
    await user.click(cards()[2]);
    expect(screen.queryByRole('dialog')).toBeNull();
    await activate(handle);
    expect(screen.queryByRole('dialog')).toBeNull();

    // Unknown is not authorization either. A capability still being read and a saved
    // intent nobody has answered are two reasons to wait, not two halves of a yes.
    await show({ capability: 'pending', gatewayEnabled: null, runtimeRead: readyRegion(runtimeOf('ok')) });
    await user.click(cards()[2]);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('ends a retry on the answer that failed, not on an unrelated later one', async () => {
    serve({ runtime: runtimeOf('not_started') });
    vi.mocked(modelsApi.startRuntime).mockRejectedValue(new ApiCallError('engine_down', 'down'));
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    await userEvent.setup().click(within(gatewayCard()).getByRole('button', { name: 'Retry' }));
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);

    // The read the retry asked for fails, and one load failure takes everything with
    // it: no capability, no saved intent, an unread machine. That is a complete answer
    // — 「不知道」 — and nothing more is coming unless someone asks again. Filing it
    // under 「still unknown」 would leave the press waiting to be spent on whatever
    // read landed next, which is not the one it asked for.
    await show({ capability: 'pending', gatewayEnabled: null, runtimeRead: unreadRegion<RuntimeDependency>() });
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);

    // Something else re-reads the machine much later and finds it installed and idle.
    await show({ capability: 'enabled', gatewayEnabled: true, runtimeRead: readyRegion(runtimeOf('not_started')) });
    await waitFor(() => expect(gatewayCard()).toBeTruthy());
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
  });

  it('refuses to continue into a screen with no engine behind it', async () => {
    // The next screen picks a model per assistant out of what the Hub supplies, so
    // arriving with a stopped engine is arriving at an empty screen with no way to
    // tell why. The label does not change; what went wrong stays on the card.
    const stopped = { ...UNSUPPORTED, status: { ...UNSUPPORTED.status, health: 'not_started' as const } };
    serve({ runtime: stopped, sources: [source({ id: 'src_zhipu', vendor: 'zhipu' })] });
    vi.mocked(modelsApi.startRuntime).mockRejectedValue(new ApiCallError('engine_down', 'down'));
    const { handle } = renderScreen({ runtimeRead: readyRegion(stopped) });
    await settled();

    await waitFor(() => expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionContinue',
      disabled: true,
      busy: false,
    }));

    await activate(handle);
    expect(navigated).toEqual([]);
  });

  it('continues once the engine is really serving', async () => {
    serve({ sources: [source({ id: 'src_zhipu', vendor: 'zhipu' })] });
    const { handle } = renderScreen();
    await settled();

    await waitFor(() => expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionContinue',
      disabled: false,
    }));

    await activate(handle);
    expect(navigated).toEqual(['assistants']);
  });

  it('treats a machine with no CLI as nothing to adopt, not as a failure', async () => {
    serve({
      agents: [supply({ backend: 'codex', cli_present: false }), supply({ backend: 'opencode', cli_present: false })],
      runtime: runtimeOf('not_installed'),
    });
    renderScreen({ runtimeRead: readyRegion(runtimeOf('not_installed')) });
    await settled();

    // The engine is ensured whatever there is to adopt. Nothing to adopt is not
    // nothing to do: the next screen picks a model per assistant out of what the Hub
    // supplies, so a machine with no CLI still arrives there needing one behind it.
    await waitFor(() => expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    // Presence is read fresh: a CLI installed while setup was open is exactly the
    // case a cached list would get wrong.
    await waitFor(() => expect(modelsApi.refreshAgentPresence).toHaveBeenCalled());
    await waitFor(() => expect(gatewayCard().dataset.state).toBe('idle'));
  });

  it('still ensures the engine on a machine where every CLI is already adopted', async () => {
    // The other exit that used to strand this screen. `resumeGatewayAdoption` returns
    // success without touching the runtime when its backend is already in hub mode,
    // so the engine stayed missing: card idle, no retry beside it, Continue blocked
    // on a read that never moves.
    serve({
      agents: [supply({ backend: 'codex', mode: 'hub' }), supply({ backend: 'claude', mode: 'hub' })],
      runtime: runtimeOf('not_installed'),
    });
    renderScreen({ runtimeRead: readyRegion(runtimeOf('not_installed')) });
    await settled();

    await waitFor(() => expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(gatewayCard().dataset.state).toBe('idle'));
  });

  it('does nothing at all while the screen is hidden', async () => {
    serve({ runtime: runtimeOf('not_installed') });
    renderScreen({ active: false, runtimeRead: readyRegion(runtimeOf('not_installed')) });

    // Give every effect the chance a mounted-but-hidden screen would have.
    await act(async () => { await Promise.resolve(); });

    expect(modelsApi.scanMigration).not.toHaveBeenCalled();
    expect(modelsApi.listSources).not.toHaveBeenCalled();
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
    expect(modelsApi.startRuntime).not.toHaveBeenCalled();
    // No claim on the shell's action either: the hidden screen is not the one
    // the button belongs to.
    expect(actions).toEqual([]);
    expect(screen.queryByText(/API key to import/)).toBeNull();
  });

  it('lets an install it started finish after the wizard hides the screen', async () => {
    // The mutation is on the server either way. Abandoning the attempt when the
    // screen is merely hidden leaves the card stuck on 「正在安装」, the shell's read
    // describing a machine that has since changed, and nothing to reconcile either.
    serve({ runtime: runtimeOf('not_installed') });
    const install = deferred<RuntimeDependency>();
    vi.mocked(modelsApi.installRuntime).mockReturnValue(install.promise);
    const { show } = renderScreen({ runtimeRead: readyRegion(runtimeOf('not_installed')) });

    await waitFor(() => expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1));
    await show({ active: false });

    await act(async () => { install.resolve(runtimeOf('not_started')); });
    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    // The engine moved, so the read that describes it is asked for again.
    await waitFor(() => expect(retrySetup).toHaveBeenCalled());

    // And coming back finds the finished attempt rather than launching a second
    // install over it.
    await show({ active: true });
    await act(async () => { await Promise.resolve(); });
    expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1);
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);
  });

  it('installs once under a StrictMode replay, and does not abandon what it started', async () => {
    // The app mounts under StrictMode, which runs every effect's cleanup and then the
    // effect again. Both halves of the attempt have to survive that: the guard, or it
    // installs twice; the attempt's identity, or the replay's cleanup discards a
    // mutation the server is performing and the card never leaves 「正在安装」.
    serve({ runtime: runtimeOf('not_installed') });
    const install = deferred<RuntimeDependency>();
    vi.mocked(modelsApi.installRuntime).mockReturnValue(install.promise);
    const handle = React.createRef<SetupScreenHandle | null>();
    render(
      <React.StrictMode>
        <Harness handle={handle} runtimeRead={readyRegion(runtimeOf('not_installed'))} />
      </React.StrictMode>,
    );

    await waitFor(() => expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1));
    await act(async () => { install.resolve(runtimeOf('not_started')); });

    await waitFor(() => expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(gatewayCard().dataset.state).toBe('idle'));
    expect(modelsApi.installRuntime).toHaveBeenCalledTimes(1);
  });

  it('says the engine could not be read rather than showing an idle one', async () => {
    // The read failed and asking again is worth doing. Folded into 「waiting」 this
    // renders as the idle card: the engine looks fine while Continue stays disabled
    // for a reason nothing on screen gives.
    serve();
    renderScreen({ runtimeRead: unreadRegion<RuntimeDependency>() });
    await settled();

    expect(gatewayCard().dataset.state).toBe('failed');
    expect(within(gatewayCard()).getByText('Model Hub is not ready. Try again.')).toBeTruthy();
    // The runtime-unread copy, never the unsupported notice: nothing has been read
    // about this host, so nothing can be said about what it supports.
    expect(within(gatewayCard()).queryByRole('link')).toBeNull();
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();

    await userEvent.setup().click(within(gatewayCard()).getByRole('button', { name: 'Retry' }));
    // The shell owns the read; this screen owns the attempt. Both are re-armed,
    // because either one could be what is stale.
    expect(retrySetup).toHaveBeenCalled();
  });

  it('stays quiet about a failed read there is nothing to ask again about', async () => {
    // The shell owns the read and has declared this one beyond retrying. A Retry
    // that cannot help is a worse answer than none.
    serve();
    renderScreen({ runtimeRead: unreadRegion<RuntimeDependency>(false) });
    await settled();

    expect(gatewayCard().dataset.state).toBe('idle');
    expect(within(gatewayCard()).queryByRole('button')).toBeNull();
  });

  it('waits rather than acting on a configuration that turned the gateway off', async () => {
    serve({ runtime: runtimeOf('not_installed', { enabled: false }) });
    renderScreen({ gatewayEnabled: false, runtimeRead: readyRegion(runtimeOf('not_installed', { enabled: false })) });

    await act(async () => { await Promise.resolve(); });

    // Setup never silently re-enables a disabled configuration, and never reads
    // the machine as if it had.
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();
    expect(modelsApi.scanMigration).not.toHaveBeenCalled();
    expect(gatewayCard().dataset.state).toBe('idle');
  });

  it('shows live MB progress while fetching, even when startup fetch leaves health at not_installed', async () => {
    const fetching = runtimeOf('not_installed', {
      status: {
        verified: false,
        health: 'not_installed',
        download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
      },
    });
    serve({ runtime: fetching });
    renderScreen({ runtimeRead: readyRegion(fetching) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    expect(within(gatewayCard()).getByText('Downloading what the models need… 23 of 54 MB')).toBeTruthy();
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionDownloading', disabled: true, busy: true });
    // The polite live region announces only the stable phase sentence without re-reading MB on every poll.
    expect(within(gatewayCard()).getByRole('status').textContent).toBe('Downloading what the models need…');
    // Startup is already fetching: do not start a second install beside it.
    expect(modelsApi.installRuntime).not.toHaveBeenCalled();

    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      expect(within(gatewayCard()).getByText('正在下载模型要用的组件… 23 / 54 MB')).toBeTruthy();
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }
  });

  it('shows downloading copy without numbers when total size is unknown', async () => {
    const installing = runtimeOf('installing', {
      status: {
        verified: false,
        health: 'installing',
        download_progress: { downloaded_bytes: 12_000_000 },
      },
    });
    serve({ runtime: installing });
    renderScreen({ runtimeRead: readyRegion(installing) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    expect(within(gatewayCard()).getByText('Downloading what the models need…')).toBeTruthy();

    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      expect(within(gatewayCard()).getByText('正在下载模型要用的组件…')).toBeTruthy();
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }
  });

  it('shows the stopped-download copy with Retry when archive download fails, while keeping other failures distinct', async () => {
    const stopped = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_progress: null,
      },
    });
    const err = new ApiCallError('engine_down', 'down');
    err.reason = 'model_hub_engine_archive_download_failed';
    serve({ runtime: stopped });
    vi.mocked(modelsApi.startRuntime).mockRejectedValue(err);
    renderScreen({ runtimeRead: readyRegion(stopped) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(gatewayCard().dataset.failureKind).toBe('download-stopped');
    expect(within(gatewayCard()).getByText('The download did not finish. It continues by itself once you are online.')).toBeTruthy();
    expect(within(gatewayCard()).getByRole('button', { name: 'Retry' })).toBeTruthy();

    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      expect(within(gatewayCard()).getByText('下载没有成功，连上网以后会自动继续。')).toBeTruthy();
      expect(within(gatewayCard()).getByRole('button', { name: '重试' })).toBeTruthy();
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }
  });

  it('keeps existing copy for starting and non-download failures', async () => {
    const starting = deferred<RuntimeDependency>();
    serve({ runtime: runtimeOf('not_started') });
    vi.mocked(modelsApi.startRuntime).mockReturnValueOnce(starting.promise);
    renderScreen({ runtimeRead: readyRegion(runtimeOf('not_started')) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('starting'));
    expect(within(gatewayCard()).getByText('Starting Model Hub…')).toBeTruthy();
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionConnecting', disabled: true, busy: true });

    await act(async () => { starting.reject(new ApiCallError('engine_down', 'start failed')); });
    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(gatewayCard().dataset.failureKind).toBeUndefined();
    expect(within(gatewayCard()).getByText('Model Hub is not ready. Try again.')).toBeTruthy();
  });

  it('recovers a red stopped-download card by itself when background retries fetch and start the engine', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const fetching = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
        },
      });
      const unpacking = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: { downloaded_bytes: 54_000_000, total_bytes: 54_000_000 },
        },
      });
      const verifiedBeforeStart = runtimeOf('down', {
        status: {
          verified: true,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const ready = runtimeOf('ok', {
        status: {
          verified: true,
          health: 'ok',
          error_reason: null,
          download_progress: null,
        },
      });
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      const starting = deferred<RuntimeDependency>();
      serve({ runtime: stopped });
      vi.mocked(modelsApi.startRuntime)
        .mockRejectedValueOnce(err)
        .mockReturnValueOnce(starting.promise);
      vi.mocked(modelsApi.getRuntimeStatus)
        .mockResolvedValueOnce(stopped)
        .mockResolvedValueOnce(fetching)
        .mockResolvedValueOnce(unpacking)
        .mockResolvedValueOnce(verifiedBeforeStart)
        .mockResolvedValue(ready);

      const onRuntimeObserved = vi.fn();
      const { show } = renderScreen({
        runtimeRead: readyRegion(stopped),
        onRuntimeObserved,
      });

      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(gatewayCard().dataset.state).toBe('failed');
      expect(gatewayCard().dataset.failureKind).toBe('download-stopped');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false });

      // Background retry starts downloading (5s passive poll).
      await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
      expect(gatewayCard().dataset.state).toBe('installing');
      expect(within(gatewayCard()).getByText('Downloading what the models need… 23 of 54 MB')).toBeTruthy();

      // Archive finishes downloading and is being unpacked under the installer lock (full size reported): never flashes red.
      await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
      expect(gatewayCard().dataset.state).toBe('installing');
      expect(within(gatewayCard()).getByText('Downloading what the models need… 54 of 54 MB')).toBeTruthy();

      // Binary is now verified while activation/start is still in flight (down + verified + stale reason + null progress):
      // transitions to Starting Model Hub… without flashing red.
      await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
      expect(gatewayCard().dataset.state).toBe('starting');
      expect(within(gatewayCard()).getByText('Starting Model Hub…')).toBeTruthy();
      expect(within(gatewayCard()).queryByRole('button', { name: 'Retry' })).toBeNull();

      // Start finishes and shell observes ready: card turns ready and primary button unlocks.
      await act(async () => {
        starting.resolve(ready);
        await Promise.resolve();
        await Promise.resolve();
      });
      await show({ runtimeRead: readyRegion(ready) });
      expect(gatewayCard().dataset.state).toBe('running');
      expect(within(gatewayCard()).queryByRole('button', { name: 'Retry' })).toBeNull();
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false });
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps showing the fetch when Retry hits install_already_running', async () => {
    const fetching = runtimeOf('not_installed', {
      status: {
        verified: false,
        health: 'not_installed',
        download_progress: { downloaded_bytes: 18_000_000, total_bytes: 54_000_000 },
      },
    });
    const alreadyRunning = new ApiCallError('engine_down', 'already running');
    alreadyRunning.reason = 'model_hub_engine_install_already_running';
    serve({ runtime: runtimeOf('not_installed', { status: { verified: false, health: 'not_installed' } }) });
    vi.mocked(modelsApi.installRuntime).mockRejectedValueOnce(alreadyRunning);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(fetching);

    renderScreen({
      runtimeRead: readyRegion(runtimeOf('not_installed', { status: { verified: false, health: 'not_installed' } })),
    });

    await waitFor(() => expect(within(gatewayCard()).getByText('Downloading what the models need… 18 of 54 MB')).toBeTruthy());
    expect(gatewayCard().dataset.state).toBe('installing');
  });

  it('pauses passive recovery polling while the page is in the background', async () => {
    vi.useFakeTimers();
    const descriptor = Object.getOwnPropertyDescriptor(document, 'visibilityState');
    let visibility: DocumentVisibilityState = 'hidden';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      serve({ runtime: stopped });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);

      renderScreen({ runtimeRead: readyRegion(stopped) });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      const callsAfterFailure = vi.mocked(modelsApi.getRuntimeStatus).mock.calls.length;

      await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
      expect(vi.mocked(modelsApi.getRuntimeStatus).mock.calls.length).toBe(callsAfterFailure);

      visibility = 'visible';
      await act(async () => {
        document.dispatchEvent(new Event('visibilitychange'));
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.getRuntimeStatus).mock.calls.length).toBe(callsAfterFailure + 1);
    } finally {
      if (descriptor) Object.defineProperty(document, 'visibilityState', descriptor);
      else delete (document as { visibilityState?: DocumentVisibilityState }).visibilityState;
      vi.useRealTimers();
    }
  });

  it('shows downloading copy (not Starting Model Hub) while retrying an unverified stopped download', async () => {
    const stopped = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_progress: null,
      },
    });
    const retrying = deferred<RuntimeDependency>();
    serve({ runtime: stopped });
    vi.mocked(modelsApi.startRuntime).mockReturnValueOnce(retrying.promise);

    renderScreen({ runtimeRead: readyRegion(stopped) });

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    expect(within(gatewayCard()).getByText('Downloading what the models need…')).toBeTruthy();
    expect(within(gatewayCard()).queryByText('Starting Model Hub…')).toBeNull();
    expect(modelsApi.startRuntime).toHaveBeenCalledTimes(1);

    const err = new ApiCallError('engine_down', 'down');
    err.reason = 'model_hub_engine_archive_download_failed';
    await act(async () => { retrying.reject(err); });
    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(within(gatewayCard()).getByText('The download did not finish. It continues by itself once you are online.')).toBeTruthy();
  });

  it('opens AddSourceDialog from + and Add more while fetching and when download stopped, and unlocks Continue once a checked API key lands', async () => {
    const fetching = runtimeOf('not_installed', {
      status: {
        verified: false,
        health: 'not_installed',
        download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
      },
    });
    const checkedOpenai = source({
      id: 'src_openai_key',
      vendor: 'openai',
      display_name: 'OpenAI',
      masked_credential: 'sk-proj-…1234',
      models: [modelOf('gpt-5')],
    });
    serve({ runtime: fetching, sources: [] });
    vi.spyOn(modelsApi, 'createApiKeySource').mockImplementation(async () => {
      vi.mocked(modelsApi.listSources).mockResolvedValue([checkedOpenai]);
      return { source: checkedOpenai, added_to: [], adopted_by: [] };
    });

    const user = userEvent.setup();
    renderScreen({ runtimeRead: readyRegion(fetching) });
    await settled();

    // "+" opens the window while downloading; Subscription shows the waiting notice.
    await user.click(cardFor('openai'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('What the models need is still downloading (23 of 54 MB). You can sign in here afterwards.')).toBeTruthy();

    // Switching to API Key and adding a checked key succeeds immediately and unlocks Continue while still downloading.
    await user.click(within(dialog).getByRole('button', { name: 'API Key' }));
    await user.type(within(dialog).getByLabelText('OpenAI API Key'), 'sk-valid-123');
    await user.click(within(dialog).getByRole('button', { name: 'Add' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionContinue',
      disabled: false,
    }));
    expect(gatewayCard().dataset.state).toBe('installing');
  });

  it('shows calm unchecked copy offline, keeps Set up later open, and unlocks Continue by itself once online re-check passes', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const unchecked = savedKey('src_offline_key', 'openai');
      const checked: Source = { ...unchecked, verification_pending: null, models: [modelOf('gpt-5')] };
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      serve({ runtime: stopped, sources: [unchecked] });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockImplementationOnce(async () => {
          vi.mocked(modelsApi.listSources).mockResolvedValue([checked]);
          return { source: checked, removed_hops: [], interrupted: [] };
        });

      renderScreen({ runtimeRead: readyRegion(stopped), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(cardFor('openai').dataset.check).toBe('unchecked');
      expect(within(cardFor('openai')).getByText('Saved. It is checked once you are online.')).toBeTruthy();
      expect(summary()?.dataset.tone).toBeUndefined();
      expect(screen.getByRole('button', { name: 'Set up later' })).toBeTruthy();
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true });

      // Browser comes online -> automatic late re-check runs immediately and unlocks Continue by itself.
      await act(async () => {
        window.dispatchEvent(new Event('online'));
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('openai').dataset.check).toBe('connected');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens the key dialog automatically with the key field ready when a late online check rejects the key', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const unchecked = savedKey('src_bad_offline', 'anthropic');
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      serve({ runtime: stopped, sources: [unchecked] });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockRejectedValueOnce(rejectedListing(401));

      renderScreen({ runtimeRead: readyRegion(stopped), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('anthropic').dataset.check).toBe('unchecked');
      expect(screen.queryByRole('dialog')).toBeNull();

      // 30s automatic late check runs -> 401 rejection -> card turns rejected AND SourceKeyDialog opens to re-enter.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('anthropic').dataset.check).toBe('rejected');
      const dialog = screen.getByRole('dialog');
      expect(within(dialog).getByLabelText('New API Key')).toBeTruthy();
      expect(within(dialog).getByText(/Key rejected \(401\)/)).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps discovery_failed without upstreamStatus as failed (not unchecked) when online with engine ok', async () => {
    const mistyped = savedKey('src_mistyped', 'openai');
    serve({
      runtime: runtimeOf('ok'),
      sources: [mistyped],
      listing: {
        src_mistyped: new ApiCallError('discovery_failed', undefined, true, [], [], [], 502),
      },
    });
    renderScreen({ runtimeRead: readyRegion(runtimeOf('ok')) });
    await settled();

    await waitFor(() => expect(cardFor('openai').dataset.check).toBe('failed'));
    expect(within(cardFor('openai')).getByText('Could not check the key · try again')).toBeTruthy();
    expect(summary()?.dataset.tone).toBe('error');
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
  });

  it('keeps the 30s late check calm without taking Continue away from a good key beside an unchecked key', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const good = source({
        id: 'src_good_key',
        vendor: 'openai',
        display_name: 'OpenAI',
        masked_credential: 'sk-good-…1234',
        models: [modelOf('gpt-5')],
      });
      const unchecked = savedKey('src_pending_key', 'anthropic');
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      const pendingLateCheck = deferred<{ source: Source; removed_hops: never[]; interrupted: never[] }>();
      serve({ runtime: stopped, sources: [good, unchecked] });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockReturnValueOnce(pendingLateCheck.promise);

      renderScreen({ runtimeRead: readyRegion(stopped), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      expect(cardFor('anthropic').dataset.check).toBe('unchecked');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });

      // 30s late check fires and stays in flight: neither the unchecked card nor Continue flickers.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
      });
      expect(cardFor('anthropic').dataset.check).toBe('unchecked');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
      expect(screen.queryByRole('button', { name: 'Set up later' })).toBeNull();

      pendingLateCheck.reject(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the main Add button enabled when download stopped with no key, and shows stopped copy with no spinner inside the dialog', async () => {
    const stopped = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_progress: null,
      },
    });
    const err = new ApiCallError('engine_down', 'down');
    err.reason = 'model_hub_engine_archive_download_failed';
    serve({ runtime: stopped, sources: [] });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);

    const { handle } = renderScreen({ runtimeRead: readyRegion(stopped) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    await waitFor(() => expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionAdd',
      disabled: false,
    }));

    await act(async () => { handle.current?.activate(); });
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('The download did not finish. It continues by itself once you are online.')).toBeTruthy();
    expect(dialog.querySelector('.setup-add-wait-icon')).toBeNull();
  });

  it('keeps retrying an unchecked key every 30s across multiple failing intervals until a later check passes', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const unchecked = savedKey('src_repeat_check', 'openai');
      const checked: Source = { ...unchecked, verification_pending: null, models: [modelOf('gpt-5')] };
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      serve({ runtime: stopped, sources: [unchecked] });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockImplementationOnce(async () => {
          vi.mocked(modelsApi.listSources).mockResolvedValue([checked]);
          return { source: checked, removed_hops: [], interrupted: [] };
        });

      renderScreen({ runtimeRead: readyRegion(stopped), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('openai').dataset.check).toBe('unchecked');
      expect(vi.mocked(modelsApi.refreshSource)).toHaveBeenCalledTimes(1);

      // Three consecutive 30s intervals each fire one more check while remaining calm unchecked.
      for (const expectedCalls of [2, 3, 4]) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(30_000);
          await Promise.resolve();
          await Promise.resolve();
        });
        expect(vi.mocked(modelsApi.refreshSource)).toHaveBeenCalledTimes(expectedCalls);
        expect(cardFor('openai').dataset.check).toBe('unchecked');
        expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true });
      }

      // Fourth 30s interval passes -> unlocks Continue by itself.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.refreshSource)).toHaveBeenCalledTimes(5);
      expect(cardFor('openai').dataset.check).toBe('connected');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
    } finally {
      vi.useRealTimers();
    }
  });

  it('treats an early key before download bytes arrive as unchecked, then flips to failed once bytes prove the machine is online', async () => {
    vi.useFakeTimers();
    try {
      const freshNotInstalled = runtimeOf('not_installed', {
        status: {
          verified: false,
          health: 'not_installed',
          download_progress: null,
        },
      });
      const installingNoBytes = runtimeOf('installing', {
        status: {
          verified: false,
          health: 'installing',
          download_progress: null,
        },
      });
      const downloading = runtimeOf('installing', {
        status: {
          verified: false,
          health: 'installing',
          download_progress: { downloaded_bytes: 5_000_000, total_bytes: 54_000_000 },
        },
      });
      const key = savedKey('src_early_key', 'openai');
      serve({ runtime: freshNotInstalled, sources: [key] });
      vi.mocked(modelsApi.installRuntime).mockResolvedValueOnce(installingNoBytes);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(downloading);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502));

      renderScreen({ runtimeRead: readyRegion(freshNotInstalled), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('openai').dataset.check).toBe('unchecked');

      // Download progress arrives at 2s (proving internet is up), rendering live MB progress.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2_000);
        await Promise.resolve();
      });
      expect(gatewayCard().textContent).toContain('5 of 54 MB');

      // Next 30s check fails while bytes are arriving -> transitions from unchecked to failed.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(28_000);
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('openai').dataset.check).toBe('failed');
      expect(within(cardFor('openai')).getByText('Could not check the key · try again')).toBeTruthy();
    } finally {
      vi.useRealTimers();
    }
  });

  it('opens an unchecked card on press with an edit cue, and keeps an offline in-place key replacement calm until a late check passes', async () => {
    vi.useFakeTimers();
    try {
      const stopped = runtimeOf('down', {
        status: {
          verified: false,
          health: 'down',
          error_reason: 'model_hub_engine_archive_download_failed',
          download_progress: null,
        },
      });
      const initial = savedKey('src_offline_edit', 'anthropic');
      const replacedUnchecked: Source = {
        ...initial,
        masked_credential: 'sk-ant-…9999',
        credential_generation: 'vp_gen_replaced',
        verification_pending: 'vp_gen_replaced',
        models: [],
      };
      const replacedChecked: Source = {
        ...replacedUnchecked,
        verification_pending: null,
        models: [modelOf('claude-sonnet-4-6')],
      };
      const err = new ApiCallError('engine_down', 'down');
      err.reason = 'model_hub_engine_archive_download_failed';
      serve({ runtime: stopped, sources: [initial] });
      vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(err);
      vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(stopped);
      vi.mocked(modelsApi.refreshSource)
        .mockRejectedValueOnce(new ApiCallError('discovery_failed', undefined, true, [], [], [], 502))
        .mockImplementationOnce(async () => {
          vi.mocked(modelsApi.listSources).mockResolvedValue([replacedChecked]);
          return { source: replacedChecked, removed_hops: [], interrupted: [] };
        });
      vi.spyOn(modelsApi, 'replaceCredential').mockImplementationOnce(async () => {
        vi.mocked(modelsApi.listSources).mockResolvedValue([replacedUnchecked]);
        return { source: replacedUnchecked, removed_hops: [], interrupted: [] };
      });

      renderScreen({ runtimeRead: readyRegion(stopped), onLater: vi.fn() });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      const card = cardFor('anthropic');
      expect(card.dataset.check).toBe('unchecked');
      expect((card as HTMLButtonElement).disabled).toBe(false);
      expect(card.querySelector('.setup-provider-add-mark')).toBeTruthy();

      // Pressing the unchecked card opens SourceKeyDialog to change or remove the key.
      fireEvent.click(card);
      const dialog = screen.getByRole('dialog');
      expect(within(dialog).getByText(/Saved\. It is checked once you are online\./)).toBeTruthy();
      expect(within(dialog).getByRole('button', { name: 'Remove' })).toBeTruthy();

      // Replacing a mistyped key in place while still offline keeps it calm as unchecked.
      fireEvent.change(within(dialog).getByLabelText('New API Key'), { target: { value: 'sk-ant-fixed-9999' } });
      fireEvent.click(within(dialog).getByRole('button', { name: 'Save and check' }));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(cardFor('anthropic').dataset.check).toBe('unchecked');
      expect(within(cardFor('anthropic')).getByText('Saved. It is checked once you are online.')).toBeTruthy();
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true });

      // When online later, automatic check validates the replaced key and unlocks Continue by itself.
      await act(async () => {
        window.dispatchEvent(new Event('online'));
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(cardFor('anthropic').dataset.check).toBe('connected');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows own providers, +, and Continue immediately without waiting for a hanging migration scan', async () => {
    const existing = source({ id: 'src_tape', vendor: 'openai', display_name: 'OpenAI' });
    serve({ sources: [existing] });
    const hangingScan = deferred<MigrationScan>();
    vi.mocked(modelsApi.scanMigration).mockReturnValue(hangingScan.promise);

    const user = userEvent.setup();
    renderScreen();

    // Own providers render and Continue unlocks while scanMigration is still hanging.
    await waitFor(() => expect(cardFor('openai').dataset.state).toBe('connected'));
    await waitFor(() => expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false }));
    expect(summary()?.dataset.tone).toBeUndefined();

    // Pressing + opens AddSourceDialog immediately while the scan is still in flight.
    await user.click(cardFor('anthropic'));
    expect(await screen.findByRole('dialog')).toBeTruthy();

    hangingScan.resolve({ items: [] });
  });

  it('shows a quiet non-red line with Retry on 409 silent folder scan, retries every 30s while visible, and clears on recovery', async () => {
    vi.useFakeTimers();
    const originalVisibility = Object.getOwnPropertyDescriptor(document, 'visibilityState');
    let visibility: DocumentVisibilityState = 'visible';
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => visibility });
    try {
      const existing = source({ id: 'src_tape', vendor: 'openai', display_name: 'OpenAI' });
      serve({ sources: [existing] });
      const conflict409 = new ApiCallError('migration_item_conflict', undefined, true, [], [], [], 409);
      vi.mocked(modelsApi.scanMigration)
        .mockRejectedValueOnce(conflict409)
        .mockRejectedValueOnce(conflict409)
        .mockResolvedValueOnce({ items: [] });

      renderScreen();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      // Normal summary stays calm (not red), Continue stays enabled, and the quiet notice appears with Retry.
      expect(summary()?.dataset.tone).toBeUndefined();
      expect(summary()?.textContent).toContain('1 provider added: OpenAI');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });

      const notice = document.querySelector<HTMLElement>('.setup-scan-notice');
      expect(notice).toBeTruthy();
      expect(notice?.dataset.tone).toBeUndefined();
      expect(within(notice!).getByText('A project folder cannot be read right now, so keys to import were not looked for.')).toBeTruthy();
      expect(within(notice!).getByRole('button', { name: 'Retry' })).toBeTruthy();

      await act(async () => { await i18n.changeLanguage('zh'); });
      try {
        expect(within(notice!).getByText('有个项目文件夹暂时读不到，没能查找可导入的 Key。')).toBeTruthy();
      } finally {
        await act(async () => { await i18n.changeLanguage('en'); });
      }

      // Clicking Retry re-runs scanMigration without hiding or re-reading own providers.
      const listCallsBefore = vi.mocked(modelsApi.listSources).mock.calls.length;
      fireEvent.click(within(notice!).getByRole('button', { name: 'Retry' }));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(2);
      expect(vi.mocked(modelsApi.listSources).mock.calls.length).toBe(listCallsBefore);
      expect(document.querySelector('.setup-scan-notice')).toBeTruthy();

      // While hidden in the background, the 30s cadence pauses.
      visibility = 'hidden';
      document.dispatchEvent(new Event('visibilitychange'));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(2);

      // Returning to the foreground after >= 30s triggers the automatic retry, which succeeds and clears the notice.
      visibility = 'visible';
      document.dispatchEvent(new Event('visibilitychange'));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(3);
      expect(document.querySelector('.setup-scan-notice')).toBeNull();
    } finally {
      if (originalVisibility) {
        Object.defineProperty(document, 'visibilityState', originalVisibility);
      } else {
        delete (document as unknown as Record<string, unknown>).visibilityState;
      }
      vi.useRealTimers();
    }
  });

  // Previously (avibe#7333), partial silent scans suppressed every import offer because the
  // server refused apply while any project did not answer. Now answering rows can be imported
  // while the quiet notice and 30s calm retry stay, and recovered keys appear as a new offer
  // without losing earlier ticks or importing by themselves.
  it('shows offers and keeps ticks on partial silent scans while keeping the quiet notice and 30s retry until recovery', async () => {
    vi.useFakeTimers();
    try {
      const existing = source({ id: 'src_existing', vendor: 'anthropic', display_name: 'Anthropic' });
      const silentMarker: MigrationItem = {
        id: 'mig_codex_silent',
        backend: 'codex',
        kind: 'api_key',
        masked_detail: '~/.codex/config.toml',
        proposed_action: 'reauth',
        selected: false,
        config_blocker: false,
        notes_key: 'settings.models.migration.blocked.silent',
        source_paths: ['/Volumes/SilentDisk/project/.codex/config.toml'],
      };
      const recoveredKey: MigrationItem = {
        id: 'mig_opencode_recovered',
        backend: 'opencode',
        kind: 'opencode_provider',
        masked_detail: 'sk-ds-…8a11',
        masked_credential: 'sk-ds-…8a11',
        proposed_action: 'import',
        selected: true,
        notes_key: null,
        vendor: 'deepseek',
        display_name: 'DeepSeek',
        source_paths: ['/Volumes/SilentDisk/project/opencode.json'],
      };
      serve({ sources: [existing] });
      vi.mocked(modelsApi.scanMigration)
        .mockResolvedValueOnce({ items: [CODEX_KEY, silentMarker], silent_projects: ['SilentDisk'] })
        .mockResolvedValueOnce({ items: [CODEX_KEY, recoveredKey], silent_projects: [] });

      renderScreen();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      // Quiet notice stands, summary is NOT red, and answering CODEX_KEY is offered & ticked right away.
      expect(document.querySelector('.setup-scan-notice')).toBeTruthy();
      expect(summary()?.dataset.tone).toBeUndefined();
      expect(cardFor('openai').dataset.state).toBe('detected');
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });

      // 30s later, the silent project answers: notice disappears, earlier tick on OpenAI stays intact,
      // and the recovered project's DeepSeek key appears as a new unticked offer (never auto-imported).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(2);
      expect(document.querySelector('.setup-scan-notice')).toBeNull();
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });
      expect(modelsApi.applyMigration).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  // Updated from avibe#7333: partial silent scans no longer suppress offers or disable an open
  // MigrationDialog (only 409 scans, where nothing at all could be read, suppress offers).
  it('keeps offers and ticks across partial silent scans, suppresses only on 409, and restores ticks on recovery', async () => {
    vi.useFakeTimers();
    try {
      const silentRows: MigrationItem[] = (['claude', 'codex', 'opencode'] as const).map((backend) => ({
        id: `mig_${backend}_silent`,
        backend,
        kind: 'api_key',
        masked_detail: `~/.${backend}/config`,
        proposed_action: 'reauth',
        selected: false,
        config_blocker: false,
        notes_key: 'settings.models.migration.blocked.silent',
        source_paths: [`/Volumes/SilentDisk/project/.${backend}/config`],
      }));
      const conflict409 = new ApiCallError('migration_item_conflict', undefined, true, [], [], [], 409);
      const pendingAutoRetry = deferred<MigrationScan>();
      serve({ sources: [] });
      vi.mocked(modelsApi.scanMigration)
        .mockResolvedValueOnce({ items: [CODEX_KEY] })
        .mockResolvedValueOnce({ items: [CODEX_KEY, ...silentRows], silent_projects: ['SilentDisk'] })
        .mockReturnValueOnce(pendingAutoRetry.promise)
        .mockRejectedValueOnce(conflict409)
        .mockResolvedValueOnce({ items: [CODEX_KEY] });

      const { show, handle } = renderScreen({ runtimeRead: readyRegion(runtimeOf('ok')) });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      // 1. Initial whole scan: OpenAI detected card is ticked, summary names it, CTA offers Migrate 1 key.
      expect(cardFor('openai').dataset.state).toBe('detected');
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(summary()?.textContent).toContain('1 provider selected: OpenAI');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });

      // 2. A second scan (new runtime observation) returns a partial silent scan:
      //    answering offers and ticks stay live while the quiet notice stands.
      await show({
        runtimeRead: readyRegion(runtimeOf('ok', {
          status: { verified: true, health: 'ok', installed_version: '2.0.0' },
        })),
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeTruthy();
      expect(cardFor('openai').dataset.state).toBe('detected');
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(summary()?.textContent).toContain('1 provider selected: OpenAI');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });

      // 3. 30s automatic retry starts: Retry button stays enabled (not dimmed) during automatic scan,
      //    and pressing Retry while it is in flight joins it and turns busy until it settles.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
      });
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(3);
      const retryBtn = within(document.querySelector<HTMLElement>('.setup-scan-notice')!)
        .getByRole('button', { name: 'Retry' }) as HTMLButtonElement;
      expect(retryBtn.disabled).toBe(false);

      fireEvent.click(retryBtn);
      expect(retryBtn.disabled).toBe(true);
      expect(vi.mocked(modelsApi.scanMigration)).toHaveBeenCalledTimes(3);

      // Resolve joined scan as whole: notice clears, OpenAI card is still ticked, import CTA stays!
      await act(async () => {
        pendingAutoRetry.resolve({ items: [CODEX_KEY] });
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeNull();
      expect(cardFor('openai').dataset.state).toBe('detected');
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(summary()?.textContent).toContain('1 provider selected: OpenAI');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });

      // 4. Whole -> 409 -> transient 5xx on manual Retry -> whole:
      //    a 409 scan (nothing could be read) still suppresses offers, and a transient
      //    error while suppressed never clears suppression or stops the 30s timer.
      vi.mocked(modelsApi.scanMigration)
        .mockReset()
        .mockRejectedValueOnce(conflict409)
        .mockRejectedValueOnce(new Error('temporary 503'))
        .mockResolvedValueOnce({ items: [CODEX_KEY] });

      await show({
        runtimeRead: readyRegion(runtimeOf('ok', {
          status: { verified: true, health: 'ok', installed_version: '2.1.0' },
        })),
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeTruthy();
      expect(cardFor('openai').dataset.state).toBe('empty');
      expect(summary()?.textContent).toContain('No provider selected');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false });

      // Manual Retry hits a transient network/5xx error -> still suppressed, still quiet, timer still armed.
      const retryBtn2 = within(document.querySelector<HTMLElement>('.setup-scan-notice')!)
        .getByRole('button', { name: 'Retry' }) as HTMLButtonElement;
      fireEvent.click(retryBtn2);
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeTruthy();
      expect(summary()?.dataset.tone).toBeUndefined();
      expect(cardFor('openai').dataset.state).toBe('empty');
      expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionAdd', disabled: false });

      // 30s later, automatic retry succeeds -> notice clears and ticks + import CTA return.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeNull();
      expect(cardFor('openai').dataset.state).toBe('detected');
      expect(cardFor('openai').getAttribute('aria-pressed')).toBe('true');
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });

      // 5. Open migration review on a whole scan, then a partial silent rescan arrives while open:
      //    the open MigrationDialog stays submittable (only a 409 disables submission).
      vi.mocked(modelsApi.scanMigration)
        .mockReset()
        .mockResolvedValueOnce({ items: [CODEX_KEY, ...silentRows], silent_projects: ['SilentDisk'] })
        .mockRejectedValueOnce(conflict409)
        .mockResolvedValueOnce({ items: [CODEX_KEY] });

      await activate(handle);
      const importDialog = screen.getByRole('dialog');
      const confirmBtn = within(importDialog).getByRole('button', { name: 'Start migration' }) as HTMLButtonElement;
      expect(confirmBtn.disabled).toBe(false);

      await show({
        runtimeRead: readyRegion(runtimeOf('ok', {
          status: { verified: true, health: 'ok', installed_version: '2.2.0' },
        })),
      });
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(confirmBtn.disabled).toBe(false);

      // A 409 scan while open still disables submission and re-enables on recovery.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(confirmBtn.disabled).toBe(true);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(confirmBtn.disabled).toBe(false);
    } finally {
      vi.useRealTimers();
    }
  });

  it('imports while a project is silent, shows the left-out sentence in the dialog and on setup, and lists the recovered project as a new unticked offer', async () => {
    vi.useFakeTimers();
    try {
      const silentClaude: MigrationItem = {
        id: 'mig_claude_silent',
        backend: 'claude',
        kind: 'api_key',
        masked_detail: '/Volumes/Offline/Archive/.claude/settings.json',
        proposed_action: 'reauth',
        selected: false,
        config_blocker: false,
        notes_key: 'settings.models.migration.blocked.silent',
        source_paths: ['/Volumes/Offline/Archive/.claude/settings.json'],
      };
      const importedOpenAI = source({ id: 'src_openai_imported', vendor: 'openai', display_name: 'OpenAI' });
      const recoveredClaude: MigrationItem = {
        id: 'mig_claude_recovered',
        backend: 'claude',
        kind: 'api_key',
        masked_detail: 'sk-ant-…4f2a',
        masked_credential: 'sk-ant-…4f2a',
        proposed_action: 'import',
        selected: true,
        notes_key: null,
        vendor: 'anthropic',
        display_name: 'Anthropic',
        source_paths: ['/Volumes/Offline/Archive/.claude/settings.json'],
      };

      serve({ sources: [] });
      vi.mocked(modelsApi.listSources)
        .mockResolvedValueOnce([])
        .mockResolvedValue([importedOpenAI]);
      vi.mocked(modelsApi.scanMigration)
        .mockResolvedValueOnce({ items: [CODEX_KEY, silentClaude], silent_projects: ['Archive'] })
        .mockResolvedValueOnce({ items: [silentClaude], silent_projects: ['Archive'] })
        .mockResolvedValueOnce({ items: [recoveredClaude], silent_projects: [] });
      vi.mocked(modelsApi.applyMigration).mockResolvedValueOnce({
        applied: 1,
        sources: [importedOpenAI],
        silent_projects: ['Archive'],
        shell_kept: true,
      });

      const { handle } = renderScreen();
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      // Open import dialog from the primary CTA and apply while Archive is silent.
      expect(lastAction()).toMatchObject({
        labelKey: 'onboarding.providers.actionImport',
        labelArgs: { count: 1 },
        disabled: false,
      });
      await activate(handle);
      const dialog = screen.getByRole('dialog');
      fireEvent.click(within(dialog).getByRole('button', { name: 'Start migration' }));
      await act(async () => {
        await Promise.resolve();
        await Promise.resolve();
        await Promise.resolve();
      });

      // Inside the setup dialog report, the neutral sentence names the left-out project
      // and includes the shell-kept sentence when shell_kept is true.
      const sentence = '"Archive" didn\'t respond, so the keys in it weren\'t imported this time. They will be listed again once it is back.';
      expect(within(dialog).getByText(sentence)).toBeTruthy();
      expect(within(dialog).getByText(
        'The key in your shell startup file was left in place, because that project may still use it. Once the project is back, both are listed again and you can clean them up then.',
      )).toBeTruthy();

      // Close the dialog: the setup screen footer shows only the left-out sentence calmly with Retry (never shell_kept).
      fireEvent.click(within(dialog).getByRole('button', { name: 'Done' }));
      await act(async () => {
        await Promise.resolve();
      });
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(cardFor('openai').dataset.state).toBe('connected');
      const notice = document.querySelector<HTMLElement>('.setup-scan-notice');
      expect(notice).toBeTruthy();
      expect(within(notice!).getByText(sentence)).toBeTruthy();
      expect(within(notice!).queryByText(/shell startup file/)).toBeNull();
      expect(within(notice!).getByRole('button', { name: 'Retry' })).toBeTruthy();

      // 30s later, Archive comes back: the notice clears and its Anthropic key appears as
      // a new unticked offer (never auto-imported).
      await act(async () => {
        await vi.advanceTimersByTimeAsync(30_000);
        await Promise.resolve();
        await Promise.resolve();
      });
      expect(document.querySelector('.setup-scan-notice')).toBeNull();
      expect(cardFor('anthropic').dataset.state).toBe('detected');
      expect(cardFor('anthropic').getAttribute('aria-pressed')).toBe('false');
      expect(modelsApi.applyMigration).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('shows the plural silent-project sentence with an expandable project list on setup after an import left several projects out', async () => {
    const importedOpenAI = source({ id: 'src_openai_imported', vendor: 'openai', display_name: 'OpenAI' });
    const silentProjects = ['Archive', 'Client Labs', 'Studio Backup'];
    const silentMarker: MigrationItem = {
      id: 'mig_claude_silent',
      backend: 'claude',
      kind: 'api_key',
      masked_detail: '/Volumes/Offline/Archive/.claude/settings.json',
      proposed_action: 'reauth',
      selected: false,
      config_blocker: false,
      notes_key: 'settings.models.migration.blocked.silent',
      source_paths: ['/Volumes/Offline/Archive/.claude/settings.json'],
    };

    serve({ sources: [] });
    vi.mocked(modelsApi.listSources)
      .mockResolvedValueOnce([])
      .mockResolvedValue([importedOpenAI]);
    vi.mocked(modelsApi.scanMigration)
      .mockResolvedValueOnce({ items: [CODEX_KEY, silentMarker], silent_projects: silentProjects })
      .mockResolvedValue({ items: [silentMarker], silent_projects: silentProjects });
    vi.mocked(modelsApi.applyMigration).mockResolvedValueOnce({
      applied: 1,
      sources: [importedOpenAI],
      silent_projects: silentProjects,
    });

    const user = userEvent.setup();
    const { handle } = renderScreen();
    await waitFor(() => expect(lastAction()).toMatchObject({
      labelKey: 'onboarding.providers.actionImport',
      labelArgs: { count: 1 },
    }));

    await activate(handle);
    const dialog = screen.getByRole('dialog');
    await user.click(within(dialog).getByRole('button', { name: 'Start migration' }));
    await within(dialog).findByText('Migrated 1 configuration item');
    await user.click(within(dialog).getByRole('button', { name: 'Done' }));

    const notice = document.querySelector<HTMLElement>('.setup-scan-notice')!;
    expect(notice).toBeTruthy();
    expect(within(notice).getByText(
      "3 projects didn't respond, so the keys in them weren't imported this time. They will be listed again once they are back.",
    )).toBeTruthy();
    const toggle = within(notice).getByRole('button', { name: 'Show projects' });
    expect(toggle.getAttribute('aria-expanded')).toBe('false');
    await user.click(toggle);
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    for (const name of silentProjects) {
      expect(within(notice).getByText(name)).toBeTruthy();
    }
  });

  it('distinguishes disk-full and other download failure causes on both the gateway card and the open dialog Subscription tab', async () => {
    const diskFull = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: null,
      },
    });
    const diskErr = new ApiCallError('engine_down', 'down');
    diskErr.reason = 'model_hub_engine_archive_download_failed';
    diskErr.downloadFailureCause = 'disk_full';
    serve({ runtime: diskFull, sources: [] });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(diskErr);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(diskFull);

    const view = renderScreen({ runtimeRead: readyRegion(diskFull) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(within(gatewayCard()).getByText('There is not enough disk space for the download. It continues by itself once there is room.')).toBeTruthy();

    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      expect(within(gatewayCard()).getByText('磁盘空间不够，下载没有成功。腾出空间以后会自动继续。')).toBeTruthy();
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }

    // Other cause (e.g. TLS cert or server refusal): card and open dialog Subscription tab share the same copy.
    view.unmount();
    const otherCause = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'other',
        download_progress: null,
      },
    });
    const otherErr = new ApiCallError('engine_down', 'down');
    otherErr.reason = 'model_hub_engine_archive_download_failed';
    otherErr.downloadFailureCause = 'other';
    serve({ runtime: otherCause, sources: [] });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(otherErr);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(otherCause);

    const user = userEvent.setup();
    renderScreen({ runtimeRead: readyRegion(otherCause) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    expect(within(gatewayCard()).getByText('The download did not finish. It is tried again by itself.')).toBeTruthy();

    await user.click(cardFor('openai'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('The download did not finish. It is tried again by itself.')).toBeTruthy();
    expect(dialog.querySelector('.setup-add-wait-icon')).toBeNull();

    await act(async () => { await i18n.changeLanguage('zh'); });
    try {
      expect(within(dialog).getByText('下载没有成功，会自动再试。')).toBeTruthy();
    } finally {
      await act(async () => { await i18n.changeLanguage('en'); });
    }
  });

  it('keeps + and Add open on disk_full while keeping Continue stopped until download progress resumes', async () => {
    const diskFull = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: null,
      },
    });
    const diskErr = new ApiCallError('engine_down', 'down');
    diskErr.reason = 'model_hub_engine_archive_download_failed';
    diskErr.downloadFailureCause = 'disk_full';
    const checkedKey = source({
      id: 'src_checked_disk_full',
      vendor: 'openai',
      display_name: 'OpenAI',
      masked_credential: 'sk-ok-…1234',
      models: [modelOf('gpt-5')],
    });
    serve({ runtime: diskFull, sources: [checkedKey] });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(diskErr);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(diskFull);

    const user = userEvent.setup();
    const view = renderScreen({ runtimeRead: readyRegion(diskFull) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('failed'));
    // Disk full keeps Continue stopped even with a checked key.
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true });

    // Pressing + still opens AddSourceDialog with the disk-full sentence on Subscription.
    await user.click(cardFor('anthropic'));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('There is not enough disk space for the download. It continues by itself once there is room.')).toBeTruthy();
    view.unmount();

    // Once space is freed and the server reports live download_progress beside the prior disk_full cause,
    // the card switches back to downloading progress, + works, and Continue unlocks for the checked key.
    const retryingWithProgress = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: { downloaded_bytes: 23_000_000, total_bytes: 54_000_000 },
      },
    });
    serve({ runtime: retryingWithProgress, sources: [checkedKey] });
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(retryingWithProgress);

    renderScreen({ runtimeRead: readyRegion(retryingWithProgress) });
    await settled();

    await waitFor(() => expect(gatewayCard().dataset.state).toBe('installing'));
    expect(within(gatewayCard()).getByText('Downloading what the models need… 23 of 54 MB')).toBeTruthy();
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: false });

    await user.click(cardFor('anthropic'));
    const resumedDialog = await screen.findByRole('dialog');
    expect(within(resumedDialog).getByText(/23 of 54/)).toBeTruthy();
  });

  it('still checks a saved API key on disk_full (401 -> rejected, good -> connected while Continue stays stopped)', async () => {
    const diskFull = runtimeOf('down', {
      status: {
        verified: false,
        health: 'down',
        error_reason: 'model_hub_engine_archive_download_failed',
        download_failure_cause: 'disk_full',
        download_progress: null,
      },
    });
    const diskErr = new ApiCallError('engine_down', 'down');
    diskErr.reason = 'model_hub_engine_archive_download_failed';
    diskErr.downloadFailureCause = 'disk_full';

    // 1. Saved key refused with 401 -> card shows rejected (not a green tick) after 1 check.
    const badKey = savedKey('src_bad_disk_full', 'openai');
    serve({
      runtime: diskFull,
      sources: [badKey],
      listing: { src_bad_disk_full: rejectedListing(401) },
    });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(diskErr);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(diskFull);

    const view = renderScreen({ runtimeRead: readyRegion(diskFull) });
    await settled();

    await waitFor(() => expect(cardFor('openai').dataset.check).toBe('rejected'));
    expect(vi.mocked(modelsApi.refreshSource)).toHaveBeenCalledTimes(1);
    expect(within(cardFor('openai')).getByText(/Key rejected \(401\)/)).toBeTruthy();
    expect(summary()?.dataset.tone).toBe('error');
    view.unmount();

    // 2. Saved key passes listing -> card shows Connected, while Continue stays disabled on disk_full.
    vi.clearAllMocks();
    const goodKey = savedKey('src_good_disk_full', 'openai');
    serve({
      runtime: diskFull,
      sources: [goodKey],
      listing: { src_good_disk_full: ['gpt-5'] },
    });
    vi.mocked(modelsApi.startRuntime).mockRejectedValueOnce(diskErr);
    vi.mocked(modelsApi.getRuntimeStatus).mockResolvedValue(diskFull);

    renderScreen({ runtimeRead: readyRegion(diskFull) });
    await settled();

    await waitFor(() => expect(cardFor('openai').dataset.check).toBe('connected'));
    expect(within(cardFor('openai')).getByText(/Connected/)).toBeTruthy();
    expect(lastAction()).toMatchObject({ labelKey: 'onboarding.providers.actionContinue', disabled: true });
  });
});
