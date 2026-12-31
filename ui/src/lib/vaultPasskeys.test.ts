import i18next from 'i18next';
import { describe, expect, it, vi } from 'vitest';

import type { VaultPasskeyKeySummary, VaultPasskeyStatus } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import {
  clearCachedProtectedPasskeyKeys,
  computeVaultRootSha256,
  deriveVaultKeyNoticeState,
  formatVaultPasskeyFact,
  formatVaultPasskeyName,
  formatVaultPasskeyNameTag,
  formatVaultPasskeyShort,
  hasUnverifiedPasskeyIndependence,
  isPasskeyPlaceUnidentified,
  parseWrapMetaCopies,
  setActiveProtectedVaultRoot,
  setCachedProtectedPasskeyKeys,
} from './vaultPasskeys';
import { vaultErrorMessage } from './vaultErrors';

function makeT(lng: 'en' | 'zh') {
  const inst = i18next.createInstance();
  void inst.init({
    lng,
    resources: { en: { translation: en }, zh: { translation: zh } },
    interpolation: { escapeValue: false },
  });
  return inst.t.bind(inst);
}

const makeKey = (overrides: Partial<VaultPasskeyKeySummary> = {}): VaultPasskeyKeySummary => ({
  id: 'vaf_1',
  provider_id: null,
  independence: 'unverified',
  created_at: '2026-12-27T06:00:00.000Z',
  last_verified_at: '2026-12-28T06:00:00.000Z',
  status: 'active',
  verified_browser_count: 2,
  verified_device_count: 2,
  is_legacy: true,
  ...overrides,
});

describe('vaultPasskeys dynamic naming, facts, and notice derivation', () => {
  it('formats legacy and unknown-place keys dynamically from each key created_at, with HH:MM on same-day clashes', () => {
    const tZh = makeT('zh');
    const tEn = makeT('en');
    const now = new Date('2026-12-29T10:00:00.000Z').getTime();

    const dec27 = makeKey({ id: 'k1', created_at: '2026-12-27T06:00:00.000Z' });
    const mar05 = makeKey({ id: 'k2', created_at: '2026-03-05T06:00:00.000Z' });
    expect(formatVaultPasskeyName(dec27, tZh, 'zh', null, now)).toBe('12 月 27 日建的通行密钥');
    expect(formatVaultPasskeyName(mar05, tZh, 'zh', null, now)).toBe('3 月 5 日建的通行密钥');
    expect(formatVaultPasskeyName(dec27, tEn, 'en', null, now)).toContain('December 27');
    expect(formatVaultPasskeyName(mar05, tEn, 'en', null, now)).toContain('March 5');

    // Two unnamed keys on the same calendar day disambiguate with HH:MM and use time alone in short CTA.
    const sameDayA = makeKey({ id: 's1', created_at: '2026-12-28T09:15:00.000Z', provider_id: null });
    const sameDayB = makeKey({ id: 's2', created_at: '2026-12-28T14:20:00.000Z', provider_id: 'unknown', is_legacy: false });
    const nameA = formatVaultPasskeyName(sameDayA, tZh, 'zh', sameDayB, now);
    const nameB = formatVaultPasskeyName(sameDayB, tZh, 'zh', sameDayA, now);
    expect(nameA).not.toBe(nameB);
    expect(nameA).toMatch(/\d{1,2}:\d{2}/);
    expect(formatVaultPasskeyShort(sameDayB, tZh, 'zh', sameDayA, now)).toMatch(/\d{1,2}:\d{2} 那把/);
    expect(formatVaultPasskeyShort(sameDayB, tEn, 'en', sameDayA, now)).toMatch(/\d{1,2}:\d{2} passkey/);
  });

  it('returns a normalized 4-hex name_tag only when both keys share a date-only name on the same local day', () => {
    const tZh = makeT('zh');
    const day1Morning = new Date(2026, 11, 29, 9, 15).toISOString();
    const day1Afternoon = new Date(2026, 11, 29, 14, 20).toISOString();
    const day0Morning = new Date(2026, 11, 28, 9, 15).toISOString();

    const first = makeKey({ id: 'k1', provider_id: null, created_at: day1Morning, name_tag: '3f9c' });
    const sameDaySecond = makeKey({ id: 'k2', provider_id: 'unknown', is_legacy: false, created_at: day1Afternoon, name_tag: ' A1B2 ' });
    const otherDaySecond = makeKey({ id: 'k3', provider_id: null, created_at: day0Morning, name_tag: 'a1b2' });
    const legacySameDay = makeKey({ id: 'k4', provider_id: null, created_at: day1Afternoon, name_tag: null });
    const sameDayOnePw = makeKey({ id: 'k5', provider_id: '1password', is_legacy: false, created_at: day1Morning, name_tag: '3f9c' });
    const sameDayApple = makeKey({ id: 'k6', provider_id: 'apple_passwords', is_legacy: false, created_at: day1Afternoon, name_tag: 'a1b2' });

    // Single key (no sibling or self): never shown.
    expect(formatVaultPasskeyNameTag(first, tZh)).toBeNull();
    expect(formatVaultPasskeyNameTag(first, tZh, null)).toBeNull();
    expect(formatVaultPasskeyNameTag(first, tZh, first)).toBeNull();

    // Two keys on different local days: never shown.
    expect(formatVaultPasskeyNameTag(first, tZh, otherDaySecond)).toBeNull();
    expect(formatVaultPasskeyNameTag(otherDaySecond, tZh, first)).toBeNull();

    // Same local day with known provider names (both named or one named beside one dated): never shown.
    expect(formatVaultPasskeyNameTag(sameDayOnePw, tZh, sameDayApple)).toBeNull();
    expect(formatVaultPasskeyNameTag(sameDayApple, tZh, sameDayOnePw)).toBeNull();
    expect(formatVaultPasskeyNameTag(sameDayOnePw, tZh, sameDaySecond)).toBeNull();
    expect(formatVaultPasskeyNameTag(sameDaySecond, tZh, sameDayOnePw)).toBeNull();

    // Two date-named keys on the same local day: normalized lowercase 4-hex tag for each valid key.
    expect(formatVaultPasskeyNameTag(first, tZh, sameDaySecond)).toBe('3f9c');
    expect(formatVaultPasskeyNameTag(sameDaySecond, tZh, first)).toBe('a1b2');

    // Legacy key without name_tag on the same day shows nothing; date-named sibling with valid tag still shows its tag.
    expect(formatVaultPasskeyNameTag(first, tZh, legacySameDay)).toBe('3f9c');
    expect(formatVaultPasskeyNameTag(legacySameDay, tZh, first)).toBeNull();
    expect(formatVaultPasskeyNameTag(makeKey({ id: 'k7', provider_id: null, created_at: day1Afternoon, name_tag: undefined }), tZh, first)).toBeNull();

    // Malformed name_tag or invalid timestamp is rejected.
    for (const badTag of ['', '   ', '3f9', '3f9c0', 'zzzz', '3f9g', '3f-c']) {
      expect(formatVaultPasskeyNameTag({ ...first, name_tag: badTag }, tZh, sameDaySecond)).toBeNull();
    }
    expect(formatVaultPasskeyNameTag({ ...first, created_at: 'not-a-date' }, tZh, sameDaySecond)).toBeNull();
  });

  it('uses known provider place names and flags unverified/unplaced keys honestly', () => {
    const tZh = makeT('zh');
    const tEn = makeT('en');
    const apple = makeKey({ id: 'a', provider_id: 'apple_passwords', independence: 'verified', is_legacy: false });
    const onePw = makeKey({ id: 'b', provider_id: '1password', independence: 'verified', is_legacy: false });
    const unknown = makeKey({ id: 'u', provider_id: 'unknown', independence: 'unverified', is_legacy: false });
    const legacy = makeKey({ id: 'l', provider_id: null, independence: 'unverified', is_legacy: true });

    expect(formatVaultPasskeyName(apple, tZh, 'zh')).toBe('苹果「密码」');
    expect(formatVaultPasskeyName(apple, tEn, 'en')).toBe('Apple Passwords');
    expect(formatVaultPasskeyName(onePw, tZh, 'zh')).toBe('1Password');

    expect(isPasskeyPlaceUnidentified(unknown)).toBe(true);
    expect(isPasskeyPlaceUnidentified(legacy)).toBe(false);
    expect(hasUnverifiedPasskeyIndependence([apple, onePw])).toBe(false);
    expect(hasUnverifiedPasskeyIndependence([apple, unknown])).toBe(true);
    expect(hasUnverifiedPasskeyIndependence([legacy, onePw])).toBe(true);
  });

  it('renders quiet fact lines matching the Show Page without extra browser/device count copy', () => {
    const tZh = makeT('zh');
    const now = new Date('2026-12-29T10:00:00.000Z').getTime();

    const justNow = makeKey({ last_verified_at: new Date(now - 60_000).toISOString() });
    expect(formatVaultPasskeyFact(justNow, tZh, 'zh', now)).toBe('刚刚验证');

    // Uses 验证过 (not 用过) because backend does not distinguish open vs verify.
    const verifiedEarlierToday = makeKey({ last_verified_at: new Date(now - 2 * 3600_000).toISOString() });
    const verifiedLine = formatVaultPasskeyFact(verifiedEarlierToday, tZh, 'zh', now);
    expect(verifiedLine).toBe('今天验证过');
    expect(verifiedLine).not.toContain('用过');
    expect(verifiedLine).not.toContain('浏览器');
    expect(verifiedLine).not.toContain('设备');

    // Never-verified date-named key omits the redundant second line (`null`).
    const neverCheckedLegacy = makeKey({ last_verified_at: null, provider_id: null });
    expect(formatVaultPasskeyFact(neverCheckedLegacy, tZh, 'zh', now)).toBeNull();

    // Backend status `drifted` renders as stopped, using `drifted_at` (NEVER `last_verified_at`).
    const driftedWithDate = makeKey({
      status: 'drifted',
      last_verified_at: '2026-12-20T06:00:00.000Z',
      drifted_at: new Date(now - 60_000).toISOString(),
    });
    expect(formatVaultPasskeyFact(driftedWithDate, tZh, 'zh', now)).toBe('今天起打不开保护档');

    const driftedUndated = makeKey({
      status: 'drifted',
      last_verified_at: '2026-12-20T06:00:00.000Z',
      drifted_at: null,
    });
    expect(formatVaultPasskeyFact(driftedUndated, tZh, 'zh', now)).toBe('已打不开保护档');
    expect(formatVaultPasskeyFact(driftedUndated, tZh, 'zh', now)).not.toContain('20');

    // Future Standard-tier probe uses `standard_drifted`.
    const stdDrifted = makeKey({ status: 'standard_drifted', drifted_at: new Date(now - 60_000).toISOString() });
    expect(formatVaultPasskeyFact(stdDrifted, tZh, 'zh', now)).toBe('今天验证过，但它给的钥匙变了');
  });

  it('enforces Stage-1 vs Stage-2 gate, Owner-only boundary, drifted-as-stopped, and both-failed suppression in deriveVaultKeyNoticeState', () => {
    const oneKey = makeKey({ id: 'k1', provider_id: 'apple_passwords', independence: 'verified', is_legacy: false });
    const twoKey = makeKey({ id: 'k2', provider_id: '1password', independence: 'verified', is_legacy: false });

    const singleOwnerStatus: VaultPasskeyStatus = {
      configured: true,
      protected_count: 5,
      key_count: 1,
      keys: [oneKey],
      single_key_notice_dismissed: false,
      can_reset: false,
      is_owner: true,
    };

    // Default (add enabled): Owner sees the one-time banner until dismissed.
    vi.unstubAllEnvs();
    expect(deriveVaultKeyNoticeState(singleOwnerStatus)).toEqual({ kind: 'one' });
    expect(deriveVaultKeyNoticeState(singleOwnerStatus, false)).toBeNull();
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', 'false');
    expect(deriveVaultKeyNoticeState(singleOwnerStatus)).toBeNull();
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_MANAGE', '');
    vi.stubEnv('VITE_VAULT_TWO_PASSKEYS_ADD', 'false');
    expect(deriveVaultKeyNoticeState(singleOwnerStatus)).toBeNull();
    vi.unstubAllEnvs();
    // Explicit enabled: Owner sees the one-time banner until dismissed.
    expect(deriveVaultKeyNoticeState(singleOwnerStatus, true)).toEqual({ kind: 'one' });
    expect(deriveVaultKeyNoticeState({ ...singleOwnerStatus, single_key_notice_dismissed: true }, true)).toBeNull();
    // Non-owner Manager NEVER sees the banner.
    expect(deriveVaultKeyNoticeState({ ...singleOwnerStatus, is_owner: false, keys: undefined }, true)).toBeNull();

    // Even in Stage 1 (rollback floor), a 2-key vault with one `drifted` (stopped) key surfaces the stopped alert.
    const driftedStatus: VaultPasskeyStatus = {
      ...singleOwnerStatus,
      key_count: 2,
      keys: [{ ...oneKey, status: 'drifted' }, twoKey],
    };
    expect(deriveVaultKeyNoticeState(driftedStatus, false)).toEqual({
      kind: 'stopped',
      failed: { ...oneKey, status: 'drifted' },
      other: twoKey,
    });

    // When BOTH keys have failed, NEVER show 「现在用…打开」!
    const bothFailedStatus: VaultPasskeyStatus = {
      ...singleOwnerStatus,
      key_count: 2,
      keys: [{ ...oneKey, status: 'drifted' }, { ...twoKey, status: 'drifted' }],
    };
    expect(deriveVaultKeyNoticeState(bothFailedStatus, true)).toBeNull();
  });

  it('parses multi-copy wrap_meta and hashes base root identically with or without record-only fields', async () => {
    const base = {
      v: 1,
      rp_id: 'sandbox.avibe.bot',
      copies: [
        { kind: 'passkey', kdf: 'webauthn-prf-hkdf-sha256', credential_id: 'cred-0', prf_salt: 's', nonce: 'n0', wrapped: 'w0' },
        { kind: 'passkey', kdf: 'webauthn-prf-hkdf-sha256', credential_id: 'cred-1', prf_salt: 's', nonce: 'n1', wrapped: 'w1' },
      ],
    };
    const withRecord = { ...base, scheme: 'aes-256-gcm', dek_nonce: 'dn', wrapped_dek: 'wd', record_meta: { kind: 'static' } };

    expect(parseWrapMetaCopies(JSON.stringify(base))).toEqual([
      { credentialId: 'cred-0', index: 0 },
      { credentialId: 'cred-1', index: 1 },
    ]);
    const hBase = await computeVaultRootSha256(JSON.stringify(base));
    const hRec = await computeVaultRootSha256(JSON.stringify(withRecord));
    expect(hBase).toMatch(/^[0-9a-f]{64}$/);
    expect(hRec).toBe(hBase);
  });

  it('formats passkey_prf_mismatch in vaultErrorMessage for 2-key single-failed cancel, 2-key both-failed, 1-key, and timeout codes', () => {
    const tZh = makeT('zh');
    const tEn = makeT('en');
    const twoCopyRoot = JSON.stringify({
      v: 1,
      copies: [
        { kind: 'passkey', credential_id: 'cred-0' },
        { kind: 'passkey', credential_id: 'cred-1' },
      ],
    });
    const oneCopyRoot = JSON.stringify({
      v: 1,
      copies: [{ kind: 'passkey', credential_id: 'cred-0' }],
    });
    const key0: VaultPasskeyKeySummary = {
      id: 'vaf_0',
      provider_id: 'apple_passwords',
      created_at: '2026-12-27T06:00:00.000Z',
      last_verified_at: null,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    };
    const key1: VaultPasskeyKeySummary = {
      id: 'vaf_1',
      provider_id: '1password',
      created_at: '2026-12-28T06:00:00.000Z',
      last_verified_at: null,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    };

    try {
      // 1. Two-key vault, ONLY key 0 failed -> already-approved stoppedText wording (ZH & EN).
      setActiveProtectedVaultRoot(twoCopyRoot, 1);
      setCachedProtectedPasskeyKeys([key0, key1]);
      const singleFailed = Object.assign(new Error('mismatch'), {
        code: 'passkey_prf_mismatch',
        diagnostics: { factor_match: 'matched', copy_index: 0 },
      });
      expect(vaultErrorMessage(tZh, singleFailed, 'fallback', 'zh')).toBe(
        '「苹果「密码」」已打不开保护档，现在用 1Password 打开。',
      );
      expect(vaultErrorMessage(tEn, singleFailed, 'fallback', 'en')).toBe(
        '"Apple Passwords" can no longer open Protected. Use 1Password for now.',
      );

      // 2. Two-key vault, 1 copy failed when cached names are NOT yet loaded -> approved unnamed fallback (never "use another device").
      clearCachedProtectedPasskeyKeys();
      expect(vaultErrorMessage(tZh, singleFailed, 'fallback', 'zh')).toBe(
        `${zh.vaults.protectedUnlock.noneOpenOnlyTitle}。${zh.vaults.protectedUnlock.failoverBody}`,
      );
      expect(vaultErrorMessage(tEn, singleFailed, 'fallback', 'en')).toBe(
        `${en.vaults.protectedUnlock.noneOpenOnlyTitle}. ${en.vaults.protectedUnlock.failoverBody}`,
      );

      // 3. Two-key vault, BOTH keys failed (`driftedCopyIndices: [0, 1]`) -> full approved reassurance!
      const bothFailed = Object.assign(new Error('both failed'), {
        code: 'passkey_prf_mismatch',
        driftedCopyIndices: [0, 1],
      });
      expect(vaultErrorMessage(tZh, bothFailed, 'fallback', 'zh')).toBe(
        '两把通行密钥都打不开保护档。条目都还在。换一台以前用过的设备再试：它可能还打得开。先别删任何一把通行密钥。',
      );
      expect(vaultErrorMessage(tEn, bothFailed, 'fallback', 'en')).toBe(
        "Neither passkey can open Protected. Your entries are intact. Try again on another device that has opened the vault before. Don't delete any passkey yet.",
      );

      // 4. One-key vault -> keeps today's errors.passkey_prf_mismatch sentence!
      setActiveProtectedVaultRoot(oneCopyRoot, 2);
      clearCachedProtectedPasskeyKeys();
      expect(vaultErrorMessage(tZh, singleFailed, 'fallback', 'zh')).toBe(zh.errors.passkey_prf_mismatch);
      expect(vaultErrorMessage(tEn, singleFailed, 'fallback', 'en')).toBe(en.errors.passkey_prf_mismatch);

      // 5. Timeout codes localize distinctly & accurately in ZH & EN.
      expect(vaultErrorMessage(tZh, { code: 'authorization_window_timeout' }, 'fb', 'zh')).toBe('安全窗口已超时，请重试。');
      expect(vaultErrorMessage(tEn, { code: 'authorization_window_timeout' }, 'fb', 'en')).toBe(
        'The secure window timed out. Please try again.',
      );
      expect(vaultErrorMessage(tZh, { code: 'sandbox_request_timeout' }, 'fb', 'zh')).toBe('等了太久没有回应，请重试。');
      expect(vaultErrorMessage(tEn, { code: 'sandbox_request_timeout' }, 'fb', 'en')).toBe(
        'There was no answer in time. Please try again.',
      );

      // 6. passkey_unknown_store_unconfirmed never leaks raw server English copy if it reaches vaultErrorMessage directly.
      expect(
        vaultErrorMessage(
          tZh,
          { code: 'passkey_unknown_store_unconfirmed', message: 'Raw server English message' },
          zh.vaults.settings.passkey.changeDialog.errors.failed,
        ),
      ).toBe(zh.vaults.settings.passkey.changeDialog.errors.failed);
      expect(
        vaultErrorMessage(
          tEn,
          { code: 'passkey_unknown_store_unconfirmed', message: 'Raw server English message' },
          en.vaults.settings.passkey.changeDialog.errors.failed,
        ),
      ).toBe(en.vaults.settings.passkey.changeDialog.errors.failed);
      // 7. Replay-protection fallback codes localize to plain EN/ZH copy and never leak raw sandbox English.
      expect(
        vaultErrorMessage(
          tZh,
          { code: 'context_replay_state_unavailable', message: 'signed context replay state is unavailable' },
          'fb',
          'zh',
        ),
      ).toBe(zh.errors.context_replay_state_unavailable);
      expect(
        vaultErrorMessage(
          tEn,
          { code: 'context_replay_state_unavailable', message: 'signed context replay state is unavailable' },
          'fb',
          'en',
        ),
      ).toBe(en.errors.context_replay_state_unavailable);
      expect(
        vaultErrorMessage(
          tZh,
          { code: 'context_replay_contention', message: 'signed context replay claim could not be serialized' },
          'fb',
          'zh',
        ),
      ).toBe(zh.errors.context_replay_contention);
      expect(
        vaultErrorMessage(
          tEn,
          { code: 'context_replay_contention', message: 'signed context replay claim could not be serialized' },
          'fb',
          'en',
        ),
      ).toBe(en.errors.context_replay_contention);
    } finally {
      setActiveProtectedVaultRoot(null, 0);
      clearCachedProtectedPasskeyKeys();
    }
  });

  it('derives default language from i18next resolvedLanguage / language when vaultErrorMessage omits the 4th argument', () => {
    const tZh = makeT('zh');
    const tEn = makeT('en');
    const twoCopyRoot = JSON.stringify({
      v: 1,
      copies: [
        { kind: 'passkey', credential_id: 'cred-0' },
        { kind: 'passkey', credential_id: 'cred-1' },
      ],
    });
    const legacyKey0: VaultPasskeyKeySummary = {
      id: 'vaf_0',
      provider_id: null,
      independence: 'unverified',
      created_at: '2026-12-27T06:00:00.000Z',
      last_verified_at: null,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: true,
    };
    const key1: VaultPasskeyKeySummary = {
      id: 'vaf_1',
      provider_id: '1password',
      independence: 'verified',
      created_at: '2026-12-28T06:00:00.000Z',
      last_verified_at: null,
      status: 'active',
      verified_browser_count: 1,
      verified_device_count: 1,
      is_legacy: false,
    };
    const singleFailed = Object.assign(new Error('mismatch'), {
      code: 'passkey_prf_mismatch',
      diagnostics: { factor_match: 'matched', copy_index: 0 },
    });
    const bothFailed = Object.assign(new Error('both failed'), {
      code: 'passkey_prf_mismatch',
      driftedCopyIndices: [0, 1],
    });

    const prevResolvedDesc = Object.getOwnPropertyDescriptor(i18next, 'resolvedLanguage');
    const prevLanguageDesc = Object.getOwnPropertyDescriptor(i18next, 'language');
    const setGlobalLang = (resolvedLanguage: string | undefined, language: string | undefined) => {
      Object.defineProperty(i18next, 'resolvedLanguage', { value: resolvedLanguage, configurable: true, writable: true });
      Object.defineProperty(i18next, 'language', { value: language, configurable: true, writable: true });
    };

    try {
      setActiveProtectedVaultRoot(twoCopyRoot, 10);
      setCachedProtectedPasskeyKeys([legacyKey0, key1]);

      // Chinese via resolvedLanguage (date-named key + Chinese punctuation on both-failed).
      setGlobalLang('zh', 'en');
      expect(vaultErrorMessage(tZh, singleFailed, 'fallback')).toBe(
        '「12 月 27 日建的通行密钥」已打不开保护档，现在用 1Password 打开。',
      );
      expect(vaultErrorMessage(tZh, bothFailed, 'fallback')).toBe(
        '两把通行密钥都打不开保护档。条目都还在。换一台以前用过的设备再试：它可能还打得开。先别删任何一把通行密钥。',
      );

      // Chinese via language fallback when resolvedLanguage is undefined (e.g. zh-CN before resolution).
      setGlobalLang(undefined, 'zh-CN');
      expect(vaultErrorMessage(tZh, singleFailed, 'fallback')).toBe(
        '「12 月 27 日建的通行密钥」已打不开保护档，现在用 1Password 打开。',
      );

      // English via resolvedLanguage.
      setGlobalLang('en', 'en');
      expect(vaultErrorMessage(tEn, singleFailed, 'fallback')).toContain('December 27');
      expect(vaultErrorMessage(tEn, bothFailed, 'fallback')).toBe(
        "Neither passkey can open Protected. Your entries are intact. Try again on another device that has opened the vault before. Don't delete any passkey yet.",
      );
    } finally {
      if (prevResolvedDesc) Object.defineProperty(i18next, 'resolvedLanguage', prevResolvedDesc);
      else delete (i18next as unknown as Record<string, unknown>).resolvedLanguage;
      if (prevLanguageDesc) Object.defineProperty(i18next, 'language', prevLanguageDesc);
      else delete (i18next as unknown as Record<string, unknown>).language;
      setActiveProtectedVaultRoot(null, 0);
      clearCachedProtectedPasskeyKeys();
    }
  });
});
