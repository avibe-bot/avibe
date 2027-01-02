import type { TFunction } from 'i18next';
import { describe, expect, it } from 'vitest';

import {
  accountStateFromCode,
  displayVaultTitles,
  formatRetryUntil,
  formatVaultList,
  normalizeVaultAllowedHost,
  onePasswordAccountErrorMessage,
  onePasswordErrorMessage,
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
  });

  it('formats retry_after_secs into same-day, tomorrow, and later local times', () => {
    const base = new Date(2026, 10, 1, 16, 0, 0).getTime();
    expect(formatRetryUntil(undefined, fakeT, base)).toBeNull();
    expect(formatRetryUntil(0, fakeT, base)).toBeNull();
    expect(formatRetryUntil(90 * 60, fakeT, base)).toBe('17:30');
    expect(formatRetryUntil(16 * 3600 + 13 * 60, fakeT, base)).toBe('明天 08:13');
    expect(formatRetryUntil(50 * 3600, fakeT, base)).toBe('11-03 18:00');
  });

  it('disambiguates duplicate vault titles across multiple accounts', () => {
    const labels = displayVaultTitles([
      {
        source_id: 'a'.repeat(32),
        last_look: 1,
        last_code: null,
        vaults: [
          { id: 'v1', title: 'Avibe', state: 'active', content_version: 1, active_items: 2 },
          { id: 'v2', title: '工作', state: 'active', content_version: 1, active_items: 1 },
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
    expect(labels.get(`${'a'.repeat(32)}:v2`)).toBe('工作');
    expect(labels.get(`${'b'.repeat(32)}:v3`)).toBe('Avibe · 2');
  });

  it('formats vault lists in Chinese and English', () => {
    expect(formatVaultList(['Avibe', '工作'], 'zh')).toBe('「Avibe」和「工作」');
    expect(formatVaultList(['Avibe', 'Work', 'Ops'], 'zh')).toBe('「Avibe」、「Work」和「Ops」');
    expect(formatVaultList(['Avibe', 'Work'], 'en')).toBe('“Avibe” and “Work”');
    expect(formatVaultList(['Avibe', 'Work', 'Ops'], 'en')).toBe('“Avibe”, “Work” and “Ops”');
  });

  it('returns drawn lines for drawn codes and backend message for undrawn codes', () => {
    expect(onePasswordErrorMessage(fakeT, { code: 'token_refused', message: 'raw' })).toBe('vaults.onepassword.tokenRefused');
    expect(onePasswordErrorMessage(fakeT, { code: 'revoked', message: 'raw' })).toBe('vaults.onepassword.tokenRefused');
    expect(onePasswordErrorMessage(fakeT, { code: 'unreachable', message: 'raw' })).toBe('vaults.onepassword.noticeUnreachable');
    expect(onePasswordErrorMessage(fakeT, { code: 'too_many_vaults', message: 'Too many vaults.' })).toBe('Too many vaults.');
    expect(onePasswordErrorMessage(fakeT, { code: 'helper_unavailable', message: 'Update Avibe first.' })).toBe('Update Avibe first.');
  });

  it('normalizes allowed hosts identically to VaultSecretForm', () => {
    expect(normalizeVaultAllowedHost('GitHub.com')).toBe('github.com');
    expect(normalizeVaultAllowedHost('.example.com')).toBe('.example.com');
    expect(normalizeVaultAllowedHost('::1')).toBe('::1');
    expect(normalizeVaultAllowedHost('https://github.com')).toBeNull();
    expect(normalizeVaultAllowedHost('github.com:443')).toBeNull();
  });

  it('translates persisted account error codes instead of exposing raw identifiers', () => {
    expect(onePasswordAccountErrorMessage(fakeT, 'agent_required')).toBe('vaults.onepassword.errors.agent_required');
    expect(onePasswordAccountErrorMessage(fakeT, 'helper_unavailable')).toBe('vaults.onepassword.errors.helper_unavailable');
    expect(onePasswordAccountErrorMessage(fakeT, 'unknown_future_code')).toBe('vaults.onepassword.errors.failed');
    expect(onePasswordErrorMessage(fakeT, { code: 'agent_required', message: 'agent_required' })).toBe(
      'vaults.onepassword.errors.agent_required',
    );
  });

  it('extracts untrusted 1Password origin metadata from approval grant_options member_fields', () => {
    const options = [
      {
        member_fields: [
          { name: 'LOCAL_KEY' },
          { name: 'TAOBAO_COM', onepassword: { title: '淘宝', vault_title: 'Avibe' } },
        ],
      },
    ];
    expect(onePasswordMemberOrigin(options, 'TAOBAO_COM')).toEqual({ title: '淘宝', vaultTitle: 'Avibe' });
    expect(onePasswordMemberOrigin(options, 'LOCAL_KEY')).toBeNull();
    expect(onePasswordMemberOrigin(options, 'MISSING')).toBeNull();
  });
});
