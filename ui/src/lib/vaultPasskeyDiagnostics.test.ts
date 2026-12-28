// @vitest-environment jsdom

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import * as apiFetchModule from './apiFetch';
import {
  parseVaultPasskeySandboxDiagnostics,
  reportVaultPasskeyHandoff,
  reportVaultPasskeyUnlockFailure,
  type VaultPasskeyUnlockDiagnosticCode,
} from './vaultPasskeyDiagnostics';

const CLOSED_KEYS = [
  'browser_family',
  'browser_version',
  'device_class',
  'flow',
  'os_version',
  'outcome_code',
  'source_surface',
];

function stubNavigator(overrides: {
  userAgent?: string;
  platform?: string;
  maxTouchPoints?: number;
  userAgentData?: unknown;
}) {
  if ('userAgent' in overrides) {
    Object.defineProperty(navigator, 'userAgent', { configurable: true, value: overrides.userAgent ?? '' });
  }
  if ('platform' in overrides) {
    Object.defineProperty(navigator, 'platform', { configurable: true, value: overrides.platform ?? '' });
  }
  if ('maxTouchPoints' in overrides) {
    Object.defineProperty(navigator, 'maxTouchPoints', { configurable: true, value: overrides.maxTouchPoints ?? 0 });
  }
  if ('userAgentData' in overrides) {
    Object.defineProperty(navigator, 'userAgentData', { configurable: true, value: overrides.userAgentData });
  }
}

describe('reportVaultPasskeyHandoff', () => {
  let apiFetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    apiFetchSpy = vi.spyOn(apiFetchModule, 'apiFetch').mockResolvedValue(new Response(null, { status: 204 }));
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([
    'passkey_wrong_credential',
    'passkey_uv_missing',
    'passkey_prf_mismatch',
    'authorization_failed',
    'approve_release_failed',
    'reveal_failed',
    'sign_failed',
    'policy_authorization_failed',
    'standard_reveal_authorization_failed',
    'standard_upgrade_authorization_failed',
    'passkey_rotate_failed',
  ])('forwards %s verbatim and does not downgrade it to "other"', (code) => {
    reportVaultPasskeyHandoff('approval', 'reply', code);
    expect(apiFetchSpy).toHaveBeenCalledExactlyOnceWith(
      '/api/vault/desktop-passkey-handoff',
      expect.objectContaining({
        method: 'POST',
        keepalive: true,
        body: JSON.stringify({ operation: 'approval', stage: 'reply', code }),
      }),
    );
  });

  it('downgrades unrecognized codes to "other"', () => {
    reportVaultPasskeyHandoff('unlock', 'reply', 'arbitrary_sandbox_text');
    expect(apiFetchSpy).toHaveBeenCalledExactlyOnceWith(
      '/api/vault/desktop-passkey-handoff',
      expect.objectContaining({
        body: JSON.stringify({ operation: 'unlock', stage: 'reply', code: 'other' }),
      }),
    );
  });
});

describe('reportVaultPasskeyUnlockFailure', () => {
  let apiFetchSpy: ReturnType<typeof vi.spyOn>;

  beforeEach(() => {
    apiFetchSpy = vi.spyOn(apiFetchModule, 'apiFetch').mockResolvedValue(new Response(null, { status: 204 }));
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
    Reflect.deleteProperty(navigator, 'userAgent');
    Reflect.deleteProperty(navigator, 'platform');
    Reflect.deleteProperty(navigator, 'maxTouchPoints');
    Reflect.deleteProperty(navigator, 'userAgentData');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_SHELL__');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_VERSION__');
    Reflect.deleteProperty(window, '__AVIBE_DESKTOP_DEVICE__');
    Reflect.deleteProperty(window, 'avibeNative');
    Reflect.deleteProperty(window, 'avibeMobile');
  });

  it.each<VaultPasskeyUnlockDiagnosticCode>([
    'passkey_wrong_credential',
    'passkey_uv_missing',
    'passkey_prf_mismatch',
    'passkey_cancelled',
    'passkey_prf_unavailable',
    'unlock_failed',
    'authorization_failed',
    'authorization_cancelled',
    'authorization_popup_blocked',
    'authorization_window_closed',
    'authorization_window_timeout',
    'approve_release_failed',
    'reveal_failed',
    'sign_failed',
    'seal_failed',
    'policy_authorization_failed',
    'standard_reveal_authorization_failed',
    'standard_upgrade_authorization_failed',
    'passkey_rotate_failed',
  ])('reports closed web diagnostic payload for %s with flow="unknown" and os_version="unknown" without userAgentData', (code) => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.6834.110 Safari/537.36',
      platform: 'MacIntel',
      maxTouchPoints: 0,
    });

    reportVaultPasskeyUnlockFailure(code);

    expect(apiFetchSpy).toHaveBeenCalledTimes(1);
    const [url, init] = apiFetchSpy.mock.calls[0];
    expect(url).toBe('/api/vault/passkey-diagnostics');
    expect(init?.method).toBe('POST');
    expect(init?.keepalive).toBe(true);
    const body = JSON.parse(String(init?.body));
    expect(Object.keys(body).sort()).toEqual(CLOSED_KEYS);
    expect(body).toEqual({
      flow: 'unknown',
      outcome_code: code,
      device_class: 'macos',
      source_surface: 'web',
      browser_family: 'chrome',
      os_version: 'unknown',
      browser_version: '132.0',
    });
  });

  it('detects ipados on web via Macintosh + maxTouchPoints > 1 and keeps frozen Mac OS X 10_15_7 as "unknown"', () => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3.1 Safari/605.1.15',
      platform: 'MacIntel',
      maxTouchPoints: 5,
    });

    reportVaultPasskeyUnlockFailure('passkey_prf_mismatch', { flow: 'reveal' });

    const body = JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body));
    expect(body).toEqual({
      flow: 'reveal',
      outcome_code: 'passkey_prf_mismatch',
      device_class: 'ipados',
      source_surface: 'web',
      browser_family: 'safari',
      os_version: 'unknown',
      browser_version: '18.3.1',
    });
  });

  it('reports real iPhone Safari and explicit iPad CPU OS versions on web, while rejecting 10.15.7', () => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_3_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.3.1 Mobile/15E148 Safari/604.1',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('reveal_failed', { flow: 'reveal' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'reveal',
      outcome_code: 'reveal_failed',
      device_class: 'ios',
      source_surface: 'web',
      browser_family: 'safari',
      os_version: '18.3.1',
      browser_version: '18.3.1',
    });

    apiFetchSpy.mockClear();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPad; CPU OS 17_4_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Mobile/15E148 Safari/604.1',
      platform: 'iPad',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('sign_failed', { flow: 'sign' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'sign',
      outcome_code: 'sign_failed',
      device_class: 'ipados',
      source_surface: 'web',
      browser_family: 'safari',
      os_version: '17.4.1',
      browser_version: '17.4',
    });

    apiFetchSpy.mockClear();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 10_15_7 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Safari/604.1',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('unlock_failed', { flow: 'unlock' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body)).os_version).toBe('unknown');
  });

  it('rejects frozen Safari 26+/iOS App 18_6 and 18_7 UA tokens while accepting genuine Safari 18.6', () => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Mobile/15E148 Safari/604.1',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('reveal_failed', { flow: 'reveal' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toMatchObject({
      source_surface: 'web',
      device_class: 'ios',
      browser_family: 'safari',
      os_version: 'unknown',
      browser_version: '26.0',
    });

    apiFetchSpy.mockClear();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/27.3.1 Mobile/15E148 Safari/604.1',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('sign_failed', { flow: 'sign' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toMatchObject({
      source_surface: 'web',
      device_class: 'ios',
      browser_family: 'safari',
      os_version: 'unknown',
      browser_version: '27.3.1',
    });

    apiFetchSpy.mockClear();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.6 Mobile/15E148 Safari/604.1',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('approve_release_failed', { flow: 'approve_release' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toMatchObject({
      source_surface: 'web',
      device_class: 'ios',
      browser_family: 'safari',
      os_version: '18.6',
      browser_version: '18.6',
    });

    apiFetchSpy.mockClear();
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      value: {
        contract: 1,
        platform: 'ios',
        shellVersion: '2.1 (120)',
        capabilities: {},
        call: vi.fn(),
        on: vi.fn(() => () => undefined),
      },
    });
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });
    reportVaultPasskeyUnlockFailure('passkey_uv_missing', { flow: 'unlock' });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toMatchObject({
      source_surface: 'ios_app',
      device_class: 'ios',
      browser_family: 'ios_app',
      os_version: 'unknown',
      browser_version: '2.1',
    });
  });

  it('resolves Chromium platformVersion via userAgentData.getHighEntropyValues and filters frozen/zero versions', async () => {
    const getHighEntropyValues = vi.fn().mockResolvedValue({ platformVersion: '15.3.1.99' });
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.6834.110 Safari/537.36',
      platform: 'MacIntel',
      maxTouchPoints: 0,
      userAgentData: { getHighEntropyValues },
    });

    reportVaultPasskeyUnlockFailure('approve_release_failed', { flow: 'approve_release' });
    await vi.waitFor(() => expect(apiFetchSpy).toHaveBeenCalledTimes(1));
    expect(getHighEntropyValues).toHaveBeenCalledWith(['platformVersion']);
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'approve_release',
      outcome_code: 'approve_release_failed',
      device_class: 'macos',
      source_surface: 'web',
      browser_family: 'chrome',
      os_version: '15.3.1',
      browser_version: '132.0',
    });

    for (const rejected of ['0', '0.0', '0.0.0', '10.15.7', '10.15', '']) {
      apiFetchSpy.mockClear();
      stubNavigator({
        userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/132.0.6834.110 Safari/537.36',
        platform: 'MacIntel',
        maxTouchPoints: 0,
        userAgentData: { getHighEntropyValues: vi.fn().mockResolvedValue({ platformVersion: rejected }) },
      });
      reportVaultPasskeyUnlockFailure('authorization_failed', { flow: 'sign' });
      await vi.waitFor(() => expect(apiFetchSpy).toHaveBeenCalledTimes(1));
      expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body)).os_version).toBe('unknown');
    }
  });

  it('falls back to os_version="unknown" when userAgentData.getHighEntropyValues times out or rejects', async () => {
    vi.useFakeTimers();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/132.0.6834.110 Safari/537.36',
      platform: 'MacIntel',
      maxTouchPoints: 0,
      userAgentData: { getHighEntropyValues: vi.fn(() => new Promise(() => undefined)) },
    });

    reportVaultPasskeyUnlockFailure('authorization_window_timeout', { flow: 'approve_release' });
    expect(apiFetchSpy).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(200);
    expect(apiFetchSpy).toHaveBeenCalledTimes(1);
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toMatchObject({
      flow: 'approve_release',
      outcome_code: 'authorization_window_timeout',
      os_version: 'unknown',
    });

    apiFetchSpy.mockClear();
    vi.useRealTimers();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/132.0.6834.110 Safari/537.36',
      platform: 'MacIntel',
      maxTouchPoints: 0,
      userAgentData: { getHighEntropyValues: vi.fn().mockRejectedValue(new Error('denied')) },
    });
    reportVaultPasskeyUnlockFailure('authorization_failed', { flow: 'sign' });
    await vi.waitFor(() => expect(apiFetchSpy).toHaveBeenCalledTimes(1));
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body)).os_version).toBe('unknown');
  });

  it('forwards validated optional WebAuthn diagnostics and strips malformed or unknown fields', () => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Version/18.3.1 Safari/605.1.15',
      platform: 'MacIntel',
      maxTouchPoints: 0,
    });

    const parsed = parseVaultPasskeySandboxDiagnostics({
      auth_flags: { up: true, uv: false, be: true, bs: false, credential_id: 'secret' },
      factor_match: 'matched',
      copy_index: 3,
      probe_fp: 'nope',
      prf_output: 'deadbeef',
    });
    expect(parsed).toEqual({
      auth_flags: { up: true, uv: false, be: true, bs: false },
      factor_match: 'matched',
      copy_index: 3,
    });

    reportVaultPasskeyUnlockFailure('passkey_prf_mismatch', {
      flow: 'approve_release',
      diagnostics: parsed,
    });
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'approve_release',
      outcome_code: 'passkey_prf_mismatch',
      device_class: 'macos',
      source_surface: 'web',
      browser_family: 'safari',
      os_version: 'unknown',
      browser_version: '18.3.1',
      auth_flags: { up: true, uv: false, be: true, bs: false },
      factor_match: 'matched',
      copy_index: 3,
    });

    // Malformed diagnostics drop invalid fields cleanly without throwing.
    expect(parseVaultPasskeySandboxDiagnostics(null)).toBeUndefined();
    expect(parseVaultPasskeySandboxDiagnostics('bad')).toBeUndefined();
    expect(parseVaultPasskeySandboxDiagnostics({ auth_flags: { up: true, uv: true, be: false } })).toBeUndefined();
    expect(parseVaultPasskeySandboxDiagnostics({ auth_flags: { up: 1, uv: true, be: false, bs: false } })).toBeUndefined();
    expect(parseVaultPasskeySandboxDiagnostics({ copy_index: 0 })).toBeUndefined();
    expect(parseVaultPasskeySandboxDiagnostics({ factor_match: 'unmatched', copy_index: 1 })).toEqual({
      factor_match: 'unmatched',
    });
    expect(parseVaultPasskeySandboxDiagnostics({ factor_match: 'matched', copy_index: 16 })).toEqual({
      factor_match: 'matched',
    });
    expect(parseVaultPasskeySandboxDiagnostics({ factor_match: 'matched', copy_index: -1 })).toEqual({
      factor_match: 'matched',
    });
    expect(parseVaultPasskeySandboxDiagnostics({ factor_match: 'matched', copy_index: 1.5 })).toEqual({
      factor_match: 'matched',
    });
  });

  it('parses Edge and Firefox browser families cleanly on web', () => {
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/132.0.0.0 Safari/537.36 Edg/132.0.2957.115',
      platform: 'Win32',
      maxTouchPoints: 0,
    });
    reportVaultPasskeyUnlockFailure('passkey_uv_missing');
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'unknown',
      outcome_code: 'passkey_uv_missing',
      device_class: 'windows',
      source_surface: 'web',
      browser_family: 'edge',
      os_version: 'unknown',
      browser_version: '132.0',
    });

    apiFetchSpy.mockClear();
    stubNavigator({
      userAgent: 'Mozilla/5.0 (X11; Linux x86_64; rv:135.0) Gecko/20100101 Firefox/135.0.1',
      platform: 'Linux x86_64',
      maxTouchPoints: 0,
    });
    reportVaultPasskeyUnlockFailure('passkey_wrong_credential');
    expect(JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body))).toEqual({
      flow: 'unknown',
      outcome_code: 'passkey_wrong_credential',
      device_class: 'linux',
      source_surface: 'web',
      browser_family: 'firefox',
      os_version: 'unknown',
      browser_version: '135.0.1',
    });
  });

  it('reports desktop_app surface with numeric OS and app versions when provided by the shell', () => {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_VERSION__', { configurable: true, value: '3.2.15-rc.1' });
    Object.defineProperty(window, '__AVIBE_DESKTOP_DEVICE__', {
      configurable: true,
      value: { kind: 'desktop_app', system_version: 'macOS 26.6.2', app_version: '3.2.15' },
    });
    stubNavigator({
      userAgent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
      platform: 'MacIntel',
      maxTouchPoints: 0,
    });

    reportVaultPasskeyUnlockFailure('passkey_prf_mismatch', { flow: 'unlock' });

    const body = JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body));
    expect(body).toEqual({
      flow: 'unlock',
      outcome_code: 'passkey_prf_mismatch',
      device_class: 'macos',
      source_surface: 'desktop_app',
      browser_family: 'desktop_app',
      os_version: '26.6.2',
      browser_version: '3.2.15',
    });
  });

  it('reports ios_app surface with native device.describe OS version and shellVersion', async () => {
    Object.defineProperty(window, 'avibeNative', {
      configurable: true,
      value: {
        contract: 1,
        platform: 'ios',
        shellVersion: '2.0 (100)',
        capabilities: { device: 1 },
        call: vi.fn().mockResolvedValue({ system_version: 'iOS 26.1', app_version: '2.0 (100)' }),
        on: vi.fn(() => () => undefined),
      },
    });
    stubNavigator({
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_3_1 like Mac OS X) AppleWebKit/605.1.15',
      platform: 'iPhone',
      maxTouchPoints: 5,
    });

    reportVaultPasskeyUnlockFailure('passkey_uv_missing', { flow: 'sign' });

    await vi.waitFor(() => expect(apiFetchSpy).toHaveBeenCalledTimes(1));
    const body = JSON.parse(String(apiFetchSpy.mock.calls[0][1]?.body));
    expect(body).toEqual({
      flow: 'sign',
      outcome_code: 'passkey_uv_missing',
      device_class: 'ios',
      source_surface: 'ios_app',
      browser_family: 'ios_app',
      os_version: '26.1',
      browser_version: '2.0',
    });
  });

  it('ignores codes outside the closed 19-code set and swallows fetch errors', async () => {
    apiFetchSpy.mockRejectedValueOnce(new Error('network down'));
    reportVaultPasskeyUnlockFailure('sandbox_integrity_failed');
    reportVaultPasskeyUnlockFailure(undefined);
    expect(apiFetchSpy).not.toHaveBeenCalled();

    expect(() => reportVaultPasskeyUnlockFailure('unlock_failed')).not.toThrow();
    expect(apiFetchSpy).toHaveBeenCalledTimes(1);
    await Promise.resolve();
  });
});
