// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

import type { VaultSecret, VaultSourceSummary } from '@/context/ApiContext';

import { VaultsPage } from './VaultsPage';

const apiMock = {
  listVaultSecrets: vi.fn(),
  getVaultGrants: vi.fn(),
  getVaultRequests: vi.fn(),
  getVaultAudit: vi.fn(),
  getAvaultAuthorization: vi.fn(),
  getVaultSettings: vi.fn(),
  syncVaultSources: vi.fn(),
  openVaultSourceItem: vi.fn(),
  disconnectVaultSource: vi.fn(),
  connectWorkbenchEvents: vi.fn(() => () => {}),
  listSkills: vi.fn(),
};

const authState = {
  capabilities: {
    is_instance_owner: true,
    can_manage_instance: true,
    can_use_vault_secrets: true,
  },
};

vi.mock('@/context/ApiContext', () => ({
  useApi: () => apiMock,
}));

vi.mock('@/context/InstanceAuthorizationContext', () => ({
  useInstanceAuthorization: () => authState,
}));

vi.mock('@/context/ToastContext', () => ({
  useToast: () => ({ showToast: vi.fn() }),
}));

vi.mock('@/lib/useProtectedVault', () => ({
  useProtectedVault: () => ({
    status: 'locked',
    refresh: vi.fn(),
    setupPasskey: vi.fn(),
    revealProtectedSecret: vi.fn(),
  }),
  useVaultSandboxWarm: () => true,
  applyPasskeyChangedState: vi.fn(),
}));

vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));
vi.mock('../ui/vault-lock-indicator', () => ({ VaultLockIndicator: () => null }));
vi.mock('../ui/vault-key-notice', () => ({ VaultKeyNoticeBanner: () => null }));
vi.mock('../ui/avault-authorization-notice', () => ({ AvaultAuthorizationNotice: () => null }));
vi.mock('../ui/vault-pending-requests', () => ({ VaultPendingRequests: () => null }));

const mockT = (key: string, opts?: Record<string, unknown>) => {
  if (key === 'vaults.search.count') return `${opts?.count} secrets`;
  if (key === 'vaults.search.filtered') return `${opts?.visible} / ${opts?.total} secrets`;
  if (key === 'vaults.proxyHost') return `proxy · ${opts?.host}`;
  if (key === 'vaults.onepassword.groupHeading') return `1Password · ${opts?.vault}`;
  if (key === 'vaults.onepassword.entryVaultMeta') return `1Password · ${opts?.vault} · ${opts?.title}`;
  if (key === 'vaults.onepassword.noticeLimit') return `limit:${opts?.until}`;
  if (key === 'vaults.onepassword.tomorrowTime') return `tomorrow ${opts?.time}`;
  return key;
};
const mockTranslation = {
  t: mockT,
  i18n: { language: 'en', resolvedLanguage: 'en' },
};

vi.mock('react-i18next', () => ({
  useTranslation: () => mockTranslation,
  Trans: ({ i18nKey }: { i18nKey: string }) => <span>{i18nKey}</span>,
}));

const SOURCE_A = '00112233445566778899aabbccddeeff';
const SOURCE_B = 'ffeeddccbbaa99887766554433221100';

const LOCAL_SECRET: VaultSecret = {
  name: 'OPENAI_API_KEY',
  default_field: 'value',
  fields: ['value'],
  tags: ['ai'],
  kind: 'static',
  protection: 'standard',
  signer_kind: null,
  source: 'user',
  description: 'OpenAI primary',
  policy: { allowed_hosts: ['api.openai.com'] },
  last_used_at: null,
  use_count: 0,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
};

const OP_SECRET_1: VaultSecret = {
  name: 'GITHUB_WORK',
  default_field: null,
  fields: [],
  tags: ['work'],
  kind: 'static',
  protection: 'standard',
  signer_kind: null,
  source: 'op-reference',
  onepassword: {
    source_id: SOURCE_A,
    vault_id: 'va1',
    vault_title: 'Avibe',
    item_id: 'i1',
    title: 'GitHub Work',
    category: 'Login',
    fields_known: false,
  },
  policy: { allowed_hosts: ['github.com'] },
  last_used_at: null,
  use_count: 0,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
};

const OP_SECRET_2: VaultSecret = {
  name: 'PROD_DB',
  default_field: null,
  fields: [],
  tags: [],
  kind: 'static',
  protection: 'standard',
  signer_kind: null,
  source: 'op-reference',
  onepassword: {
    source_id: SOURCE_A,
    vault_id: 'va2',
    vault_title: 'Work',
    item_id: 'i2',
    title: 'Production DB',
    category: 'Database',
    fields_known: false,
  },
  policy: {},
  last_used_at: null,
  use_count: 0,
  created_at: '2026-11-01T00:00:00Z',
  updated_at: '2026-11-01T00:00:00Z',
};

const SOURCES_OK: VaultSourceSummary[] = [
  {
    source_id: SOURCE_A,
    last_look: 1800000000,
    last_code: null,
    vaults: [
      { id: 'va1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 },
      { id: 'va2', title: 'Work', state: 'active', content_version: 1, active_items: 1 },
    ],
  },
];

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/vaults']}>
      <VaultsPage />
    </MemoryRouter>,
  );
}

describe('VaultsPage 1Password groups, sync, and permissions', () => {
  afterEach(() => {
    cleanup();
  });
  beforeEach(() => {
    vi.clearAllMocks();
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true,
      value: { writeText: vi.fn().mockResolvedValue(undefined), readText: vi.fn().mockResolvedValue('') },
    });
    document.execCommand = vi.fn().mockReturnValue(true);
    authState.capabilities = {
      is_instance_owner: true,
      can_manage_instance: true,
      can_use_vault_secrets: true,
    };
    apiMock.getVaultGrants.mockResolvedValue({ ok: true, grants: [] });
    apiMock.getVaultRequests.mockResolvedValue({ ok: true, requests: [] });
    apiMock.getVaultAudit.mockResolvedValue({ ok: true, events: [] });
    apiMock.getAvaultAuthorization.mockResolvedValue({ ok: true, required: false });
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: SOURCES_OK });
    apiMock.listSkills.mockResolvedValue({ ok: true, skills: [] });
  });

  it('renders combined count, groups below ours, non-blocking sync on open, forced sync on refresh, and search across groups', async () => {
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: SOURCES_OK,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('3 secrets')).toBeTruthy();
      expect(screen.getByText('1Password · Avibe')).toBeTruthy();
      expect(screen.getByText('1Password · Work')).toBeTruthy();
    });

    // Page open triggered force:false sync beside the list.
    expect(apiMock.syncVaultSources).toHaveBeenCalledWith({ force: false });

    // 1Password row menu has ONLY Edit key (no reveal, delete, or upgrade).
    const avibeGroup = screen.getByRole('region', { name: '1Password · Avibe' });
    const rowMenuBtn = within(avibeGroup).getByRole('button', { name: 'vaults.rowActions' });
    fireEvent.click(rowMenuBtn);
    await waitFor(() => {
      const items = screen.getAllByRole('menuitem');
      expect(items).toHaveLength(1);
      expect(items[0].textContent).toContain('vaults.editSecret');
    });

    // Clicking Refresh sends force:true and re-reads list with cache:false.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.refresh' }));
    await waitFor(() => {
      expect(apiMock.syncVaultSources).toHaveBeenCalledWith({ force: true });
      expect(apiMock.listVaultSecrets).toHaveBeenCalledWith({ quiet: true, cache: false, unanswered: 'fail' });
    });

    // Searching by 1Password item title filters both lists together.
    fireEvent.change(screen.getByLabelText('vaults.search.label'), { target: { value: 'Production DB' } });
    await waitFor(() => {
      expect(screen.getByText('1 / 3 secrets')).toBeTruthy();
      expect(screen.queryByText('1Password · Avibe')).toBeNull();
      expect(screen.getByText('1Password · Work')).toBeTruthy();
    });
  });

  it('shows one account notice above multiple groups on revoked and hides owner controls for non-owners', async () => {
    authState.capabilities = {
      is_instance_owner: false,
      can_manage_instance: false,
      can_use_vault_secrets: true,
    };
    const revokedSources: VaultSourceSummary[] = [
      { ...SOURCES_OK[0], last_code: 'revoked' },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: revokedSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: false },
      sources: revokedSources,
    });

    renderPage();

    await waitFor(() => {
      // ONE notice for the whole account, NOT two.
      expect(screen.getAllByText('vaults.onepassword.noticeRefused')).toHaveLength(1);
    });
    // Non-owner without management sees NO group menu, NO New token button, and NO row edit menu (Item 12).
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.groupActionsLabel' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.menuNewToken' })).toBeNull();
    const avibeGroup = screen.getByRole('region', { name: '1Password · Avibe' });
    expect(within(avibeGroup).queryByRole('button', { name: 'vaults.rowActions' })).toBeNull();

    // Opening Import dialog hides the 1Password choice for non-owners.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.envImport.button' }));
    await waitFor(() => {
      expect(screen.getAllByText('vaults.envImport.title').length).toBeGreaterThan(0);
    });
    expect(screen.queryByRole('radiogroup', { name: 'vaults.onepassword.sourceLabel' })).toBeNull();
  });

  it('disambiguates duplicate vault names across two accounts and hides 1Password choice when capability is false', async () => {
    const secondAccountSecret: VaultSecret = {
      ...OP_SECRET_1,
      name: 'GITHUB_PERSONAL',
      onepassword: {
        ...OP_SECRET_1.onepassword!,
        source_id: SOURCE_B,
        vault_id: 'vb1',
        vault_title: 'Avibe',
        item_id: 'ib1',
      },
    };
    const twoSources: VaultSourceSummary[] = [
      {
        source_id: SOURCE_A,
        last_look: 1800000000,
        last_code: null,
        vaults: [{ id: 'va1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 }],
      },
      {
        source_id: SOURCE_B,
        last_look: 1800000000,
        last_code: null,
        vaults: [{ id: 'vb1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 }],
      },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: twoSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [OP_SECRET_1, secondAccountSecret],
      capabilities: { onepassword: false, onepassword_manage: true },
      sources: twoSources,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('1Password · Avibe')).toBeTruthy();
      expect(screen.getByText('1Password · Avibe · 2')).toBeTruthy();
    });

    // capabilities.onepassword is false -> Import dialog has NO 1Password choice.
    fireEvent.click(screen.getByRole('button', { name: 'vaults.envImport.button' }));
    await waitFor(() => {
      expect(screen.getAllByText('vaults.envImport.title').length).toBeGreaterThan(0);
    });
    expect(screen.queryByRole('radiogroup', { name: 'vaults.onepassword.sourceLabel' })).toBeNull();
  });

  it('withholds connect, group menu, and New token button when capabilities.onepassword_manage is missing even for owner', async () => {
    authState.capabilities = {
      is_instance_owner: true,
      can_manage_instance: true,
      can_use_vault_secrets: true,
    };
    const revokedSources: VaultSourceSummary[] = [
      { ...SOURCES_OK[0], last_code: 'revoked' },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: revokedSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      // Positive capability word `onepassword_manage` is absent.
      capabilities: { onepassword: true },
      sources: revokedSources,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('1Password · Avibe')).toBeTruthy();
      expect(screen.getAllByText('vaults.onepassword.noticeRefused')).toHaveLength(1);
    });
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.groupActionsLabel' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.menuNewToken' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'vaults.envImport.button' }));
    await waitFor(() => {
      expect(screen.getAllByText('vaults.envImport.title').length).toBeGreaterThan(0);
    });
    expect(screen.queryByRole('radiogroup', { name: 'vaults.onepassword.sourceLabel' })).toBeNull();
  });

  it('grows a large 1Password group 60 rows at a time via useIncrementalList (Item 6) and maps account last_code too_large to list_too_large', async () => {
    const manyEntries: VaultSecret[] = Array.from({ length: 130 }, (_, index) => ({
      ...OP_SECRET_1,
      name: `OP_ITEM_${String(index + 1).padStart(3, '0')}`,
      onepassword: {
        ...OP_SECRET_1.onepassword!,
        item_id: `item_${index + 1}`,
        title: `Entry ${index + 1}`,
      },
    }));
    // Real backend shape: `too_large` arrives on `source.last_code`, while vault state stays `active`.
    const sourcesWithLarge: VaultSourceSummary[] = [
      {
        source_id: SOURCE_A,
        last_look: 1800000000,
        last_code: 'too_large',
        vaults: [
          { id: 'va1', title: 'Avibe', state: 'active', content_version: 1, active_items: 130 },
        ],
      },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: sourcesWithLarge });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: manyEntries,
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: sourcesWithLarge,
    });

    renderPage();

    const avibeGroup = await screen.findByRole('region', { name: '1Password · Avibe' });
    expect(within(avibeGroup).getAllByRole('listitem')).toHaveLength(60);
    expect(screen.getByText('vaults.onepassword.errors.list_too_large')).toBeTruthy();
    expect(screen.queryByText('vaults.onepassword.noticeFailed')).toBeNull();

    fireEvent.click(within(avibeGroup).getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(within(avibeGroup).getAllByRole('listitem')).toHaveLength(120);

    fireEvent.click(within(avibeGroup).getByRole('button', { name: 'workbench.inbox.loadMore' }));
    expect(within(avibeGroup).getAllByRole('listitem')).toHaveLength(130);
    expect(within(avibeGroup).queryByRole('button', { name: 'workbench.inbox.loadMore' })).toBeNull();
  });

  it('shows list_too_large only inside the too_large vault group while sibling groups stay active and undimmed', async () => {
    const perVaultTooLarge: VaultSourceSummary[] = [
      {
        source_id: SOURCE_A,
        last_look: 1800000000,
        last_code: null,
        vaults: [
          { id: 'va1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 },
          { id: 'va2', title: 'Huge', state: 'too_large', content_version: null, active_items: 0 },
        ],
      },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: perVaultTooLarge });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: perVaultTooLarge,
    });

    renderPage();

    const avibeGroup = await screen.findByRole('region', { name: '1Password · Avibe' });
    const hugeGroup = screen.getByRole('region', { name: '1Password · Huge' });

    // Too-large group keeps its header, shows the ruled sentence, has no count badge and no action button.
    expect(within(hugeGroup).getByText('vaults.onepassword.errors.list_too_large')).toBeTruthy();
    expect(within(hugeGroup).queryByText('0')).toBeNull();
    expect(within(hugeGroup).queryByRole('button', { name: 'vaults.onepassword.menuNewToken' })).toBeNull();

    // Sibling active group stays normal and undimmed, with no account-level error banner above it.
    expect(within(avibeGroup).getByText('GITHUB_WORK')).toBeTruthy();
    const activeRow = within(avibeGroup).getByRole('listitem');
    expect(activeRow.className).not.toContain('opacity-60');
    expect(screen.queryByText('vaults.onepassword.noticeFailed')).toBeNull();
    expect(screen.getAllByText('vaults.onepassword.errors.list_too_large')).toHaveLength(1);
  });

  it('never lets a 1Password entry titled "github" hide own GITHUB_TOKEN and GITHUB_DEPLOY_KEY in search, keeping own list above groups (86269)', async () => {
    const githubToken: VaultSecret = {
      ...LOCAL_SECRET,
      name: 'GITHUB_TOKEN',
      description: 'Personal GitHub token',
    };
    const githubDeploy: VaultSecret = {
      ...LOCAL_SECRET,
      name: 'GITHUB_DEPLOY_KEY',
      description: 'Deploy key',
    };
    const opGithubExact: VaultSecret = {
      ...OP_SECRET_1,
      name: 'OP_GITHUB_SHARED',
      onepassword: {
        ...OP_SECRET_1.onepassword!,
        title: 'github',
      },
    };
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: SOURCES_OK });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [githubToken, githubDeploy, opGithubExact],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: SOURCES_OK,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('3 secrets')).toBeTruthy();
    });
    const listCallsBeforeSearch = apiMock.listVaultSecrets.mock.calls.length;

    fireEvent.change(screen.getByLabelText('vaults.search.label'), { target: { value: 'github' } });

    await waitFor(() => {
      expect(screen.getByText('3 / 3 secrets')).toBeTruthy();
    });
    // Client-side filter only: searching does not ask the home again.
    expect(apiMock.listVaultSecrets.mock.calls.length).toBe(listCallsBeforeSearch);

    const ownList = screen.getByRole('list', { name: 'vaults.title' });
    const avibeGroup = screen.getByRole('region', { name: '1Password · Avibe' });
    // Both own secrets stand in our own list; the 1Password entry stands in its group below.
    expect(ownList.textContent).toContain('GITHUB_TOKEN');
    expect(ownList.textContent).toContain('GITHUB_DEPLOY_KEY');
    expect(avibeGroup.textContent).toContain('OP_GITHUB_SHARED');
    expect(ownList.compareDocumentPosition(avibeGroup) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it('restores focus to the originating ⋯ button after closing New token, Disconnect, and opened entry dialogs', async () => {
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: SOURCES_OK,
    });
    apiMock.openVaultSourceItem.mockResolvedValue({
      ok: true,
      secret: { ...OP_SECRET_1, fields: ['password'], default_field: 'password', onepassword: { ...OP_SECRET_1.onepassword!, fields_known: true } },
    });

    renderPage();

    const avibeGroup = await screen.findByRole('region', { name: '1Password · Avibe' });
    const groupTrigger = within(avibeGroup).getByRole('button', { name: 'vaults.onepassword.groupActionsLabel' });

    // 1. Replace token (`换令牌`)
    fireEvent.click(groupTrigger);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'vaults.onepassword.menuNewToken' }));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.cancel' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(document.activeElement).toBe(groupTrigger);
    });

    // 2. Disconnect (`断开`)
    fireEvent.click(groupTrigger);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'vaults.onepassword.menuDisconnect' }));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: 'common.cancel' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(document.activeElement).toBe(groupTrigger);
    });

    // 3. Opened entry (`编辑密钥`)
    const rowTrigger = within(avibeGroup).getByRole('button', { name: 'vaults.rowActions' });
    fireEvent.click(rowTrigger);
    fireEvent.click(await screen.findByRole('menuitem', { name: 'vaults.editSecret' }));
    await screen.findByRole('dialog');
    fireEvent.click(screen.getByRole('button', { name: 'vaults.dialog.cancel' }));
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).toBeNull();
      expect(document.activeElement).toBe(rowTrigger);
    });
  });

  it('shows the disambiguated vault label (Avibe · 2) when opening a 1Password entry via ?edit=NAME link', async () => {
    const secondAccountSecret: VaultSecret = {
      ...OP_SECRET_1,
      name: 'GITHUB_PERSONAL',
      onepassword: {
        ...OP_SECRET_1.onepassword!,
        source_id: SOURCE_B,
        vault_id: 'vb1',
        vault_title: 'Avibe',
        item_id: 'ib1',
      },
    };
    const twoSources: VaultSourceSummary[] = [
      {
        source_id: SOURCE_A,
        last_look: 1800000000,
        last_code: null,
        vaults: [{ id: 'va1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 }],
      },
      {
        source_id: SOURCE_B,
        last_look: 1800000000,
        last_code: null,
        vaults: [{ id: 'vb1', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 }],
      },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: twoSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [OP_SECRET_1, secondAccountSecret],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: twoSources,
    });
    apiMock.openVaultSourceItem.mockResolvedValue({
      ok: true,
      secret: { ...secondAccountSecret, fields: ['password'], default_field: 'password', onepassword: { ...secondAccountSecret.onepassword!, fields_known: true } },
    });

    render(
      <MemoryRouter initialEntries={['/vaults?edit=GITHUB_PERSONAL']}>
        <VaultsPage />
      </MemoryRouter>,
    );

    const dialog = await screen.findByRole('dialog');
    expect(dialog.textContent).toContain('Avibe · 2');
  });

  it('surfaces ReadFailed (and lets Retry re-run manual refresh) when the ⟳ sync request itself fails', async () => {
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: SOURCES_OK,
    });
    apiMock.syncVaultSources
      .mockResolvedValueOnce({ ok: true, sources: SOURCES_OK })
      .mockRejectedValueOnce(new Error('network error'))
      .mockResolvedValueOnce({ ok: true, sources: SOURCES_OK });

    renderPage();

    await screen.findByRole('region', { name: '1Password · Avibe' });
    expect(screen.queryByText('waits.loadError')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'vaults.refresh' }));
    await waitFor(() => {
      expect(screen.getByText('waits.loadError')).toBeTruthy();
    });
    // Must not falsely display the 1Password account-unusable banner when entries are still usable.
    expect(screen.queryByText('vaults.onepassword.noticeFailed')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'common.retry' }));
    await waitFor(() => {
      expect(screen.queryByText('waits.loadError')).toBeNull();
    });
    expect(apiMock.syncVaultSources).toHaveBeenLastCalledWith({ force: true });
  });

  it('without a line the refresh button is free again and the page says that it could not read', async () => {
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: SOURCES_OK,
    });
    renderPage();
    await waitFor(() => expect(screen.getByText('1Password · Avibe')).toBeTruthy());
    // The line is cut: who does not say that a lost answer is a failure waits for it.
    const cut = (opts?: { unanswered?: 'fail' }) => (
      opts?.unanswered === 'fail' ? Promise.reject(new TypeError('Load failed')) : new Promise(() => {})
    );
    apiMock.syncVaultSources.mockRejectedValue(new TypeError('Load failed'));
    apiMock.listVaultSecrets.mockImplementation(cut);
    apiMock.getVaultGrants.mockImplementation((_params: unknown, opts?: { unanswered?: 'fail' }) => cut(opts));
    const button = () => screen.getByRole('button', { name: 'vaults.refresh' }) as HTMLButtonElement;
    fireEvent.click(button());
    await waitFor(() => expect(screen.getByRole('button', { name: 'common.retry' })).toBeTruthy());
    await waitFor(() => expect(button().disabled).toBe(false));
  });

  it('shows pipe_untrusted sentence with ⓘ hint and no button above dimmed groups', async () => {
    const pipeUntrustedSources: VaultSourceSummary[] = [
      { ...SOURCES_OK[0], last_code: 'pipe_untrusted' },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: pipeUntrustedSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: pipeUntrustedSources,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.errors.pipe_untrusted')).toBeTruthy();
    });
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.menuNewToken' })).toBeNull();
    const infoBtn = screen.getByRole('button', { name: 'vaults.onepassword.errors.pipe_untrusted_hint_label' });
    fireEvent.click(infoBtn);
    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.errors.pipe_untrusted_hint')).toBeTruthy();
    });
  });

  it('shows session_unavailable sentence above dimmed groups with no New token button even for owner', async () => {
    const sessionUnavailableSources: VaultSourceSummary[] = [
      { ...SOURCES_OK[0], last_code: 'session_unavailable' },
    ];
    apiMock.syncVaultSources.mockResolvedValue({ ok: true, sources: sessionUnavailableSources });
    apiMock.listVaultSecrets.mockResolvedValue({
      ok: true,
      secrets: [LOCAL_SECRET, OP_SECRET_1, OP_SECRET_2],
      capabilities: { onepassword: true, onepassword_manage: true },
      sources: sessionUnavailableSources,
    });

    renderPage();

    await waitFor(() => {
      expect(screen.getByText('vaults.onepassword.errors.session_unavailable')).toBeTruthy();
    });
    expect(screen.queryByRole('button', { name: 'vaults.onepassword.menuNewToken' })).toBeNull();
  });
});
