/* @vitest-environment jsdom */

import type { ReactNode } from 'react';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { createInstance } from 'i18next';
import { initReactI18next } from 'react-i18next';

import en from '../../i18n/en.json';
import type { VaultGrant, VaultSecret } from '../../context/ApiContext';
import { InstanceAuthorizationContext } from '../../context/InstanceAuthorizationContext';
import { OWNER_INSTANCE_CAPABILITIES } from '../../lib/sessionInfo';
import { USE_WITHOUT_MANAGE_CAPABILITIES } from '../../lib/testing/instanceRoleCapabilities';
import { RouteSurfaceActiveContext } from '../../lib/routeSurfaceActivity';
import { VaultsPage } from './VaultsPage';

const counters = vi.hoisted(() => ({
  rowTagRenders: 0,
  pendingRequestsRenders: 0,
  settingsDialogMounts: 0,
  envImportDialogMounts: 0,
  secretDialogMounts: 0,
  confirmDialogMounts: 0,
}));

vi.mock('./VaultListTags', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./VaultListTags')>();
  return {
    ...actual,
    VaultRowTags: (props: Parameters<typeof actual.VaultRowTags>[0]) => {
      counters.rowTagRenders += 1;
      return actual.VaultRowTags(props);
    },
  };
});

vi.mock('../ui/vault-pending-requests', () => ({
  VaultPendingRequests: () => {
    counters.pendingRequestsRenders += 1;
    return <div data-testid="pending-requests" />;
  },
}));

vi.mock('../ui/vault-settings-dialog', () => ({
  VaultSettingsDialog: ({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) => {
    counters.settingsDialogMounts += 1;
    return open ? (
      <div data-testid="settings-dialog">
        <button type="button" onClick={() => onOpenChange(false)}>
          Close settings
        </button>
      </div>
    ) : null;
  },
}));

vi.mock('../ui/vault-env-import-dialog', () => ({
  VaultEnvImportDialog: () => {
    counters.envImportDialogMounts += 1;
    return null;
  },
}));

vi.mock('../ui/vault-secret-dialog', () => ({
  VaultSecretDialog: ({
    open,
    editSecret,
    onCreated,
    onSaved,
  }: {
    open: boolean;
    editSecret?: VaultSecret | null;
    onCreated?: (name: string) => void;
    onSaved?: (name: string) => void;
  }) => {
    counters.secretDialogMounts += 1;
    if (!open) return null;
    return (
      <div data-testid={editSecret ? 'edit-secret-dialog' : 'add-secret-dialog'}>
        <button
          type="button"
          onClick={() => (editSecret ? onSaved?.(editSecret.name) : onCreated?.('SECRET_115'))}
        >
          {editSecret ? 'Complete save' : 'Complete create'}
        </button>
      </div>
    );
  },
}));

vi.mock('../ui/confirm-dialog', () => ({
  ConfirmDialog: () => {
    counters.confirmDialogMounts += 1;
    return null;
  },
}));

vi.mock('../ui/avault-authorization-notice', () => ({ AvaultAuthorizationNotice: () => null }));
vi.mock('../ui/vault-lock-indicator', () => ({ VaultLockIndicator: () => null }));
vi.mock('./CapabilityTabs', () => ({ CapabilityTabs: () => null }));
vi.mock('./WorkbenchPageHeader', () => ({
  WorkbenchPageHeader: ({ title, actions }: { title: ReactNode; actions?: ReactNode }) => (
    <div>
      <h1>{title}</h1>
      <div>{actions}</div>
    </div>
  ),
}));

const api = vi.hoisted(() => ({
  listVaultSecrets: vi.fn(),
  getVaultGrants: vi.fn(),
  getVaultRequests: vi.fn(),
  getVaultAudit: vi.fn(),
  connectWorkbenchEvents: vi.fn(),
  createVaultRevealContext: vi.fn(),
  deleteVaultSecret: vi.fn(),
  revokeVaultGrant: vi.fn(),
}));

vi.mock('../../context/ApiContext', async (importOriginal) => ({
  ...(await importOriginal<typeof import('../../context/ApiContext')>()),
  useApi: () => api,
}));

const showToast = vi.hoisted(() => vi.fn());
vi.mock('../../context/ToastContext', () => ({
  useToast: () => ({ showToast }),
}));

vi.mock('../../lib/useProtectedVault', () => ({
  useProtectedVault: () => ({ revealProtectedSecret: vi.fn(), status: 'locked', refresh: vi.fn(), hasPasskey: () => false }),
  useVaultSandboxWarm: () => true,
  useVaultLock: () => ({ unlocked: false, remainingMs: 0, lockNow: vi.fn() }),
}));

const testI18n = createInstance();
void testI18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en } },
  initAsync: false,
});
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: testI18n.t }),
}));

const makeSecret = (index: number): VaultSecret => ({
  name: `SECRET_${String(index).padStart(3, '0')}`,
  description: `API key ${index}`,
  kind: 'static',
  protection: 'standard',
  tags: ['prod'],
  fields: ['value'],
  default_field: 'value',
  field_types: {},
  fields_state: 'ok',
  signing_addresses: null,
  signing_curve: null,
  bitcoin_address_types: null,
  signer_kind: null,
  source: 'user',
  policy: {},
  last_used_at: index % 2 === 0 ? '2026-12-11T11:55:00Z' : null,
  use_count: index % 2 === 0 ? 3 : 0,
  created_at: new Date(Date.UTC(2026, 11, 11, 12, 0, 0) - index * 60_000).toISOString(),
  updated_at: '2026-12-11T11:55:00Z',
} as unknown as VaultSecret);

const allSecrets = Array.from({ length: 120 }, (_, i) => makeSecret(i));
const activeGrant: VaultGrant = {
  id: 'grant-1',
  status: 'active',
  expires_at: '2026-12-11T12:15:00Z',
  source_selector: { tags: ['prod'] },
  member_snapshot: ['SECRET_000'],
  member_count: 1,
  session_id: null,
} as unknown as VaultGrant;

const ownerAuth = {
  remote: false,
  instanceKind: 'personal' as const,
  instanceRole: 'owner' as const,
  capabilities: OWNER_INSTANCE_CAPABILITIES,
};

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['setInterval', 'clearInterval', 'setTimeout', 'clearTimeout', 'Date'],
    now: Date.UTC(2026, 11, 11, 12, 0, 0),
  });
  counters.rowTagRenders = 0;
  counters.pendingRequestsRenders = 0;
  counters.settingsDialogMounts = 0;
  counters.envImportDialogMounts = 0;
  counters.secretDialogMounts = 0;
  counters.confirmDialogMounts = 0;

  api.listVaultSecrets.mockResolvedValue({ secrets: allSecrets, capabilities: { totp_standard: true, totp_protected: true } });
  api.getVaultGrants.mockResolvedValue({ grants: [activeGrant] });
  api.getVaultRequests.mockResolvedValue({ requests: [] });
  api.getVaultAudit.mockResolvedValue({ events: [] });
  api.connectWorkbenchEvents.mockImplementation(({ onEventBridgeStatus }: { onEventBridgeStatus?: (s: { connected: boolean }) => void }) => {
    onEventBridgeStatus?.({ connected: true });
    return () => undefined;
  });
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('VaultsPage scale & render isolation', () => {
  it('progressively slices 120 secrets, mounts closed dialogs on first open, and isolates 1s grant ticks & row menus to O(1)', async () => {
    render(
      <InstanceAuthorizationContext.Provider value={ownerAuth}>
        <MemoryRouter initialEntries={['/vaults?sort=name']}>
          <RouteSurfaceActiveContext.Provider value>
            <VaultsPage />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Initial mount renders 60 rows (not 120) while count badge reports all 120.
    expect(screen.getByText('SECRET_000')).toBeTruthy();
    expect(screen.getByText('SECRET_059')).toBeTruthy();
    expect(screen.queryByText('SECRET_060')).toBeNull();
    expect(screen.getByRole('status').textContent).toContain('120');

    // Closed dialogs are NOT mounted prior to first open.
    expect(counters.settingsDialogMounts).toBe(0);
    expect(counters.envImportDialogMounts).toBe(0);
    expect(counters.secretDialogMounts).toBe(0);
    expect(counters.confirmDialogMounts).toBe(0);

    // 1. Five separate 1-second active-grant ticks must trigger 0 SecretRow re-renders and 0 PendingRequestsSection re-renders.
    counters.rowTagRenders = 0;
    counters.pendingRequestsRenders = 0;
    for (let tick = 0; tick < 5; tick += 1) {
      act(() => {
        vi.advanceTimersByTime(1_000);
      });
    }
    expect(counters.rowTagRenders).toBe(0);
    expect(counters.pendingRequestsRenders).toBe(0);

    // 2. Opening one row's actions menu re-renders ONLY that 1 SecretRow (not the other 59).
    counters.rowTagRenders = 0;
    counters.pendingRequestsRenders = 0;
    const actionButtons = screen.getAllByRole('button', { name: testI18n.t('vaults.rowActions') });
    fireEvent.click(actionButtons[0]);
    expect(counters.rowTagRenders).toBe(1);
    expect(counters.pendingRequestsRenders).toBe(0);

    // Close the menu: only that 1 row re-renders.
    counters.rowTagRenders = 0;
    fireEvent.click(actionButtons[0]);
    expect(counters.rowTagRenders).toBe(1);

    // 3. Opening & closing Settings mounts VaultSettingsDialog on demand with 0 SecretRow re-renders.
    counters.rowTagRenders = 0;
    counters.pendingRequestsRenders = 0;
    fireEvent.click(screen.getByRole('button', { name: 'Vault settings' }));
    expect(counters.settingsDialogMounts).toBe(1);
    expect(screen.getByTestId('settings-dialog')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Close settings' }));
    expect(counters.rowTagRenders).toBe(0);
    expect(counters.pendingRequestsRenders).toBe(0);

    // 4. Subsequent 1s tick after closing settings does NOT re-render the closed dialog either.
    const mountsAfterClose = counters.settingsDialogMounts;
    act(() => {
      vi.advanceTimersByTime(1_000);
    });
    expect(counters.settingsDialogMounts).toBe(mountsAfterClose);
    expect(counters.rowTagRenders).toBe(0);

    // 5. Clicking Load More appends the remaining 60 rows without re-rendering the initial 60 rows.
    counters.rowTagRenders = 0;
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    expect(screen.getByText('SECRET_119')).toBeTruthy();
    expect(counters.rowTagRenders).toBe(60);

    // 6. Search searches the full 120-secret inventory and finds SECRET_115 immediately.
    const searchInput = screen.getByRole('textbox', { name: testI18n.t('vaults.search.label') });
    fireEvent.change(searchInput, { target: { value: 'SECRET_115' } });
    expect(screen.getByText('SECRET_115')).toBeTruthy();
    expect(screen.queryByText('SECRET_000')).toBeNull();
  });

  it('auto-expands the progressive slice on ?reveal= and keeps the row mounted after closing its menu', async () => {
    render(
      <InstanceAuthorizationContext.Provider value={ownerAuth}>
        <MemoryRouter initialEntries={['/vaults?sort=name&reveal=SECRET_115']}>
          <RouteSurfaceActiveContext.Provider value>
            <VaultsPage />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );

    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });

    // Even before clicking Load More, SECRET_115 is visible so its reveal menu can open cleanly.
    expect(screen.getByText('SECRET_115')).toBeTruthy();

    // Closing the row menu must NOT snap visibleCount back to 60 and unmount SECRET_115.
    const actionButtons = screen.getAllByRole('button', { name: testI18n.t('vaults.rowActions') });
    fireEvent.click(actionButtons[115]);
    expect(screen.getByText('SECRET_115')).toBeTruthy();
  });

  it('auto-expands the progressive slice on ?edit= for both Managers and Editors and on create/save', async () => {
    const editorAuth = {
      remote: true,
      instanceKind: 'organization' as const,
      instanceRole: 'member' as const,
      capabilities: USE_WITHOUT_MANAGE_CAPABILITIES,
    };

    // 1. Editor with ?edit=SECRET_115 (cannot open edit dialog, but row must be revealed in list).
    render(
      <InstanceAuthorizationContext.Provider value={editorAuth}>
        <MemoryRouter initialEntries={['/vaults?sort=name&edit=SECRET_115']}>
          <RouteSurfaceActiveContext.Provider value>
            <VaultsPage />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('SECRET_115')).toBeTruthy();
    cleanup();

    // 2. Manager with ?edit=SECRET_115 opens edit dialog and keeps SECRET_115 mounted after saving.
    render(
      <InstanceAuthorizationContext.Provider value={ownerAuth}>
        <MemoryRouter initialEntries={['/vaults?sort=name&edit=SECRET_115']}>
          <RouteSurfaceActiveContext.Provider value>
            <VaultsPage />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId('edit-secret-dialog')).toBeTruthy();
    expect(screen.getByText('SECRET_115')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Complete save' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('SECRET_115')).toBeTruthy();
    cleanup();

    // 3. Creating a secret that sorts past index 60 keeps it visible in the rendered slice.
    render(
      <InstanceAuthorizationContext.Provider value={ownerAuth}>
        <MemoryRouter initialEntries={['/vaults?sort=name']}>
          <RouteSurfaceActiveContext.Provider value>
            <VaultsPage />
          </RouteSurfaceActiveContext.Provider>
        </MemoryRouter>
      </InstanceAuthorizationContext.Provider>,
    );
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.queryByText('SECRET_115')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: testI18n.t('vaults.add') }));
    fireEvent.click(screen.getByRole('button', { name: 'Complete create' }));
    await act(async () => {
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByText('SECRET_115')).toBeTruthy();
  });
});
