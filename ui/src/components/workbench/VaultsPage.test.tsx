/* @vitest-environment jsdom */

import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { createMemoryRouter, MemoryRouter, RouterProvider, useLocation, useNavigate, useNavigationType } from 'react-router-dom';
import { createInstance } from 'i18next';
import { initReactI18next } from 'react-i18next';
import en from '../../i18n/en.json';
import zh from '../../i18n/zh.json';
import type { VaultGrant, VaultSecret } from '../../context/ApiContext';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { resetVaultSandboxClient } from '../../lib/vaultSandboxClient';
import { base64ToBytes, bytesToBase64, sealBlindBox, standardRevealBlindBoxContext } from '../../lib/vaultCrypto';
import type { StandardRevealContext } from '../../lib/vaultStandardRevealWire';
import { VAULT_SANDBOX_IFRAME_URL } from '../../lib/vaultSandboxManifest';
import { stubBlankPopup, stubReleaseFetch } from '../../lib/__fixtures__/vaultSandboxTransport';

import { InstanceAuthorizationContext, type InstanceAuthorizationValue } from '../../context/InstanceAuthorizationContext';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { capabilitiesFor, USE_WITHOUT_MANAGE_CAPABILITIES } from '../../lib/testing/instanceRoleCapabilities';
import { VaultsPage } from './VaultsPage';

type WorkbenchEventHandlers = {
  onVaultsUpdated?: (data: unknown) => void;
  onEventBridgeStatus?: (data: { connected: boolean }) => void;
};

const eventHandlers = vi.hoisted(() => [] as WorkbenchEventHandlers[]);
const api = vi.hoisted(() => ({
  deleteVaultSecret: vi.fn(),
  connectWorkbenchEvents: vi.fn(() => () => undefined),
  cleanupVaultStandardUpgradeWal: vi.fn(),
  createVaultRevealContext: vi.fn(),
  createVaultStandardRevealChallenge: vi.fn(),
  completeVaultStandardReveal: vi.fn(),
  generateVaultTotpCode: vi.fn(),
  getVaultAudit: vi.fn(),
  getAvaultAuthorization: vi.fn(),
  getVaultGrants: vi.fn(),
  getVaultRequests: vi.fn(),
  // A handed-off request's full read; left unanswered unless a test answers it.
  getVaultRequest: vi.fn(() => new Promise(() => {})),
  listVaultSecrets: vi.fn(),
  listDependencies: vi.fn(),
  listSkills: vi.fn(),
}));
const showToast = vi.hoisted(() => vi.fn());
const revealProtectedSecret = vi.hoisted(() => vi.fn());
const vaultHookState = vi.hoisted(() => ({ status: 'locked' as 'checking' | 'needs-setup' | 'locked' | 'unlocked' | 'error' }));
const standardRevealSandboxOverride = vi.hoisted(() => ({
  client: null as { authorizeStandardReveal: ReturnType<typeof vi.fn> } | null,
}));
const upgradeStandardSecret = vi.hoisted(() => vi.fn());
const stageStandardKeyUpgrade = vi.hoisted(() => vi.fn());
const verifyAndCommitStandardKeyUpgrade = vi.hoisted(() => vi.fn());
const cancelStandardKeyUpgrade = vi.hoisted(() => vi.fn());
const useVaultSandboxWarm = vi.hoisted(() => vi.fn((_enabled: boolean) => true));
const remoteOwner = {
  remote: true,
  instanceKind: 'organization' as const,
  instanceRole: 'owner' as const,
  capabilities: {
    ...OWNER_INSTANCE_CAPABILITIES,
    can_use_system: false,
  },
};

const editor: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: 'organization',
  instanceRole: 'member',
  capabilities: USE_WITHOUT_MANAGE_CAPABILITIES,
};

const member: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: 'organization',
  instanceRole: 'member',
  capabilities: capabilitiesFor('member'),
};

vi.mock('../../context/ApiContext', async (loadOriginal) => {
  const original = await loadOriginal<typeof import('../../context/ApiContext')>();
  return { ...original, useApi: () => api };
});

vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast }),
}));

vi.mock('../../lib/useProtectedVault', () => ({
  useProtectedVault: () => ({ revealProtectedSecret, status: vaultHookState.status, refresh: vi.fn(), hasPasskey: () => false }),
  applyPasskeyChangedState: vi.fn(),
  useVaultSandboxWarm,
  useVaultLock: () => ({ unlocked: false, remainingMs: 0, lockNow: vi.fn() }),
}));

vi.mock('../../lib/vaultSandboxClient', async (loadOriginal) => {
  const original = await loadOriginal<typeof import('../../lib/vaultSandboxClient')>();
  return {
    ...original,
    getVaultSandboxClient: (...args: Parameters<typeof original.getVaultSandboxClient>) =>
      standardRevealSandboxOverride.client
        ? Promise.resolve(standardRevealSandboxOverride.client as never)
        : original.getVaultSandboxClient(...args),
  };
});

vi.mock('../../lib/vaultStandardUpgrade', async (loadOriginal) => ({
  ...await loadOriginal<typeof import('../../lib/vaultStandardUpgrade')>(),
  upgradeStandardSecret: (...args: unknown[]) => upgradeStandardSecret(...args),
  stageStandardKeyUpgrade: (...args: unknown[]) => stageStandardKeyUpgrade(...args),
  verifyAndCommitStandardKeyUpgrade: (...args: unknown[]) => verifyAndCommitStandardKeyUpgrade(...args),
  cancelStandardKeyUpgrade: (...args: unknown[]) => cancelStandardKeyUpgrade(...args),
}));

const testI18n = createInstance();
void testI18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en }, zh: { translation: zh } }, initAsync: false });
vi.mock('react-i18next', async (loadOriginal) => ({
  ...await loadOriginal<typeof import('react-i18next')>(),
  useTranslation: () => ({ t: testI18n.t }),
}));

vi.mock('./CapabilityTabs', () => ({
  CapabilityTabs: () => <div data-testid="capability-tabs" />,
}));

vi.mock('./WorkbenchPageHeader', () => ({
  WorkbenchPageHeader: ({ title, actions }: { title: ReactNode; actions?: ReactNode }) => (
    <div>
      <h1>{title}</h1>
      <div>{actions}</div>
    </div>
  ),
}));

function LocationProbe() {
  const location = useLocation();
  const navigation = useNavigationType();
  const navigate = useNavigate();
  return <>
    <output data-testid="location">{location.search}</output>
    <output data-testid="navigation">{navigation}</output>
    <button onClick={() => navigate('/vaults?q=beta&tag=shared&sort=added')}>Follow saved view</button>
  </>;
}

function renderPage(context: InstanceAuthorizationValue = remoteOwner, entry = '/vaults', active = true) {
  return render(
    <InstanceAuthorizationContext.Provider value={context}>
      <MemoryRouter initialEntries={[entry]}>
        <RouteSurfaceActiveContext.Provider value={active}><VaultsPage /></RouteSurfaceActiveContext.Provider>
        <LocationProbe />
      </MemoryRouter>
    </InstanceAuthorizationContext.Provider>,
  );
}

beforeEach(async () => {
  await testI18n.changeLanguage('en');
  eventHandlers.length = 0;
  api.getAvaultAuthorization.mockResolvedValue({ ok: true, required: false, detected_at: null, attempt: null });
  api.connectWorkbenchEvents.mockImplementation((handlers: WorkbenchEventHandlers) => {
    eventHandlers.push(handlers);
    return () => {
      const at = eventHandlers.indexOf(handlers);
      if (at >= 0) eventHandlers.splice(at, 1);
    };
  });
  api.listDependencies.mockResolvedValue({ deps: [] });
  api.listSkills.mockResolvedValue({ ok: true, skills: [] });
  api.getVaultRequests.mockResolvedValue({ requests: [] });
  api.listVaultSecrets.mockResolvedValue({ secrets: [] });
  api.getVaultGrants.mockResolvedValue({ grants: [] });
  api.getVaultAudit.mockResolvedValue({
    events: [{ id: 'audit-1', event: 'grant_created', secret_name: 'alpha', ts: '2026-08-11T00:00:00Z' }],
  });
  api.generateVaultTotpCode.mockResolvedValue({ ok: true, code: '482910', period: 30, remaining_seconds: 22 });
});

afterEach(async () => {
  await testI18n.changeLanguage('en');
  vaultHookState.status = 'locked';
  standardRevealSandboxOverride.client = null;
  useVaultSandboxWarm.mockImplementation((_enabled: boolean) => true);
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('VaultsPage remote audit history', () => {
  it('keeps the History button reachable for a remote owner and loads audit rows', async () => {
    const user = userEvent.setup();

    renderPage();

    const history = await screen.findByRole('button', { name: 'History' });
    expect(screen.getAllByRole('button', { name: 'Add secret' }).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('button', { name: 'Import' })).toBeTruthy();

    await user.click(history);

    await waitFor(() => expect(api.getVaultAudit).toHaveBeenCalledWith({ limit: 50 }, { quiet: true }));
    expect(await screen.findByText('Recent activity')).toBeTruthy();
    expect(await screen.findByText('grant_created')).toBeTruthy();
    expect(await screen.findByText('alpha')).toBeTruthy();
  });

  it('marks a signature nobody could read, and no other row', async () => {
    const event = (id: string, delivery?: string | null) => ({ id, event: 'signed', secret_name: id, ts: '2027-01-01T00:00:00Z', delivery });
    api.getVaultAudit.mockResolvedValue({ events: [
      event('only-a-digest', JSON.stringify({ review_mode: 'digest_only' })),
      event('read', JSON.stringify({ review_mode: 'understood' })),
      event('a-standard-key', JSON.stringify({ scheme: 'ed25519' })),
      event('broken', '{'),
      event('none', null),
    ] });
    renderPage();
    await userEvent.setup().click(await screen.findByRole('button', { name: 'History' }));

    const mark = await screen.findByText(en.vaults.audit.digestOnly);
    expect(screen.getAllByText(en.vaults.audit.digestOnly)).toHaveLength(1);
    expect(mark.closest('li')?.textContent).toContain('only-a-digest');
  });

  it('keeps Add secret available to an Editor', async () => {
    renderPage(editor);

    expect((await screen.findAllByRole('button', { name: 'Add secret' })).length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText('Read-only')).toBeNull();
  });

  it('offers Authorize avault before a Vault call fails, and only to an instance manager', async () => {
    api.getAvaultAuthorization.mockResolvedValue({ ok: true, required: true, detected_at: '2026-10-26T09:00:00Z', attempt: null });

    renderPage(member);
    expect(await screen.findByRole('button', { name: 'Authorize avault' })).toBeTruthy();
    cleanup();

    renderPage(editor);
    expect(await screen.findByText(en.vaults.avaultAuthorization.askAdmin)).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Authorize avault' })).toBeNull();
  });
});

describe('PERMISSIONS-013 VaultsPage capability-gated management actions', () => {
  const protectedSecret: VaultSecret = {
    name: 'protected-secret', description: 'protected deployment', tags: [], kind: 'static', protection: 'protected',
    signer_kind: null, source: 'user', policy: {}, last_used_at: null, use_count: 0,
    created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-01T00:00:00Z',
  };
  const standardSecret: VaultSecret = {
    name: 'standard-secret', description: 'standard deployment', tags: [], kind: 'static', protection: 'standard',
    signer_kind: null, source: 'user', policy: {}, last_used_at: null, use_count: 0,
    created_at: '2026-10-02T00:00:00Z', updated_at: '2026-10-02T00:00:00Z',
  };
  const keypairSecret: VaultSecret = { ...protectedSecret, name: 'keypair-secret', kind: 'keypair' };
  const activeGrant: VaultGrant = {
    id: 'grant-1', source_selector: { env: ['PROD_KEY'] }, session_id: null, purpose: 'run', status: 'active',
    request_id: null, created_at: '2026-10-01T00:00:00Z', expires_at: '2026-12-31T00:00:00Z', revoked_at: null,
    member_snapshot: ['protected-secret'], member_count: 1, runtime_member_count: 1,
  };
  const cases = [
    {
      label: 'Editor', context: editor, canRevoke: true, hasSettings: false,
      protectedMenu: ['View secret'], standardMenu: null, keypairMenu: null,
    },
    {
      label: 'Member', context: member, canRevoke: true, hasSettings: true,
      protectedMenu: ['View secret', 'Edit key', 'Delete'],
      standardMenu: ['View or copy value', 'Edit key', 'Delete'],
      keypairMenu: ['Edit key', 'Delete'],
    },
  ] as const;

  const rowFor = (name: string) => {
    const row = screen.getByText(name, { exact: true }).closest('li');
    if (!row) throw new Error(`missing row for ${name}`);
    return row as HTMLElement;
  };

  it.each(cases)('$label sees only the Vault controls its capability tier permits', async ({ context, canRevoke, hasSettings, protectedMenu, standardMenu, keypairMenu }) => {
    const user = userEvent.setup();
    api.listVaultSecrets.mockResolvedValue({ secrets: [protectedSecret, standardSecret, keypairSecret] });
    api.getVaultGrants.mockResolvedValue({ grants: [activeGrant] });
    renderPage(context);

    expect(await screen.findByRole('button', { name: 'Add secret' })).toBeTruthy();
    expect(Boolean(screen.queryByRole('button', { name: 'Vault settings' }))).toBe(hasSettings);
    await screen.findByText('PROD_KEY');
    // _require_secret_names_access admits Editors before its management branch.
    expect(Boolean(screen.queryByRole('button', { name: 'Revoke' }))).toBe(canRevoke);

    const protectedRow = rowFor('protected-secret');
    const protectedTrigger = within(protectedRow).queryByRole('button', { name: 'More actions' });
    expect(protectedTrigger).toBeTruthy();
    await user.click(protectedTrigger!);
    expect(screen.getAllByRole('menuitem').map((item) => item.textContent?.trim())).toEqual(protectedMenu);
    await user.keyboard('{Escape}');

    for (const [name, expectedMenu] of [
      ['standard-secret', standardMenu],
      ['keypair-secret', keypairMenu],
    ] as const) {
      const trigger = within(rowFor(name)).queryByRole('button', { name: 'More actions' });
      if (expectedMenu === null) {
        expect(trigger).toBeNull();
      } else {
        expect(trigger).toBeTruthy();
        await user.click(trigger!);
        expect(screen.getAllByRole('menuitem').map((item) => item.textContent?.trim())).toEqual(expectedMenu);
        await user.keyboard('{Escape}');
      }
    }
  });

  it('keeps an Editor edit handoff in the list instead of opening a manager-only dialog', async () => {
    const editorSecret = { ...protectedSecret };
    api.listVaultSecrets.mockResolvedValue({ secrets: [editorSecret] });
    renderPage(editor, '/vaults?edit=protected-secret');
    await screen.findAllByText('protected-secret');

    // Wait for the handoff effect, not the initially absent dialog, before checking its result.
    await waitFor(() => expect(screen.getByTestId('location').textContent).not.toContain('edit='));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.getByRole('list', { name: 'Vaults' })).toBeTruthy();
  });

  it('keeps long secret names inside the delete confirmation and leaves actions reachable', async () => {
    const user = userEvent.setup();
    const longName = 'AVIBE_UI_REGRESSION_STANDARD_20260810_1234567890_abcdefghijklmnopqrstuvwxyz';
    api.listVaultSecrets.mockResolvedValue({ secrets: [{ ...protectedSecret, name: longName }] });
    renderPage(member);

    const row = (await screen.findByText(longName, { exact: true })).closest('li') as HTMLElement;
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    await user.click(screen.getByRole('menuitem', { name: 'Delete' }));

    const dialog = await screen.findByRole('dialog');
    const title = within(dialog).getByRole('heading', { name: `Delete "${longName}"?` });
    expect(dialog.className).toContain('min-w-0');
    expect(title.className).toContain('break-words');
    expect(title.className).toContain('[overflow-wrap:anywhere]');
    expect(within(dialog).getByRole('button', { name: /^Delete/ })).toBeTruthy();
    expect(within(dialog).getByRole('button', { name: 'Cancel' })).toBeTruthy();
  });
});

describe('VaultsPage list discovery', () => {
  const makeSecret = (name: string, overrides: Partial<VaultSecret> = {}): VaultSecret => ({
    name, description: `${name} deployment`, tags: [], kind: 'static', protection: 'standard',
    signer_kind: null, source: 'user', policy: {}, last_used_at: null, use_count: 0,
    created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z', ...overrides,
  });
  const inventory = [
    makeSecret('beta', { kind: 'keypair', protection: 'protected', tags: ['shared', 'prod', 'skill:sign'], last_used_at: '2026-10-13T11:00:00Z', created_at: '2026-05-01T00:00:00Z' }),
    makeSecret('zeta', { tags: ['shared', 'z-only', 'skill:release', 'third'], created_at: '2026-09-01T00:00:00Z', policy: { allowed_hosts: ['api.example.test'] } }),
    makeSecret('alpha', { description: 'Alpha 支付 [prod]', protection: 'protected', tags: ['shared', 'shared', 'prod', 'skill:release'], last_used_at: '2026-10-10T12:00:00Z', use_count: 7 }),
  ];
  const rows = () => within(screen.getByRole('list', { name: 'Vaults' })).getAllByRole('listitem');
  const names = () => rows().map((row) => row.querySelector('.font-mono')?.textContent);
  const params = () => new URLSearchParams(screen.getByTestId('location').textContent ?? '');
  const count = () => screen.getAllByRole('status').find((element) => element.tagName === 'SPAN')?.textContent;

  beforeEach(() => {
    api.listVaultSecrets.mockResolvedValue({ secrets: inventory });
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-10-13T12:00:00Z'));
  });

  // Existing tests cover audit and reveal, not any of the list's discovery controls.
  // These assert the page's actual rendered rows rather than duplicating the matcher.
  it('searches and highlights literal name/description terms, reports counts, and clears from keyboard and button', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('alpha');
    const search = screen.getByRole('textbox', { name: 'Search secrets' });
    expect(count()).toBe('3 secrets');
    await user.keyboard('/');
    expect(document.activeElement).toBe(search);
    await user.type(search, 'ALPHA 支付');
    expect(names()).toEqual(['alpha']);
    expect(count()).toBe('1 / 3 secrets');
    expect([...rows()[0].querySelectorAll('mark')].map((mark) => mark.textContent)).toEqual(['alpha', 'Alpha', '支付']);
    expect(rows()[0].textContent).toContain('used 7× · 3d ago');
    await user.keyboard('{Escape}');
    expect(count()).toBe('3 secrets');
    await user.paste('[prod]');
    expect(rows()[0].querySelector('mark')?.textContent).toBe('[prod]');
    await user.click(screen.getByRole('button', { name: 'Clear search' }));
    expect(params().has('q')).toBe(false);
    expect(names()).toEqual(['beta', 'alpha', 'zeta']);
  });

  // A Solana key is one identity. Its row must not borrow the EVM/Bitcoin rows or their notes, and
  // the list finds it by chain and by address, which the existing discovery tests never searched.
  it('lists a Solana key by its one address and finds it by chain or by address', async () => {
    const solana = 'FVen3X669xLzsi6N2V91DoiyzHzg1uAgqiT8jZ9nS96Z';
    api.listVaultSecrets.mockResolvedValue({
      secrets: [
        makeSecret('devnet', { kind: 'keypair', signer_kind: 'local', signing_curve: 'ed25519', signing_addresses: { solana } }),
        makeSecret('hot', {
          kind: 'keypair', signer_kind: 'local', signing_curve: 'secp256k1',
          signing_addresses: { eth: '0x7E5F4552091A69125d5DfCb7b8C2659029395Bdf', btc_taproot: 'bc1pmfr3p9j00pfxjh0zmgp99y8zftmd3s5pmedqhyptwy6lm87hf5sspknck9' },
        }),
      ],
    });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('devnet');
    const row = rows()[0];
    expect(within(row).getByText(solana)).toBeTruthy();
    expect(within(row).getAllByRole('button', { name: /^Copy .* address$/ })).toHaveLength(1);
    expect(within(row).queryByRole('note')).toBeNull();
    // A standard Bitcoin key carries no signing-scheme note: that was developer detail (product, 2026-11-12).
    expect(within(rows()[1]).queryByRole('note')).toBeNull();

    const search = screen.getByRole('textbox', { name: 'Search secrets' });
    await user.type(search, 'solana');
    expect(names()).toEqual(['devnet']);
    await user.clear(search);
    await user.type(search, 'fven3x669xlzsi6n2v91');
    expect(names()).toEqual(['devnet']);
  });

  it('pluralizes the unfiltered singular count in English', async () => {
    api.listVaultSecrets.mockResolvedValue({ secrets: [inventory[0]] });
    renderPage();
    await screen.findByText('beta');
    expect(count()).toBe('1 secret');
  });

  it('renders unit-bearing counts in Chinese for both unfiltered and filtered states', async () => {
    await testI18n.changeLanguage('zh');
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('alpha');
    expect(count()).toBe('3 个密钥');
    await user.type(screen.getByRole('textbox', { name: '搜索密钥' }), 'alpha');
    expect(count()).toBe('1 / 3 个密钥');
  });
  it('leaves slash in editable controls and does not steal focus from a hidden route', async () => {
    const user = userEvent.setup();
    const view = renderPage();
    await screen.findByText('alpha');
    await user.click(screen.getByRole('button', { name: 'Tags' }));
    const tagSearch = screen.getByRole('textbox', { name: 'Search tags' });
    await user.type(tagSearch, '/');
    expect(document.activeElement).toBe(tagSearch);
    expect((tagSearch as HTMLInputElement).value).toBe('/');
    view.unmount();
    renderPage(remoteOwner, '/vaults', false);
    await screen.findByText('alpha');
    await user.keyboard('/');
    expect(document.activeElement).not.toBe(screen.getByRole('textbox', { name: 'Search secrets' }));
  });

  it('groups and sorts dropdown inventory counts, searches tags, and intersects multi-selection without closing', async () => {
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('alpha');
    await user.click(screen.getByRole('button', { name: 'Tags' }));
    expect(screen.getAllByRole('checkbox').map((item) => item.textContent)).toEqual(['release2', 'sign1', 'shared3', 'prod2', 'third1', 'z-only1']);
    await user.click(screen.getByRole('checkbox', { name: 'release · 2' }));
    await user.click(screen.getByRole('checkbox', { name: 'prod · 2' }));
    expect(names()).toEqual(['alpha']);
    expect(screen.getByRole('checkbox', { name: 'release · 2' }).getAttribute('aria-checked')).toBe('true');
    expect(count()).toBe('1 / 3 secrets');
    const tagSearch = screen.getByRole('textbox', { name: 'Search tags' });
    await user.type(tagSearch, 'SHAR');
    expect(screen.getAllByRole('checkbox').map((item) => item.textContent)).toEqual(['shared3']);
    await user.clear(tagSearch);
    await user.type(tagSearch, 'no-such-tag');
    expect(screen.getByText('No matching tags')).toBeTruthy();
    await user.keyboard('{Escape}');
    expect(screen.getByRole('button', { name: 'Tags (2)' })).toBeTruthy();
    await user.click(screen.getByRole('button', { name: 'Remove filter: prod' }));
    expect(names()).toEqual(['alpha', 'zeta']);
    await user.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(count()).toBe('3 secrets');
  });

  it.each(['hover', 'click', 'focus'] as const)('caps inline tags at two with skills first and reveals actionable overflow on %s', async (method) => {
    api.listVaultSecrets.mockResolvedValue({ secrets: [inventory[1]] });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('zeta');
    const row = rows()[0];
    expect(within(row).getAllByRole('button').map((button) => button.textContent)).toEqual(['release', 'shared', '+2', '']);
    expect(screen.queryByRole('button', { name: 'z-only' })).toBeNull();
    const more = within(row).getByRole('button', { name: 'Show 2 more tags' });
    if (method === 'hover') await user.hover(more);
    if (method === 'click') await user.click(more);
    if (method === 'focus') {
      act(() => more.focus());
      await user.keyboard('{Tab}');
      expect(document.activeElement).toBe(screen.getByRole('button', { name: 'z-only' }));
    }
    await user.click(screen.getByRole('button', { name: 'z-only' }));
    expect(params().getAll('tag')).toEqual(['z-only']);
    await user.keyboard('{Escape}');
    expect(document.activeElement).toBe(more);
    expect(screen.queryByRole('button', { name: 'z-only' })).toBeNull();
    await user.click(within(row).getByRole('button', { name: 'release' }));
    expect(params().getAll('skill')).toEqual(['release']);
    expect(count()).toBe('1 / 1 secrets');
  });

  it('shows a seed-phrase wallet by its accounts, and keeps one whose address check failed blocked until it is deleted', async () => {
    const accounts = [0, 1].map((n) => ({
      account: n, name: n ? 'Trading' : null, eth: `0xE${n}`, btc_taproot: `bc1pB${n}`, solana: `S${n}`,
      paths: { evm: '', bitcoin: '', solana: '' }, always_ask: false, last_signer: null,
    }));
    api.listVaultSecrets.mockResolvedValue({ secrets: [makeSecret('AGENT_WALLET', { kind: 'keypair', signer_kind: 'hd-seed', accounts, account_limit: 20 })] });
    renderPage();
    await screen.findByText('AGENT_WALLET');
    expect(screen.getByText('Trading')).toBeTruthy();
    expect(screen.getByRole('button', { name: en.vaults.hd.wallet.open })).toBeTruthy();
    cleanup();
    localStorage.setItem('avibe.vault.hdAddressCheckFailed', JSON.stringify(['AGENT_WALLET']));
    renderPage();
    await screen.findByText('AGENT_WALLET');
    expect(screen.getByText(en.vaults.hd.blocked)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.hd.wallet.open })).toBeNull();
    expect(screen.queryByText('Trading')).toBeNull();
    // A refused delete keeps it blocked.
    api.deleteVaultSecret.mockResolvedValueOnce({ ok: false, message: 'nope' });
    // The keypair delete confirm holds for 5 s; run that countdown on fake timers.
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fireEvent.click(screen.getByRole('button', { name: en.vaults.rowActions }));
    fireEvent.click(await screen.findByRole('menuitem', { name: en.vaults.delete }));
    const dialog = await screen.findByRole('dialog');
    await act(async () => { vi.advanceTimersByTime(5000); });
    vi.useRealTimers();
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: /^Delete/ })); });
    expect(api.deleteVaultSecret).toHaveBeenCalledWith('AGENT_WALLET');
    expect(JSON.parse(localStorage.getItem('avibe.vault.hdAddressCheckFailed') ?? '[]').map((b: { name: string }) => b.name)).toEqual(['AGENT_WALLET']);
    localStorage.clear();
  });

  it('composes quick filters and sorting, most recent activity first by default, dates relative even beyond a week', async () => {
    api.listVaultSecrets.mockResolvedValue({ secrets: [...inventory, makeSecret('aardvark', { last_used_at: '2026-09-30T12:00:00Z' })] });
    const user = userEvent.setup();
    renderPage();
    await screen.findByText('alpha');
    // Last activity: last used, or added when never used (zeta, added 2026-09-01, after
    // a secret last used before that would be).
    expect(names()).toEqual(['beta', 'alpha', 'aardvark', 'zeta']);
    expect(rows()[2].textContent).toContain('13d ago');
    const sort = screen.getByRole('combobox', { name: 'Sort' }) as HTMLSelectElement;
    expect(sort.value).toBe('recent');
    await user.selectOptions(sort, 'name');
    expect(names()).toEqual(['aardvark', 'alpha', 'beta', 'zeta']);
    expect(params().get('sort')).toBe('name');
    await user.selectOptions(sort, 'recent');
    expect(params().get('sort')).toBeNull();
    expect(names()).toEqual(['beta', 'alpha', 'aardvark', 'zeta']);
    await user.selectOptions(sort, 'added');
    expect(names()).toEqual(['zeta', 'beta', 'aardvark', 'alpha']);
    await user.click(screen.getByRole('radio', { name: 'Protected' }));
    expect(names()).toEqual(['beta', 'alpha']);
    await user.click(screen.getByRole('radio', { name: 'Signing keys' }));
    expect(names()).toEqual(['beta']);
    await user.click(screen.getByRole('radio', { name: 'Never used' }));
    expect(names()).toEqual(['zeta']);
    expect(count()).toBe('1 / 4 secrets');
    await user.click(screen.getByRole('radio', { name: 'All', exact: true }));
    expect(count()).toBe('4 secrets');
  });

  // With SSE connected there is no fallback polling, and an inventory without
  // grants has no countdown. Relative labels still need to advance: the earlier
  // static-label tests could not detect coupling the clock to grant lifetime.
  it('advances last-use labels with a connected bridge and no grants, without refetching', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    try {
      api.listVaultSecrets.mockResolvedValue({ secrets: [makeSecret('alpha', { last_used_at: '2026-10-13T11:55:00Z' })] });
      renderPage();
      await screen.findByText('alpha');
      await act(async () => {
        for (const handler of eventHandlers) handler.onEventBridgeStatus?.({ connected: true });
      });
      expect(rows()[0].textContent).toContain('5m ago');
      const fetches = api.listVaultSecrets.mock.calls.length;
      vi.mocked(Date.now).mockReturnValue(Date.parse('2026-10-13T12:01:00Z'));
      act(() => vi.advanceTimersByTime(60_000));
      expect(rows()[0].textContent).toContain('6m ago');
      expect(api.listVaultSecrets).toHaveBeenCalledTimes(fetches);
    } finally {
      cleanup();
      vi.useRealTimers();
    }
  });

  it('round-trips repeatable URL filters with replace, preserving pending handoff and unrelated parameters', async () => {
    const user = userEvent.setup();
    const entry = '/vaults?q=ALPHA&tag=shared&tag=prod&skill=release&filter=protected&sort=added&request_id=waiting&protection=protected&other=keep';
    const view = renderPage(remoteOwner, entry);
    await screen.findByText('alpha');
    expect(names()).toEqual(['alpha']);
    expect((screen.getByRole('textbox', { name: 'Search secrets' }) as HTMLInputElement).value).toBe('ALPHA');
    expect((screen.getByRole('combobox', { name: 'Sort' }) as HTMLSelectElement).value).toBe('added');
    await user.click(screen.getByRole('button', { name: 'Remove filter: prod' }));
    expect(params().getAll('tag')).toEqual(['shared']);
    expect(params().get('request_id')).toBe('waiting');
    expect(screen.getByTestId('navigation').textContent).toBe('REPLACE');
    const saved = `/vaults${screen.getByTestId('location').textContent}`;
    view.unmount();
    renderPage(remoteOwner, saved);
    await screen.findByText('alpha');
    expect(names()).toEqual(['alpha']);
    await user.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(Object.fromEntries(params())).toEqual({ sort: 'added', request_id: 'waiting', protection: 'protected', other: 'keep' });
    await user.click(screen.getByRole('button', { name: 'Follow saved view' }));
    expect(names()).toEqual(['beta']);
    expect((screen.getByRole('textbox', { name: 'Search secrets' }) as HTMLInputElement).value).toBe('beta');
  });

  it('consumes a reveal handoff without dropping the saved view', async () => {
    api.createVaultRevealContext.mockResolvedValue({ ok: true, context: {} });
    renderPage(remoteOwner, '/vaults?q=alpha&tag=shared&skill=release&filter=protected&sort=recent&reveal=alpha&other=keep');
    await screen.findByRole('menuitem', { name: 'View secret' });
    await waitFor(() => expect(Object.fromEntries(params())).toEqual({ q: 'alpha', tag: 'shared', skill: 'release', filter: 'protected', sort: 'recent', other: 'keep' }));
    expect(names()).toEqual(['alpha']);
  });

  it('opens a reveal target hidden by saved filters, clearing those filters but keeping sort', async () => {
    api.createVaultRevealContext.mockResolvedValue({ ok: true, context: {} });
    renderPage(remoteOwner, '/vaults?q=zeta&tag=z-only&skill=missing&filter=unused&sort=added&reveal=alpha&other=keep');
    await screen.findByRole('menuitem', { name: 'View secret' });
    await waitFor(() => expect(Object.fromEntries(params())).toEqual({ sort: 'added', other: 'keep' }));
    expect(names()).toEqual(['zeta', 'beta', 'alpha']);
  });

  it('distinguishes no matches from empty inventory and resets search/filters but not sorting', async () => {
    const user = userEvent.setup();
    const view = renderPage(remoteOwner, '/vaults?q=not-found&tag=shared&filter=protected&sort=added');
    await screen.findByText('No matching secrets');
    expect(count()).toBe('0 / 3 secrets');
    await user.click(screen.getByRole('button', { name: 'Clear search and filters' }));
    expect(names()).toEqual(['zeta', 'beta', 'alpha']);
    expect(Object.fromEntries(params())).toEqual({ sort: 'added' });
    view.unmount();
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });
    renderPage();
    await screen.findByText(en.vaults.envImport.emptyTitle);
    expect(screen.getByRole('button', { name: en.vaults.envImport.emptyImportCta })).toBeTruthy();
    expect(screen.queryByText('No matching secrets')).toBeNull();
  });

  it('never calls a list empty that could not be read, and shows no exception', async () => {
    const user = userEvent.setup();
    const broken = new Error("'utf-8' codec can't encode characters in position 76584-76585: surrogates not allowed");
    let answer: (error: Error) => void = () => {};
    api.listVaultSecrets.mockImplementation(() => new Promise((_resolve, reject) => { answer = reject; }));
    renderPage();
    // Not for a moment before the answer either.
    expect(screen.getByText(en.vaults.loading)).toBeTruthy();
    expect(count()).toBe('');
    await act(async () => answer(broken));

    expect(screen.getByRole('alert').textContent).toContain(en.waits.loadErrorInitial);
    expect(screen.queryByText(en.vaults.envImport.emptyTitle)).toBeNull();
    expect(screen.queryByText(/codec/)).toBeNull();
    expect(count()).toBe('');

    api.listVaultSecrets.mockResolvedValue({ secrets: inventory });
    await user.click(screen.getByRole('button', { name: en.common.retry }));
    await waitFor(() => expect(names()).toHaveLength(3));
    expect(screen.queryByRole('alert')).toBeNull();

    // A later read fails: what was read stays, with a word that it is older.
    api.listVaultSecrets.mockRejectedValue(broken);
    await user.click(screen.getByRole('button', { name: en.vaults.refresh }));
    expect((await screen.findByRole('alert')).textContent).toContain(en.waits.loadError);
    expect(names()).toHaveLength(3);
  });

  it('says that the history could not be read, not that there is none', async () => {
    const user = userEvent.setup();
    api.getVaultAudit.mockRejectedValue(new Error('surrogates not allowed'));
    renderPage();
    await user.click(await screen.findByRole('button', { name: en.vaults.history }));
    expect((await screen.findByRole('alert')).textContent).toContain(en.waits.loadErrorInitial);
    expect(screen.queryByText(en.vaults.audit.empty)).toBeNull();
    api.getVaultAudit.mockResolvedValue({ events: [] });
    await user.click(screen.getByRole('button', { name: en.common.retry }));
    expect(await screen.findByText(en.vaults.audit.empty)).toBeTruthy();
  });

  // WebKit/iOS Pinyin IME composition: React Router v7 runs setSearchParams inside
  // React.startTransition, so wiring <Input value={searchParams.get('q')} /> directly
  // causes React's restoreStateOfTarget to overwrite input.value back to the stale URL
  // param synchronously after each input event, then rewrite it when the transition
  // commits — corrupting marked text on iOS WebKit and churning history.replaceState.
  it('preserves IME composition without overwriting input.value, syncs q after settle, and restores on Back/Forward', async () => {
    const router = createMemoryRouter(
      [
        {
          path: '/vaults',
          element: (
            <InstanceAuthorizationContext.Provider value={remoteOwner}>
              <RouteSurfaceActiveContext.Provider value={true}>
                <VaultsPage />
              </RouteSurfaceActiveContext.Provider>
              <LocationProbe />
            </InstanceAuthorizationContext.Provider>
          ),
        },
      ],
      { initialEntries: ['/vaults'] },
    );
    render(<RouterProvider router={router} />);
    await screen.findByText('alpha');

    const search = screen.getByRole('textbox', { name: 'Search secrets' }) as HTMLInputElement;
    // "/" shortcut focuses the search box.
    fireEvent.keyDown(window, { key: '/' });
    expect(document.activeElement).toBe(search);

    const nativeValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!;
    const programmaticWrites: Array<{ prev: string; next: string }> = [];
    Object.defineProperty(search, 'value', {
      configurable: true,
      get() {
        return nativeValue.get!.call(this);
      },
      set(next: string) {
        programmaticWrites.push({ prev: nativeValue.get!.call(this), next });
        nativeValue.set!.call(this, next);
      },
    });
    const browserSetValue = (next: string) => {
      nativeValue.set!.call(search, next);
    };

    // Start IME composition and type intermediate pinyin letters.
    fireEvent(search, new CompositionEvent('compositionstart', { bubbles: true, data: '' }));
    for (const partial of ['z', 'zh', 'zhi']) {
      browserSetValue(partial);
      fireEvent(search, new CompositionEvent('compositionupdate', { bubbles: true, data: partial }));
      fireEvent(search, new InputEvent('input', { bubbles: true, data: partial, inputType: 'insertCompositionText', isComposing: true }));
      expect(programmaticWrites).toEqual([]);
      expect(nativeValue.get!.call(search)).toBe(partial);
      expect(params().get('q')).toBeNull();
    }
    // Escape while composing belongs to the IME, not the search box clear shortcut.
    fireEvent.keyDown(search, { key: 'Escape', isComposing: true });
    expect(nativeValue.get!.call(search)).toBe('zhi');

    // WebKit commit sequence: compositionupdate + input, then compositionend (no trailing input).
    browserSetValue('支付');
    fireEvent(search, new CompositionEvent('compositionupdate', { bubbles: true, data: '支付' }));
    fireEvent(search, new InputEvent('input', { bubbles: true, data: '支付', inputType: 'insertCompositionText', isComposing: true }));
    fireEvent(search, new CompositionEvent('compositionend', { bubbles: true, data: '支付' }));

    expect(nativeValue.get!.call(search)).toBe('支付');
    expect(names()).toEqual(['alpha']);
    await waitFor(() => expect(params().get('q')).toBe('支付'));
    expect(programmaticWrites).toEqual([]);

    // Restore original descriptor before external navigation checks.
    delete (search as { value?: string }).value;

    // External navigation (push a saved view, then browser Back) restores the input and list.
    await act(async () => {
      await router.navigate('/vaults?q=beta');
    });
    await waitFor(() => expect(search.value).toBe('beta'));
    expect(names()).toEqual(['beta']);

    await act(async () => {
      await router.navigate(-1);
    });
    await waitFor(() => expect(search.value).toBe('支付'));
    expect(names()).toEqual(['alpha']);
  });
});

// PERMISSIONS-016 — `vaults.updated` is admitted at the Editor tier that owns
// the endpoint it announces, and below runtime management the controller reduces
// the frame to its type alone. The pending-requests list is the consumer that
// has to wake on it, so it is driven here through the real page rather than
// asserted on the stream stub.
describe('PERMISSIONS-016 VaultsPage wakes an Editor on the bare vaults.updated frame', () => {
  it('refetches pending requests from the signal alone', async () => {
    renderPage(editor);
    await waitFor(() => expect(api.getVaultRequests).toHaveBeenCalled());
    const before = api.getVaultRequests.mock.calls.length;

    await act(async () => {
      for (const handler of [...eventHandlers]) handler.onVaultsUpdated?.({});
    });

    await waitFor(() => expect(api.getVaultRequests.mock.calls.length).toBeGreaterThan(before));
    // The frame carried no secret name; the refetch still asks for this Editor's
    // own pending scope.
    const [query] = api.getVaultRequests.mock.calls.at(-1) ?? [];
    expect(query).toMatchObject({ status: 'pending' });
  });
});

// A popup must be reserved synchronously to retain the click's user activation. The page prepares
// its daemon-signed context and sandbox client before that click; fresh popup integrity verification
// still runs after it, before protected navigation. Physical iOS/PWA suspension is a separate release
// check. A failed menu fetch is not kept, and an open menu refreshes a stale signed context.
describe('VaultsPage protected reveal', () => {
  const protectedSecret = (name: string) => ({
    name,
    tags: [],
    kind: 'static',
    protection: 'protected',
    signer_kind: null,
    source: 'user',
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-08-11T00:00:00Z',
    updated_at: '2026-08-11T00:00:00Z',
  });
  const envelope = { ciphertext: 'c', nonce: 'n', wrap_meta: 'w' };

  beforeEach(() => {
    // Only the menu's refresh interval is faked, so promises and Testing Library keep real timers.
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    stubReleaseFetch();
    api.listVaultSecrets.mockResolvedValue({ secrets: [protectedSecret('alpha')] });
    revealProtectedSecret.mockResolvedValue(undefined);
  });

  afterEach(() => {
    resetVaultSandboxClient();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  const showValue = () => screen.getByRole('menuitem', { name: 'View secret' }) as HTMLButtonElement;

  const openMenu = async (index = 0) => {
    const user = userEvent.setup();
    if (index === 0) renderPage();
    const [button] = (await screen.findAllByRole('button', { name: 'More actions' })).slice(index);
    await user.click(button);
  };

  it('shows the unsupported-entry notice before preparing reveal and keeps metadata edit available', async () => {
    vi.stubGlobal('location', new URL('http://192.0.2.1:5123'));
    vi.stubGlobal('isSecureContext', false);
    const open = vi.spyOn(window, 'open');
    await openMenu();
    expect(screen.getByText(en.vaults.entry.addressTitle)).toBeTruthy();
    expect(showValue().disabled).toBe(true);
    expect(showValue().querySelector('.animate-spin')).toBeNull();
    expect((screen.getByRole('menuitem', { name: en.vaults.editSecret }) as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(showValue());
    expect(api.createVaultRevealContext).not.toHaveBeenCalled();
    expect(useVaultSandboxWarm).not.toHaveBeenCalledWith(true);
    expect(revealProtectedSecret).not.toHaveBeenCalled();
    expect(open).not.toHaveBeenCalled();
    expect(fetch).not.toHaveBeenCalled();
  });

  it('catches and localizes a synchronous defensive preopen rejection', async () => {
    api.createVaultRevealContext.mockResolvedValue({ ok: true, context: {}, envelope });
    await openMenu();
    await vi.waitFor(() => expect(showValue().disabled).toBe(false));
    // Change only the browser capability after rendering; the real shared guard
    // throws before the API claim. A throw outside reveal's try used to escape.
    vi.stubGlobal('isSecureContext', false);
    const open = vi.spyOn(window, 'open');
    fireEvent.click(showValue());
    await vi.waitFor(() => expect(showToast).toHaveBeenCalledWith(en.errors.sandbox_browser_unavailable, 'warning'));
    expect(revealProtectedSecret).not.toHaveBeenCalled();
    expect(open).not.toHaveBeenCalled();
  });

  const clickShowValue = async () => {
    // Keep the public hook operation pending while the REAL opener verifies source-fixture bytes.
    // Settling it immediately would close the handle before asynchronous verification can finish.
    let finish!: () => void;
    revealProtectedSecret.mockImplementationOnce(() => new Promise<void>((resolve) => { finish = resolve; }));
    const popup = stubBlankPopup();
    const open = vi.mocked(window.open);
    await vi.waitFor(() => expect(showValue().disabled).toBe(false));
    fireEvent.click(showValue());
    // Asserted synchronously after the click dispatch, before any awaited work can run.
    expect(open).toHaveBeenCalledExactlyOnceWith('about:blank', '_blank', expect.stringMatching(/^popup,width=520,height=760,left=\d+,top=\d+$/));
    expect(popup.location.replace).not.toHaveBeenCalled();
    await vi.waitFor(() => expect(popup.location.replace).toHaveBeenCalledOnce());
    const opened = new URL(String(popup.location.replace.mock.calls[0][0]));
    expect(`${opened.origin}${opened.pathname}`).toBe(VAULT_SANDBOX_IFRAME_URL);
    expect(opened.search).toBe('');
    const params = new URLSearchParams(opened.hash.slice(1));
    expect(params.get('mode')).toBe('authorize');
    expect(params.get('id')).toMatch(/^[a-f0-9]{32}$/);
    await vi.waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(revealProtectedSecret.mock.calls[0][2]).toBe(params.get('id'));
    finish();
    await vi.waitFor(() => expect(popup.close).toHaveBeenCalledOnce());
    expect(popup.closed).toBe(true);
    return { open };
  };

  it.each([
    { menuFetch: 'succeeded', menuReply: { ok: true, context: { secret_name: 'alpha', menu: true } }, fetches: 1, revealed: { secret_name: 'alpha', menu: true } },
    { menuFetch: 'failed', menuReply: { ok: false, code: 'vault_error', message: 'transient' }, fetches: 2, revealed: { secret_name: 'alpha' } },
  ])('opens the sandbox authorization window inside the click and hands it a good context when the menu fetch $menuFetch', async ({ menuReply, fetches, revealed }) => {
    api.createVaultRevealContext
      .mockResolvedValueOnce({ ...menuReply, envelope })
      .mockResolvedValue({ ok: true, context: { secret_name: 'alpha' }, envelope });

    await openMenu();
    await clickShowValue();

    expect(revealProtectedSecret.mock.calls[0][0][0].context).toEqual(revealed);
    expect(api.createVaultRevealContext).toHaveBeenCalledTimes(fetches);
  });

  it('keeps the fields warning visible, and offers one View secret entry with no field picker or copy entry', async () => {
    api.listVaultSecrets.mockResolvedValue({
      secrets: [{ ...protectedSecret('alpha'), default_field: 'password', fields: ['password', 'username'], fields_state: 'corrupt' }],
    });
    renderPage();
    expect(await screen.findByText(/password/)).toBeTruthy();
    expect(screen.getByRole('alert')).toBeTruthy();
    await openMenu();
    expect(within(screen.getByRole('menu')).queryByRole('combobox')).toBeNull();
    expect(screen.getByRole('menuitem', { name: 'View secret' })).toBeTruthy();
    expect(screen.queryByRole('menuitem', { name: /Copy/ })).toBeNull();
  });

  it('shows the whole secret: one context per field, every field sent in order under its record name', async () => {
    api.listVaultSecrets.mockResolvedValue({
      secrets: [{ ...protectedSecret('alpha'), default_field: 'password', fields: ['password', 'username', 'totp'] }],
    });
    api.createVaultRevealContext.mockImplementation(async (_name, payload) => ({ ok: true, context: { field: payload.field }, envelope }));
    await openMenu();
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledTimes(3));
    for (const field of ['password', 'username', 'totp']) {
      expect(api.createVaultRevealContext).toHaveBeenCalledWith('alpha', { session_label: 'Vaults', field });
    }
    await clickShowValue();
    const [items, defaultFieldLabel] = revealProtectedSecret.mock.calls[0];
    expect(items.map((item: { material: { name: string } }) => item.material.name)).toEqual(['alpha', 'alpha.username', 'alpha.totp']);
    expect(items.map((item: { context: unknown }) => item.context)).toEqual([{ field: 'password' }, { field: 'username' }, { field: 'totp' }]);
    expect(defaultFieldLabel).toBe('password');
  });

  it('does not open the window on a field whose context failed: it says so and shows nothing', async () => {
    api.listVaultSecrets.mockResolvedValue({
      secrets: [{ ...protectedSecret('alpha'), default_field: 'password', fields: ['password', 'username'] }],
    });
    api.createVaultRevealContext.mockImplementation(async (_name, payload) => (
      payload.field === 'username' ? { ok: false, code: 'vault_error', message: 'boom' } : { ok: true, context: { field: payload.field }, envelope }
    ));
    await openMenu();
    await vi.waitFor(() => expect(showValue().disabled).toBe(false));
    const popup = stubBlankPopup();
    fireEvent.click(showValue());
    await vi.waitFor(() => expect(showToast).toHaveBeenCalled());
    expect(revealProtectedSecret).not.toHaveBeenCalled();
    // The window the click reserved is closed again, empty.
    await vi.waitFor(() => expect(popup.close).toHaveBeenCalledOnce());
  });

  it('a link naming one field (older handoff) opens View secret for the whole secret', async () => {
    api.listVaultSecrets.mockResolvedValue({
      secrets: [{ ...protectedSecret('alpha'), default_field: 'password', fields: ['password'] }],
    });
    api.createVaultRevealContext.mockResolvedValue({ ok: true, context: {}, envelope });
    renderPage(remoteOwner, '/vaults?reveal=alpha&field=username&sort=recent');
    expect(await screen.findByRole('menuitem', { name: 'View secret' })).toBeTruthy();
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledWith('alpha', { session_label: 'Vaults', field: 'password' }));
    expect(revealProtectedSecret).not.toHaveBeenCalled();
    await waitFor(() => expect(screen.getByTestId('location').textContent).toContain('sort=recent'));
  });
  it('keeps Show value waiting while the context or the sandbox client are not ready', async () => {
    let answer: () => void = () => undefined;
    api.createVaultRevealContext.mockImplementation(
      () => new Promise((resolve) => (answer = () => resolve({ ok: true, context: { secret_name: 'alpha' }, envelope }))),
    );
    useVaultSandboxWarm.mockImplementation((enabled: boolean) => !enabled);

    await openMenu();
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledOnce());
    expect(showValue().disabled).toBe(true);
    answer();
    await vi.waitFor(() => expect(useVaultSandboxWarm).toHaveBeenLastCalledWith(true));
    expect(showValue().disabled).toBe(true);

    useVaultSandboxWarm.mockImplementation(() => true);
    await clickShowValue();
    expect(api.createVaultRevealContext).toHaveBeenCalledOnce();
  });

  it('prepares a second secret without waiting on the first one', async () => {
    api.listVaultSecrets.mockResolvedValue({ secrets: [protectedSecret('alpha'), protectedSecret('beta')] });
    api.createVaultRevealContext.mockImplementation((name: string) =>
      name === 'alpha' ? new Promise(() => undefined) : Promise.resolve({ ok: true, context: { secret_name: name }, envelope }),
    );

    await openMenu();
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledWith('alpha', expect.anything()));
    fireEvent.keyDown(document, { key: 'Escape' });
    await openMenu(1);
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledWith('beta', expect.anything()));
    await clickShowValue();

    expect(revealProtectedSecret.mock.calls[0][0][0].context).toEqual({ secret_name: 'beta' });
  });

  it('refreshes the context while the menu stays open, so the click fetches nothing', async () => {
    let fetched = 0;
    api.createVaultRevealContext.mockImplementation(async () => ({ ok: true, context: { fetch: ++fetched }, envelope }));
    const opened = Date.now();
    const now = vi.spyOn(Date, 'now');

    await openMenu();
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledOnce());
    now.mockReturnValue(opened + 20_000);
    vi.advanceTimersByTime(20_000);
    await vi.waitFor(() => expect(api.createVaultRevealContext).toHaveBeenCalledTimes(2));
    now.mockReturnValue(opened + 35_000);
    const { open } = await clickShowValue();

    expect(revealProtectedSecret.mock.calls[0][0][0].context).toEqual({ fetch: 2 });
    expect(api.createVaultRevealContext).toHaveBeenCalledTimes(2);
    for (const order of api.createVaultRevealContext.mock.invocationCallOrder) {
      expect(order).toBeLessThan(open.mock.invocationCallOrder[0]);
    }
  });
});

describe('VaultsPage temporary secrets', () => {
  const tempSecret = (name: string, expiresAt: string): VaultSecret => ({
    name,
    tags: [],
    kind: 'static',
    protection: 'standard',
    signer_kind: null,
    source: 'user',
    description: 'one-off deploy token',
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-12-07T00:00:00Z',
    updated_at: '2026-12-07T00:00:00Z',
    temporary: true,
    expires_at: expiresAt,
  });

  const ordinarySecret = (name: string): VaultSecret => ({
    name,
    tags: [],
    kind: 'static',
    protection: 'standard',
    signer_kind: null,
    source: 'user',
    description: 'permanent key',
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-12-06T00:00:00Z',
    updated_at: '2026-12-06T00:00:00Z',
  });

  it('shows Temporary badge, live countdown, delete-only row menu, and disappears silently at expiry with a deadline refetch', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] });
    const start = Date.parse('2026-12-07T18:00:00Z');
    vi.setSystemTime(start);
    const expiresAt = new Date(start + 3_000).toISOString();
    try {
      api.listVaultSecrets.mockImplementation(async () => ({
        secrets: Date.now() >= Date.parse(expiresAt)
          ? [ordinarySecret('OPENAI_API_KEY')]
          : [tempSecret('STAGING_TOKEN', expiresAt), ordinarySecret('OPENAI_API_KEY')],
      }));

      renderPage(remoteOwner);
      await act(async () => { await Promise.resolve(); });
      const row = screen.getByText('STAGING_TOKEN').closest('li')!;
      expect(within(row).getByText('Temporary')).toBeTruthy();
      expect(within(row).getByText('00:03')).toBeTruthy();
      expect(within(row).queryByText('Standard')).toBeNull();
      expect(within(row).queryByText('Protected')).toBeNull();

      // Row menu offers ONLY Delete now (no Edit secret, no View secret).
      fireEvent.click(within(row).getByRole('button', { name: 'More actions' }));
      expect(screen.getByRole('menuitem', { name: 'Delete now' })).toBeTruthy();
      expect(screen.queryByRole('menuitem', { name: 'Edit secret' })).toBeNull();
      expect(screen.queryByRole('menuitem', { name: 'View secret' })).toBeNull();
      fireEvent.keyDown(document, { key: 'Escape' });

      // Countdown ticks down every second.
      await act(async () => { vi.advanceTimersByTime(1_000); });
      expect(within(row).getByText('00:02')).toBeTruthy();

      const callsBeforeExpiry = api.listVaultSecrets.mock.calls.length;
      // Crossing expiry removes the row silently (no toast) and refetches at the deadline.
      await act(async () => { vi.advanceTimersByTime(2_200); });
      expect(screen.queryByText('STAGING_TOKEN')).toBeNull();
      expect(screen.getByText('OPENAI_API_KEY')).toBeTruthy();
      expect(showToast).not.toHaveBeenCalled();
      expect(api.listVaultSecrets.mock.calls.length).toBeGreaterThan(callsBeforeExpiry);
    } finally {
      vi.useRealTimers();
    }
  });

  it('refetches on focus/reactivation while SSE is connected so background-expired temporary secrets disappear', async () => {
    const expiresAt = new Date(Date.now() + 60_000).toISOString();
    let expiredOnServer = false;
    api.listVaultSecrets.mockImplementation(async () => ({
      secrets: expiredOnServer ? [ordinarySecret('OPENAI_API_KEY')] : [tempSecret('STAGING_TOKEN', expiresAt), ordinarySecret('OPENAI_API_KEY')],
    }));

    renderPage(remoteOwner);
    expect(await screen.findByText('STAGING_TOKEN')).toBeTruthy();
    act(() => {
      eventHandlers.forEach((h) => h.onEventBridgeStatus?.({ connected: true }));
    });
    const callsBeforeFocus = api.listVaultSecrets.mock.calls.length;

    expiredOnServer = true;
    const hasFocusSpy = vi.spyOn(document, 'hasFocus');
    try {
      hasFocusSpy.mockReturnValue(false);
      fireEvent(window, new Event('blur'));
      hasFocusSpy.mockReturnValue(true);
      fireEvent(window, new Event('focus'));
    } finally {
      hasFocusSpy.mockRestore();
    }

    await waitFor(() => expect(api.listVaultSecrets.mock.calls.length).toBeGreaterThan(callsBeforeFocus));
    await waitFor(() => expect(screen.queryByText('STAGING_TOKEN')).toBeNull());
    expect(showToast).not.toHaveBeenCalled();
  });
});

describe('VaultsPage Standard-tier view and copy', () => {
  beforeEach(() => {
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
  });

  afterEach(() => {
    resetVaultSandboxClient();
    vi.unstubAllGlobals();
  });

  const standardSecret: VaultSecret = {
    name: 'AWS_CHAINBOT_AUTOMATION',
    tags: [],
    kind: 'static',
    protection: 'standard',
    signer_kind: null,
    source: 'user',
    description: 'Standard key',
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-12-12T00:00:00Z',
    updated_at: '2026-12-12T00:00:00Z',
  };

  async function sha256Hex(bytes: Uint8Array): Promise<string> {
    const digest = await globalThis.crypto.subtle.digest(
      'SHA-256',
      bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) as ArrayBuffer,
    );
    return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('');
  }

  async function makeChallengeContext(recipientPublicKeyB64: string): Promise<StandardRevealContext> {
    return {
      v: 1,
      purpose: 'vault-standard-reveal',
      challengeId: 'stdrev_unloaded_01',
      origin: 'https://sandbox.avibe.bot',
      rpId: 'sandbox.avibe.bot',
      nonce: bytesToBase64(new Uint8Array(32).fill(9)),
      expiresAt: '2026-12-12T19:05:00.000Z',
      target: { secretId: 'sec_1', name: 'AWS_CHAINBOT_AUTOMATION', fields: ['value'] },
      recipientPublicKeySha256: await sha256Hex(base64ToBytes(recipientPublicKeyB64)),
      factors: [{ factorId: 'fac_active', credentialId: 'Y3JlZF9vd25lcg==' }],
    };
  }

  it('opens the passkey authorization window instead of the setup sheet when client Protected-vault state is the unloaded needs-setup default', async () => {
    vaultHookState.status = 'needs-setup';
    api.listVaultSecrets.mockResolvedValue({ secrets: [standardSecret] });
    api.createVaultStandardRevealChallenge.mockImplementation(async (_name: string, payload: { recipient_public_key: string }) => ({
      ok: true,
      context: await makeChallengeContext(payload.recipient_public_key),
    }));
    api.completeVaultStandardReveal.mockImplementation(async (_name: string, payload: { recipient_public_key: string }) => {
      const ctx = await standardRevealBlindBoxContext(
        'stdrev_unloaded_01',
        'AWS_CHAINBOT_AUTOMATION',
        base64ToBytes(payload.recipient_public_key),
      );
      const blind_box = await sealBlindBox(new TextEncoder().encode('fake-standard-secret'), payload.recipient_public_key, ctx);
      return {
        ok: true,
        request_id: 'stdrev_unloaded_01',
        secret: 'AWS_CHAINBOT_AUTOMATION',
        default_field: 'value',
        items: [{ field: 'value', name: 'AWS_CHAINBOT_AUTOMATION', blind_box }],
      };
    });
    const authorizeStandardReveal = vi.fn(async ({ context }: { context: StandardRevealContext }) => ({
      challengeId: context.challengeId,
      assertion: {
        id: 'Y3JlZF9vd25lcg',
        rawId: 'Y3JlZF9vd25lcg==',
        type: 'public-key' as const,
        response: {
          authenticatorData: 'YXV0aA==',
          clientDataJSON: 'Y2xpZW50',
          signature: 'c2ln',
          userHandle: null,
        },
      },
    }));
    standardRevealSandboxOverride.client = { authorizeStandardReveal };

    const popup = stubBlankPopup();
    const user = userEvent.setup();
    renderPage(remoteOwner);

    const row = (await screen.findByText('AWS_CHAINBOT_AUTOMATION')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    const viewItem = screen.getByRole('menuitem', { name: en.vaults.standardReveal.menuAction }) as HTMLButtonElement;
    expect(viewItem.disabled).toBe(false);

    fireEvent.click(viewItem);

    // Opens the sandbox authorization window synchronously on tap and asks the server for a challenge.
    expect(window.open).toHaveBeenCalledOnce();
    await waitFor(() => expect(api.createVaultStandardRevealChallenge).toHaveBeenCalledOnce());
    await waitFor(() => expect(authorizeStandardReveal).toHaveBeenCalledOnce());
    expect(await screen.findByText(en.vaults.standardReveal.verifiedBanner)).toBeTruthy();
    expect(screen.queryByText(en.vaults.standardReveal.setupTitle)).toBeNull();
    await waitFor(() => expect(popup.close).toHaveBeenCalledOnce());
  });

  it('keeps revealPreparing active while the sandbox warms even when Protected-vault status is needs-setup', async () => {
    vaultHookState.status = 'needs-setup';
    useVaultSandboxWarm.mockReturnValue(false);
    api.listVaultSecrets.mockResolvedValue({ secrets: [standardSecret] });

    const user = userEvent.setup();
    renderPage(remoteOwner);

    const row = (await screen.findByText('AWS_CHAINBOT_AUTOMATION')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    const viewItem = screen.getByRole('menuitem', { name: en.vaults.standardReveal.menuAction }) as HTMLButtonElement;
    expect(viewItem.disabled).toBe(true);
  });

  it('opens the setup sheet only when the server answers setup_required, and keeps legacy/unavailable sentences distinct', async () => {
    vaultHookState.status = 'needs-setup';
    api.listVaultSecrets.mockResolvedValue({ secrets: [standardSecret] });
    const user = userEvent.setup();
    renderPage(remoteOwner);

    // 1. Server answers setup_required -> opens setup sheet and closes the pre-opened window.
    api.createVaultStandardRevealChallenge.mockResolvedValueOnce({
      ok: false,
      code: 'vault_standard_reveal_setup_required',
      message: 'Set up a passkey first before viewing or copying Standard values.',
    });
    const popup1 = stubBlankPopup();
    const row = (await screen.findByText('AWS_CHAINBOT_AUTOMATION')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    fireEvent.click(screen.getByRole('menuitem', { name: en.vaults.standardReveal.menuAction }));
    expect(await screen.findByText(en.vaults.standardReveal.setupTitle)).toBeTruthy();
    await waitFor(() => expect(popup1.close).toHaveBeenCalledOnce());
    await user.click(screen.getByRole('button', { name: en.common.cancel }));

    // 2. Server answers legacy_registration_missing -> shows its own sentence, never the setup sheet.
    const legacySentence = 'This passkey cannot be verified by the server. Register a passkey in Vault settings to continue.';
    api.createVaultStandardRevealChallenge.mockResolvedValueOnce({
      ok: false,
      code: 'vault_standard_reveal_legacy_registration_missing',
      message: legacySentence,
    });
    const popup2 = stubBlankPopup();
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    fireEvent.click(screen.getByRole('menuitem', { name: en.vaults.standardReveal.menuAction }));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith(legacySentence, 'warning'));
    expect(screen.queryByText(en.vaults.standardReveal.setupTitle)).toBeNull();
    await waitFor(() => expect(popup2.close).toHaveBeenCalledOnce());

    // 3. Server answers factor_unavailable -> shows its own sentence, never the setup sheet.
    const unavailableSentence = 'The saved passkey is unavailable. Check Vault settings and try again.';
    api.createVaultStandardRevealChallenge.mockResolvedValueOnce({
      ok: false,
      code: 'vault_standard_reveal_factor_unavailable',
      message: unavailableSentence,
    });
    const popup3 = stubBlankPopup();
    await user.click(within(row).getByRole('button', { name: 'More actions' }));
    fireEvent.click(screen.getByRole('menuitem', { name: en.vaults.standardReveal.menuAction }));
    await waitFor(() => expect(showToast).toHaveBeenCalledWith(unavailableSentence, 'warning'));
    expect(screen.queryByText(en.vaults.standardReveal.setupTitle)).toBeNull();
    await waitFor(() => expect(popup3.close).toHaveBeenCalledOnce());
  });
});

describe('VaultsPage Standard to Protected move when the commit answer is lost', () => {
  const standardSecret: VaultSecret = {
    name: 'AWS_CHAINBOT_AUTOMATION',
    tags: [],
    kind: 'static',
    protection: 'standard',
    signer_kind: null,
    source: 'user',
    description: 'Standard key',
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-12-12T00:00:00Z',
    updated_at: '2026-12-12T00:00:00Z',
  };

  beforeEach(() => {
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
    api.listVaultSecrets.mockResolvedValue({ secrets: [standardSecret] });
    upgradeStandardSecret.mockResolvedValue({ ok: false, reason: 'commit_uncertain' });
    stubBlankPopup();
  });

  afterEach(() => {
    resetVaultSandboxClient();
    vi.unstubAllGlobals();
  });

  async function moveToProtected(lang: 'en' | 'zh' = 'en') {
    const copy = lang === 'en' ? en : zh;
    const user = userEvent.setup();
    renderPage(remoteOwner);
    const row = (await screen.findByText('AWS_CHAINBOT_AUTOMATION')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: copy.vaults.rowActions }));
    fireEvent.click(screen.getByRole('menuitem', { name: copy.vaults.standardUpgrade.menuAction }));
    await user.click(await screen.findByRole('button', { name: copy.vaults.standardUpgrade.confirm }));
    await waitFor(() => expect(upgradeStandardSecret).toHaveBeenCalledOnce());
  }

  function listedProtectedAfterLostAnswer(walCleanupPending = false) {
    // The list loaded as Standard; the re-read after the lost answer shows it committed.
    upgradeStandardSecret.mockImplementation(async () => {
      api.listVaultSecrets.mockResolvedValue({
        secrets: [{
          ...standardSecret,
          protection: 'protected',
          ...(walCleanupPending ? { wal_cleanup_pending: true } : {}),
        }],
      });
      return { ok: false, reason: 'commit_uncertain' };
    });
  }

  it('finishes as an ordinary success when the re-read shows Protected without pending WAL cleanup', async () => {
    listedProtectedAfterLostAnswer(false);
    await moveToProtected();

    await waitFor(() => expect(showToast).toHaveBeenCalledWith(
      `${standardSecret.name} moved to Protected`,
      'success',
    ));
    expect(api.cleanupVaultStandardUpgradeWal).not.toHaveBeenCalled();
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('shows the calm WAL-cleanup end-state dialog with Done only when the re-read shows wal_cleanup_pending', async () => {
    listedProtectedAfterLostAnswer(true);
    await moveToProtected();

    const dialog = await screen.findByRole('dialog');
    const status = within(dialog).getByRole('status');
    expect(status.textContent).toBe(en.vaults.standardUpgrade.walCleanupPending);
    expect(within(dialog).queryByRole('alert')).toBeNull();
    expect(within(dialog).getByRole('button', { name: en.common.done })).toBeTruthy();
    expect(within(dialog).queryByRole('button', { name: /retry/i })).toBeNull();
    expect(api.cleanupVaultStandardUpgradeWal).not.toHaveBeenCalled();
    expect(showToast).not.toHaveBeenCalled();

    fireEvent.click(within(dialog).getByRole('button', { name: en.common.done }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it.each([
    { lang: 'en' as const, copy: en },
    { lang: 'zh' as const, copy: zh },
  ])(
    'shows the calm end-state dialog when commit returns walCleanupPending: true ($lang)',
    async ({ lang, copy }) => {
      await testI18n.changeLanguage(lang);
      const protectedPending: VaultSecret = {
        ...standardSecret,
        protection: 'protected',
        wal_cleanup_pending: true,
      };
      upgradeStandardSecret.mockImplementation(async () => {
        api.listVaultSecrets.mockResolvedValue({ secrets: [protectedPending] });
        return { ok: true, secret: protectedPending, verifiedStandardRemoved: false, walCleanupPending: true };
      });

      await moveToProtected(lang);

      const dialog = await screen.findByRole('dialog');
      expect(within(dialog).getByRole('status').textContent).toBe(copy.vaults.standardUpgrade.walCleanupPending);
      expect(within(dialog).queryByRole('alert')).toBeNull();
      expect(within(dialog).getByRole('button', { name: copy.common.done })).toBeTruthy();
      expect(within(dialog).queryByRole('button', { name: /retry|重试/i })).toBeNull();
      expect(dialog.textContent ?? '').not.toMatch(/restart|重启/i);
      expect(api.cleanupVaultStandardUpgradeWal).not.toHaveBeenCalled();
      expect(showToast).not.toHaveBeenCalled();

      fireEvent.click(within(dialog).getByRole('button', { name: copy.common.done }));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    },
  );

  it('closes immediately with ordinary success toast when commit returns walCleanupPending: false', async () => {
    const protectedClean: VaultSecret = {
      ...standardSecret,
      protection: 'protected',
    };
    upgradeStandardSecret.mockImplementation(async () => {
      api.listVaultSecrets.mockResolvedValue({ secrets: [protectedClean] });
      return { ok: true, secret: protectedClean, verifiedStandardRemoved: true, walCleanupPending: false };
    });

    await moveToProtected('en');

    await waitFor(() => expect(showToast).toHaveBeenCalledWith(
      `${standardSecret.name} moved to Protected`,
      'success',
    ));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(api.cleanupVaultStandardUpgradeWal).not.toHaveBeenCalled();
  });

  it.each([
    { lang: 'en' as const, expected: 'Clearing the old Standard ciphertext' },
    { lang: 'zh' as const, expected: '旧标准档密文清除中' },
  ])(
    'shows one quiet status line on a Protected row while wal_cleanup_pending is true ($lang) and removes it once cleared',
    async ({ lang, expected }) => {
      await testI18n.changeLanguage(lang);
      const pendingProtected: VaultSecret = {
        ...standardSecret,
        name: 'GITHUB_TOKEN',
        protection: 'protected',
        wal_cleanup_pending: true,
      };
      const standardIgnored: VaultSecret = {
        ...standardSecret,
        name: 'STANDARD_KEY',
        protection: 'standard',
        wal_cleanup_pending: true,
      };
      api.listVaultSecrets.mockResolvedValue({ secrets: [pendingProtected, standardIgnored] });
      renderPage(remoteOwner);

      const protectedRow = (await screen.findByText('GITHUB_TOKEN')).closest('li')!;
      expect(within(protectedRow).getByText(expected)).toBeTruthy();
      expect(within(protectedRow).queryByRole('button', { name: /retry|重试/i })).toBeNull();

      const standardRow = (await screen.findByText('STANDARD_KEY')).closest('li')!;
      expect(within(standardRow).queryByText(expected)).toBeNull();

      // Simulate background WAL cleanup finishing and emitting vaults_updated SSE event.
      api.listVaultSecrets.mockResolvedValue({
        secrets: [{ ...pendingProtected, wal_cleanup_pending: false }, standardIgnored],
      });
      act(() => {
        for (const handler of [...eventHandlers]) handler.onVaultsUpdated?.({ scope: 'secret', secret_name: 'GITHUB_TOKEN' });
      });

      await waitFor(() => expect(screen.queryByText(expected)).toBeNull());
    },
  );

  it('says the secret is still Standard and leaves the dialog ready to try again', async () => {
    await moveToProtected();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toBe(en.vaults.standardUpgrade.errors.commitStillStandard);
    expect(showToast).not.toHaveBeenCalled();
    const confirm = screen.getByRole('button', { name: en.vaults.standardUpgrade.confirm }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
  });

  it('says only that the protection level could not be read when the re-read fails', async () => {
    await testI18n.changeLanguage('zh');
    // The list loaded before the move; the re-read after the lost answer is the one that fails.
    upgradeStandardSecret.mockImplementation(async () => {
      api.listVaultSecrets.mockRejectedValue(new Error('offline'));
      return { ok: false, reason: 'commit_uncertain' };
    });
    await moveToProtected('zh');

    const alert = await screen.findByText(zh.vaults.standardUpgrade.errors.commitUnreadable);
    expect(alert.getAttribute('role')).toBe('alert');
    expect(alert.textContent).not.toContain('暂时无法确认');
    expect(showToast).not.toHaveBeenCalledWith(expect.stringContaining('保护档'), 'success');
    const confirm = screen.getByRole('button', { name: zh.vaults.standardUpgrade.confirm }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);
  });

  it.each([
    ['en', 'passkey_wrong_credential', en.errors.passkey_wrong_credential],
    ['zh', 'passkey_wrong_credential', zh.errors.passkey_wrong_credential],
    ['en', 'passkey_uv_missing', en.errors.passkey_uv_missing],
    ['zh', 'passkey_uv_missing', zh.errors.passkey_uv_missing],
    ['en', 'passkey_prf_mismatch', en.errors.passkey_prf_mismatch],
    ['zh', 'passkey_prf_mismatch', zh.errors.passkey_prf_mismatch],
  ] as const)(
    'shows verbatim %s passkey unlock copy in the Standard-upgrade dialog on %s',
    async (lng, reason, expected) => {
      await testI18n.changeLanguage(lng);
      upgradeStandardSecret.mockResolvedValue({ ok: false, reason });
      await moveToProtected(lng);

      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toBe(expected);
      expect(showToast).not.toHaveBeenCalled();
    },
  );

  it.each(['factor_unavailable', 'legacy_registration'] as const)(
    'drops staged signing-key state and calls cancelStandardKeyUpgrade when Phase 2 fails with %s',
    async (reason) => {
      const standardKeySecret: VaultSecret = {
        ...standardSecret,
        name: 'SOL_SIGNING_KEY',
        kind: 'keypair',
        signer_kind: 'local',
        public_meta: { signing_public_key: { curve: 'ed25519', chain: 'solana', public_key: 'aa'.repeat(32) } },
      } as VaultSecret;
      api.listVaultSecrets.mockResolvedValue({ secrets: [standardKeySecret] });
      stageStandardKeyUpgrade.mockReset().mockResolvedValue({
        ok: true,
        staged: {
          secretName: 'SOL_SIGNING_KEY',
          verifyContext: {
            v: 1,
            purpose: 'vault-standard-upgrade-key-verify',
            verifyChallengeId: 'vfy_drop_staged_1',
            secretId: 'vlt_1',
            name: 'SOL_SIGNING_KEY',
            mode: 'keypair-ed25519',
            proofNonce: '11'.repeat(32),
            stagedEnvelopeSha256: '22'.repeat(32),
            slots: ['local:ed25519'],
            expectedPublicKey: 'aa'.repeat(32),
            expiresAt: '2026-12-15T12:00:00Z',
          },
          stagedEnvelope: { ciphertext: 'Y3Q=', nonce: 'bm9uY2U=', wrap_meta: '{}' },
        },
      });
      verifyAndCommitStandardKeyUpgrade.mockReset().mockResolvedValue({
        ok: false,
        reason,
        message: 'Refusal from server',
      });
      cancelStandardKeyUpgrade.mockReset().mockResolvedValue(undefined);

      const user = userEvent.setup();
      renderPage(remoteOwner);
      const row = (await screen.findByText('SOL_SIGNING_KEY')).closest('li')!;
      await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));
      fireEvent.click(screen.getByRole('menuitem', { name: en.vaults.standardUpgrade.menuAction }));
      await user.click(await screen.findByRole('button', { name: en.vaults.standardUpgrade.confirm }));
      const step2Btn = await screen.findByRole('button', { name: en.vaults.standardUpgrade.step2Confirm });
      await user.click(step2Btn);

      await waitFor(() => expect(cancelStandardKeyUpgrade).toHaveBeenCalledWith(api, 'SOL_SIGNING_KEY', 'vfy_drop_staged_1'));
      const alert = await screen.findByRole('alert');
      expect(alert.textContent).toBe('Refusal from server');
      expect(screen.queryByRole('button', { name: en.vaults.standardUpgrade.step2Confirm })).toBeNull();
      expect(screen.getByRole('button', { name: en.vaults.standardUpgrade.confirm })).toBeTruthy();
    },
  );
});

describe('VaultsPage 2FA chips and Protected TOTP reveal', () => {
  const envelope = { ciphertext: 'c', nonce: 'n', wrap_meta: 'w' };
  const viewer: InstanceAuthorizationValue = {
    remote: true,
    instanceKind: 'organization',
    instanceRole: 'viewer',
    capabilities: capabilitiesFor('viewer'),
  };
  const makeSecret = (name: string, extra: Partial<VaultSecret> = {}): VaultSecret => ({
    name,
    default_field: 'value',
    fields: ['value'],
    tags: [],
    kind: 'static',
    protection: 'standard',
    signer_kind: null,
    source: 'user',
    description: null,
    policy: {},
    last_used_at: null,
    use_count: 0,
    created_at: '2026-12-10T00:00:00Z',
    updated_at: '2026-12-10T00:00:00Z',
    ...extra,
  });

  beforeEach(() => {
    stubReleaseFetch();
    revealProtectedSecret.mockResolvedValue(undefined);
    useVaultSandboxWarm.mockImplementation(() => true);
  });

  afterEach(() => {
    resetVaultSandboxClient();
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
    vi.unstubAllGlobals();
  });

  it('renders a 2FA chip on a single-value Standard 2FA secret and opens VaultTotpRevealDialog for value', async () => {
    const user = userEvent.setup();
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('NPM_2FA', { field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    renderPage(remoteOwner);

    const chip = await screen.findByRole('button', { name: 'View 2FA code for NPM_2FA' });
    expect(chip.textContent).toContain('2FA');
    expect(chip.textContent).not.toContain('value');

    await user.click(chip);

    await waitFor(() => expect(api.generateVaultTotpCode).toHaveBeenCalledWith('NPM_2FA', { field: 'value' }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByText('482 910')).toBeTruthy();
  });

  it('opens Protected single-value 2FA directly from chip and menu, omitting redundant View secret', async () => {
    const user = userEvent.setup();
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('GITHUB_2FA', { protection: 'protected', field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    api.createVaultRevealContext.mockResolvedValue({
      ok: true,
      context: { secret_name: 'GITHUB_2FA', field: 'value' },
      envelope,
      field_type: 'totp',
    });

    renderPage(remoteOwner);

    const chip = await screen.findByRole('button', { name: "Open secure reveal for GITHUB_2FA's 2FA code" });
    expect(chip.textContent).toContain('2FA');
    expect(chip.textContent).not.toContain('value');

    const popup1 = stubBlankPopup();
    fireEvent.click(chip);
    // Opens the secure window directly without opening the row menu.
    expect(screen.queryByRole('menu')).toBeNull();
    expect(window.open).toHaveBeenCalledOnce();
    await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(api.createVaultRevealContext).toHaveBeenCalledExactlyOnceWith('GITHUB_2FA', {
      session_label: 'Vaults',
      field: 'value',
    });
    const [chipItems, chipDefaultField] = revealProtectedSecret.mock.calls[0];
    expect(chipItems).toHaveLength(1);
    expect(chipItems[0].material.name).toBe('GITHUB_2FA');
    expect(chipItems[0].fieldType).toBe('totp');
    expect(chipDefaultField).toBe('value');
    await waitFor(() => expect(popup1.close).toHaveBeenCalledOnce());

    // Opening the menu shows View 2FA code and omits redundant View secret.
    api.createVaultRevealContext.mockClear();
    revealProtectedSecret.mockClear();
    const row = (await screen.findByText('GITHUB_2FA')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));

    const menu = await screen.findByRole('menu');
    expect(within(menu).queryByRole('menuitem', { name: en.vaults.reveal.view })).toBeNull();
    const viewTotpItem = within(menu).getByRole('menuitem', { name: en.vaults.totp.menuView }) as HTMLButtonElement;
    await waitFor(() => expect(viewTotpItem.disabled).toBe(false));

    const popup2 = stubBlankPopup();
    fireEvent.click(viewTotpItem);
    await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(revealProtectedSecret.mock.calls[0][0]).toHaveLength(1);
    expect(revealProtectedSecret.mock.calls[0][0][0].material.name).toBe('GITHUB_2FA');
    expect(revealProtectedSecret.mock.calls[0][0][0].fieldType).toBe('totp');
    await waitFor(() => expect(popup2.close).toHaveBeenCalledOnce());
  });

  it('opens Protected multi-field 2FA chip for ONLY totp, while menu offers both View secret (all) and View 2FA code (totp only)', async () => {
    const user = userEvent.setup();
    api.listVaultSecrets.mockResolvedValue({
      secrets: [
        makeSecret('AWS_ROOT_LOGIN', {
          protection: 'protected',
          default_field: 'password',
          fields: ['username', 'password', 'totp'],
          field_types: { totp: 'totp' },
        }),
      ],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    api.createVaultRevealContext.mockImplementation(async (_name, payload) => ({
      ok: true,
      context: { field: payload.field },
      envelope,
      ...(payload.field === 'totp' ? { field_type: 'totp' } : {}),
    }));

    renderPage(remoteOwner);

    const chip = await screen.findByRole('button', { name: 'Open secure reveal for AWS_ROOT_LOGIN (totp)' });
    const popupChip = stubBlankPopup();
    fireEvent.click(chip);
    expect(screen.queryByRole('menu')).toBeNull();
    await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(api.createVaultRevealContext).toHaveBeenCalledExactlyOnceWith('AWS_ROOT_LOGIN', {
      session_label: 'Vaults',
      field: 'totp',
    });
    const [chipItems] = revealProtectedSecret.mock.calls[0];
    expect(chipItems.map((item: { material: { name: string } }) => item.material.name)).toEqual(['AWS_ROOT_LOGIN.totp']);
    expect(chipItems[0].fieldType).toBe('totp');
    await waitFor(() => expect(popupChip.close).toHaveBeenCalledOnce());

    // Open menu: both View secret and View 2FA code are shown.
    api.createVaultRevealContext.mockClear();
    revealProtectedSecret.mockClear();
    const row = (await screen.findByText('AWS_ROOT_LOGIN')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));

    const menu = await screen.findByRole('menu');
    const viewSecretItem = within(menu).getByRole('menuitem', { name: en.vaults.reveal.view }) as HTMLButtonElement;
    const viewTotpItem = within(menu).getByRole('menuitem', { name: en.vaults.totp.menuView }) as HTMLButtonElement;
    await waitFor(() => expect(viewSecretItem.disabled).toBe(false));
    expect(viewTotpItem.disabled).toBe(false);

    // Click View secret -> reveals all fields.
    const popupAll = stubBlankPopup();
    fireEvent.click(viewSecretItem);
    await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(
      revealProtectedSecret.mock.calls[0][0].map((item: { material: { name: string } }) => item.material.name),
    ).toEqual(['AWS_ROOT_LOGIN', 'AWS_ROOT_LOGIN.username', 'AWS_ROOT_LOGIN.totp']);
    await waitFor(() => expect(popupAll.close).toHaveBeenCalledOnce());

    // Reopen menu and click View 2FA code -> reuses the menu's prepared contexts (ZERO extra daemon calls)
    // and reveals ONLY totp.
    api.createVaultRevealContext.mockClear();
    revealProtectedSecret.mockClear();
    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));
    const menu2 = await screen.findByRole('menu');
    const viewTotpItem2 = within(menu2).getByRole('menuitem', { name: en.vaults.totp.menuView }) as HTMLButtonElement;
    await waitFor(() => expect(viewTotpItem2.disabled).toBe(false));
    expect(api.createVaultRevealContext).toHaveBeenCalledTimes(3);

    api.createVaultRevealContext.mockClear();
    const popupTotp = stubBlankPopup();
    fireEvent.click(viewTotpItem2);
    await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
    expect(api.createVaultRevealContext).not.toHaveBeenCalled();
    expect(
      revealProtectedSecret.mock.calls[0][0].map((item: { material: { name: string } }) => item.material.name),
    ).toEqual(['AWS_ROOT_LOGIN.totp']);
    expect(revealProtectedSecret.mock.calls[0][0][0].fieldType).toBe('totp');
    await waitFor(() => expect(popupTotp.close).toHaveBeenCalledOnce());
  });

  it.each(['pointerEnter', 'focus', 'pointerDown'] as const)(
    'does not warm sandbox on idle load, warms Protected 2FA chip on %s, and reuses the prepared context on click',
    async (trigger) => {
      api.listVaultSecrets.mockResolvedValue({
        secrets: [
          makeSecret('AWS_ROOT_LOGIN', {
            protection: 'protected',
            default_field: 'password',
            fields: ['username', 'password', 'totp'],
            field_types: { totp: 'totp' },
          }),
        ],
        capabilities: { totp_standard: true, totp_protected: true },
      });
      api.createVaultRevealContext.mockResolvedValue({
        ok: true,
        context: { field: 'totp', prepared: true },
        envelope,
        field_type: 'totp',
      });
      useVaultSandboxWarm.mockClear();

      renderPage(remoteOwner);
      const chip = await screen.findByRole('button', { name: 'Open secure reveal for AWS_ROOT_LOGIN (totp)' });

      // Idle page load never warms the sandbox or fetches reveal contexts.
      expect(useVaultSandboxWarm).not.toHaveBeenCalledWith(true);
      expect(api.createVaultRevealContext).not.toHaveBeenCalled();

      // Interacting with the Protected 2FA chip warms sandbox + single-field reveal context.
      fireEvent[trigger](chip);
      await waitFor(() => expect(useVaultSandboxWarm).toHaveBeenCalledWith(true));
      await waitFor(() =>
        expect(api.createVaultRevealContext).toHaveBeenCalledExactlyOnceWith('AWS_ROOT_LOGIN', {
          session_label: 'Vaults',
          field: 'totp',
        }),
      );

      // Clicking the warmed chip reuses the prepared context with zero additional daemon calls.
      api.createVaultRevealContext.mockClear();
      const popup = stubBlankPopup();
      fireEvent.click(chip);
      await waitFor(() => expect(revealProtectedSecret).toHaveBeenCalledOnce());
      expect(api.createVaultRevealContext).not.toHaveBeenCalled();
      expect(revealProtectedSecret.mock.calls[0][0]).toHaveLength(1);
      expect(revealProtectedSecret.mock.calls[0][0][0].material.name).toBe('AWS_ROOT_LOGIN.totp');
      expect(revealProtectedSecret.mock.calls[0][0][0].context).toEqual({ field: 'totp', prepared: true });
      expect(revealProtectedSecret.mock.calls[0][0][0].fieldType).toBe('totp');
      await waitFor(() => expect(popup.close).toHaveBeenCalledOnce());
    },
  );

  it('shows a non-clickable 2FA badge for a non-usable Viewer', async () => {
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('GITHUB_2FA', { protection: 'protected', field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    renderPage(viewer);

    const row = (await screen.findByText('GITHUB_2FA')).closest('li')!;
    expect(within(row).getByText('2FA')).toBeTruthy();
    expect(within(row).queryByRole('button', { name: /2FA/i })).toBeNull();
  });

  it('hides Protected 2FA chip and View 2FA code while keeping View secret when totp_protected is false', async () => {
    const user = userEvent.setup();
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('GITHUB_2FA', { protection: 'protected', field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: false },
    });
    api.createVaultRevealContext.mockResolvedValue({ ok: true, context: {}, envelope });
    renderPage(remoteOwner);

    const row = (await screen.findByText('GITHUB_2FA')).closest('li')!;
    expect(within(row).queryByText('2FA')).toBeNull();

    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));
    const menu = await screen.findByRole('menu');
    expect(within(menu).queryByRole('menuitem', { name: en.vaults.totp.menuView })).toBeNull();
    expect(within(menu).getByRole('menuitem', { name: en.vaults.reveal.view })).toBeTruthy();
  });

  it('opens the row menu showing VaultEntryNotice when revealBlocked is true and a Protected 2FA chip is clicked', async () => {
    vi.stubGlobal('location', new URL('http://192.0.2.1:5123'));
    vi.stubGlobal('isSecureContext', false);
    const open = vi.spyOn(window, 'open');
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('GITHUB_2FA', { protection: 'protected', field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    renderPage(remoteOwner);

    const chip = await screen.findByRole('button', { name: "Open secure reveal for GITHUB_2FA's 2FA code" });
    fireEvent.click(chip);

    const menu = await screen.findByRole('menu');
    expect(within(menu).getByText(en.vaults.entry.addressTitle)).toBeTruthy();
    expect((within(menu).getByRole('menuitem', { name: en.vaults.totp.menuView }) as HTMLButtonElement).disabled).toBe(true);
    expect(open).not.toHaveBeenCalled();
    expect(revealProtectedSecret).not.toHaveBeenCalled();
  });

  it('hands off Protected 2FA chip and View 2FA code in browser to openVaultsInBrowser when revealInBrowser is true', async () => {
    const user = userEvent.setup();
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    api.listVaultSecrets.mockResolvedValue({
      secrets: [makeSecret('GITHUB_2FA', { protection: 'protected', field_types: { value: 'totp' } })],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    renderPage(remoteOwner);

    const chip = await screen.findByRole('button', { name: "Open secure reveal for GITHUB_2FA's 2FA code" });
    fireEvent.click(chip);
    expect(open).toHaveBeenCalledOnce();
    const chipUrl = new URL(String(open.mock.calls[0][0]));
    expect(chipUrl.pathname).toBe('/vaults');
    expect(chipUrl.searchParams.get('reveal')).toBe('GITHUB_2FA');
    expect(chipUrl.searchParams.get('from')).toBe('desktop');

    open.mockClear();
    const row = (await screen.findByText('GITHUB_2FA')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));
    const menu = await screen.findByRole('menu');
    expect(within(menu).queryByRole('menuitem', { name: en.vaults.reveal.viewInBrowser })).toBeNull();
    const inBrowserItem = within(menu).getByRole('menuitem', { name: en.vaults.totp.menuViewInBrowser });
    fireEvent.click(inBrowserItem);
    expect(open).toHaveBeenCalledOnce();
    const menuUrl = new URL(String(open.mock.calls[0][0]));
    expect(menuUrl.pathname).toBe('/vaults');
    expect(menuUrl.searchParams.get('reveal')).toBe('GITHUB_2FA');
    expect(menuUrl.searchParams.get('from')).toBe('desktop');
    expect(revealProtectedSecret).not.toHaveBeenCalled();
  });

  it('shows only one View in browser menu entry for a mixed Protected row on Desktop handoff', async () => {
    const user = userEvent.setup();
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    api.listVaultSecrets.mockResolvedValue({
      secrets: [
        makeSecret('AWS_ROOT_LOGIN', {
          protection: 'protected',
          default_field: 'password',
          fields: ['username', 'password', 'totp'],
          field_types: { totp: 'totp' },
        }),
      ],
      capabilities: { totp_standard: true, totp_protected: true },
    });
    renderPage(remoteOwner);

    const row = (await screen.findByText('AWS_ROOT_LOGIN')).closest('li')!;
    await user.click(within(row).getByRole('button', { name: en.vaults.rowActions }));
    const menu = await screen.findByRole('menu');
    const viewInBrowser = within(menu).getByRole('menuitem', { name: en.vaults.reveal.viewInBrowser });
    expect(within(menu).queryByRole('menuitem', { name: en.vaults.totp.menuViewInBrowser })).toBeNull();

    fireEvent.click(viewInBrowser);
    expect(open).toHaveBeenCalledOnce();
    const url = new URL(String(open.mock.calls[0][0]));
    expect(url.pathname).toBe('/vaults');
    expect(url.searchParams.get('reveal')).toBe('AWS_ROOT_LOGIN');
    expect(url.searchParams.get('from')).toBe('desktop');
  });
});

describe('VaultsPage single-key backup banner (Stage-1 gate vs Stage-2 Owner-only)', () => {
  const apiRecord = api as Record<string, unknown>;
  afterEach(() => {
    vi.unstubAllEnvs();
    delete apiRecord.getVaultSettings;
    delete apiRecord.saveVaultSettings;
  });

  const singleKeySettings = {
    ok: true,
    settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 'one-time' as const },
    policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
    passkey: {
      configured: true,
      protected_count: 4,
      key_count: 1,
      max_keys: 2,
      keys: [
        {
          id: 'vaf_1',
          provider_id: null,
          independence: 'unverified',
          created_at: '2026-12-27T06:00:00.000Z',
          last_verified_at: '2026-12-28T06:00:00.000Z',
          status: 'active',
          verified_browser_count: 1,
          verified_device_count: 1,
          is_legacy: true,
        },
      ],
      single_key_notice_dismissed: false,
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: true,
    },
  };

  it('routes single-key banner and ?passkey_add=1 into Settings showing the 3.2.14 rollback warning in default add-only mode, and hides them when Stage-1 kill switch is set', async () => {
    vi.unstubAllEnvs();
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    apiRecord.saveVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow');

    try {
      // Default add-only mode: clicking single-key banner opens Settings (never bypasses the rollback warning).
      const bannerView = renderPage(remoteOwner);
      expect(await screen.findByText(en.vaults.settings.passkey.notice.oneText)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      const dialog = await screen.findByRole('dialog');
      expect(within(dialog).getByText(en.vaults.settings.passkey.addSecondRollbackNote)).toBeTruthy();
      expect(within(dialog).getByRole('button', { name: en.vaults.settings.passkey.addSecond })).toBeTruthy();
      expect(flowSpy).not.toHaveBeenCalled();
      bannerView.unmount();

      // ?passkey_add=1 opens Settings with rollback warning + button ready (does not auto-launch).
      const handoffView = renderPage(remoteOwner, '/vaults?passkey_add=1');
      const handoffDialog = await screen.findByRole('dialog');
      expect(within(handoffDialog).getByText(en.vaults.settings.passkey.addSecondRollbackNote)).toBeTruthy();
      expect(within(handoffDialog).getByRole('button', { name: en.vaults.settings.passkey.addSecond })).toBeTruthy();
      expect(flowSpy).not.toHaveBeenCalled();
      handoffView.unmount();

      // Default add-only mode with 0 Protected items (can_add true): clicking the single-key banner
      // opens Settings with the 3.2.14 rollback warning and an enabled Add button (not a dead end).
      vi.stubGlobal('isSecureContext', true);
      vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
      apiRecord.getVaultSettings = vi.fn().mockResolvedValue({
        ...singleKeySettings,
        passkey: {
          ...singleKeySettings.passkey,
          protected_count: 0,
          can_add: true,
          can_change: false,
          can_reset: true,
        },
      });
      const zeroItemView = renderPage(remoteOwner);
      expect(await screen.findByText(en.vaults.settings.passkey.notice.oneText)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      const zeroDialog = await screen.findByRole('dialog');
      expect(within(zeroDialog).getByText(en.vaults.settings.passkey.addSecondRollbackNote)).toBeTruthy();
      const zeroAddBtn = within(zeroDialog).getByRole('button', {
        name: en.vaults.settings.passkey.addSecond,
      }) as HTMLButtonElement;
      expect(zeroAddBtn.disabled).toBe(false);
      expect(within(zeroDialog).getByRole('button', { name: en.vaults.settings.passkey.reset })).toBeTruthy();
      expect(flowSpy).not.toHaveBeenCalled();
      zeroItemView.unmount();
      vi.unstubAllGlobals();

      // Explicit Stage-1 kill switch hides banner, rollback warning, and Add button.
      apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
      vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
      const stage1View = renderPage(remoteOwner, '/vaults?passkey_add=1');
      await waitFor(() => expect(apiRecord.getVaultSettings).toHaveBeenCalled());
      expect(await screen.findByRole('dialog')).toBeTruthy();
      expect(screen.queryByText(en.vaults.settings.passkey.notice.oneText)).toBeNull();
      expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.addSecond })).toBeNull();
      expect(screen.queryByText(en.vaults.settings.passkey.addSecondRollbackNote)).toBeNull();
      expect(flowSpy).not.toHaveBeenCalled();
      stage1View.unmount();
    } finally {
      vi.unstubAllEnvs();
      flowSpy.mockRestore();
    }
  });

  it('uses Stage-1 drifted banner copy without change advice when gate is off (EN & ZH) and Stage-2 copy when gate is on', async () => {
    const stdDriftedTwoKeys = {
      ...singleKeySettings,
      passkey: {
        ...singleKeySettings.passkey,
        key_count: 2,
        can_add: false,
        keys: [
          {
            id: 'vaf_1',
            provider_id: 'apple_passwords' as const,
            created_at: '2026-12-27T00:00:00Z',
            last_verified_at: '2026-12-27T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'standard_drifted' as const,
            drifted_at: '2026-12-29T00:00:00Z',
          },
          {
            id: 'vaf_2',
            provider_id: '1password' as const,
            created_at: '2026-12-28T00:00:00Z',
            last_verified_at: '2026-12-28T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'ok' as const,
            drifted_at: null,
          },
        ],
      },
    };
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(stdDriftedTwoKeys);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    // Gate OFF (default unset): omits "and change it now" and routes to read-only Settings.
    vi.unstubAllEnvs();
    const enStage1 = renderPage(remoteOwner);
    expect(
      await screen.findByText(/Apple Passwords.*gave a different key and may no longer open Protected\. Try opening with 1Password\./),
    ).toBeTruthy();
    expect(screen.queryByText(/and change it now/)).toBeNull();
    enStage1.unmount();

    // Gate ON (Stage 2): includes "Test with ... and change it now.".
    try {
      vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
      const enStage2 = renderPage(remoteOwner);
      expect(
        await screen.findByText(/Apple Passwords.*gave a different key and may no longer open Protected\. Test with 1Password and change it now\./),
      ).toBeTruthy();
      enStage2.unmount();
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('shows exact approved banner to Owner in Stage 2 and persists permanent dismiss via PATCH /api/vault/settings', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    const saveVaultSettings = vi.fn().mockResolvedValue({
      ...singleKeySettings,
      passkey: { ...singleKeySettings.passkey, single_key_notice_dismissed: true },
    });
    apiRecord.getVaultSettings = getVaultSettings;
    apiRecord.saveVaultSettings = saveVaultSettings;
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    renderPage(remoteOwner);

    expect(await screen.findByText(en.vaults.settings.passkey.notice.oneText)).toBeTruthy();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.notice.oneAction })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.common.close }));
    await waitFor(() => expect(saveVaultSettings).toHaveBeenCalledWith({ single_key_notice_dismissed: true }));
    expect(screen.queryByText(en.vaults.settings.passkey.notice.oneText)).toBeNull();
  });

  it('never renders the single-key backup banner for non-owner Managers', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const getVaultSettings = vi.fn().mockResolvedValue({
      ...singleKeySettings,
      passkey: { configured: true, protected_count: 4, key_count: 1, is_owner: false, can_add: false, can_change: false, can_reset: false },
    });
    apiRecord.getVaultSettings = getVaultSettings;
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    renderPage({
      ...remoteOwner,
      capabilities: { ...remoteOwner.capabilities, is_instance_owner: false },
    });
    await waitFor(() => expect(api.listVaultSecrets).toHaveBeenCalled());
    expect(getVaultSettings).not.toHaveBeenCalled();
    expect(screen.queryByText(en.vaults.settings.passkey.notice.oneText)).toBeNull();
  });

  it('routes banner Step-3 leave and unknown outcomes into VaultSettingsDialog while keeping before-create leave silent', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
    const getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    apiRecord.getVaultSettings = getVaultSettings;
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow');

    try {
      // 1. Leave before a passkey was made -> stays silent (Settings dialog does NOT open).
      flowSpy.mockResolvedValueOnce({
        ok: false,
        stage: 'before-create',
        reason: 'cancelled',
        code: 'passkey_cancelled',
      });
      renderPage(remoteOwner);
      const addBtn = await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction });
      fireEvent.click(addBtn);
      await waitFor(() => expect(flowSpy).toHaveBeenCalledTimes(1));
      expect(screen.queryByRole('dialog')).toBeNull();

      // 2. Leave at Step 3 after a passkey was made -> opens Settings with post-create guidance.
      flowSpy.mockResolvedValueOnce({
        ok: false,
        stage: 'after-create',
        reason: 'cancelled',
        code: 'passkey_cancelled',
      });
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      expect(await screen.findByText(en.vaults.settings.passkey.noteAddInterruptedCreated)).toBeTruthy();
      fireEvent.click(screen.getByRole('button', { name: en.common.close }));
      await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

      // 3. Unknown commit outcome -> opens Settings directly on confirming view with Check again button.
      flowSpy.mockResolvedValueOnce({
        ok: false,
        stage: 'after-create',
        reason: 'commit_uncertain',
        code: 'commit_uncertain',
        reconcile: {
          kind: 'commit',
          mode: 'add',
          rotationId: 'rot_banner_unc',
          oldWrapMeta: '{"v":1,"copies":[1]}',
          stagedNewWrapMeta: '{"v":1,"copies":[1,2]}',
        },
      });
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.confirmingUncertainAdd)).toBeTruthy();
      expect(screen.getByRole('button', { name: en.vaults.settings.passkey.changeDialog.checkAgain })).toBeTruthy();
    } finally {
      flowSpy.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('allows later drift/verified status notifications to supersede an earlier Settings snapshot in VaultKeyNoticeBanner', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const healthyTwoKeys = {
      ...singleKeySettings,
      passkey: {
        ...singleKeySettings.passkey,
        key_count: 2,
        can_add: false,
        keys: [
          {
            id: 'vaf_1',
            provider_id: 'apple_passwords' as const,
            created_at: '2026-12-27T00:00:00Z',
            last_verified_at: '2026-12-27T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'ok' as const,
            drifted_at: null,
          },
          {
            id: 'vaf_2',
            provider_id: '1password' as const,
            created_at: '2026-12-28T00:00:00Z',
            last_verified_at: '2026-12-28T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'ok' as const,
            drifted_at: null,
          },
        ],
      },
    };
    const driftedTwoKeys = {
      ...healthyTwoKeys,
      passkey: {
        ...healthyTwoKeys.passkey,
        keys: [
          { ...healthyTwoKeys.passkey.keys[0], status: 'drifted' as const, drifted_at: '2026-12-29T00:00:00Z' },
          healthyTwoKeys.passkey.keys[1],
        ],
      },
    };
    const getVaultSettings = vi.fn().mockResolvedValue(healthyTwoKeys);
    apiRecord.getVaultSettings = getVaultSettings;
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    renderPage(remoteOwner);
    // Open Settings once and wait for keys to load so VaultsPage sets `passkeyStatusOverride` (`externalStatus`)
    // to the healthy 2-key snapshot before closing.
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.title }));
    expect(await screen.findByText('1Password')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.common.close }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    // Now a background unlock reports drift and fires notifyVaultPasskeyStatusChanged():
    // the banner MUST supersede the stale externalStatus snapshot and show the drifted warning!
    getVaultSettings.mockResolvedValue(driftedTwoKeys);
    const { notifyVaultPasskeyStatusChanged } = await import('../../lib/vaultPasskeys');
    act(() => notifyVaultPasskeyStatusChanged());

    expect(await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.stoppedAction })).toBeTruthy();
  });

  it('routes Stage-1 drifted 2-copy stopped banner to read-only Settings instead of launching Stage-2 replacement', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
    const driftedTwoKeys = {
      ...singleKeySettings,
      passkey: {
        ...singleKeySettings.passkey,
        key_count: 2,
        can_add: false,
        keys: [
          {
            id: 'vaf_1',
            provider_id: 'apple_passwords' as const,
            created_at: '2026-12-27T00:00:00Z',
            last_verified_at: '2026-12-27T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'drifted' as const,
            drifted_at: '2026-12-29T00:00:00Z',
          },
          {
            id: 'vaf_2',
            provider_id: '1password' as const,
            created_at: '2026-12-28T00:00:00Z',
            last_verified_at: '2026-12-28T00:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'ok' as const,
            drifted_at: null,
          },
        ],
      },
    };
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(driftedTwoKeys);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow');

    try {
      renderPage(remoteOwner);
      // Button uses Open settings (`driftedAction`), NOT Change (`stoppedAction`), and opens read-only Settings.
      const btn = await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.driftedAction });
      fireEvent.click(btn);
      expect(await screen.findByRole('dialog')).toBeTruthy();
      expect(flowSpy).not.toHaveBeenCalled();
    } finally {
      flowSpy.mockRestore();
    }
  });

  it('hands off Banner Add to browser on a non-capable Desktop App without running in-app flow', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    const open = vi.spyOn(window, 'open').mockReturnValue(null);
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow');

    try {
      renderPage(remoteOwner);
      const addBtn = await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction });
      fireEvent.click(addBtn);

      expect(open).toHaveBeenCalledOnce();
      const url = new URL(String(open.mock.calls[0][0]));
      expect(url.pathname).toBe('/vaults');
      expect(url.searchParams.get('passkey_add')).toBe('1');
      expect(url.searchParams.get('from')).toBe('desktop');
      expect(flowSpy).not.toHaveBeenCalled();
    } finally {
      flowSpy.mockRestore();
      open.mockRestore();
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    }
  });

  it('routes Banner verify_window_needed into Settings VaultPasskeyChangeVerifyView (mode add) and completes Step 3', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const stagedAdd = {
      rotationId: 'rot_banner_focus',
      mode: 'add' as const,
      verifyContext: {
        version: 1,
        action: 'vault_passkey_rotate_verify' as const,
        rotationId: 'rot_banner_focus',
        challengeId: 'ch_banner_v',
        challenge: 'abc',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        credentialId: 'cred_new',
        issuedAt: 1,
        expiresAt: 2,
        signature: 'sig',
        mode: 'add' as const,
      },
      stagedNewWrapMeta: '{"v":2,"copies":[1,2]}',
      sampleRecord: null,
      oldWrapMeta: '{"v":2,"copies":[1]}',
      newProviderId: '1password',
    };
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow').mockResolvedValueOnce({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });
    const step2Spy = vi.spyOn(passkeyChange, 'runPasskeyChangeStep2').mockResolvedValueOnce({
      ok: true,
      changed: true,
      wrapMeta: stagedAdd.stagedNewWrapMeta,
      passkey: {
        ...singleKeySettings.passkey,
        key_count: 2,
        can_add: false,
        keys: [
          ...singleKeySettings.passkey.keys,
          {
            id: 'vaf_2',
            provider_id: '1password' as const,
            created_at: '2026-12-30T10:00:00Z',
            last_verified_at: '2026-12-30T10:00:00Z',
            verified_surface_count: 1,
            verified_device_count: 1,
            is_legacy: false,
            status: 'ok' as const,
            drifted_at: null,
          },
        ],
      },
    });

    try {
      renderPage(remoteOwner);
      fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));

      expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
      expect(screen.queryByText(en.vaults.settings.passkey.changeDialog.step2)).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.changeDialog.verifyAction }));

      await waitFor(() => expect(step2Spy).toHaveBeenCalledTimes(1));
      expect(await screen.findByText(en.vaults.settings.passkey.addedBadge)).toBeTruthy();
    } finally {
      flowSpy.mockRestore();
      step2Spy.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('adopts Banner verify_window_needed even when Settings was opened manually mid-flight, and cancels staged rotation if VaultsPage unmounts mid-flight', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    const cancelSpy = vi.fn().mockResolvedValue({ ok: true, cancelled: true });
    apiRecord.cancelVaultPasskeyChange = cancelSpy;
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const stagedAdd = {
      rotationId: 'rot_banner_open_gear',
      mode: 'add' as const,
      verifyContext: {
        version: 1,
        action: 'vault_passkey_rotate_verify' as const,
        rotationId: 'rot_banner_open_gear',
        challengeId: 'ch_banner_g',
        challenge: 'abc',
        rpId: 'sandbox.avibe.bot',
        origin: 'https://sandbox.avibe.bot',
        credentialId: 'cred_new',
        issuedAt: 1,
        expiresAt: 2,
        signature: 'sig',
        mode: 'add' as const,
      },
      stagedNewWrapMeta: '{"v":2,"copies":[1,2]}',
      sampleRecord: null,
      oldWrapMeta: '{"v":2,"copies":[1]}',
      newProviderId: '1password',
    };

    let resolveMidFlight!: (outcome: unknown) => void;
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow').mockImplementationOnce(
      () => new Promise((resolve) => { resolveMidFlight = resolve; }),
    );

    try {
      // 1. User clicks Banner Add, then manually opens Settings gear while the flow is in flight.
      const firstRender = renderPage(remoteOwner);
      fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.title }));
      expect(await screen.findByRole('dialog')).toBeTruthy();

      // Now Banner flow resolves with verify_window_needed while Settings is already open.
      resolveMidFlight({
        ok: false,
        stage: 'after-create',
        reason: 'verify_window_needed',
        staged: stagedAdd,
      });
      expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
      expect(screen.getByText(en.vaults.settings.passkey.changeDialog.verifyFactStillActiveAdd)).toBeTruthy();
      firstRender.unmount();

      // 2. VaultsPage unmounts while Banner flow is in flight -> cancels staged rotation immediately.
      cancelSpy.mockClear();
      let resolveUnmounted!: (outcome: unknown) => void;
      flowSpy.mockImplementationOnce(() => new Promise((resolve) => { resolveUnmounted = resolve; }));
      const secondRender = renderPage(remoteOwner);
      fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));
      secondRender.unmount();
      resolveUnmounted({
        ok: false,
        stage: 'after-create',
        reason: 'verify_window_needed',
        staged: { ...stagedAdd, rotationId: 'rot_banner_unmount' },
      });
      await waitFor(() =>
        expect(cancelSpy).toHaveBeenCalledExactlyOnceWith({ rotation_id: 'rot_banner_unmount' }),
      );
    } finally {
      flowSpy.mockRestore();
      vi.unstubAllGlobals();
    }
  });

  it('opens Settings with the fallback note when Banner Add ends in browser_fallback on Desktop App', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('location', new URL('https://app.avibe.bot/vaults'));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__', { configurable: true, value: true });
    apiRecord.getVaultSettings = vi.fn().mockResolvedValue(singleKeySettings);
    api.listVaultSecrets.mockResolvedValue({ secrets: [] });

    const passkeyChange = await import('../../lib/vaultPasskeyChange');
    const handoff = await import('../../lib/vaultBrowserHandoff');
    const flowSpy = vi.spyOn(passkeyChange, 'runTwoPasskeysSingleWindowFlow').mockImplementationOnce(async () => {
      handoff.recordVaultPasskeyOutcome({ code: 'authorization_popup_blocked' });
      return {
        ok: false,
        stage: 'before-create',
        reason: 'browser_fallback',
        code: 'authorization_popup_blocked',
      };
    });

    try {
      renderPage(remoteOwner);
      fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.notice.oneAction }));

      expect(await screen.findByRole('dialog')).toBeTruthy();
      expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeTruthy();
    } finally {
      flowSpy.mockRestore();
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
      Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
      vi.unstubAllGlobals();
    }
  });
});
