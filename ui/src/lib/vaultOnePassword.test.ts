import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';

import {
  accountStateFromCode,
  clipOnePasswordApprovalTitle,
  displayVaultTitles,
  extractOnePasswordError,
  formatRetryUntil,
  formatVaultList,
  normalizeVaultAllowedHost,
  onePasswordAccountErrorMessage,
  onePasswordConnectErrorMessage,
  onePasswordEntryErrorMessage,
  onePasswordMemberOrigin,
} from './vaultOnePassword';

const fakeT = ((key: string, opts?: Record<string, unknown>) => {
  if (key === 'vaults.onepassword.tomorrowTime') return `明天 ${opts?.time}`;
  if (key === 'vaults.onepassword.noticeLimit') return `limit:${opts?.until}`;
  return key;
}) as unknown as TFunction;

describe('vaultOnePassword helpers', () => {
  it('maps backend error codes to account notice states', () => {
    expect(accountStateFromCode(null)).toBe('ok');
    expect(accountStateFromCode(undefined)).toBe('ok');
    expect(accountStateFromCode('unreachable')).toBe('unreachable');
    expect(accountStateFromCode('limit')).toBe('limit');
    expect(accountStateFromCode('token_refused')).toBe('refused');
    expect(accountStateFromCode('revoked')).toBe('refused');
    expect(accountStateFromCode('cannot_open')).toBe('cannot-open');
    expect(accountStateFromCode('helper_unavailable')).toBe('error');
    expect(accountStateFromCode('agent_required')).toBe('error');
    expect(accountStateFromCode('too_large')).toBe('error');
    expect(accountStateFromCode('pipe_untrusted')).toBe('error');
    expect(accountStateFromCode('session_unavailable')).toBe('error');
    expect(accountStateFromCode('busy')).toBe('error');
  });

  it('formats retry_after_secs against the live page clock nowMs (Item 10)', () => {
    const fetchedAt = new Date(2026, 10, 1, 16, 0, 0).getTime();
    const retrySecs = 16 * 3600 + 13 * 60; // next day 08:13
    expect(formatRetryUntil(undefined, fakeT, fetchedAt)).toBeNull();
    expect(formatRetryUntil(0, fakeT, fetchedAt)).toBeNull();
    expect(formatRetryUntil(90 * 60, fakeT, fetchedAt, fetchedAt)).toBe('17:30');
    expect(formatRetryUntil(retrySecs, fakeT, fetchedAt, fetchedAt)).toBe('明天 08:13');
    // After midnight, page clock `nowMs` is on Nov 2 -> same day `08:13` instead of stale `明天 08:13`.
    const afterMidnight = new Date(2026, 10, 2, 0, 5, 0).getTime();
    expect(formatRetryUntil(retrySecs, fakeT, afterMidnight, fetchedAt)).toBe('08:13');
    // Once the recovery instant has passed, return null so caller shows noticeLimitSoon.
    const pastRecovery = new Date(2026, 10, 2, 8, 15, 0).getTime();
    expect(formatRetryUntil(retrySecs, fakeT, pastRecovery, fetchedAt)).toBeNull();
    expect(formatRetryUntil(50 * 3600, fakeT, fetchedAt, fetchedAt)).toBe('11-03 18:00');
  });

  it('disambiguates duplicate vault titles across accounts and within a single token (Item 9)', () => {
    const labels = displayVaultTitles([
      {
        source_id: 'a'.repeat(32),
        last_look: 1,
        last_code: null,
        vaults: [
          { id: 'v1', title: 'Avibe', state: 'active', content_version: 1, active_items: 2 },
          { id: 'v2', title: 'Avibe', state: 'active', content_version: 1, active_items: 1 },
        ],
      },
      {
        source_id: 'b'.repeat(32),
        last_look: 1,
        last_code: null,
        vaults: [{ id: 'v3', title: 'Avibe', state: 'active', content_version: 1, active_items: 3 }],
      },
    ]);
    expect(labels.get(`${'a'.repeat(32)}:v1`)).toBe('Avibe');
    expect(labels.get(`${'a'.repeat(32)}:v2`)).toBe('Avibe · 2');
    expect(labels.get(`${'b'.repeat(32)}:v3`)).toBe('Avibe · 3');
  });

  it('formats vault lists in Chinese and English', () => {
    expect(formatVaultList(['Avibe', '工作'], 'zh')).toBe('「Avibe」和「工作」');
    expect(formatVaultList(['Avibe', 'Work', 'Ops'], 'zh')).toBe('「Avibe」、「Work」和「Ops」');
    expect(formatVaultList(['Avibe', 'Work'], 'en')).toBe('“Avibe” and “Work”');
    expect(formatVaultList(['Avibe', 'Work', 'Ops'], 'en')).toBe('“Avibe”, “Work” and “Ops”');
  });

  it('maps place-specific error sentences for account (A), opened entry (C), and connect (D) and ignores Error.message (Finding 2)', () => {
    // A. Account banner
    expect(onePasswordAccountErrorMessage(fakeT, 'too_large')).toBe('vaults.onepassword.errors.list_too_large');
    expect(onePasswordAccountErrorMessage(fakeT, 'pipe_untrusted')).toBe('vaults.onepassword.errors.pipe_untrusted');
    expect(onePasswordAccountErrorMessage(fakeT, 'session_unavailable')).toBe('vaults.onepassword.errors.session_unavailable');
    expect(onePasswordAccountErrorMessage(fakeT, 'helper_unavailable')).toBe('vaults.onepassword.errors.helper_unavailable');
    expect(onePasswordAccountErrorMessage(fakeT, 'agent_required')).toBe('vaults.onepassword.errors.agent_required');
    expect(onePasswordAccountErrorMessage(fakeT, 'busy')).toBe('vaults.onepassword.noticeFailed');
    expect(onePasswordAccountErrorMessage(fakeT, 'failed')).toBe('vaults.onepassword.noticeFailed');
    expect(onePasswordAccountErrorMessage(fakeT, 'unknown_future_code')).toBe('vaults.onepassword.noticeFailed');

    // C. Opened entry
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'token_refused' })).toBe('vaults.onepassword.noticeRefused');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'revoked' })).toBe('vaults.onepassword.noticeRefused');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'cannot_open' })).toBe('vaults.onepassword.noticeCannotOpen');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'unreachable' })).toBe('vaults.onepassword.entryUnreachable');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'member_limit' })).toBe('vaults.onepassword.errors.member_limit');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'busy' })).toBe('vaults.onepassword.errors.busy');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'not_found' })).toBe('vaults.onepassword.errors.not_found');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'too_large' })).toBe('vaults.onepassword.errors.too_large');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'pipe_untrusted' })).toBe('vaults.onepassword.errors.pipe_untrusted');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'session_unavailable' })).toBe('vaults.onepassword.errors.session_unavailable');
    expect(onePasswordEntryErrorMessage(fakeT, { code: 'unknown' })).toBe('vaults.onepassword.errors.failed');

    // D. Connect & replace dialog
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'token_refused' })).toBe('vaults.onepassword.tokenRefused');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'too_many_vaults' })).toBe('vaults.onepassword.errors.too_many_vaults');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'too_large' })).toBe('vaults.onepassword.errors.list_too_large');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'pipe_untrusted' })).toBe('vaults.onepassword.errors.pipe_untrusted');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'session_unavailable' })).toBe('vaults.onepassword.errors.session_unavailable');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'busy' })).toBe('vaults.onepassword.errors.busy');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'unreachable' })).toBe('vaults.onepassword.connectUnreachable');
    expect(onePasswordConnectErrorMessage(fakeT, { code: 'failed' })).toBe('vaults.onepassword.connectFailed');
    expect(onePasswordConnectErrorMessage(fakeT, {})).toBe('vaults.onepassword.connectFailed');

    // Finding 2: thrown Error.message is never extracted or shown.
    expect(extractOnePasswordError(new Error('avault public key fingerprint mismatch'))).toEqual({
      code: undefined,
      retry_after_secs: undefined,
    });
    expect(extractOnePasswordError(new Error('Failed to fetch'))).toEqual({
      code: undefined,
      retry_after_secs: undefined,
    });
  });

  it('pins approved catalog wording in en.json and zh.json (Findings 13 & 14)', () => {
    expect(en.vaults.onepassword.noticeCannotOpen).toBe('The old token doesn’t work on this computer.');
    expect(zh.vaults.onepassword.noticeCannotOpen).toBe('原来的令牌在这台电脑上用不了了。');
    expect(en.vaults.onepassword.errors.helper_unavailable).toBe(
      'Avibe on this computer cannot connect 1Password. It needs an update first.',
    );
    expect(zh.vaults.onepassword.errors.helper_unavailable).toBe(
      '这台电脑上的 Avibe 连不了 1Password，需要先更新。',
    );
    expect(en.vaults.onepassword.errors.member_limit).toBe(
      'Members’ looks into 1Password are used up for today; the owner of this Avibe can still open it.',
    );
    expect(zh.vaults.onepassword.errors.member_limit).toBe(
      '今天成员查看 1Password 的次数用完了，这台 Avibe 的所有者还可以打开。',
    );
    expect(zh.vaults.onepassword.errors.pipe_untrusted).toBe(
      '这台电脑上的另一个帐户占用了 Avibe 的连接，这些条目暂时用不了。',
    );
    expect(en.vaults.onepassword.errors.pipe_untrusted).toBe(
      'Another account on this computer is using Avibe’s connection, so these entries can’t be used for now.',
    );
    expect(zh.vaults.onepassword.errors.pipe_untrusted_hint).toBe('没有把任何东西交给它。');
    expect(en.vaults.onepassword.errors.pipe_untrusted_hint).toBe('Nothing has been handed to it.');
    expect(zh.vaults.onepassword.errors.session_unavailable).toBe(
      'Avibe 是远程启动的，这样打不开 1Password 的令牌；在这台电脑上登录后重新启动 Avibe 就好。',
    );
    expect(en.vaults.onepassword.errors.session_unavailable).toBe(
      'Avibe was started remotely, and that way it can’t open the 1Password token. Start Avibe again while signed in at this computer.',
    );
  });

  it('normalizes allowed hosts identically to VaultSecretForm and clips long approval titles at 120 chars', () => {
    expect(normalizeVaultAllowedHost('GitHub.com')).toBe('github.com');
    expect(normalizeVaultAllowedHost('.example.com')).toBe('.example.com');
    expect(normalizeVaultAllowedHost('::1')).toBe('::1');
    expect(normalizeVaultAllowedHost('https://github.com')).toBeNull();
    expect(normalizeVaultAllowedHost('github.com:443')).toBeNull();

    expect(clipOnePasswordApprovalTitle('淘宝')).toBe('淘宝');
    const long = 'a'.repeat(150);
    expect(Array.from(clipOnePasswordApprovalTitle(long))).toHaveLength(121);
    expect(clipOnePasswordApprovalTitle(long).endsWith('…')).toBe(true);
  });

  it('extracts untrusted 1Password origin metadata from approval grant_options member_fields, preferring vault_display_title', () => {
    const options = [
      {
        member_fields: [
          { name: 'LOCAL_KEY' },
          { name: 'TAOBAO_COM', onepassword: { title: '淘宝', vault_title: 'Avibe' } },
          {
            name: 'TAOBAO_SECOND',
            onepassword: { title: '淘宝', vault_title: 'Avibe', vault_display_title: 'Avibe · 2' },
          },
        ],
      },
    ];
    expect(onePasswordMemberOrigin(options, 'TAOBAO_COM')).toEqual({ title: '淘宝', vaultTitle: 'Avibe' });
    expect(onePasswordMemberOrigin(options, 'TAOBAO_SECOND')).toEqual({ title: '淘宝', vaultTitle: 'Avibe · 2' });
    expect(onePasswordMemberOrigin(options, 'LOCAL_KEY')).toBeNull();
    expect(onePasswordMemberOrigin(options, 'MISSING')).toBeNull();
  });
});
