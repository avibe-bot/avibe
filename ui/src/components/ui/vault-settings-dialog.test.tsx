// @vitest-environment jsdom

import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyStatus, VaultSettingsResult } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';

const api = vi.hoisted(() => ({
  getVaultSettings: vi.fn(),
  saveVaultSettings: vi.fn(),
  resetVaultPasskey: vi.fn(),
}));

const vault = vi.hoisted(() => ({
  lockAndResetForPolicyChange: vi.fn(),
  clearAfterPasskeyReset: vi.fn(),
}));

vi.mock('@/context/ApiContext', () => ({
  useApi: () => api,
}));

vi.mock('@/lib/useProtectedVault', () => ({
  useProtectedVault: () => vault,
}));

import { VaultSettingsDialog } from './vault-settings-dialog';

const BASE_POLICY = { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true };

function settingsResponse(passkey?: VaultPasskeyStatus): VaultSettingsResult {
  return {
    ok: true,
    settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
    policy: BASE_POLICY,
    ...(passkey !== undefined ? { passkey } : {}),
  };
}

const PASSKEY_NONE: VaultPasskeyStatus = {
  configured: false,
  protected_count: 0,
  can_reset: false,
  reset_blocked_reason: null,
  is_owner: true,
  legacy: false,
};

const PASSKEY_PROTECTED: VaultPasskeyStatus = {
  configured: true,
  protected_count: 5,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  is_owner: true,
  legacy: false,
};

const PASSKEY_EMPTY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 0,
  can_reset: true,
  reset_blocked_reason: null,
  is_owner: true,
  legacy: false,
};

const PASSKEY_LEGACY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 3,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  is_owner: true,
  legacy: true,
};

const PASSKEY_MEMBER: VaultPasskeyStatus = {
  configured: true,
  protected_count: 5,
  can_reset: false,
  reset_blocked_reason: 'not_owner',
  is_owner: false,
  legacy: false,
};

const PASSKEY_CONVERSION: VaultPasskeyStatus = {
  configured: true,
  protected_count: 0,
  can_reset: false,
  reset_blocked_reason: 'conversion_in_flight',
  is_owner: true,
  legacy: false,
};

async function renderDialog(lng: 'en' | 'zh' = 'en') {
  const i18n = createInstance();
  await i18n.use(initReactI18next).init({
    lng,
    fallbackLng: false,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  const onOpenChange = vi.fn();
  const view = render(
    <I18nextProvider i18n={i18n}>
      <VaultSettingsDialog open onOpenChange={onOpenChange} />
    </I18nextProvider>,
  );
  return { ...view, onOpenChange };
}

beforeEach(() => {
  api.getVaultSettings.mockReset();
  api.saveVaultSettings.mockReset();
  api.resetVaultPasskey.mockReset();
  vault.lockAndResetForPolicyChange.mockReset();
  vault.clearAfterPasskeyReset.mockReset();
});

afterEach(() => {
  cleanup();
});

describe('VaultSettingsDialog passkey section states', () => {
  it('renders not-configured state with setup note and no reset button or lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_NONE));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusNone)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.noteNone)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeNull();
  });

  it('renders configured state with Protected items: no reset or change button, shows lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 5 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByText(/change/i)).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('renders configured empty state for owner with Reset button and lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_EMPTY));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusEmpty)).toBeTruthy();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.reset })).toBeTruthy();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('renders legacy configured state identically without a Reset button', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_LEGACY));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 3 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('renders non-owner member state with owner-only note and no buttons', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_MEMBER));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 5 items')).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.noteMember)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeNull();
  });

  it('renders conversion-in-flight state without Reset button and with progress note', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_CONVERSION));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusEmpty)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.noteConversionInFlight)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('omits passkey section gracefully when an older server omits the passkey field', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(undefined));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.unlockWindow)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.strict)).toBeTruthy();
    expect(screen.queryByText(en.vaults.settings.passkey.title)).toBeNull();
  });
});

describe('VaultSettingsDialog passkey reset flow', () => {
  it('walks Reset -> ResetConfirm (3 facts) -> POST reset -> clearAfterPasskeyReset -> Settings with Reset badge', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_EMPTY));
    api.resetVaultPasskey.mockResolvedValue({ ok: true, reset: true, passkey: PASSKEY_NONE });
    await renderDialog('zh');

    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.reset }));

    expect(screen.getByText(zh.vaults.settings.passkey.resetDialog.subtitle)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.resetDialog.factNextSetup)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.resetDialog.factOldRemains)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.resetDialog.factStandardWorks)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.resetDialog.confirm }));

    await waitFor(() => {
      expect(api.resetVaultPasskey).toHaveBeenCalledOnce();
      expect(vault.clearAfterPasskeyReset).toHaveBeenCalledOnce();
    });

    expect(await screen.findByText(zh.vaults.settings.passkey.resetBadge)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.statusNone)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.reset })).toBeNull();
  });

  it('shows inline error on 409 conflict and refreshes live settings so Cancel reflects updated state', async () => {
    api.getVaultSettings
      .mockResolvedValueOnce(settingsResponse(PASSKEY_EMPTY))
      .mockResolvedValueOnce(settingsResponse(PASSKEY_PROTECTED));
    api.resetVaultPasskey.mockResolvedValue({
      ok: false,
      code: 'vault_passkey_reset_protected_items_exist',
      message: "This vault still has Protected items, so the passkey can't be reset.",
    });

    await renderDialog('en');

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.reset }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }));

    expect((await screen.findByRole('alert')).textContent).toBe(
      "This vault still has Protected items, so the passkey can't be reset.",
    );
    expect(vault.clearAfterPasskeyReset).not.toHaveBeenCalled();
    await waitFor(() => expect(api.getVaultSettings).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.cancel }));
    expect(screen.getByText('Set up · Protecting 5 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
  });

  it('clears resetting when dialog closes while reset is pending and fails, so reopening allows retry', async () => {
    let rejectFirst!: (reason?: unknown) => void;
    const firstReset = new Promise((_, reject) => {
      rejectFirst = reject;
    });
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_EMPTY));
    api.resetVaultPasskey
      .mockReturnValueOnce(firstReset)
      .mockResolvedValueOnce({ ok: true, reset: true, passkey: PASSKEY_NONE });

    const i18n = createInstance();
    await i18n.use(initReactI18next).init({
      lng: 'en',
      fallbackLng: false,
      resources: { en: { translation: en } },
      interpolation: { escapeValue: false },
    });
    const onOpenChange = vi.fn();
    const view = render(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.reset }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }));
    expect(api.resetVaultPasskey).toHaveBeenCalledTimes(1);

    // Close while mounted (as LazyDialogSlot does), then let the in-flight request fail.
    view.rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open={false} onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    rejectFirst(new Error('network down'));
    await Promise.resolve();
    await Promise.resolve();

    // Reopen and retry: Reset button must be enabled and succeed.
    view.rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.reset }));
    const confirm = screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);

    fireEvent.click(confirm);
    await waitFor(() => {
      expect(api.resetVaultPasskey).toHaveBeenCalledTimes(2);
      expect(vault.clearAfterPasskeyReset).toHaveBeenCalledOnce();
    });
    expect(await screen.findByText(en.vaults.settings.passkey.resetBadge)).toBeTruthy();
  });
});

describe('VaultSettingsDialog lost passkey flow', () => {
  it('shows 3 facts and Got it when Protected items exist', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    await renderDialog('en');

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.lostLink }));

    expect(screen.getByText('5 Protected items can only be opened with this passkey.')).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.protectedFactSynced)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.protectedFactStandard)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.gotIt }));
    expect(screen.getByText(en.vaults.settings.unlockWindow)).toBeTruthy();
  });

  it('transitions from Lost to ResetConfirm when vault has 0 Protected items and owner can reset', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_EMPTY));
    await renderDialog('en');

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.emptyCanReset)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction }));
    expect(screen.getByText(en.vaults.settings.passkey.resetDialog.subtitle)).toBeTruthy();
  });

  it('shows conversion-in-flight note and Got it when a move to Protected is in progress', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_CONVERSION));
    await renderDialog('en');

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.emptyConversionInFlight)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.gotIt })).toBeTruthy();
  });
});
