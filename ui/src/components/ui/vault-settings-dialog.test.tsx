// @vitest-environment jsdom

import { createInstance } from 'i18next';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyStatus, VaultSettingsResult } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import { recordVaultPasskeyOutcome } from '@/lib/vaultBrowserHandoff';
import { notifyVaultPasskeyStatusChanged } from '@/lib/vaultPasskeys';
import { getVaultSandboxPolicy } from '@/lib/vaultSandboxPolicy';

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
  hasPasskey: vi.fn(() => true),
  refresh: vi.fn().mockResolvedValue(undefined),
  unlockPasskey: vi.fn().mockResolvedValue(undefined),
}));

const applyPasskeyChangedState = vi.hoisted(() => vi.fn());
const reconcilePasskeyChangeCommit = vi.hoisted(() => vi.fn());
const runPasskeyChangeStep1 = vi.hoisted(() => vi.fn());
const runPasskeyChangeStep2 = vi.hoisted(() => vi.fn());
const runTwoPasskeysSingleWindowFlow = vi.hoisted(() => vi.fn());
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
  runTwoPasskeysSingleWindowFlow,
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
  vault.hasPasskey.mockReset().mockReturnValue(true);
  vault.refresh.mockReset().mockResolvedValue(undefined);
  vault.unlockPasskey.mockReset().mockResolvedValue(undefined);
  applyPasskeyChangedState.mockReset();
  reconcilePasskeyChangeCommit.mockReset();
  runPasskeyChangeStep1.mockReset();
  runPasskeyChangeStep2.mockReset();
  runTwoPasskeysSingleWindowFlow.mockReset();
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

  it('renders non-owner member state with Stage-1 gate-off note by default and Stage-2 note when enabled', async () => {
    vi.unstubAllEnvs();
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_MEMBER));
    await renderDialog('zh');

    expect(await screen.findByText('已设置 · 保护着 5 个条目')).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.noteMemberStage1)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.settings.passkey.noteMember)).toBeNull();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.reset })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.change })).toBeNull();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.lostLink })).toBeNull();

    cleanup();
    try {
      vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
      await renderDialog('en');
      expect(await screen.findByText('Set up · Protecting 5 items')).toBeTruthy();
      expect(screen.getByText(en.vaults.settings.passkey.noteMember)).toBeTruthy();
      expect(screen.queryByText(en.vaults.settings.passkey.noteMemberStage1)).toBeNull();
    } finally {
      vi.unstubAllEnvs();
    }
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
  beforeEach(() => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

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

    // Step 1: ChangeIntro verbatim Stage-1 copy (MUST NOT promise re-encryption!)
    expect(screen.getByText('保护档条目原样不变。')).toBeTruthy();
    expect(screen.getByText('第 1 步，共 2 步')).toBeTruthy();
    expect(screen.getByText('先用旧通行密钥确认，再创建新的。')).toBeTruthy();
    expect(screen.getByText('新的试开一次成功后，旧的才停用；在那之前旧的照常能用。')).toBeTruthy();
    expect(screen.queryByText(/重新加密/)).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: '用旧通行密钥确认' }));

    // Step 2: ChangeVerify verbatim Stage-1 copy (no re-encryption promise!)
    expect(await screen.findByText('新通行密钥已创建。')).toBeTruthy();
    expect(screen.getByText('第 2 步，共 2 步')).toBeTruthy();
    expect(screen.getByText('用新通行密钥试开一次保险库。')).toBeTruthy();
    expect(screen.getByText('试开成功才换过去；现在旧通行密钥还在用。')).toBeTruthy();
    expect(screen.queryByText(/重新加密/)).toBeNull();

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

  it('hands off Change directly to browser in the desktop app (including capable signed macOS Desktop) in Stage 1 without running WebAuthn in-webview', async () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__', { configurable: true, value: true });
    api.getVaultSettings.mockResolvedValue(settingsResponse(PASSKEY_PROTECTED));

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '更换' }));

    expect(openVaultsInBrowser).toHaveBeenCalledExactlyOnceWith({ kind: 'passkey-change' });
    expect(runPasskeyChangeStep1).not.toHaveBeenCalled();
    expect(runTwoPasskeysSingleWindowFlow).not.toHaveBeenCalled();
    expect(screen.queryByText(zh.vaults.settings.passkey.changeDialog.introAction)).toBeNull();
  });

  it('uses Stage-1 revoke_rollback_pending blocked copy (without add mention) for 1-key Change in EN and ZH', async () => {
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        ...PASSKEY_PROTECTED,
        can_change: false,
        change_blocked_reason: 'revoke_rollback_pending',
      }),
    );

    await renderDialog('en');
    const enBtn = (await screen.findByRole('button', {
      name: en.vaults.settings.passkey.change,
    })) as HTMLButtonElement;
    expect(enBtn.disabled).toBe(true);
    expect(screen.getByText(en.vaults.settings.passkey.changeBlocked.revokeRollbackPendingStage1)).toBeTruthy();
    expect(screen.queryByText(en.vaults.settings.passkey.changeBlocked.revokeRollbackPending)).toBeNull();

    cleanup();
    await renderDialog('zh');
    const zhBtn = (await screen.findByRole('button', {
      name: zh.vaults.settings.passkey.change,
    })) as HTMLButtonElement;
    expect(zhBtn.disabled).toBe(true);
    expect(screen.getByText(zh.vaults.settings.passkey.changeBlocked.revokeRollbackPendingStage1)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.settings.passkey.changeBlocked.revokeRollbackPending)).toBeNull();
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

    expect(screen.getByText('保护档条目只能用这个通行密钥打开，也只能用它更换。')).toBeTruthy();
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

describe('VaultSettingsDialog Two Independent Passkeys (Stage-1 gate vs Stage-2 management)', () => {
  afterEach(() => {
    vi.unstubAllEnvs();
  });

  const KEY_LEGACY = {
    id: 'vaf_legacy',
    provider_id: null,
    independence: 'unverified' as const,
    created_at: '2026-12-27T06:00:00.000Z',
    last_verified_at: '2026-12-28T06:00:00.000Z',
    status: 'active' as const,
    verified_browser_count: 2,
    verified_device_count: 2,
    is_legacy: true,
  };

  const KEY_ONEPW = {
    id: 'vaf_1pw',
    provider_id: '1password' as const,
    independence: 'verified' as const,
    created_at: '2026-12-28T08:00:00.000Z',
    last_verified_at: '2026-12-28T08:00:00.000Z',
    status: 'active' as const,
    verified_browser_count: 1,
    verified_device_count: 1,
    is_legacy: false,
  };

  const KEY_UNKNOWN = {
    id: 'vaf_unknown',
    provider_id: 'unknown' as const,
    independence: 'unverified' as const,
    created_at: '2026-12-28T14:20:00.000Z',
    last_verified_at: '2026-12-28T14:20:00.000Z',
    status: 'active' as const,
    verified_browser_count: 1,
    verified_device_count: 1,
    is_legacy: false,
  };

  it('defaults to add-only mode (unset): exposes [添加第二把] with 3.2.14 rollback warning, keeps 1-key [更换] unchanged, keeps 2-key read-only (no replace/revoke), and respects kill switches', async () => {
    vi.unstubAllEnvs();
    const oneKeyResp = settingsResponse({
      configured: true,
      protected_count: 5,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_LEGACY],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: true,
    });
    api.getVaultSettings.mockResolvedValue(oneKeyResp);

    // Default 1-key Owner (ZH): legacy [更换] intact + rollback warning + [添加第二把].
    await renderDialog('zh');
    await screen.findByText('已设置 · 保护着 5 个条目');
    expect(screen.getByRole('button', { name: '更换' })).toBeTruthy();
    expect(screen.getByText('加了第二把以后，就不能再退回 3.2.14 了，那一版打不开有两把钥匙的保险库。')).toBeTruthy();
    const addBtnZh = screen.getByRole('button', { name: '添加第二把' });
    expect(addBtnZh).toBeTruthy();

    runTwoPasskeysSingleWindowFlow.mockResolvedValueOnce({
      ok: false,
      stage: 'before-create',
      reason: 'cancelled',
    });
    fireEvent.click(addBtnZh);
    await waitFor(() =>
      expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledWith(
        expect.anything(),
        expect.objectContaining({ mode: 'add' }),
      ),
    );

    cleanup();
    // Default 1-key Owner (EN): exact approved rollback sentence before Add button.
    await renderDialog('en');
    await screen.findByText('Set up · Protecting 5 items');
    expect(
      screen.getByText('Once you add a second passkey, you can no longer go back to 3.2.14: that version cannot open a Vault with two.'),
    ).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Add a second one' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Change' })).toBeTruthy();

    cleanup();
    // Signed Desktop App in default add-only mode: 1-key [更换] stays routed to browser (unchanged),
    // while [添加第二把] runs directly in-app.
    (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;
    (window as unknown as { __AVIBE_DESKTOP_VAULT_PASSKEY__?: boolean }).__AVIBE_DESKTOP_VAULT_PASSKEY__ = true;
    openVaultsInBrowser.mockClear();
    runTwoPasskeysSingleWindowFlow.mockClear();
    try {
      await renderDialog('zh');
      await screen.findByText('已设置 · 保护着 5 个条目');
      fireEvent.click(screen.getByRole('button', { name: '更换' }));
      expect(openVaultsInBrowser).toHaveBeenCalledExactlyOnceWith({ kind: 'passkey-change' });
      expect(runTwoPasskeysSingleWindowFlow).not.toHaveBeenCalled();

      openVaultsInBrowser.mockClear();
      runTwoPasskeysSingleWindowFlow.mockResolvedValueOnce({
        ok: false,
        stage: 'before-create',
        reason: 'cancelled',
      });
      fireEvent.click(screen.getByRole('button', { name: '添加第二把' }));
      await waitFor(() =>
        expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledWith(
          expect.anything(),
          expect.objectContaining({ mode: 'add' }),
        ),
      );
      expect(openVaultsInBrowser).not.toHaveBeenCalled();
    } finally {
      delete (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__;
      delete (window as unknown as { __AVIBE_DESKTOP_VAULT_PASSKEY__?: boolean }).__AVIBE_DESKTOP_VAULT_PASSKEY__;
    }

    cleanup();
    // Default 1-key Owner with 0 Protected items (can_add true, can_reset true): shows rollback warning
    // + [添加第二把], disables [重置] while add is running, and deduplicates conversion_in_flight notes.
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 0,
        key_count: 1,
        max_keys: 2,
        keys: [KEY_LEGACY],
        can_add: true,
        can_change: false,
        can_reset: true,
        is_owner: true,
        legacy: false,
      }),
    );
    let resolvePendingAdd: ((value: { ok: false; stage: 'before-create'; reason: 'cancelled' }) => void) | undefined;
    runTwoPasskeysSingleWindowFlow.mockImplementationOnce(
      () =>
        new Promise((resolve) => {
          resolvePendingAdd = resolve;
        }),
    );
    await renderDialog('zh');
    await screen.findByText('已设置 · 没有保护档条目');
    expect(screen.getByText(zh.vaults.settings.passkey.addSecondRollbackNote)).toBeTruthy();
    const zeroResetBtn = screen.getByRole('button', { name: '重置' }) as HTMLButtonElement;
    const zeroAddBtn = screen.getByRole('button', { name: '添加第二把' }) as HTMLButtonElement;
    expect(zeroResetBtn.disabled).toBe(false);
    expect(zeroAddBtn.disabled).toBe(false);
    fireEvent.click(zeroAddBtn);
    await waitFor(() => expect(zeroResetBtn.disabled).toBe(true));
    resolvePendingAdd?.({ ok: false, stage: 'before-create', reason: 'cancelled' });
    await waitFor(() => expect(zeroResetBtn.disabled).toBe(false));

    cleanup();
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 0,
        key_count: 1,
        max_keys: 2,
        keys: [KEY_LEGACY],
        can_add: false,
        add_blocked_reason: 'conversion_in_flight',
        can_change: false,
        change_blocked_reason: 'conversion_in_flight',
        can_reset: false,
        reset_blocked_reason: 'conversion_in_flight',
        is_owner: true,
        legacy: false,
      }),
    );
    await renderDialog('zh');
    await screen.findByText(zh.vaults.settings.passkey.noteConversionInFlight);
    expect(screen.queryByText(zh.vaults.settings.passkey.changeBlocked.conversionInFlight)).toBeNull();
    expect((screen.getByRole('button', { name: '添加第二把' }) as HTMLButtonElement).disabled).toBe(true);

    cleanup();
    // Explicit kill switches (VITE_VAULT_TWO_PASSKEYS_MANAGE=false or VITE_VAULT_TWO_PASSKEYS_ADD=false)
    // hide [添加第二把] and rollback note completely.
    api.getVaultSettings.mockResolvedValue(oneKeyResp);
    for (const [key, value] of [
      ['VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false'],
      ['VITE_VAULT_TWO_PASSKEYS_ADD', 'false'],
    ] as const) {
      vi.unstubAllEnvs();
      vi.stubEnv(key, value);
      await renderDialog('zh');
      await screen.findByText('已设置 · 保护着 5 个条目');
      expect(screen.queryByRole('button', { name: '添加第二把' })).toBeNull();
      expect(screen.queryByText(zh.vaults.settings.passkey.addSecondRollbackNote)).toBeNull();
      cleanup();
    }
    vi.unstubAllEnvs();

    // 2-key Owner vault in default add-only mode renders both keys read-only:
    // zero [添加第二把], zero per-key [更换], zero revoke/take-away, and zero rollback warning.
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 5,
        key_count: 2,
        max_keys: 2,
        keys: [KEY_LEGACY, KEY_ONEPW],
        can_add: false,
        can_change: true,
        can_reset: false,
        is_owner: true,
        legacy: false,
      }),
    );
    await renderDialog('zh');
    expect(await screen.findByText('1Password')).toBeTruthy();
    expect(screen.getByText(/12\s*月\s*27\s*日/)).toBeTruthy();
    expect(screen.queryByRole('button', { name: '添加第二把' })).toBeNull();
    expect(screen.queryByRole('button', { name: '更换' })).toBeNull();
    expect(screen.queryByText(zh.vaults.settings.passkey.addSecondRollbackNote)).toBeNull();

    cleanup();
    // Non-owner Manager sees coarse count ONLY: zero key rows, zero buttons, zero lost link.
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 5,
        key_count: 2,
        can_add: false,
        can_change: false,
        can_reset: false,
        is_owner: false,
      }),
    );
    await renderDialog('zh');
    expect(await screen.findByText('已设置 2 把 · 保护着 5 个条目')).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.noteMemberStage1)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.settings.passkey.noteMember)).toBeNull();
    expect(screen.queryByRole('button', { name: '更换' })).toBeNull();
    expect(screen.queryByRole('button', { name: '添加第二把' })).toBeNull();
    expect(screen.queryByText(zh.vaults.settings.passkey.addSecondRollbackNote)).toBeNull();
    expect(screen.queryByRole('button', { name: '通行密钥丢了？' })).toBeNull();
  });

  it('Stage-2 Owner sees dynamic key rows, Change-only actions (no Remove), drifted-as-stopped badge, omitted redundant date subtitle, and extra authz note', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 19,
        key_count: 2,
        max_keys: 2,
        keys: [
          { ...KEY_LEGACY, last_verified_at: null },
          { ...KEY_UNKNOWN, status: 'drifted', drifted_at: null },
        ],
        extra_authz_factor_count: 1,
        revoke_rollback_pending: true,
        can_add: false,
        add_blocked_reason: 'revoke_rollback_pending',
        can_change: false,
        change_blocked_reason: 'revoke_rollback_pending',
        can_reset: false,
        is_owner: true,
        legacy: false,
      }),
    );

    await renderDialog('zh');
    expect(await screen.findByText('保护着 19 个条目')).toBeTruthy();
    expect(screen.getByText('12 月 27 日建的通行密钥')).toBeTruthy();
    // Never-verified date-named key omits the redundant second line 「12 月 27 日建的」!
    expect(screen.queryByText('12 月 27 日建的')).toBeNull();
    // Backend `drifted` renders as stopped (`已失效`) with undated fact (never shows last_verified_at as failure day).
    expect(screen.getByText('已失效')).toBeTruthy();
    expect(screen.getByText('已打不开保护档')).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.noteUnplaced)).toBeTruthy();
    expect(screen.getByText('另有 1 把通行密钥只用来批准操作，打不开保护档。')).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeTruthy();
    expect(screen.getAllByRole('button', { name: '更换' })).toHaveLength(2);
    expect(screen.queryByRole('button', { name: '移除' })).toBeNull();
    expect(screen.queryByRole('button', { name: '添加第二把' })).toBeNull();

    // Two-key Lost dialog has zero item counts.
    fireEvent.click(screen.getByRole('button', { name: '通行密钥丢了？' }));
    expect(screen.getByText(zh.vaults.settings.passkey.lostDialog.twoKeysFactSafe)).toBeTruthy();
    expect(screen.queryByText(/19 个/)).toBeNull();
  });

  it('Stage-2 [更换] opens single security window directly (ZERO Avibe intermediate dialogs) and adopts revocation even if Settings closes', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const twoKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 19,
      key_count: 2,
      max_keys: 2,
      keys: [KEY_LEGACY, KEY_ONEPW],
      can_add: false,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    const afterRevokeStatus: VaultPasskeyStatus = {
      ...twoKeyStatus,
      key_count: 1,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      can_change: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(twoKeyStatus));
    let finishFlow!: (value: unknown) => void;
    runTwoPasskeysSingleWindowFlow.mockImplementation(
      () => new Promise((resolve) => { finishFlow = resolve; }),
    );

    const view = await renderDialog('zh');
    const changeButtons = await screen.findAllByRole('button', { name: '更换' });
    fireEvent.click(changeButtons[0]);

    // Launched directly with zero intermediate Avibe dialogs (`change-intro` / `replace-step2` / `revoke-confirm`).
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(1);
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledWith(
      { api },
      expect.objectContaining({
        mode: 'replace',
        targetFactorId: KEY_LEGACY.id,
        uiContext: {
          targetKey: { providerId: undefined, createdAt: KEY_LEGACY.created_at },
          otherKey: { providerId: '1password', createdAt: KEY_ONEPW.created_at },
        },
      }),
    );
    expect(screen.queryByText('第 1 步，共 2 步')).toBeNull();

    // Even if Settings closes while revoke is in flight, successful revocation MUST still call applyPasskeyChangedState!
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });
    view.rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open={false} onOpenChange={vi.fn()} />
      </I18nextProvider>,
    );
    finishFlow({
      ok: true,
      action: 'revoked',
      wrapMeta: '{"v":1,"copies":[{"kind":"passkey","credential_id":"cred_1pw"}]}',
      passkey: afterRevokeStatus,
    });
    await waitFor(() =>
      expect(applyPasskeyChangedState).toHaveBeenCalledWith(
        '{"v":1,"copies":[{"kind":"passkey","credential_id":"cred_1pw"}]}',
      ),
    );
  });

  it('Stage-2 [添加第二把] opens single security window directly and shows exact approved noteAdded wording', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const oneKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 3,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_LEGACY],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: true,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(oneKeyStatus));
    runTwoPasskeysSingleWindowFlow.mockResolvedValue({
      ok: true,
      action: 'added',
      wrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
      passkey: {
        ...oneKeyStatus,
        key_count: 2,
        keys: [KEY_LEGACY, KEY_ONEPW],
        can_add: false,
      },
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: '添加第二把' }));

    // Zero intermediate Avibe dialog; launches single-window flow immediately.
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledWith(
      { api },
      expect.objectContaining({
        mode: 'add',
        uiContext: { firstKey: { providerId: undefined, createdAt: KEY_LEGACY.created_at } },
      }),
    );
    expect(await screen.findByText('两把通行密钥都已可用，平时用哪一把都可以打开保险库。')).toBeTruthy();
    expect(screen.getByText('已添加')).toBeTruthy();
  });

  it('applies banner handoff outcomes (success, Step-3 leave after-create, add uncertain) without open resets wiping them', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({
      lng: 'zh',
      fallbackLng: false,
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
    });
    const oneKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      keys: [KEY_LEGACY],
      can_reset: false,
      reset_blocked_reason: 'has_protected_items',
      can_change: true,
      change_blocked_reason: null,
      can_add: true,
      add_blocked_reason: null,
      staged_change_state: null,
      is_owner: true,
      legacy: true,
    };
    const addedPasskey: VaultPasskeyStatus = {
      ...oneKeyStatus,
      key_count: 2,
      can_add: false,
      add_blocked_reason: 'max_keys_reached',
      keys: [KEY_LEGACY, KEY_ONEPW],
    };

    // 1. Success from banner -> opens Settings with 已添加 badge + green line.
    api.getVaultSettings.mockResolvedValue(settingsResponse(addedPasskey));
    const first = render(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog
          open
          onOpenChange={vi.fn()}
          initialFlowOutcome={{
            id: 1,
            mode: 'add',
            beforeKeyIds: [KEY_LEGACY.id],
            outcome: { ok: true, action: 'added', wrapMeta: '{"v":1,"copies":[1,2]}', passkey: addedPasskey },
          }}
        />
      </I18nextProvider>,
    );
    expect(await screen.findByText('两把通行密钥都已可用，平时用哪一把都可以打开保险库。')).toBeTruthy();
    expect(screen.getByText('已添加')).toBeTruthy();
    // VaultsPage already called applyPasskeyChangedState before opening Settings; handoff must not duplicate it.
    expect(applyPasskeyChangedState).not.toHaveBeenCalled();
    first.unmount();

    // 2. Step-3 leave after passkey made (or Step-2 time-over with madePasskey) -> shows post-create note, no red alert.
    api.getVaultSettings.mockResolvedValue(settingsResponse(oneKeyStatus));
    const second = render(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog
          open
          onOpenChange={vi.fn()}
          initialFlowOutcome={{
            id: 2,
            mode: 'add',
            beforeKeyIds: [KEY_LEGACY.id],
            outcome: {
              ok: false,
              stage: 'after-create',
              reason: 'expired',
              code: 'passkey_rotate_expired',
            },
          }}
        />
      </I18nextProvider>,
    );
    expect(await screen.findByText('上次添加没有完成，原来的通行密钥照常能用。')).toBeTruthy();
    expect(
      screen.getByText('那次新建的那把没有用上，留着不碍事。先别去删，免得删错原来那把。'),
    ).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    second.unmount();

    // 3. Unknown outcome when adding -> opens directly on Confirming view with add title, add sentence, and 重新确认 button.
    render(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog
          open
          onOpenChange={vi.fn()}
          initialFlowOutcome={{
            id: 3,
            mode: 'add',
            beforeKeyIds: [KEY_LEGACY.id],
            outcome: {
              ok: false,
              stage: 'after-create',
              reason: 'commit_uncertain',
              code: 'commit_uncertain',
              reconcile: {
                kind: 'commit',
                mode: 'add',
                rotationId: 'rot_unc',
                oldWrapMeta: '{"v":1,"copies":[1]}',
                stagedNewWrapMeta: '{"v":1,"copies":[1,2]}',
              },
            },
          }}
        />
      </I18nextProvider>,
    );
    expect(await screen.findByRole('heading', { name: '添加第二把' })).toBeTruthy();
    expect(screen.getByText('暂时无法确认添加结果。请先保留新旧两个通行密钥，稍后重新确认。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '重新确认' })).toBeTruthy();
  });

  it('retains beforeKeyIds across banner-entry replace commit_uncertain so Check again highlights the real new passkey even when it is first', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({
      lng: 'zh',
      fallbackLng: false,
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
    });
    const newFirstKey = { ...KEY_LEGACY, id: 'vaf_new_first', is_legacy: false, provider_id: 'google_password_manager' as const };
    const afterReplacePasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 2,
      // New key is FIRST, surviving KEY_ONEPW is LAST: without preserved beforeKeyIds,
      // Check again would wrongly fall back to the last row (KEY_ONEPW).
      keys: [newFirstKey, KEY_ONEPW],
      can_reset: false,
      reset_blocked_reason: 'has_protected_items',
      can_change: true,
      change_blocked_reason: null,
      can_add: false,
      add_blocked_reason: 'max_keys_reached',
      staged_change_state: null,
      is_owner: true,
      legacy: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(afterReplacePasskey));
    reconcilePasskeyChangeCommit.mockResolvedValue({
      ok: true,
      wrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
      passkey: afterReplacePasskey,
    });

    render(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog
          open
          onOpenChange={vi.fn()}
          initialFlowOutcome={{
            id: 99,
            mode: 'replace',
            beforeKeyIds: [KEY_LEGACY.id, KEY_ONEPW.id],
            outcome: {
              ok: false,
              stage: 'after-create',
              reason: 'commit_uncertain',
              code: 'commit_uncertain',
              reconcile: {
                kind: 'commit',
                mode: 'replace',
                rotationId: 'rot_rep_unc',
                oldWrapMeta: '{"v":1,"copies":[1,2]}',
                stagedNewWrapMeta: STAGED_PAYLOAD.stagedNewWrapMeta,
              },
            },
          }}
        />
      </I18nextProvider>,
    );

    fireEvent.click(await screen.findByRole('button', { name: '重新确认' }));
    const badge = await screen.findByText('已更换');
    // The 已更换 badge MUST live inside the Google row (vaf_new_first), NOT the 1Password row!
    expect(badge.closest('li')?.textContent).toContain('Google');
    expect(badge.closest('li')?.textContent).not.toContain('1Password');
  });

  it('omits two-key replacement instruction in Lost Passkey dialog when Stage-1 management gate is off', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
    api.getVaultSettings.mockResolvedValue(
      settingsResponse({
        configured: true,
        protected_count: 3,
        key_count: 2,
        keys: [KEY_LEGACY, KEY_ONEPW],
        can_reset: false,
        reset_blocked_reason: 'has_protected_items',
        can_change: true,
        change_blocked_reason: null,
        can_add: false,
        add_blocked_reason: 'max_keys_reached',
        staged_change_state: null,
        is_owner: true,
        legacy: false,
      }),
    );

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.lostLink }));
    expect(await screen.findByText(zh.vaults.settings.passkey.lostDialog.twoKeysFactSafe)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.lostDialog.twoKeysFactBothLost)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.settings.passkey.lostDialog.twoKeysFactReplace)).toBeNull();
  });

  it('refreshes Settings live on notifyVaultPasskeyStatusChanged while open and re-enables Add/Change after rollback clears', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    const clearedPasskey: VaultPasskeyStatus = {
      ...pendingPasskey,
      revoke_rollback_pending: false,
      can_add: true,
      add_blocked_reason: null,
      can_change: true,
      change_blocked_reason: null,
    };

    api.getVaultSettings
      .mockResolvedValueOnce(settingsResponse(pendingPasskey))
      .mockResolvedValueOnce(settingsResponse(clearedPasskey));

    const { unmount } = await renderDialog('zh');
    expect(await screen.findByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeTruthy();
    expect((screen.getByRole('button', { name: '添加第二把' }) as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByRole('button', { name: '更换' }) as HTMLButtonElement).disabled).toBe(true);

    notifyVaultPasskeyStatusChanged();

    await waitFor(() => {
      expect(screen.queryByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeNull();
      expect((screen.getByRole('button', { name: '添加第二把' }) as HTMLButtonElement).disabled).toBe(false);
      expect((screen.getByRole('button', { name: '更换' }) as HTMLButtonElement).disabled).toBe(false);
    });

    unmount();
    const callsAfterUnmount = api.getVaultSettings.mock.calls.length;
    notifyVaultPasskeyStatusChanged();
    await new Promise((r) => setTimeout(r, 10));
    expect(api.getVaultSettings).toHaveBeenCalledTimes(callsAfterUnmount);
  });

  it('clicks inline Open it now to refresh (when root not loaded), unlock, and clear revoke_rollback_pending; handles cancel & errors cleanly', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 0,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: true,
      is_owner: true,
      legacy: false,
    };
    const clearedPasskey: VaultPasskeyStatus = {
      ...pendingPasskey,
      revoke_rollback_pending: false,
      can_add: true,
      add_blocked_reason: null,
      can_change: true,
      change_blocked_reason: null,
    };

    const callOrder: string[] = [];
    let loaded = false;
    vault.hasPasskey.mockImplementation(() => loaded);
    vault.refresh.mockImplementation(async () => {
      callOrder.push('refresh');
      loaded = true;
    });
    vault.unlockPasskey.mockImplementation(async () => {
      callOrder.push('unlockPasskey');
    });
    api.getVaultSettings
      .mockResolvedValueOnce(settingsResponse(pendingPasskey))
      .mockImplementationOnce(async () => {
        callOrder.push('getVaultSettings');
        return settingsResponse(clearedPasskey);
      });

    await renderDialog('zh');
    const openNowBtn = await screen.findByRole('button', { name: zh.vaults.settings.passkey.openNow });
    fireEvent.click(openNowBtn);

    await waitFor(() => {
      expect(screen.queryByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeNull();
      expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.openNow })).toBeNull();
      expect((screen.getByRole('button', { name: '添加第二把' }) as HTMLButtonElement).disabled).toBe(false);
      expect((screen.getByRole('button', { name: '更换' }) as HTMLButtonElement).disabled).toBe(false);
    });
    expect(callOrder).toEqual(['refresh', 'unlockPasskey', 'getVaultSettings']);
    cleanup();

    // User cancel stays quiet (no alarming alert); real failure shows inline error.
    vault.hasPasskey.mockReturnValue(true);
    vault.refresh.mockClear();
    vault.unlockPasskey
      .mockReset()
      .mockRejectedValueOnce(Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' }))
      .mockRejectedValueOnce(Object.assign(new Error('unlock failed'), { code: 'passkey_uv_missing' }));
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));

    await renderDialog('en');
    const enBtn = await screen.findByRole('button', { name: en.vaults.settings.passkey.openNow });
    fireEvent.click(enBtn);
    await waitFor(() => expect(vault.unlockPasskey).toHaveBeenCalledTimes(1));
    expect(vault.refresh).toHaveBeenCalledWith({ force: true, throwOnError: true });
    expect(screen.queryByRole('alert')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.openNow }));
    expect(await screen.findByRole('alert')).toBeTruthy();
  });

  it('shows friendly discoveryFailed (without calling unlockPasskey) when refresh fails to load a root, and friendly prfUnavailableUnlock on passkey_prf_unavailable', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 1,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: false,
      is_owner: true,
      legacy: false,
    };

    // (a) refresh() resolves without discovering a root (offline / sandbox unreachable) ->
    //     shows discoveryFailed, never raw "vault-not-setup", and never calls unlockPasskey().
    vault.hasPasskey.mockReturnValue(false);
    vault.refresh.mockResolvedValue(undefined);
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));

    await renderDialog('en');
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.openNow }));
    const discoveryAlert = await screen.findByRole('alert');
    expect(discoveryAlert.textContent).toBe(en.vaults.protectedUnlock.errors.discoveryFailed);
    expect(discoveryAlert.textContent).not.toContain('vault-not-setup');
    expect(vault.refresh).toHaveBeenCalledWith({ force: true, throwOnError: true });
    expect(vault.unlockPasskey).not.toHaveBeenCalled();
    cleanup();

    // (a2) refresh({ force: true, throwOnError: true }) rejects while an old root is still cached ->
    //      shows discoveryFailed and never calls unlockPasskey() against the stale root.
    vault.hasPasskey.mockReturnValue(true);
    vault.refresh.mockRejectedValueOnce(new Error('vmk-discovery-failed'));
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));

    await renderDialog('en');
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.openNow }));
    const forcedErrAlert = await screen.findByRole('alert');
    expect(forcedErrAlert.textContent).toBe(en.vaults.protectedUnlock.errors.discoveryFailed);
    expect(vault.unlockPasskey).not.toHaveBeenCalled();
    cleanup();

    // (b) unlockPasskey() rejects with passkey_prf_unavailable -> shows friendly prfUnavailableUnlock copy.
    vault.hasPasskey.mockReturnValue(true);
    vault.refresh.mockResolvedValue(undefined);
    vault.unlockPasskey.mockRejectedValueOnce(
      Object.assign(new Error('passkey-prf-unavailable'), { code: 'passkey_prf_unavailable' }),
    );
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.openNow }));
    const prfAlert = await screen.findByRole('alert');
    expect(prfAlert.textContent).toBe(zh.vaults.protectedUnlock.errors.prfUnavailableUnlock);
    expect(prfAlert.textContent).not.toContain('passkey-prf-unavailable');
    expect(prfAlert.textContent).not.toBe(zh.vaults.settings.loadFailed);
  });

  it('shows spinner and aria-busy only on Open it now while unlocking, keeping Change and Add disabled without spinners', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 1,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: false,
      is_owner: true,
      legacy: false,
    };

    let resolveUnlock!: () => void;
    vault.hasPasskey.mockReturnValue(true);
    vault.unlockPasskey.mockReturnValueOnce(new Promise<void>((resolve) => { resolveUnlock = resolve; }));
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));

    await renderDialog('zh');
    const openNowBtn = (await screen.findByRole('button', { name: zh.vaults.settings.passkey.openNow })) as HTMLButtonElement;
    const changeBtn = screen.getByRole('button', { name: zh.vaults.settings.passkey.change }) as HTMLButtonElement;
    const addBtn = screen.getByRole('button', { name: zh.vaults.settings.passkey.addSecond }) as HTMLButtonElement;

    fireEvent.click(openNowBtn);

    await waitFor(() => {
      expect(openNowBtn.disabled).toBe(true);
      expect(openNowBtn.getAttribute('aria-busy')).toBe('true');
      expect(openNowBtn.querySelector('.animate-spin')).not.toBeNull();
    });
    expect(changeBtn.disabled).toBe(true);
    expect(changeBtn.querySelector('.animate-spin')).toBeNull();
    expect(addBtn.disabled).toBe(true);
    expect(addBtn.querySelector('.animate-spin')).toBeNull();

    resolveUnlock();
    await waitFor(() => expect(openNowBtn.getAttribute('aria-busy')).toBeNull());
  });

  it('hides inline Open it now when revoke_rollback_pending is false, in desktop browser-handoff mode, or when blocked by entry issue', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: false,
      is_owner: true,
      legacy: false,
    };

    // 1. revoke_rollback_pending === false -> hidden.
    api.getVaultSettings.mockResolvedValue(settingsResponse({ ...pendingPasskey, revoke_rollback_pending: false, can_add: true, can_change: true }));
    await renderDialog('zh');
    await screen.findByText('保护着 2 个条目');
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.openNow })).toBeNull();
    cleanup();

    // 2. needsBrowserForAdd (non-capable desktop shell) -> stays visible and hands off to browser on click.
    (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));
    await renderDialog('zh');
    expect(await screen.findByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeTruthy();
    const desktopOpenNow = screen.getByRole('button', { name: zh.vaults.settings.passkey.openNow });
    fireEvent.click(desktopOpenNow);
    expect(openVaultsInBrowser).toHaveBeenCalledExactlyOnceWith({ kind: 'passkey-change' });
    expect(vault.unlockPasskey).not.toHaveBeenCalled();
    openVaultsInBrowser.mockReset();
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    cleanup();

    // 3. blockedByEntry (non-secure non-localhost address) -> hidden.
    vi.stubGlobal('location', new URL('http://192.168.1.20:5123'));
    vi.stubGlobal('isSecureContext', false);
    api.getVaultSettings.mockResolvedValue(settingsResponse(pendingPasskey));
    await renderDialog('zh');
    expect(await screen.findByText(zh.vaults.settings.passkey.noteRevokeRollbackPending)).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.vaults.settings.passkey.openNow })).toBeNull();
  });

  it('fences background passkey-status GETs so a stale response cannot overwrite a newer Strict policy save', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const pendingPasskey: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      revoke_rollback_pending: true,
      can_add: false,
      add_blocked_reason: 'revoke_rollback_pending',
      can_change: false,
      change_blocked_reason: 'revoke_rollback_pending',
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    const clearedPasskey: VaultPasskeyStatus = {
      ...pendingPasskey,
      revoke_rollback_pending: false,
      can_add: true,
      add_blocked_reason: null,
      can_change: true,
      change_blocked_reason: null,
    };
    const strictPolicy = { windowSeconds: 600, strictApprovals: true, parentValueSealAllowed: true };

    let resolveBgGet!: (res: VaultSettingsResult) => void;
    const bgGetPromise = new Promise<VaultSettingsResult>((resolve) => {
      resolveBgGet = resolve;
    });

    api.getVaultSettings
      .mockResolvedValueOnce(settingsResponse(pendingPasskey))
      .mockReturnValueOnce(bgGetPromise);
    api.saveVaultSettings.mockResolvedValueOnce({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: true, last_grant_ttl: 300 },
      policy: strictPolicy,
      passkey: pendingPasskey,
    });

    await renderDialog('en');
    const strictSwitch = (await screen.findByRole('switch', { name: en.vaults.settings.strict })) as HTMLButtonElement;
    expect(strictSwitch.getAttribute('aria-checked')).toBe('false');

    // Background passkey-status notification starts a slow GET carrying stale strictApprovals: false.
    notifyVaultPasskeyStatusChanged();
    await waitFor(() => expect(api.getVaultSettings).toHaveBeenCalledTimes(2));

    // User enables Strict approvals before that background GET finishes.
    fireEvent.click(strictSwitch);
    await waitFor(() => expect(api.saveVaultSettings).toHaveBeenCalledWith({ strict_approvals: true }));
    await waitFor(() => expect(strictSwitch.getAttribute('aria-checked')).toBe('true'));
    expect(getVaultSandboxPolicy().strictApprovals).toBe(true);

    // Now the stale background GET resolves with relaxed policy + cleared passkey state.
    resolveBgGet({
      ok: true,
      settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
      policy: BASE_POLICY,
      passkey: clearedPasskey,
    });

    // Passkey state refreshes live, while Strict control and sandbox policy mirror stay strict!
    await waitFor(() => {
      expect(screen.queryByText(en.vaults.settings.passkey.noteRevokeRollbackPending)).toBeNull();
    });
    expect(strictSwitch.getAttribute('aria-checked')).toBe('true');
    expect(getVaultSandboxPolicy().strictApprovals).toBe(true);
  });

  it('runs Add, Change, and inline Open it now in-app on a signed macOS Desktop App (__AVIBE_DESKTOP_VAULT_PASSKEY__ = true)', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;
    (window as unknown as { __AVIBE_DESKTOP_VAULT_PASSKEY__?: boolean }).__AVIBE_DESKTOP_VAULT_PASSKEY__ = true;

    const singleKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(singleKeyStatus));
    runTwoPasskeysSingleWindowFlow.mockResolvedValue({
      ok: false,
      stage: 'before-create',
      reason: 'cancelled',
    });

    await renderDialog('zh');
    const addBtn = await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond });
    expect(screen.queryByText('在浏览器中添加')).toBeNull();
    fireEvent.click(addBtn);
    await waitFor(() => expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(1));
    expect(openVaultsInBrowser).not.toHaveBeenCalled();

    const changeBtn = screen.getByRole('button', { name: zh.vaults.settings.passkey.change });
    fireEvent.click(changeBtn);
    await waitFor(() => expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(2));
    expect(openVaultsInBrowser).not.toHaveBeenCalled();
    cleanup();

    // Inline Open it now also renders and runs in-app when revoke_rollback_pending is true.
    api.getVaultSettings.mockResolvedValue(settingsResponse({
      ...singleKeyStatus,
      revoke_rollback_pending: true,
      can_add: false,
      can_change: false,
    }));
    await renderDialog('zh');
    const openNowBtn = await screen.findByRole('button', { name: zh.vaults.settings.passkey.openNow });
    fireEvent.click(openNowBtn);
    await waitFor(() => expect(vault.unlockPasskey).toHaveBeenCalledTimes(1));
    expect(openVaultsInBrowser).not.toHaveBeenCalled();
  });

  it('keeps Add label as addSecond and hands off Add and Change to browser on a non-capable Desktop App', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;

    const singleKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(singleKeyStatus));

    await renderDialog('zh');
    const addBtn = await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond });
    expect(screen.queryByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeNull();
    fireEvent.click(addBtn);
    expect(openVaultsInBrowser).toHaveBeenCalledWith({ kind: 'passkey-add' });

    const changeBtn = screen.getByRole('button', { name: zh.vaults.settings.passkey.change });
    fireEvent.click(changeBtn);
    expect(openVaultsInBrowser).toHaveBeenCalledWith({ kind: 'passkey-change' });
    expect(runTwoPasskeysSingleWindowFlow).not.toHaveBeenCalled();
  });

  it('verify_window_needed opens VaultPasskeyChangeVerifyView (mode add), completes Step 3 with new-key highlight, and cancels cleanly leaving Key 1 untouched', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    const singleKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    const twoKeyAfter: VaultPasskeyStatus = {
      ...singleKeyStatus,
      key_count: 2,
      can_add: false,
      keys: [
        KEY_ONEPW,
        {
          ...KEY_ONEPW,
          id: 'vaf_new_2',
          provider_id: 'apple_passwords',
          created_at: '2026-12-30T10:00:00Z',
        },
      ],
    };
    const stagedAdd = {
      ...STAGED_PAYLOAD,
      rotationId: 'rot_add_focus_1',
      mode: 'add' as const,
      newProviderId: 'apple_passwords',
    };

    // 1. Complete Step 3 from VaultPasskeyChangeVerifyView -> highlights new key and applies wrapMeta.
    api.getVaultSettings.mockResolvedValue(settingsResponse(singleKeyStatus));
    runTwoPasskeysSingleWindowFlow.mockResolvedValueOnce({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });
    runPasskeyChangeStep2.mockResolvedValueOnce({
      ok: true,
      changed: true,
      wrapMeta: stagedAdd.stagedNewWrapMeta,
      passkey: twoKeyAfter,
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond }));

    expect(await screen.findByText(zh.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.settings.passkey.changeDialog.step2)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.changeDialog.verifyAction }));

    expect(await screen.findByText(zh.vaults.settings.passkey.addedBadge)).toBeTruthy();
    expect(screen.getByText(zh.vaults.settings.passkey.noteAdded)).toBeTruthy();
    expect(applyPasskeyChangedState).toHaveBeenCalledWith(stagedAdd.stagedNewWrapMeta);
    cleanup();

    // 2. Cancel from VaultPasskeyChangeVerifyView -> sends /cancel and leaves Key 1 untouched with post-create note.
    api.cancelVaultPasskeyChange.mockResolvedValueOnce({ ok: true, cancelled: true, passkey: singleKeyStatus });
    runTwoPasskeysSingleWindowFlow.mockResolvedValueOnce({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond }));
    expect(await screen.findByText(zh.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.changeDialog.cancel }));

    expect(await screen.findByText(zh.vaults.settings.passkey.noteAddInterruptedCreated)).toBeTruthy();
    expect(api.cancelVaultPasskeyChange).toHaveBeenCalledWith({ rotation_id: stagedAdd.rotationId });
    cleanup();

    // 3. Settings dismissed while flow is in flight -> when verify_window_needed resolves, cancels staged rotation instead of orphaning it.
    let resolveInFlight!: (outcome: unknown) => void;
    api.cancelVaultPasskeyChange.mockClear();
    runTwoPasskeysSingleWindowFlow.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveInFlight = resolve;
      }),
    );

    const { rerender, i18n, onOpenChange } = await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond }));
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(3);

    rerender(
      <I18nextProvider i18n={i18n}>
        <VaultSettingsDialog open={false} onOpenChange={onOpenChange} />
      </I18nextProvider>,
    );
    resolveInFlight({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });
    await waitFor(() =>
      expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: stagedAdd.rotationId }),
    );
    cleanup();

    // 4. Route navigation unmounts Settings (while open=true) mid-flight -> when verify_window_needed resolves, cancels staged rotation instead of orphaning it.
    let resolveUnmounted!: (outcome: unknown) => void;
    api.cancelVaultPasskeyChange.mockClear();
    runTwoPasskeysSingleWindowFlow.mockReturnValueOnce(
      new Promise((resolve) => {
        resolveUnmounted = resolve;
      }),
    );

    const mounted = await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond }));
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(4);

    mounted.unmount();
    resolveUnmounted({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });
    await waitFor(() =>
      expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: stagedAdd.rotationId }),
    );
    cleanup();

    // 5. Second focus loss during Step-2 verify click keeps change-verify open without cancelling /stage.
    api.cancelVaultPasskeyChange.mockClear();
    runTwoPasskeysSingleWindowFlow.mockResolvedValueOnce({
      ok: false,
      stage: 'after-create',
      reason: 'verify_window_needed',
      staged: stagedAdd,
    });
    runPasskeyChangeStep2.mockResolvedValueOnce({
      ok: false,
      reason: 'verify_window_needed',
    });

    await renderDialog('zh');
    fireEvent.click(await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond }));
    expect(await screen.findByText(zh.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.changeDialog.verifyAction }));
    await waitFor(() => expect(runPasskeyChangeStep2).toHaveBeenCalledTimes(2));
    expect(screen.getByText(zh.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
    expect(api.cancelVaultPasskeyChange).not.toHaveBeenCalled();
    cleanup();

    // 6. When Settings is already open and a Banner initialFlowOutcome arrives later, adopts change-verify and cancels on close.
    api.cancelVaultPasskeyChange.mockClear();
    const alreadyOpen = await renderDialog('zh');
    await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond });
    alreadyOpen.rerender(
      <I18nextProvider i18n={alreadyOpen.i18n}>
        <VaultSettingsDialog
          open
          onOpenChange={alreadyOpen.onOpenChange}
          initialFlowOutcome={{
            id: 99,
            mode: 'add',
            beforeKeyIds: [KEY_ONEPW.id],
            outcome: {
              ok: false,
              stage: 'after-create',
              reason: 'verify_window_needed',
              staged: stagedAdd,
            },
          }}
        />
      </I18nextProvider>,
    );
    expect(await screen.findByText(zh.vaults.settings.passkey.changeDialog.verifySubtitle)).toBeTruthy();
    alreadyOpen.rerender(
      <I18nextProvider i18n={alreadyOpen.i18n}>
        <VaultSettingsDialog open={false} onOpenChange={alreadyOpen.onOpenChange} initialFlowOutcome={null} />
      </I18nextProvider>,
    );
    await waitFor(() =>
      expect(api.cancelVaultPasskeyChange).toHaveBeenCalledExactlyOnceWith({ rotation_id: stagedAdd.rotationId }),
    );
  });

  it('browser_fallback switches Settings reactively to show the fallback note and sends the next Add click to the browser', async () => {
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    (window as unknown as { __AVIBE_DESKTOP_SHELL__?: boolean }).__AVIBE_DESKTOP_SHELL__ = true;
    (window as unknown as { __AVIBE_DESKTOP_VAULT_PASSKEY__?: boolean }).__AVIBE_DESKTOP_VAULT_PASSKEY__ = true;

    const singleKeyStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 2,
      key_count: 1,
      max_keys: 2,
      keys: [KEY_ONEPW],
      can_add: true,
      can_change: true,
      can_reset: false,
      is_owner: true,
      legacy: false,
    };
    api.getVaultSettings.mockResolvedValue(settingsResponse(singleKeyStatus));
    runTwoPasskeysSingleWindowFlow.mockImplementationOnce(async () => {
      act(() => {
        recordVaultPasskeyOutcome({ code: 'authorization_popup_blocked' });
      });
      return {
        ok: false,
        stage: 'before-create',
        reason: 'browser_fallback',
        code: 'authorization_popup_blocked',
      };
    });

    await renderDialog('zh');
    const addBtn = await screen.findByRole('button', { name: zh.vaults.settings.passkey.addSecond });
    fireEvent.click(addBtn);

    // Settings re-renders immediately with the browser fallback note.
    expect(await screen.findByText(zh.vaults.settings.passkey.changeDialog.browserFallbackNote)).toBeTruthy();
    expect(openVaultsInBrowser).not.toHaveBeenCalled();

    // Next click hands off directly to the browser without retrying in-app.
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.addSecond }));
    expect(openVaultsInBrowser).toHaveBeenCalledExactlyOnceWith({ kind: 'passkey-add' });
    expect(runTwoPasskeysSingleWindowFlow).toHaveBeenCalledTimes(1);
  });
});

// Passkeys of every Avibe lie together in a password manager under names nobody can tell apart,
// and one of them may be the only key to the Protected entries. None of these strings may ever
// tell someone to delete, remove, or clean up a passkey. Any key mentioning deletion words must
// be explicitly reviewed and listed below as a warning AGAINST deleting.
const ALLOWED_DELETE_WARNING_KEYS = new Set([
  'vaults.settings.passkey.noteInterruptedCreated',
  'vaults.settings.passkey.noteAddInterruptedCreated',
  'vaults.protectedUnlock.noneOpenKeepWarning',
]);

function collectStringLeaves(value: unknown, prefix: string): Array<[string, string]> {
  if (typeof value === 'string') return [[prefix, value]];
  if (!value || typeof value !== 'object') return [];
  return Object.entries(value).flatMap(([key, child]) =>
    collectStringLeaves(child, `${prefix}.${key}`),
  );
}

it.each([
  ['zh', zh, /删|移除|清理|去掉/, /先别(?:去)?删/],
  ['en', en, /(?:delet|remov|eras)/i, /don't delete/i],
] as const)(
  'never advises deleting or removing a passkey across settings.passkey and protectedUnlock (%s)',
  (_lang, locale, mentionsDelete, warnsAgainst) => {
    const entries = [
      ...collectStringLeaves(locale.vaults.settings.passkey, 'vaults.settings.passkey'),
      ...collectStringLeaves(locale.vaults.protectedUnlock, 'vaults.protectedUnlock'),
    ];
    const offending = entries.filter(([key, text]) => {
      if (!mentionsDelete.test(text)) return false;
      return !ALLOWED_DELETE_WARNING_KEYS.has(key) || !warnsAgainst.test(text);
    });
    expect(
      offending,
      'Only explicitly reviewed warning-against-deleting keys may mention deleting/removing a passkey',
    ).toEqual([]);
  },
);
