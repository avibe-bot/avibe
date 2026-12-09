/* @vitest-environment jsdom */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { createInstance } from 'i18next';
import { I18nextProvider, initReactI18next } from 'react-i18next';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { VaultSecret } from '@/context/ApiContext';
import { VaultEnvImportDialog } from './vault-env-import-dialog';

const apiMock = vi.hoisted(() => ({
  getVaultPubkey: vi.fn(),
  createVaultSecret: vi.fn(),
  updateVaultSecretFields: vi.fn(),
}));

const protectedVaultMock = vi.hoisted(() => ({
  status: 'unlocked' as 'loading' | 'needs-setup' | 'locked' | 'unlocked' | 'error',
  error: null as string | null,
  busy: false,
  refresh: vi.fn(),
  setupPasskey: vi.fn(),
  unlock: vi.fn(),
  sealValue: vi.fn(),
  afterCreated: vi.fn(),
  discardAndRefresh: vi.fn(),
  hasPasskey: () => true,
  lockNow: vi.fn(),
  remainingMs: 60_000,
}));

vi.mock('./vault-protected-unlock', () => ({
  VaultProtectedUnlock: ({
    vault,
    onContinueInBrowser,
  }: {
    vault: { status: string };
    onContinueInBrowser?: () => void;
  }) => (
    <div
      data-testid="protected-unlock-gate"
      data-status={vault.status}
      data-has-browser-handoff={String(Boolean(onContinueInBrowser))}
    />
  ),
}));

vi.mock('./avault-authorization-notice', () => ({
  AvaultAuthorizationNotice: ({ forceVisible }: { forceVisible?: boolean }) => (
    <div data-testid="avault-auth-notice" data-force={String(Boolean(forceVisible))} />
  ),
}));

vi.mock('@/context/ApiContext', async (loadOriginal) => {
  const original = await loadOriginal<typeof import('@/context/ApiContext')>();
  return { ...original, useApi: () => apiMock };
});

vi.mock('@/lib/useProtectedVault', () => ({
  useProtectedVault: () => protectedVaultMock,
}));

vi.mock('@/lib/vaultCrypto', async () => {
  const actual = await vi.importActual<typeof import('@/lib/vaultCrypto')>('@/lib/vaultCrypto');
  return {
    ...actual,
    sealBlindBox: vi.fn(async (_plaintext: unknown, _pubkey: unknown, ctx: { name?: string }) => ({
      v: 1,
      suite: 'hpke-x25519-sha256-aes256gcm',
      enc: 'enc',
      ct: `ct-${ctx.name ?? ''}`,
    })),
  };
});

const testI18n = createInstance();
void testI18n.use(initReactI18next).init({
  lng: 'en',
  resources: { en: { translation: en }, zh: { translation: zh } },
  initAsync: false,
});

const existingSecret: VaultSecret = {
  name: 'EXISTING_APP',
  default_field: 'database_url',
  fields: ['database_url', 'redis_url'],
  tags: ['app'],
  kind: 'static',
  protection: 'standard',
  signer_kind: null,
  source: 'user',
  description: null,
  policy: {},
  last_used_at: null,
  use_count: 0,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: '2026-12-09T00:00:00Z',
};

beforeEach(() => {
  protectedVaultMock.status = 'unlocked';
  apiMock.getVaultPubkey.mockResolvedValue({ pubkey_b64: 'pk', fingerprint: 'fp' });
  apiMock.createVaultSecret.mockImplementation(
    async (payload: { name: string; default_field?: string; fields?: Array<{ name: string }> }) => ({
      ok: true,
      secret: {
        ...existingSecret,
        name: payload.name,
        default_field: payload.default_field ?? 'value',
        fields: [payload.default_field ?? 'value', ...(payload.fields ?? []).map((f) => f.name)],
      },
    }),
  );
  apiMock.updateVaultSecretFields.mockImplementation(async (name: string) => ({
    ok: true,
    secret: { ...existingSecret, name, fields: ['database_url', 'redis_url', 'new_key'] },
  }));
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.unstubAllGlobals();
});

function renderDialog(existing: VaultSecret[] = [], canUpdateExisting = true) {
  const onOpenChange = vi.fn();
  const onImported = vi.fn();
  const utils = render(
    <I18nextProvider i18n={testI18n}>
      <VaultEnvImportDialog
        open
        onOpenChange={onOpenChange}
        existingSecrets={existing}
        canUpdateExisting={canUpdateExisting}
        onImported={onImported}
      />
    </I18nextProvider>,
  );
  return { ...utils, onOpenChange, onImported };
}

describe('VaultEnvImportDialog', () => {
  it('imports pasted .env into one new Standard multi-field secret via blind boxes and shows --env-from command', async () => {
    const { onImported } = renderDialog();
    const textarea = screen.getByRole('textbox');
    fireEvent.change(textarea, {
      target: {
        value: '# demo\nDATABASE_URL=postgres://dev:pass@localhost/app\nREDIS_URL=redis://localhost:6379\nEMPTY_VAR=\n',
      },
    });

    fireEvent.click(screen.getByRole('button', { name: /3/ }));
    expect(screen.getByRole('checkbox', { name: 'database_url' }).getAttribute('aria-checked')).toBe('true');
    expect(screen.getByRole('checkbox', { name: 'redis_url' }).getAttribute('aria-checked')).toBe('true');
    expect((screen.getByRole('checkbox', { name: 'empty_var' }) as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /APP_ENV/ }));

    await waitFor(() => expect(apiMock.createVaultSecret).toHaveBeenCalledTimes(1));
    const payload = apiMock.createVaultSecret.mock.calls[0][0];
    expect(payload.name).toBe('APP_ENV');
    expect(payload.protection).toBe('standard');
    expect(payload.default_field).toBe('database_url');
    expect(payload.fields).toHaveLength(1);
    expect(payload.fields[0].name).toBe('redis_url');
    expect(payload.fields[0].record).toBe('APP_ENV.redis_url');
    expect(onImported).toHaveBeenCalledWith('APP_ENV');
    expect(screen.getByText('vibe vault run --env-from APP_ENV -- npm run dev')).toBeTruthy();
  });

  it('incrementally updates an existing static secret via updateVaultSecretFields with CAS timestamp', async () => {
    const { onImported } = renderDialog([existingSecret]);
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'DATABASE_URL=postgres://new/app\nNEW_KEY=val123456\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /2/ }));
    fireEvent.click(screen.getByRole('radio', { name: 'Update existing' }));
    // Safe default is Keep; explicitly opt into Overwrite to replace existing database_url.
    expect(screen.getByRole('checkbox', { name: 'database_url' }).getAttribute('aria-checked')).toBe('false');
    fireEvent.click(screen.getByRole('radio', { name: 'Overwrite' }));

    fireEvent.click(screen.getByRole('button', { name: /EXISTING_APP/ }));

    await waitFor(() => expect(apiMock.updateVaultSecretFields).toHaveBeenCalledTimes(1));
    const [targetName, batch] = apiMock.updateVaultSecretFields.mock.calls[0];
    expect(targetName).toBe('EXISTING_APP');
    expect(batch.expected_updated_at).toBe('2026-12-09T00:00:00Z');
    expect(batch.values.map((v: { field: string; record: string }) => [v.field, v.record])).toEqual([
      ['database_url', 'EXISTING_APP'],
      ['new_key', 'EXISTING_APP.new_key'],
    ]);
    expect(onImported).toHaveBeenCalledWith('EXISTING_APP');
  });

  it('disables Update existing when the member cannot manage existing secrets', () => {
    renderDialog([existingSecret], false);
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'DATABASE_URL=postgres://new/app\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /1/ }));
    const updateRadio = screen.getByRole('radio', { name: 'Update existing' }) as HTMLButtonElement;
    expect(updateRadio.disabled).toBe(true);
  });

  it('shows Will overwrite immediately when re-selecting an existing field under Keep policy', () => {
    renderDialog([existingSecret]);
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'DATABASE_URL=postgres://new/app\nNEW_KEY=val123456\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /2/ }));
    fireEvent.click(screen.getByRole('radio', { name: 'Update existing' }));
    fireEvent.click(screen.getByRole('radio', { name: 'Keep' }));

    const dbCheckbox = screen.getByRole('checkbox', { name: 'database_url' });
    expect(dbCheckbox.getAttribute('aria-checked')).toBe('false');
    expect(screen.getByText('Exists · kept')).toBeTruthy();
    expect(screen.queryByText('Will overwrite')).toBeNull();

    // Manually re-check existing field: warning must match the destructive write.
    fireEvent.click(dbCheckbox);
    expect(dbCheckbox.getAttribute('aria-checked')).toBe('true');
    expect(screen.getByText('Will overwrite')).toBeTruthy();
  });

  it('prepares the Protected Vault via refresh() and blocks submit until unlocked', async () => {
    vi.stubGlobal('isSecureContext', true);
    protectedVaultMock.status = 'locked';
    renderDialog([existingSecret]);
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'DATABASE_URL=postgres://new/app\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /1/ }));
    fireEvent.click(screen.getByRole('button', { name: /Protected/ }));

    await waitFor(() => expect(protectedVaultMock.refresh).toHaveBeenCalledTimes(1));
    const gate = screen.getByTestId('protected-unlock-gate');
    expect(gate.getAttribute('data-status')).toBe('locked');
    expect(gate.getAttribute('data-has-browser-handoff')).toBe('true');
    const submit = screen.getByRole('button', { name: /APP_ENV/ }) as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
  });

  it('initializes Protected tier when startProtected is set for browser handoff', async () => {
    vi.stubGlobal('isSecureContext', true);
    protectedVaultMock.status = 'locked';
    render(
      <VaultEnvImportDialog
        open
        startProtected
        onOpenChange={() => {}}
        existingSecrets={[]}
        onImported={() => {}}
      />,
    );
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'API_KEY=demo_value_12345678901234\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /1/ }));
    await waitFor(() => expect(protectedVaultMock.refresh).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId('protected-unlock-gate')).toBeTruthy();
  });

  it('shows AvaultAuthorizationNotice inline when avault requires Keychain authorization', async () => {
    apiMock.createVaultSecret.mockResolvedValueOnce({
      ok: false,
      code: 'avault_authorization_required',
      message: 'Authorize avault',
    });
    renderDialog();
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'API_KEY=demo_value_12345678901234\n' },
    });
    fireEvent.click(screen.getByRole('button', { name: /1/ }));
    fireEvent.click(screen.getByRole('button', { name: /APP_ENV/ }));

    await waitFor(() => expect(screen.getByTestId('avault-auth-notice')).toBeTruthy());
  });
});
