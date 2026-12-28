import { apiFetch } from './apiFetch';
import { isDesktopShell } from './desktopShell';
import { desktopDeviceDescription, hasNativeCapability, isNativeShell, nativeDeviceDescribe } from './native';

export type VaultPasskeyStage = 'window_open' | 'present' | 'dispatch' | 'reply' | 'handoff';
type VaultPasskeyOperation = 'setup' | 'unlock' | 'static_seal' | 'approval';

export type VaultPasskeyDiagnosticFlow =
  | 'unlock'
  | 'reveal'
  | 'approve_release'
  | 'sign'
  | 'seal'
  | 'passkey_change'
  | 'policy'
  | 'standard_reveal'
  | 'standard_upgrade'
  | 'hd_wallet'
  | 'delete_authz'
  | 'approval'
  | 'unknown';

export type VaultPasskeyUnlockDiagnosticCode =
  | 'passkey_wrong_credential'
  | 'passkey_uv_missing'
  | 'passkey_prf_mismatch'
  | 'passkey_cancelled'
  | 'passkey_prf_unavailable'
  | 'unlock_failed'
  | 'authorization_failed'
  | 'authorization_cancelled'
  | 'authorization_popup_blocked'
  | 'authorization_window_closed'
  | 'authorization_window_timeout'
  | 'approve_release_failed'
  | 'reveal_failed'
  | 'sign_failed'
  | 'seal_failed'
  | 'policy_authorization_failed'
  | 'standard_reveal_authorization_failed'
  | 'standard_upgrade_authorization_failed'
  | 'passkey_rotate_failed';

export type VaultPasskeyDeviceClass = 'ios' | 'ipados' | 'macos' | 'windows' | 'linux' | 'android' | 'other';
export type VaultPasskeySourceSurface = 'web' | 'ios_app' | 'desktop_app';
export type VaultPasskeyBrowserFamily = 'safari' | 'chrome' | 'edge' | 'firefox' | 'ios_app' | 'desktop_app' | 'other';

export type VaultPasskeyAuthFlags = { up: boolean; uv: boolean; be: boolean; bs: boolean };
export type VaultPasskeyFactorMatch = 'matched' | 'unmatched' | 'unknown';
export type VaultPasskeySandboxDiagnostics = {
  auth_flags?: VaultPasskeyAuthFlags;
  factor_match?: VaultPasskeyFactorMatch;
  copy_index?: number;
};

export type VaultPasskeyUnlockDiagnosticPayload = {
  flow: VaultPasskeyDiagnosticFlow;
  outcome_code: VaultPasskeyUnlockDiagnosticCode;
  device_class: VaultPasskeyDeviceClass;
  source_surface: VaultPasskeySourceSurface;
  browser_family: VaultPasskeyBrowserFamily;
  os_version: string;
  browser_version: string;
  auth_flags?: VaultPasskeyAuthFlags;
  factor_match?: VaultPasskeyFactorMatch;
  copy_index?: number;
};

// Keep this allowlist in sync with the UI server. Sandbox errors may carry arbitrary text.
const codes = new Set([
  'authorization_failed', 'approve_release_failed', 'reveal_failed', 'sign_failed',
  'policy_authorization_failed', 'standard_reveal_authorization_failed',
  'standard_upgrade_authorization_failed', 'passkey_rotate_failed',
  'authorization_cancelled', 'authorization_popup_blocked', 'authorization_window_closed',
  'authorization_window_timeout', 'passkey_cancelled', 'passkey_prf_mismatch',
  'passkey_prf_unavailable', 'passkey_uv_missing', 'passkey_wrong_credential',
  'sandbox_ready_timeout', 'sandbox_request_timeout', 'sandbox_unavailable',
  'seal_failed', 'setup_failed', 'setup_popup_blocked', 'setup_window_closed', 'setup_window_timeout', 'unlock_failed',
]);

const DIAGNOSTIC_FLOWS: ReadonlySet<string> = new Set<VaultPasskeyDiagnosticFlow>([
  'unlock',
  'reveal',
  'approve_release',
  'sign',
  'seal',
  'passkey_change',
  'policy',
  'standard_reveal',
  'standard_upgrade',
  'hd_wallet',
  'delete_authz',
  'approval',
  'unknown',
]);

const UNLOCK_DIAGNOSTIC_CODES: ReadonlySet<string> = new Set<VaultPasskeyUnlockDiagnosticCode>([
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
]);

const FACTOR_MATCH_VALUES: ReadonlySet<string> = new Set<VaultPasskeyFactorMatch>(['matched', 'unmatched', 'unknown']);
const REJECTED_WEB_OS_VERSIONS: ReadonlySet<string> = new Set(['0', '0.0', '0.0.0', '10.15', '10.15.7']);

const ASCII_VERSION_SEGMENT = /^[0-9]{1,3}$/;
const NATIVE_DESCRIBE_TIMEOUT_MS = 300;
const WEB_UA_DATA_TIMEOUT_MS = 200;

type NavigatorUAData = {
  getHighEntropyValues?: (hints: string[]) => Promise<{ platformVersion?: unknown }>;
};

function isOwnBoolean(obj: Record<string, unknown>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key) && typeof obj[key] === 'boolean';
}

export function parseVaultPasskeySandboxDiagnostics(raw: unknown): VaultPasskeySandboxDiagnostics | undefined {
  try {
    if (typeof raw !== 'object' || raw === null || Array.isArray(raw)) return undefined;
    const record = raw as Record<string, unknown>;
    const parsed: VaultPasskeySandboxDiagnostics = {};

    if (Object.prototype.hasOwnProperty.call(record, 'auth_flags')) {
      const rawFlags = record.auth_flags;
      if (typeof rawFlags === 'object' && rawFlags !== null && !Array.isArray(rawFlags)) {
        const flags = rawFlags as Record<string, unknown>;
        if (
          isOwnBoolean(flags, 'up')
          && isOwnBoolean(flags, 'uv')
          && isOwnBoolean(flags, 'be')
          && isOwnBoolean(flags, 'bs')
        ) {
          parsed.auth_flags = {
            up: flags.up as boolean,
            uv: flags.uv as boolean,
            be: flags.be as boolean,
            bs: flags.bs as boolean,
          };
        }
      }
    }

    if (Object.prototype.hasOwnProperty.call(record, 'factor_match')) {
      const rawMatch = record.factor_match;
      if (typeof rawMatch === 'string' && FACTOR_MATCH_VALUES.has(rawMatch)) {
        parsed.factor_match = rawMatch as VaultPasskeyFactorMatch;
      }
    }

    if (parsed.factor_match === 'matched' && Object.prototype.hasOwnProperty.call(record, 'copy_index')) {
      const rawIndex = record.copy_index;
      if (typeof rawIndex === 'number' && Number.isInteger(rawIndex) && rawIndex >= 0 && rawIndex <= 15) {
        parsed.copy_index = rawIndex === 0 ? 0 : rawIndex;
      }
    }

    return parsed.auth_flags !== undefined || parsed.factor_match !== undefined || parsed.copy_index !== undefined
      ? parsed
      : undefined;
  } catch {
    return undefined;
  }
}

function normalizeDiagnosticVersion(raw: unknown): string {
  if (typeof raw !== 'string') return 'unknown';
  const match = /[0-9]+(?:\.[0-9]+)*/.exec(raw);
  if (!match) return 'unknown';
  const accepted: string[] = [];
  for (const part of match[0].split('.')) {
    if (accepted.length >= 3 || !ASCII_VERSION_SEGMENT.test(part)) break;
    accepted.push(part);
  }
  return accepted.length > 0 ? accepted.join('.') : 'unknown';
}

function detectSourceSurface(): VaultPasskeySourceSurface {
  if (isDesktopShell()) return 'desktop_app';
  if (isNativeShell() && typeof window !== 'undefined' && window.avibeNative?.platform === 'ios') {
    return 'ios_app';
  }
  const mobile =
    typeof window !== 'undefined'
      ? (window as unknown as { avibeMobile?: { contract?: unknown; platform?: unknown } }).avibeMobile
      : undefined;
  if (mobile?.contract === 1 && mobile.platform !== 'android') {
    return 'ios_app';
  }
  return 'web';
}

function detectDeviceClass(surface: VaultPasskeySourceSurface): VaultPasskeyDeviceClass {
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  const platform = typeof navigator !== 'undefined' ? (navigator.platform || '') : '';
  const maxTouchPoints =
    typeof navigator !== 'undefined' && typeof navigator.maxTouchPoints === 'number'
      ? navigator.maxTouchPoints
      : 0;
  if (/iPad/i.test(ua) || ((/Macintosh/i.test(ua) || platform === 'MacIntel') && maxTouchPoints > 1)) {
    return 'ipados';
  }
  if (/iPhone|iPod/i.test(ua)) return 'ios';
  if (/Android/i.test(ua)) return 'android';
  if (/Macintosh|Mac OS X|MacIntel/i.test(ua) || /Mac/i.test(platform)) return 'macos';
  if (/Windows|Win32|Win64/i.test(ua) || /Win/i.test(platform)) return 'windows';
  if (/Linux|X11/i.test(ua) || /Linux/i.test(platform)) return 'linux';
  return surface === 'ios_app' ? 'ios' : 'other';
}

function readDeviceStringField(value: unknown, key: 'system_version' | 'app_version'): string | undefined {
  if (typeof value !== 'object' || value === null) return undefined;
  const field = (value as Record<string, unknown>)[key];
  return typeof field === 'string' ? field : undefined;
}

function detectBrowser(surface: VaultPasskeySourceSurface): {
  browser_family: VaultPasskeyBrowserFamily;
  browser_version: string;
} {
  if (surface === 'desktop_app') {
    const shellVersion = typeof window !== 'undefined' ? window.__AVIBE_DESKTOP_VERSION__ : undefined;
    const describedVersion = readDeviceStringField(desktopDeviceDescription(), 'app_version');
    return {
      browser_family: 'desktop_app',
      browser_version: normalizeDiagnosticVersion(shellVersion ?? describedVersion),
    };
  }
  if (surface === 'ios_app') {
    const shellVersion = typeof window !== 'undefined' ? window.avibeNative?.shellVersion : undefined;
    return {
      browser_family: 'ios_app',
      browser_version: normalizeDiagnosticVersion(shellVersion),
    };
  }
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  const edge = /\bEdg(?:A|iOS)?\/([0-9]+(?:\.[0-9]+)*)/i.exec(ua);
  if (edge) return { browser_family: 'edge', browser_version: normalizeDiagnosticVersion(edge[1]) };
  const firefox = /\b(?:Firefox|FxiOS)\/([0-9]+(?:\.[0-9]+)*)/i.exec(ua);
  if (firefox) return { browser_family: 'firefox', browser_version: normalizeDiagnosticVersion(firefox[1]) };
  if (!/\bOPR\//i.test(ua)) {
    const chrome = /\b(?:Chrome|CriOS)\/([0-9]+(?:\.[0-9]+)*)/i.exec(ua);
    if (chrome) return { browser_family: 'chrome', browser_version: normalizeDiagnosticVersion(chrome[1]) };
  }
  if (/\bSafari\//i.test(ua) && !/\b(?:Chrome|CriOS|Chromium|Edg|EdgA|EdgiOS|FxiOS|Firefox|OPR|OPiOS)\b/i.test(ua)) {
    const safari = /\bVersion\/([0-9]+(?:\.[0-9]+)*)/i.exec(ua);
    return { browser_family: 'safari', browser_version: normalizeDiagnosticVersion(safari?.[1]) };
  }
  return { browser_family: 'other', browser_version: 'unknown' };
}

function sanitizeWebOsVersion(raw: unknown): string {
  const normalized = normalizeDiagnosticVersion(raw);
  if (normalized === 'unknown' || REJECTED_WEB_OS_VERSIONS.has(normalized)) {
    return 'unknown';
  }
  return normalized;
}

function parseIosUaOsVersion(ua: string): string {
  const iosUa = /(?:iPhone |CPU )OS ([0-9]{1,3}(?:_[0-9]{1,3}){0,2})/i.exec(ua);
  if (!iosUa) return 'unknown';
  const parsed = sanitizeWebOsVersion(iosUa[1].replace(/_/g, '.'));
  if (parsed === 'unknown') return 'unknown';
  const [majorStr, minorStr] = parsed.split('.');
  const major = Number(majorStr);
  const minor = minorStr !== undefined ? Number(minorStr) : 0;
  if (major === 18 && minor >= 6 && !/\bVersion\/18(?:\.[0-9]+)*\b/i.test(ua)) {
    return 'unknown';
  }
  return parsed;
}

function detectWebIosOsVersion(deviceClass: VaultPasskeyDeviceClass): string {
  if (deviceClass !== 'ios' && deviceClass !== 'ipados') return 'unknown';
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  return parseIosUaOsVersion(ua);
}

function getWebUserAgentData(): NavigatorUAData | undefined {
  if (typeof navigator === 'undefined') return undefined;
  const uaData = (navigator as Navigator & { userAgentData?: unknown }).userAgentData;
  if (typeof uaData !== 'object' || uaData === null) return undefined;
  return uaData as NavigatorUAData;
}

function detectOsVersionSync(surface: VaultPasskeySourceSurface, deviceClass: VaultPasskeyDeviceClass): string {
  if (surface === 'web') return detectWebIosOsVersion(deviceClass);
  if (surface === 'desktop_app') {
    return normalizeDiagnosticVersion(readDeviceStringField(desktopDeviceDescription(), 'system_version'));
  }
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  return parseIosUaOsVersion(ua);
}

export function detectVaultPasskeySurface(): {
  device_class: VaultPasskeyDeviceClass;
  source_surface: VaultPasskeySourceSurface;
  browser_family: VaultPasskeyBrowserFamily;
} {
  const source_surface = detectSourceSurface();
  const device_class = detectDeviceClass(source_surface);
  const { browser_family } = detectBrowser(source_surface);
  return { device_class, source_surface, browser_family };
}

function sendUnlockDiagnostic(payload: VaultPasskeyUnlockDiagnosticPayload): void {
  void apiFetch('/api/vault/passkey-diagnostics', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    keepalive: true,
  }).catch(() => undefined);
}

/**
 * Best-effort, closed-schema local diagnostic log when a Protected Vault passkey or authorization
 * step fails on any surface (web, iOS App, Desktop App). Sends ONLY closed enum values, bounded
 * numeric versions, and optional closed WebAuthn flags/factor-match metadata — never raw
 * User-Agent, credential IDs, keys, salts, PRF bytes, or exception text.
 */
export function reportVaultPasskeyUnlockFailure(
  errorCode: string | undefined,
  options?: { flow?: VaultPasskeyDiagnosticFlow; diagnostics?: VaultPasskeySandboxDiagnostics },
): void {
  try {
    if (!errorCode || !UNLOCK_DIAGNOSTIC_CODES.has(errorCode)) return;
    const outcome_code = errorCode as VaultPasskeyUnlockDiagnosticCode;
    const flow: VaultPasskeyDiagnosticFlow =
      options?.flow && DIAGNOSTIC_FLOWS.has(options.flow) ? options.flow : 'unknown';
    const diagnostics = parseVaultPasskeySandboxDiagnostics(options?.diagnostics);
    const source_surface = detectSourceSurface();
    const device_class = detectDeviceClass(source_surface);
    const { browser_family, browser_version } = detectBrowser(source_surface);
    const os_version = detectOsVersionSync(source_surface, device_class);
    const basePayload: VaultPasskeyUnlockDiagnosticPayload = {
      flow,
      outcome_code,
      device_class,
      source_surface,
      browser_family,
      os_version,
      browser_version,
      ...(diagnostics?.auth_flags ? { auth_flags: diagnostics.auth_flags } : {}),
      ...(diagnostics?.factor_match ? { factor_match: diagnostics.factor_match } : {}),
      ...(diagnostics?.copy_index !== undefined ? { copy_index: diagnostics.copy_index } : {}),
    };

    if (source_surface === 'web' && os_version === 'unknown' && device_class !== 'ios') {
      const uaData = getWebUserAgentData();
      if (typeof uaData?.getHighEntropyValues === 'function') {
        let timer: ReturnType<typeof setTimeout> | undefined;
        const timeout = new Promise<null>((resolve) => {
          timer = setTimeout(() => resolve(null), WEB_UA_DATA_TIMEOUT_MS);
        });
        let highEntropy: Promise<{ platformVersion?: unknown } | null>;
        try {
          highEntropy = Promise.resolve(uaData.getHighEntropyValues(['platformVersion'])).catch(() => null);
        } catch {
          if (timer !== undefined) clearTimeout(timer);
          sendUnlockDiagnostic(basePayload);
          return;
        }
        void Promise.race([highEntropy, timeout])
          .then((values) => {
            if (timer !== undefined) clearTimeout(timer);
            const platformVersion =
              typeof values === 'object' && values !== null
                ? sanitizeWebOsVersion((values as { platformVersion?: unknown }).platformVersion)
                : 'unknown';
            sendUnlockDiagnostic({
              ...basePayload,
              os_version: platformVersion !== 'unknown' ? platformVersion : basePayload.os_version,
            });
          })
          .catch(() => {
            if (timer !== undefined) clearTimeout(timer);
            sendUnlockDiagnostic(basePayload);
          });
        return;
      }
    }

    if (source_surface === 'ios_app' && hasNativeCapability('device')) {
      let timer: ReturnType<typeof setTimeout> | undefined;
      const timeout = new Promise<null>((resolve) => {
        timer = setTimeout(() => resolve(null), NATIVE_DESCRIBE_TIMEOUT_MS);
      });
      void Promise.race([
        nativeDeviceDescribe().catch(() => null),
        timeout,
      ])
        .then((described) => {
          if (timer !== undefined) clearTimeout(timer);
          const nativeOs = normalizeDiagnosticVersion(readDeviceStringField(described, 'system_version'));
          const nativeApp = normalizeDiagnosticVersion(readDeviceStringField(described, 'app_version'));
          sendUnlockDiagnostic({
            ...basePayload,
            os_version: nativeOs !== 'unknown' ? nativeOs : basePayload.os_version,
            browser_version: basePayload.browser_version !== 'unknown' ? basePayload.browser_version : nativeApp,
          });
        })
        .catch(() => {
          if (timer !== undefined) clearTimeout(timer);
          sendUnlockDiagnostic(basePayload);
        });
      return;
    }

    sendUnlockDiagnostic(basePayload);
  } catch {
    // Best-effort diagnostics must never block or alter the user-facing error flow.
  }
}

export function reportVaultPasskeyHandoff(operation: VaultPasskeyOperation, stage: VaultPasskeyStage, errorCode?: string): void {
  const code = errorCode && codes.has(errorCode) ? errorCode : 'other';
  if (code === 'setup_popup_blocked' || code === 'authorization_popup_blocked') stage = 'window_open';
  // A sandbox report with this code counts toward handoff only when the reserved window is still
  // open. This is a pairing/presentation failure, not evidence that the native card was visible.
  if (code === 'authorization_window_closed') stage = 'present';
  void apiFetch('/api/vault/desktop-passkey-handoff', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ operation, stage, code }),
    keepalive: true,
  }).catch(() => undefined);
}
