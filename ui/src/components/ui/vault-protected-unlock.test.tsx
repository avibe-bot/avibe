// @vitest-environment jsdom

import { webcrypto } from 'node:crypto';
import type { ComponentProps } from 'react';
import { createInstance } from 'i18next';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { I18nextProvider, initReactI18next } from 'react-i18next';
import { afterEach, describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyStatus } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';

const optionalApiState = vi.hoisted(() => ({
  current: undefined as
    | {
        getVaultSettings: ReturnType<typeof vi.fn>;
        resetVaultPasskey: ReturnType<typeof vi.fn>;
      }
    | undefined,
}));

vi.mock('@/context/apiContextInstance', async (original) => ({
  ...await original<typeof import('@/context/apiContextInstance')>(),
  useOptionalApi: () => optionalApiState.current,
}));

const mockProtectedCopies = vi.hoisted(() => ({ current: [] as Array<{ credentialId: string | null; index: number }> }));
const mockReportDrifted = vi.hoisted(() => vi.fn());

vi.mock('@/lib/vaultPasskeys', async (original) => ({
  ...await original<typeof import('@/lib/vaultPasskeys')>(),
  getProtectedVaultCopies: () => mockProtectedCopies.current,
  getProtectedVaultWrapMeta: () => '{"v":1,"copies":[{"kind":"passkey","credential_id":"cred-0"},{"kind":"passkey","credential_id":"cred-1"}]}',
  reportProtectedPasskeyDrifted: mockReportDrifted,
}));

import { VaultProtectedUnlock } from './vault-protected-unlock';

type Vault = ComponentProps<typeof VaultProtectedUnlock>['vault'];

function lockedVault(status: 'needs-setup' | 'locked'): Vault {
  const forbidden = vi.fn(async (): Promise<never> => { throw new Error('No credential or key operations in this test'); });
  return {
    status,
    error: null,
    setError: vi.fn(),
    refresh: forbidden,
    setupPasskey: forbidden,
    unlockPasskey: forbidden,
    sealValue: forbidden,
    signProtectedRequest: forbidden,
    approveProtectedRelease: forbidden,
    revealProtectedSecret: forbidden,
    afterCreated: forbidden,
    lock: forbidden,
    lockAndResetForPolicyChange: forbidden,
    clearAfterPasskeyReset: forbidden,
    discardAndRefresh: forbidden,
    hasPasskey: () => status === 'locked',
    passkeyUsableHere: () => status === 'locked',
  };
}

afterEach(() => {
  optionalApiState.current = undefined;
  cleanup();
  vi.unstubAllGlobals();
});

// Both statuses use the shared entry notice. Independent EN/ZH expectations protect
// the loopback/remote distinction; key parity cannot detect misleading advice.
// Make all other prerequisites valid, then restore only WebCrypto to prove it —
// not an earlier address/secure-context rejection — selected this notice.
const locales = [
  {
    lng: 'en',
    title: 'Protected Vault is unavailable in this browser context',
    setup: 'Add a passkey',
    unlock: 'Unlock with passkey',
    guidance: 'Use a compatible browser. On the computer running Avibe, open Vaults from localhost or 127.0.0.1; on other devices, use your HTTPS avibe.bot address. LAN HTTP addresses (such as 192.168.x.x) are not supported.',
  },
  {
    lng: 'zh',
    title: '当前浏览器环境无法使用受保护的 Vault',
    setup: '添加通行密钥',
    unlock: '用 passkey 解锁',
    guidance: '请使用兼容的浏览器。在运行 Avibe 的电脑上，通过 localhost 或 127.0.0.1 打开保险库；在其他设备上，使用你的 HTTPS avibe.bot 地址。不支持局域网 HTTP 地址（如 192.168.x.x）。',
  },
] as const;

describe('entry notice takes precedence over stale vault status', () => {
  it.each(['checking', 'error', 'unlocked'] as const)('does not spin, retry or claim availability for %s at LAN HTTP', async (status) => {
    vi.stubGlobal('location', new URL('http://192.0.2.1:5123'));
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } } });
    const vault = { ...lockedVault('locked'), status };
    const dismiss = vi.fn();
    render(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={vault} onDismiss={dismiss} /></I18nextProvider>);
    expect(screen.getByText(en.vaults.entry.addressTitle)).toBeTruthy();
    expect(screen.queryByText(en.vaults.protectedUnlock.checking)).toBeNull();
    expect(screen.queryByText(en.vaults.protectedUnlock.unlocked)).toBeNull();
    expect(screen.queryByText(en.vaults.protectedUnlock.retry)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.protectedUnlock.cancel }));
    expect(dismiss).toHaveBeenCalledOnce();
    expect(vault.setupPasskey).not.toHaveBeenCalled();
  });
});

// A desktop app whose in-app passkey step failed may have left this page checking, unlocked or in
// error. Nothing runs here any more, so the panel offers the browser, where the step starts over.
describe('browser hand-off takes precedence over stale vault status', () => {
  afterEach(() => {
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
  });

  it.each(['checking', 'error', 'unlocked'] as const)('offers the browser instead of %s in the desktop app', async (status) => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } } });
    const vault = { ...lockedVault('locked'), status };
    const continueInBrowser = vi.fn();
    render(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={vault} onContinueInBrowser={continueInBrowser} /></I18nextProvider>);
    expect(screen.getByText(en.vaults.protectedUnlock.browserNote)).toBeTruthy();
    expect(screen.queryByText(en.vaults.protectedUnlock.checking)).toBeNull();
    expect(screen.queryByText(en.vaults.protectedUnlock.unlocked)).toBeNull();
    expect(screen.queryByText(en.vaults.protectedUnlock.retry)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.protectedUnlock.openInBrowser }));
    expect(continueInBrowser).toHaveBeenCalledOnce();
  });
});

describe.each(['needs-setup', 'locked'] as const)('protected vault %s entry guidance', (status) => {
  it.each(locales)('renders actionable, loopback-aware $lng guidance only while WebCrypto is missing, without starting a ceremony', async ({ lng, guidance, title, setup, unlock }) => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', { subtle: undefined });
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({
      lng,
      fallbackLng: false,
      resources: { en: { translation: en }, zh: { translation: zh } },
      interpolation: { escapeValue: false },
    });
    const vault = lockedVault(status);
    const panel = <I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={vault} /></I18nextProvider>;
    const view = render(panel);

    expect(screen.getByText(title)).toBeTruthy();
    expect(screen.getByText(guidance)).toBeTruthy();
    expect(screen.queryAllByRole('button')).toEqual([]);
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(vault.setupPasskey).not.toHaveBeenCalled();

    vi.stubGlobal('crypto', webcrypto);
    // A new element forces the real component to reassess; no helper is mocked.
    view.rerender(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={vault} /></I18nextProvider>);
    expect(screen.queryByText(guidance)).toBeNull();
    expect(screen.queryByText(title)).toBeNull();
    const action = screen.getByRole('button', { name: status === 'needs-setup' ? setup : unlock }) as HTMLButtonElement;
    if (status === 'needs-setup') {
      expect(action.disabled).toBe(true);
      fireEvent.click(screen.getByRole('checkbox'));
    }
    expect(action.disabled).toBe(false);
    // lockedVault shares one forbidden spy across discovery, setup, unlock and
    // every key/value operation, so this asserts all stay untouched after recovery.
    expect(vault.setupPasskey).not.toHaveBeenCalled();
  });
});

describe('a passkey without the encryption Protected needs', () => {
  it.each([
    ['en', en, 'needs-setup', en.vaults.protectedUnlock.errors.prfUnavailable],
    ['en', en, 'locked', en.vaults.protectedUnlock.errors.prfUnavailableUnlock],
    ['zh', zh, 'needs-setup', zh.vaults.protectedUnlock.errors.prfUnavailable],
    ['zh', zh, 'locked', zh.vaults.protectedUnlock.errors.prfUnavailableUnlock],
  ] as const)('(%s, %s): setup says where to save a new passkey; unlock says the vault is still locked', async (lng, translation, status, expected) => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng, resources: { [lng]: { translation } } });
    render(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={{ ...lockedVault(status), error: 'passkey-prf-unavailable' }} /></I18nextProvider>);
    expect(screen.getByText(expected)).toBeTruthy();
  });
});

// When a failed in-app step moves the panel to the browser hand-off, the control the user pressed
// is gone (a seed-phrase wallet's launch button, Add a passkey) and focus falls to the page. It
// lands on the hand-off's action, described by its sentence; focus that is elsewhere stays there.
describe('browser hand-off after an in-app failure', () => {
  async function fallbackPanel() {
    vi.resetModules();
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__', { configurable: true, value: true });
    const { VaultProtectedUnlock: Panel } = await import('./vault-protected-unlock');
    const { recordVaultPasskeyOutcome } = await import('@/lib/vaultBrowserHandoff');
    recordVaultPasskeyOutcome({ code: 'seal_hd_failed' });
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'en', resources: { en: { translation: en } } });
    return (vault: Vault) => render(<I18nextProvider i18n={i18n}><Panel vault={vault} onContinueInBrowser={vi.fn()} /></I18nextProvider>);
  }

  afterEach(() => {
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VAULT_PASSKEY__');
  });

  it('lands focus that fell to the page on the hand-off action', async () => {
    const renderPanel = await fallbackPanel();
    (document.activeElement as HTMLElement | null)?.blur();
    renderPanel({ ...lockedVault('locked'), status: 'unlocked' });
    const action = screen.getByRole('button', { name: en.vaults.protectedUnlock.openInBrowser });
    expect(document.activeElement).toBe(action);
    expect(action.getAttribute('aria-describedby')).toBe(screen.getByText(en.vaults.protectedUnlock.browserFallbackNote).id);
  });

  it('leaves focus that is elsewhere where it is', async () => {
    const renderPanel = await fallbackPanel();
    const field = document.createElement('input');
    document.body.appendChild(field);
    field.focus();
    renderPanel(lockedVault('needs-setup'));
    expect(document.activeElement).toBe(field);
    field.remove();
  });
});

describe('lost passkey dialog from VaultProtectedUnlock', () => {
  const settingsWith = (passkey: VaultPasskeyStatus) => ({
    ok: true,
    settings: { unlock_window_seconds: 600, strict_approvals: false, last_grant_ttl: 300 },
    policy: { windowSeconds: 600, strictApprovals: false, parentValueSealAllowed: true },
    passkey,
  });

  async function renderLocked(passkey: VaultPasskeyStatus, clearAfterPasskeyReset = vi.fn()) {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const getVaultSettings = vi.fn().mockResolvedValue(settingsWith(passkey));
    const resetVaultPasskey = vi.fn().mockResolvedValue({
      ok: true,
      reset: true,
      passkey: { configured: false, protected_count: 0, can_reset: false, reset_blocked_reason: null, is_owner: true, legacy: false },
    });
    optionalApiState.current = { getVaultSettings, resetVaultPasskey };
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({
      lng: 'en',
      fallbackLng: false,
      resources: { en: { translation: en } },
      interpolation: { escapeValue: false },
    });
    const vault = { ...lockedVault('locked'), clearAfterPasskeyReset };
    render(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={vault} secretName="STRIPE_LIVE_KEY" /></I18nextProvider>);
    return { getVaultSettings, resetVaultPasskey, clearAfterPasskeyReset };
  }

  it('walks Lost -> ResetConfirm -> clears vault to needs-setup when 0 Protected items exist', async () => {
    const clearAfterPasskeyReset = vi.fn();
    const { resetVaultPasskey } = await renderLocked(
      { configured: true, protected_count: 0, can_reset: true, reset_blocked_reason: null, is_owner: true, legacy: false },
      clearAfterPasskeyReset,
    );

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(await screen.findByText(en.vaults.settings.passkey.lostDialog.emptyCanReset)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction }));
    expect(screen.getByText(en.vaults.settings.passkey.resetDialog.subtitle)).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }));
    await waitFor(() => {
      expect(resetVaultPasskey).toHaveBeenCalledOnce();
      expect(clearAfterPasskeyReset).toHaveBeenCalledOnce();
    });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  });

  it('shows 3 facts and Got it when Protected items exist', async () => {
    await renderLocked({
      configured: true,
      protected_count: 2,
      can_reset: false,
      reset_blocked_reason: 'protected_items_exist',
      is_owner: true,
      legacy: false,
    });

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(await screen.findByText('Protected entries open only with this passkey, and only it can change them.')).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.protectedFactSynced)).toBeTruthy();
    expect(screen.getByText(en.vaults.settings.passkey.lostDialog.protectedFactStandard)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.gotIt })).toBeTruthy();
  });

  it('shows owner-only message and Got it for a non-owner member with 0 Protected items', async () => {
    await renderLocked({
      configured: true,
      protected_count: 0,
      can_reset: false,
      reset_blocked_reason: 'not_owner',
      is_owner: false,
      legacy: false,
    });

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(await screen.findByText(en.vaults.settings.passkey.lostDialog.emptyMember)).toBeTruthy();
    expect(screen.queryByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction })).toBeNull();
    expect(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.gotIt })).toBeTruthy();
  });

  it('clears resetting when dialog closes while reset is pending and fails, so reopening allows retry', async () => {
    let rejectFirst!: (reason?: unknown) => void;
    const firstReset = new Promise((_, reject) => {
      rejectFirst = reject;
    });
    const clearAfterPasskeyReset = vi.fn();
    const { resetVaultPasskey } = await renderLocked(
      { configured: true, protected_count: 0, can_reset: true, reset_blocked_reason: null, is_owner: true, legacy: false },
      clearAfterPasskeyReset,
    );
    resetVaultPasskey
      .mockReturnValueOnce(firstReset)
      .mockResolvedValueOnce({
        ok: true,
        reset: true,
        passkey: { configured: false, protected_count: 0, can_reset: false, reset_blocked_reason: null, is_owner: true, legacy: false },
      });

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction }));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }));
    expect(resetVaultPasskey).toHaveBeenCalledTimes(1);

    // Close via close button while reset is in flight, then reject the pending request.
    fireEvent.click(screen.getByRole('button', { name: en.common.close }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    rejectFirst(new Error('network down'));
    await Promise.resolve();
    await Promise.resolve();

    // Reopen and retry: confirm button must not be stuck disabled.
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    fireEvent.click(await screen.findByRole('button', { name: en.vaults.settings.passkey.lostDialog.resetAction }));
    const confirm = screen.getByRole('button', { name: en.vaults.settings.passkey.resetDialog.confirm }) as HTMLButtonElement;
    expect(confirm.disabled).toBe(false);

    fireEvent.click(confirm);
    await waitFor(() => {
      expect(resetVaultPasskey).toHaveBeenCalledTimes(2);
      expect(clearAfterPasskeyReset).toHaveBeenCalledOnce();
    });
  });

  it('clears stale lostPasskey on reopen so a failed reload shows the error alert instead of old status', async () => {
    const { getVaultSettings } = await renderLocked({
      configured: true,
      protected_count: 2,
      can_reset: false,
      reset_blocked_reason: 'protected_items_exist',
      is_owner: true,
      legacy: false,
    });

    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));
    expect(await screen.findByText('Protected entries open only with this passkey, and only it can change them.')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostDialog.gotIt }));
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());

    getVaultSettings.mockRejectedValueOnce(new Error('settings unavailable'));
    fireEvent.click(screen.getByRole('button', { name: en.vaults.settings.passkey.lostLink }));

    expect((await screen.findByRole('alert')).textContent).toBe('settings unavailable');
    expect(screen.queryByText('Protected entries open only with this passkey, and only it can change them.')).toBeNull();
  });
});

describe('plain-language passkey unlock failure copy', () => {
  it.each([
    ['en', en, 'passkey_wrong_credential', "That isn't this vault's passkey. Try again with another one."],
    ['zh', zh, 'passkey_wrong_credential', '这不是这个保险库的通行密钥。再试一次，换一把。'],
    ['en', en, 'passkey_uv_missing', "Verification didn't finish. Try again."],
    ['zh', zh, 'passkey_uv_missing', '验证没有完成，再试一次。'],
    ['en', en, 'passkey_prf_mismatch', "This device can't open the vault: verification worked, but the passkey gave a different result. Use another of your devices for now."],
    ['zh', zh, 'passkey_prf_mismatch', '这台设备打不开保险库：验证成功了，但通行密钥算出的结果变了。先用你的其他设备打开。'],
  ] as const)('(%s, %s) renders verbatim copy in the existing error slot with no new buttons', async (lng, translation, code, expected) => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng, resources: { [lng]: { translation } } });
    const baseVault = lockedVault('locked');
    const baseline = render(<I18nextProvider i18n={i18n}><VaultProtectedUnlock vault={baseVault} /></I18nextProvider>);
    const baselineButtons = screen.getAllByRole('button').length;
    baseline.unmount();

    const setError = vi.fn();
    const unlockPasskey = vi.fn().mockRejectedValue(Object.assign(new Error('sandbox raw message'), { code }));
    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...baseVault, unlockPasskey, setError, error: code }} />
      </I18nextProvider>,
    );
    expect(screen.getByText(expected)).toBeTruthy();
    expect(screen.getAllByRole('button')).toHaveLength(baselineButtons);

    fireEvent.click(screen.getByRole('button', { name: translation.vaults.protectedUnlock.unlockWithPasskey }));
    await waitFor(() => expect(setError).toHaveBeenLastCalledWith(expected));
  });
});

describe('Two Independent Passkeys unlock failover & none-open screens', () => {
  afterEach(() => {
    mockProtectedCopies.current = [];
    mockReportDrifted.mockReset();
    optionalApiState.current = undefined;
    cleanup();
    vi.unstubAllGlobals();
  });

  it('offers 改用 <另一把> 继续 with preferredCredentialId on 2-key PRF mismatch, reports /drifted, and shows both-fail screen if second key also fails', async () => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    mockProtectedCopies.current = [
      { credentialId: 'cred-0', index: 0 },
      { credentialId: 'cred-1', index: 1 },
    ];
    optionalApiState.current = {
      getVaultSettings: vi.fn().mockResolvedValue({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 5,
          key_count: 2,
          is_owner: true,
          can_reset: false,
          keys: [
            {
              id: 'vaf_0',
              provider_id: null,
              independence: 'unverified',
              created_at: '2026-12-27T06:00:00.000Z',
              last_verified_at: '2026-12-28T06:00:00.000Z',
              status: 'active',
              verified_browser_count: 1,
              verified_device_count: 1,
              is_legacy: true,
            },
            {
              id: 'vaf_1',
              provider_id: '1password',
              independence: 'verified',
              created_at: '2026-12-28T08:00:00.000Z',
              last_verified_at: '2026-12-28T08:00:00.000Z',
              status: 'active',
              verified_browser_count: 1,
              verified_device_count: 1,
              is_legacy: false,
            },
          ],
        },
      }),
      resetVaultPasskey: vi.fn(),
    };

    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });
    const setError = vi.fn();
    const unlockPasskey = vi
      .fn()
      .mockRejectedValueOnce(
        Object.assign(new Error('prf mismatch'), {
          code: 'passkey_prf_mismatch',
          diagnostics: { factor_match: 'matched', copy_index: 0 },
        }),
      )
      .mockRejectedValueOnce(
        Object.assign(new Error('prf mismatch 2'), {
          code: 'passkey_prf_mismatch',
          diagnostics: { factor_match: 'matched', copy_index: 1 },
        }),
      );

    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...lockedVault('locked'), unlockPasskey, setError }} secretName="STRIPE_LIVE_KEY" />
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));

    // Drift reported for copy 0 bound to the attempted root, and failover CTA names 1Password.
    await waitFor(() =>
      expect(mockReportDrifted).toHaveBeenCalledWith(
        optionalApiState.current,
        0,
        '{"v":1,"copies":[{"kind":"passkey","credential_id":"cred-0"},{"kind":"passkey","credential_id":"cred-1"}]}',
      ),
    );
    const failoverBtn = await screen.findByRole('button', { name: /改用 1Password 继续/ });
    expect(screen.getByText('12 月 27 日建的通行密钥打不开保护档了')).toBeTruthy();

    // Clicking failover passes preferredCredentialId of the OTHER copy (`cred-1`).
    // 1. Cancelling Face ID once on Key B stays silent on prf-mismatch-other pointing to Key B (`cred-1`),
    //    NEVER forgetting Key A failed and NEVER offering Key A (`cred-0`)!
    // 2. A non-cancel failure (e.g. timeout) ALSO keeps prf-mismatch-other pointing to Key B AND
    //    shows an inline error alert on the card instead of silently stopping.
    unlockPasskey.mockReset();
    unlockPasskey
      .mockRejectedValueOnce(Object.assign(new Error('cancelled'), { code: 'passkey_cancelled' }))
      .mockRejectedValueOnce(Object.assign(new Error('operation-cancelled'), { code: 'unlock_failed' }))
      .mockRejectedValueOnce(Object.assign(new Error('timed out'), { code: 'sandbox_timeout' }))
      .mockRejectedValueOnce(
        Object.assign(new Error('second key drifted'), {
          code: 'passkey_prf_mismatch',
          diagnostics: { factor_match: 'matched', copy_index: 1 },
        }),
      );

    fireEvent.click(failoverBtn);
    await waitFor(() => expect(unlockPasskey).toHaveBeenNthCalledWith(1, { preferredCredentialId: 'cred-1' }));
    const stillOtherBtn = await screen.findByRole('button', { name: /改用 1Password 继续/ });
    expect(screen.getByText('12 月 27 日建的通行密钥打不开保护档了')).toBeTruthy();
    expect(screen.queryByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey })).toBeNull();
    expect(setError).not.toHaveBeenCalledWith(expect.any(String));

    // Clicking Cancel on the security window's own unlock card (`unlock_failed: operation-cancelled`)
    // also stays silent on prf-mismatch-other (never leaks raw English `operation-cancelled`).
    fireEvent.click(stillOtherBtn);
    await waitFor(() => expect(unlockPasskey).toHaveBeenNthCalledWith(2, { preferredCredentialId: 'cred-1' }));
    expect(await screen.findByRole('button', { name: /改用 1Password 继续/ })).toBeTruthy();
    expect(setError).not.toHaveBeenCalledWith(expect.any(String));

    // Non-cancel failure on Key B keeps prf-mismatch-other AND reports the error on the card.
    fireEvent.click(screen.getByRole('button', { name: /改用 1Password 继续/ }));
    await waitFor(() => expect(unlockPasskey).toHaveBeenNthCalledWith(3, { preferredCredentialId: 'cred-1' }));
    expect(await screen.findByRole('button', { name: /改用 1Password 继续/ })).toBeTruthy();
    expect(setError).toHaveBeenCalledWith(expect.any(String));

    // Pressing it again STILL targets Key B (`cred-1`), NEVER Key A (`cred-0`), and when Key B
    // also fails with `passkey_prf_mismatch`, transitions to "两把通行密钥都打不开保护档".
    fireEvent.click(screen.getByRole('button', { name: /改用 1Password 继续/ }));
    await waitFor(() => expect(unlockPasskey).toHaveBeenNthCalledWith(4, { preferredCredentialId: 'cred-1' }));
    expect(unlockPasskey).not.toHaveBeenCalledWith({ preferredCredentialId: 'cred-0' });

    // When the second key also fails, shows exact both-fail screen (no delete advice!)
    // AND keeps the lost-passkey dialog mounted so clicking 通行密钥丢了？ opens it.
    expect(await screen.findByText('两把通行密钥都打不开保护档')).toBeTruthy();
    expect(screen.getByText('先别删任何一把通行密钥。')).toBeTruthy();
    expect(screen.getByRole('button', { name: '再试一次' })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.settings.passkey.lostLink }));
    expect(await screen.findByRole('dialog')).toBeTruthy();
    expect(await screen.findByText(zh.vaults.settings.passkey.lostDialog.twoKeysFactSafe)).toBeTruthy();
  });

  it('keeps normal unlock button on repeated 2-key cancels (NEVER claims keys failed), offers other key as secondary option, and shows only-fail screen on 1-key PRF mismatch', async () => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });

    // Cancel Face ID TWICE with 2 keys -> MUST keep normal unlock button, offer other passkey as
    // a second choice, and NEVER render 「两把通行密钥都打不开保护档」!
    mockProtectedCopies.current = [
      { credentialId: 'cred-0', index: 0 },
      { credentialId: 'cred-1', index: 1 },
    ];
    const unlockCancel = vi
      .fn()
      .mockRejectedValueOnce(Object.assign(new Error('cancelled 1'), { code: 'passkey_cancelled' }))
      .mockRejectedValueOnce(Object.assign(new Error('cancelled 2'), { code: 'passkey_cancelled' }))
      .mockResolvedValueOnce(undefined);
    const view = render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...lockedVault('locked'), unlockPasskey: unlockCancel, setError: vi.fn() }} />
      </I18nextProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    // Normal unlock button stays visible alongside secondary "use other passkey" button!
    expect(await screen.findByRole('button', { name: /改用另一把继续/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey })).toBeTruthy();

    // Cancel a second time -> STILL never claims keys are broken!
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    await waitFor(() => expect(unlockCancel).toHaveBeenCalledTimes(2));
    expect(screen.queryByText('两把通行密钥都打不开保护档')).toBeNull();
    expect(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey })).toBeTruthy();

    // Choosing the secondary failover button passes preferredCredentialId of the other copy.
    fireEvent.click(screen.getByRole('button', { name: /改用另一把继续/ }));
    await waitFor(() => expect(unlockCancel).toHaveBeenNthCalledWith(3, { preferredCredentialId: 'cred-1' }));
    view.unmount();

    // 1-key PRF mismatch -> exact only-fail screen
    mockProtectedCopies.current = [{ credentialId: 'cred-only', index: 0 }];
    const unlockOnlyFail = vi.fn().mockRejectedValueOnce(
      Object.assign(new Error('prf mismatch'), { code: 'passkey_prf_mismatch' }),
    );
    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...lockedVault('locked'), unlockPasskey: unlockOnlyFail, setError: vi.fn() }} />
      </I18nextProvider>,
    );
    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    expect(await screen.findByText('这把通行密钥打不开保护档了')).toBeTruthy();
    expect(screen.getByText('先别删任何一把通行密钥。')).toBeTruthy();
  });

  it('gates the setup panel second-passkey promise behind isTwoPasskeysAddEnabled', async () => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });

    // Default (unset): add-second-passkey is open, so setup promises adding a second one in settings.
    vi.unstubAllEnvs();
    const defaultView = render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={lockedVault('needs-setup')} />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarningTwoKeys)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarning)).toBeNull();
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyAckTwoKeys)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.protectedUnlock.passkeyAck)).toBeNull();
    defaultView.unmount();

    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
    const stage1 = render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={lockedVault('needs-setup')} />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarning)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarningTwoKeys)).toBeNull();
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyAck)).toBeTruthy();
    stage1.unmount();

    vi.unstubAllEnvs();
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_ADD', 'false');
    const addOff = render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={lockedVault('needs-setup')} />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarning)).toBeTruthy();
    expect(screen.queryByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarningTwoKeys)).toBeNull();
    addOff.unmount();

    vi.unstubAllEnvs();
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'true');
    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={lockedVault('needs-setup')} />
      </I18nextProvider>,
    );
    expect(screen.getByText(zh.vaults.protectedUnlock.passkeyUnrecoverableWarningTwoKeys)).toBeTruthy();
    vi.unstubAllEnvs();
  });

  it('never guesses a named key when passkey_prf_mismatch omits copy_index (keeps both keys selectable) and transitions to both-fail when driftedCopyIndices names both', async () => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });

    mockProtectedCopies.current = [
      { index: 0, credentialId: 'cred-0' },
      { index: 1, credentialId: 'cred-1' },
    ];
    optionalApiState.current = {
      getVaultSettings: vi.fn().mockResolvedValue({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 2,
          key_count: 2,
          is_owner: true,
          keys: [
            { id: 'vaf_0', provider_id: null, created_at: '2026-12-27T06:00:00.000Z', is_legacy: true },
            { id: 'vaf_1', provider_id: '1password', created_at: '2026-12-28T08:00:00.000Z', is_legacy: false },
          ],
        },
      }),
    };

    const setError = vi.fn();
    const unlockPasskey = vi
      .fn()
      // 1. Unnamed PRF mismatch (`factor_match !== 'matched'`, no `copy_index`): MUST NOT blame copy 0!
      .mockRejectedValueOnce(
        Object.assign(new Error('unnamed mismatch'), {
          code: 'passkey_prf_mismatch',
          diagnostics: { factor_match: 'unmatched' },
        }),
      )
      // 2. Multi-failed error carrying `driftedCopyIndices: [0, 1]`: MUST report both & show both-fail!
      .mockRejectedValueOnce(
        Object.assign(new Error('both failed'), {
          code: 'passkey_prf_mismatch',
          driftedCopyIndices: [0, 1],
        }),
      );

    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...lockedVault('locked'), unlockPasskey, setError }} />
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    await waitFor(() => expect(setError).toHaveBeenCalledWith(zh.errors.passkey_prf_mismatch));
    expect(mockReportDrifted).not.toHaveBeenCalled();
    expect(screen.queryByRole('button', { name: /改用 1Password 继续/ })).toBeNull();
    expect(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey })).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    expect(await screen.findByText('两把通行密钥都打不开保护档')).toBeTruthy();
    expect(mockReportDrifted).toHaveBeenCalledWith(optionalApiState.current, 0, expect.any(String));
    expect(mockReportDrifted).toHaveBeenCalledWith(optionalApiState.current, 1, expect.any(String));
  });

  it('falls back to unnamed labels when server keys.length does not match root copy count (length guard)', async () => {
    vi.stubGlobal('location', new URL('http://127.0.0.1:5123'));
    vi.stubGlobal('isSecureContext', true);
    vi.stubGlobal('crypto', webcrypto);
    const i18n = createInstance();
    await i18n.use(initReactI18next).init({ lng: 'zh', resources: { zh: { translation: zh } } });

    mockProtectedCopies.current = [
      { index: 0, credentialId: 'cred-0' },
      { index: 1, credentialId: 'cred-1' },
    ];
    // Root has 2 copies, server returns ONLY 1 key (copy 1 shifted into keys[0]):
    // MUST NOT name 1Password as the failed key!
    optionalApiState.current = {
      getVaultSettings: vi.fn().mockResolvedValue({
        ok: true,
        passkey: {
          configured: true,
          protected_count: 2,
          key_count: 1,
          is_owner: true,
          keys: [
            { id: 'vaf_only_copy1', provider_id: '1password', created_at: '2026-12-28T08:00:00.000Z', is_legacy: false },
          ],
        },
      }),
    };

    const unlockPasskey = vi.fn().mockRejectedValueOnce(
      Object.assign(new Error('copy 0 drifted'), {
        code: 'passkey_prf_mismatch',
        diagnostics: { factor_match: 'matched', copy_index: 0 },
      }),
    );

    render(
      <I18nextProvider i18n={i18n}>
        <VaultProtectedUnlock vault={{ ...lockedVault('locked'), unlockPasskey }} />
      </I18nextProvider>,
    );

    fireEvent.click(screen.getByRole('button', { name: zh.vaults.protectedUnlock.unlockWithPasskey }));
    expect(await screen.findByRole('button', { name: '改用另一把继续' })).toBeTruthy();
    expect(screen.queryByText(/1Password/)).toBeNull();
  });
});
