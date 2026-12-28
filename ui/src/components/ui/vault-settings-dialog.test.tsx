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
  beginVaultPasskeyChange: vi.fn(),
  authorizeVaultPasskeyChange: vi.fn(),
  stageVaultPasskeyChange: vi.fn(),
  commitVaultPasskeyChange: vi.fn(),
  cancelVaultPasskeyChange: vi.fn(),
  getVaultVmk: vi.fn(),
}));

const vault = vi.hoisted(() => ({
  lockAndResetForPolicyChange: vi.fn(),
  clearAfterPasskeyReset: vi.fn(),
}));

const applyPasskeyChangedState = vi.hoisted(() => vi.fn());
const reconcilePasskeyChangeCommit = vi.hoisted(() => vi.fn());
const runPasskeyChangeStep1 = vi.hoisted(() => vi.fn());
const runPasskeyChangeStep2 = vi.hoisted(() => vi.fn());
const openVaultsInBrowser = vi.hoisted(() => vi.fn());

vi.mock('@/context/ApiContext', () => ({
  useApi: () => api,
}));

vi.mock('@/lib/useProtectedVault', () => ({
  useProtectedVault: () => vault,
  applyPasskeyChangedState,
}));

vi.mock('@/lib/vaultPasskeyChange', async (original) => ({
  ...await original<typeof import('@/lib/vaultPasskeyChange')>(),
  reconcilePasskeyChangeCommit,
  runPasskeyChangeStep1,
  runPasskeyChangeStep2,
}));

vi.mock('@/lib/vaultBrowserHandoff', async (original) => ({
  ...await original<typeof import('@/lib/vaultBrowserHandoff')>(),
  openVaultsInBrowser,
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
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

const PASSKEY_PROTECTED: VaultPasskeyStatus = {
  configured: true,
  protected_count: 5,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

const PASSKEY_EMPTY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 0,
  can_reset: true,
  reset_blocked_reason: null,
  can_change: false,
  change_blocked_reason: 'no_protected_items',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

const PASSKEY_LEGACY: VaultPasskeyStatus = {
  configured: true,
  protected_count: 3,
  can_reset: false,
  reset_blocked_reason: 'protected_items_exist',
  can_change: true,
  change_blocked_reason: null,
  staged_change_state: null,
  is_owner: true,
  legacy: true,
};

const PASSKEY_MEMBER: VaultPasskeyStatus = {
  configured: true,
  protected_count: 5,
  can_reset: false,
  reset_blocked_reason: 'not_owner',
  can_change: false,
  change_blocked_reason: 'not_owner',
  staged_change_state: null,
  is_owner: false,
  legacy: false,
};

const PASSKEY_CONVERSION: VaultPasskeyStatus = {
  configured: true,
  protected_count: 0,
  can_reset: false,
  reset_blocked_reason: 'conversion_in_flight',
  can_change: false,
  change_blocked_reason: 'conversion_in_flight',
  staged_change_state: null,
  is_owner: true,
  legacy: false,
};

const STAGED_PAYLOAD = {
  rotationId: 'rot_test_1234567890',
  verifyContext: {
    v: 1 as const,
    purpose: 'vault-passkey-rotate-verify' as const,
    rotationId: 'rot_test_1234567890',
    challengeId: 'vop_verify_1',
    nonce: 'nonce_1234567890abcd',
    expiresAt: '2026-12-17T21:05:00.000Z',
    rpId: 'sandbox.avibe.bot',
    origin: 'https://sandbox.avibe.bot',
    vaultHost: 'max-app.avibe.bot',
    protectedCount: 5,
    oldRootSha256: '1'.repeat(64),
    serverNonce: 'srv_nonce_1234567890',
    newRootSha256: '2'.repeat(64),
    factor: { factorId: 'vaf_new', credentialId: 'bmV3' },
  },
  stagedNewWrapMeta: '{"v":2,"copies":[{"kind":"passkey","credential_id":"bmV3"}]}',
  sampleRecord: {
    name: 'STRIPE_LIVE_KEY',
    ciphertext: 'Y3Q=',
    nonce: 'AAAAAAAAAAAAAAAA',
    wrap_meta: '{"v":2}',
  },
  oldWrapMeta: '{"v":2,"copies":[{"kind":"passkey","credential_id":"b2xk"}]}',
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
  return { ...view, onOpenChange, i18n };
}

beforeEach(() => {
  vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
  vi.stubGlobal('isSecureContext', true);
  vi.stubGlobal('crypto', { subtle: {} });
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
  api.getVaultSettings.mockReset();
  api.saveVaultSettings.mockReset();
  api.resetVaultPasskey.mockReset();
  api.cancelVaultPasskeyChange.mockReset().mockResolvedValue({ ok: true, cancelled: true, passkey: PASSKEY_PROTECTED });
  vault.lockAndResetForPolicyChange.mockReset();
  vault.clearAfterPasskeyReset.mockReset();
  applyPasskeyChangedState.mockReset();
  reconcilePasskeyChangeCommit.mockReset();
  runPasskeyChangeStep1.mockReset();
  runPasskeyChangeStep2.mockReset();
  openVaultsInBrowser.mockReset();
});

afterEach(() => {
  cleanup();
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
  vi.unstubAllGlobals();
});

describe('VaultSettingsDialog passkey section states', () => {
  it('renders not-configured state with setup note and no reset/change button or lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_NONE));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusNone)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.noteNone)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.change })).toBeNull();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeNull();
  });

  it('renders configured state with Protected items: Change button enabled, no Reset button, shows lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 5 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    const changeBtn = screen.getByRole('button', { name: en.vaults.settings.passkey.change }) as HTMLButtonElement;
    expect(changeBtn.disabled).toBe(false);
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('omits Change button when an older server omits can_change', async () => {
    const olderPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 5,
      can_reset: false,
      reset_blocked_reason: 'protected_items_exist',
      is_owner: true,
      legacy: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(olderPasskey));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 5 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.change })).toBeNull();
  });

  it.each([
    ['conversion_in_flight', en.vaults.settings.passkey.changeBlocked.conversionInFlight],
    ['sandbox_unsupported', en.vaults.settings.passkey.changeBlocked.sandboxUnsupported],
    ['legacy_registration_missing', en.vaults.settings.passkey.changeBlocked.legacyRegistrationMissing],
    ['factor_unavailable', en.vaults.settings.passkey.changeBlocked.factorUnavailable],
  ] as const)('disables Change button and shows calm reason when blocked by %s', async (reason, expectedText) => {
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        ...PASSKEY_PROTECTED,
        can_change: false,
        change_blocked_reason: reason,
      }),
    );
    await renderDialog('en');

    const changeBtn = (await screen.findByRole('button', {
      name: en.vaults.settings.passkey.change,
    })) as HTMLButtonElement;
    expect(changeBtn.disabled).toBe(true);
    expect(screen.getByText(expectedText)).toBeTruthy();
  });

  it('renders configured empty state for owner with Reset button and lost link', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_EMPTY));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusEmpty)).toBeTruthy();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.reset })).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.change })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('renders legacy configured state with enabled Change button when can_change is true', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_LEGACY));
    await renderDialog('en');

    expect(await screen.findByText('Set up · Protecting 3 items')).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    const changeBtn = screen.getByRole('button', { name: en.vaults.settings.passkey.change }) as HTMLButtonElement;
    expect(changeBtn.disabled).toBe(false);
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it('renders non-owner member state with owner-only change/reset note and no buttons', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_MEMBER));
    await renderDialog('zh');

    expect(await screen.findByText('已设置 · 保护着 5 个条目')).toBeTruthy();
    expect(screen.getByText('只有所有者能更换或重置。')).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.change })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.lostLink })).toBeNull();
  });

  it('renders conversion-in-flight state without Reset button and with progress note', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_CONVERSION));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.passkey.statusEmpty)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.noteConversionInFlight)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink })).toBeTruthy();
  });

  it.each(['pending', 'authorized', 'staged'] as const)(
    'renders neutral interrupted note ONLY (never unused-passkey deletion advice) when server reports staged_change_state=%s',
    async (stagedState) => {
      api.getVaultSettings.mockResolvedValue(
        settingsResponse({ ...PASSKEY_PROTECTED, staged_change_state: stagedState }),
      );
      await renderDialog('zh');

      expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
      expect(screen.queryByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeNull();
    },
  );

  it('omits passkey section gracefully when an older server omits the passkey field', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(undefined));
    await renderDialog('en');

    expect(await screen.findByText(en.vaults.settings.unlockWindow)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.strict)).toBeTruthy();
    expect(screen.queryByText(en.vaults.settings.passkey.title)).toBeNull();
  });
});

describe('VaultSettingsDialog passkey change flow', () => {
  it('walks Settings -> ChangeIntro -> Step 1 -> ChangeVerify -> Step 2 -> Confirming -> Changed with verbatim ZH copy', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });

    let finishStep2!: (value: unknown) => void;
    runPasskeyChangeStep2.mockImplementation(
      (_deps: unknown, _staged: unknown, callbacks?: { onConfirming?: () => void }) => {
        callbacks?.onConfirming?.();
        return new Promise((resolve) => {
          finishStep2 = resolve;
        });
      },
    );

    await renderDialog('zh');

    fireEvent.click(await screen.findByRole('button', { name: '更换' }));

    // Step 1: ChangeIntro verbatim copy
    expect(screen.getByText('5 个保护档条目原样不变。')).toBeTruthy();
    expect(screen.getByText('第 1 步，共 2 步')).toBeTruthy();
    expect(screen.getByText('先用旧通行密钥确认，再创建新的。')).toBeTruthy();
    expect(screen.getByText('新的试开一次成功后，旧的才停用；在那之前旧的照常能用。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));

    // Step 2: ChangeVerify verbatim copy
    expect(await screen.findByText('新通行密钥已创建。')).toBeTruthy();
    expect(screen.getByText('第 2 步，共 2 步')).toBeTruthy();
    expect(screen.getByText('用新通行密钥试开一次保险库。')).toBeTruthy();
    expect(screen.getByText('试开成功才换过去；现在旧通行密钥还在用。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '用新通行密钥试开' }));

    // Confirming view while reconciling
    const status = await screen.findByRole('status');
    expect(status.textContent).toContain('正在确认结果…');

    finishStep2({
      ok: true,
      changed: true,
      wrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
      passkey: PASSKEY_PROTECTED,
    });

    // Returned to Settings with Changed badge & note
    expect(await screen.findByText('已更换')).toBeTruthy();
    expect(screen.getByText('新的通行密钥已经在用，旧的留着不碍事。请在你的每台设备上都打开一次保险库，确认能用。')).toBeTruthy();
    expect(applyPasskeyChangedState).toHaveBeenCalledExactlyOnceWith(STAGED_PAYLOAD.stagedNewWrapMeta);
  });

  it('cancels Step 1 before create -> returns to Settings with interrupted note only', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({
      ok: false,
      stage: 'before-create',
      reason: 'cancelled',
      code: 'authorization_cancelled',
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));

    expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
    expect(screen.queryByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeNull();
  });

  it('cancels Step 2 -> shows interrupted-created when /cancel returns ok:true, and falls back to interrupted (no delete advice) when /cancel fails', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));
    expect(await screen.findByText('新通行密钥已创建。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '取消' }));

    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({
      rotation_id: STAGED_PAYLOAD.rotationId,
    });
    expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
    expect(screen.getByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeTruthy();

    // Now simulate /cancel failing: MUST fall back to neutral `interrupted` without delete advice.
    cleanup();
    api.cancelVaultPasskeyChange.mockReset().mockRejectedValueOnce(new Error('network down'));
    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));
    expect(await screen.findByText('新通行密钥已创建。')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: '取消' }));

    expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
    expect(screen.queryByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeNull();
  });

  it('handles uncertain unchanged commit -> returns to Settings with interrupted-created note', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });
    runPasskeyChangeStep2.mockResolvedValue({
      ok: false,
      reason: 'commit_uncertain_unchanged',
      code: 'commit_uncertain_unchanged',
      passkey: PASSKEY_PROTECTED,
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));
    await screen.findByText('新通行密钥已创建。');

    fireEvent.click(screen.getByRole('button', { name: '用新通行密钥试开' }));

    expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
    expect(screen.getByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeTruthy();
    expect(applyPasskeyChangedState).not.toHaveBeenCalled();
  });

  it('stays in neutral uncertain view (never advises deleting new passkey) and resolves on Check again', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });
    runPasskeyChangeStep2.mockResolvedValue({
      ok: false,
      reason: 'commit_uncertain',
      code: 'commit_uncertain',
    });
    reconcilePasskeyChangeCommit.mockResolvedValue({
      ok: true,
      outcome: 'changed',
      wrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
      passkey: PASSKEY_PROTECTED,
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));
    await screen.findByText('新通行密钥已创建。');

    fireEvent.click(screen.getByRole('button', { name: '用新通行密钥试开' }));

    // Must stay in Confirming view with neutral "keep both" warning — NEVER delete advice!
    expect(await screen.findByText('暂时无法确认更换结果。请先保留新旧两个通行密钥，稍后重新确认。')).toBeTruthy();
    expect(screen.queryByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeNull();
    expect(screen.queryByText('上次更换没有完成，旧通行密钥照常能用。')).toBeNull();
    expect(applyPasskeyChangedState).not.toHaveBeenCalled();
    expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();

    // Clicking 重新确认 re-runs reconciliation and finishes cleanly.
    fireEvent.click(screen.getByRole('button', { name: '重新确认' }));

    expect(await screen.findByText('已更换')).toBeTruthy();
    expect(screen.getByText('新的通行密钥已经在用，旧的留着不碍事。请在你的每台设备上都打开一次保险库，确认能用。')).toBeTruthy();
    expect(reconcilePasskeyChangeCommit).toHaveBeenCalledExactlyOnceWith({
      api,
      rotationId: STAGED_PAYLOAD.rotationId,
      oldWrapMeta: STAGED_PAYLOAD.oldWrapMeta,
      stagedNewWrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
    });
    expect(applyPasskeyChangedState).toHaveBeenCalledExactlyOnceWith(STAGED_PAYLOAD.stagedNewWrapMeta);
  });

  it('sends scoped /cancel when closing the dialog while in change-verify', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });

    const { onOpenChange } = await renderDialog('en');
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.change }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.changeDialog.introAction }));
    expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.common.close }));

    expect(onOpenChange).toHaveBeenCalledWith(false);
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({
      rotation_id: STAGED_PAYLOAD.rotationId,
    });
  });

  it.each([
    ['cancelled', 'authorization_cancelled'],
    ['proof_mismatch', 'proof_mismatch'],
  ] as const)('sends scoped /cancel on terminal non-uncertain Step 2 failure (%s)', async (reason, code) => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    runPasskeyChangeStep1.mockResolvedValue({ ok: true, staged: STAGED_PAYLOAD });
    runPasskeyChangeStep2.mockResolvedValue({ ok: false, reason, code });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));
    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));
    await screen.findByText('新通行密钥已创建。');

    fireEvent.click(screen.getByRole('button', { name: '用新通行密钥试开' }));

    expect(await screen.findByText('上次更换没有完成，旧通行密钥照常能用。')).toBeTruthy();
    expect(screen.getByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。')).toBeTruthy();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({
      rotation_id: STAGED_PAYLOAD.rotationId,
    });
  });

  it('hands off Change directly to browser in the desktop app without running WebAuthn in-webview', async () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));

    expect(openVaultsInBrowser).toHaveBeenCalledExactlyOnceWith({ kind: 'passkey-change' });
    expect(runPasskeyChangeStep1).not.toHaveBeenCalled();
  });

  it('clears changing when dialog closes mid-flight so reopening allows retry', async () => {
    let resolveFirst!: (value: unknown) => void;
    runPasskeyChangeStep1
      .mockReturnValueOnce(
        new Promise((resolve) => {
          resolveFirst = resolve;
        }),
      )
      .mockResolvedValueOnce({ ok: true, staged: STAGED_PAYLOAD });
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));

    const { rerender, i18n, onOpenChange } = await renderDialog('en');
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.change }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.changeDialog.introAction }));
    expect(runPasskeyChangeStep1).toHaveBeenCalledTimes(1);

    rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open={false} onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    resolveFirst({ ok: false, stage: 'before-create', reason: 'cancelled' });
    await Promise.resolve();
    await Promise.resolve();

    rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.change }));
    const startBtn = screen.getByRole('button', {
      name: en.vaults.settings.passkey.changeDialog.introAction,
    }) as HTMLButtonElement;
    expect(startBtn.disabled).toBe(false);
    fireEvent.click(startBtn);
    expect(await screen.findByText(en.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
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

    const { rerender, i18n, onOpenChange } = await renderDialog('en');

    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.reset }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }));
    expect(api.resetVaultPasskey).toHaveBeenCalledTimes(1);

    // Close while mounted (as LazyDialogSlot does), then let the in-flight request fail.
    rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open={false} onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    rejectFirst(new Error('network down'));
    await Promise.resolve();
    await Promise.resolve();

    // Reopen and retry: Reset button must be enabled and succeed.
    rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.reset }));
    const confirm = screen.getByRole('button', {
      name: en.vaults.settings.passkey.resetDialog.confirm,
    }) as HTMLButtonElement;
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
  it('shows 3 facts (including change clause) and Got it when Protected items exist', async () => {
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));
    await renderDialog('zh');

    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.lostLink }));

    expect(screen.getByText('5 个保护档条目只能用这个通行密钥打开，也只能用它更换。')).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.lostDialog.protectedFactSynced)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.lostDialog.protectedFactStandard)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.lostDialog.resetAction })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.lostDialog.gotIt }));
    expect(screen.getByText(zh.vaults.settings.unlockWindow)).toBeTruthy();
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

// Passkeys of every Avibe lie together in a password manager under names nobody can tell apart, and one of
// them may be the only key to the Protected entries. So none of these sentences tells anyone to delete one.
it.each([
  ['zh', zh, /删/, /先别去删/],
  ['en', en, /\b(delete|remove)\b/i, /don't delete/i],
] as const)('never advises deleting a passkey (%s)', (_lang, locale, mentions, warnsAgainst) => {
  const sentences = (value: object): string[] =>
    Object.values(value).flatMap((entry) => (typeof entry === 'string' ? [entry] : sentences(entry)));
  const about = sentences(locale.vaults.settings.passkey).filter((sentence) => mentions.test(sentence));
  expect(about.filter((sentence) => !warnsAgainst.test(sentence))).toEqual([]);
});
