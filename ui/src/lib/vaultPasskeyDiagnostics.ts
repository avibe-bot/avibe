import { apiFetch } from './apiFetch';
import { isDesktopShell } from './desktopShell';
import { desktopDeviceDescription, hasNativeCapability, isNativeShell, nativeDeviceDescribe } from './native';

export type VaultPasskeyStage = 'window_open' | 'present' | 'dispatch' | 'reply' | 'handoff';
type VaultPasskeyOperation = 'setup' | 'unlock' | 'static_seal' | 'approval';

export type VaultPasskeyUnlockDiagnosticCode =
  | 'passkey_wrong_credential'
  | 'passkey_uv_missing'
  | 'passkey_prf_mismatch'
  | 'passkey_cancelled'
  | 'passkey_prf_unavailable'
  | 'unlock_failed';

export type VaultPasskeyDeviceClass = 'ios' | 'ipados' | 'macos' | 'windows' | 'linux' | 'android' | 'other';
export type VaultPasskeySourceSurface = 'web' | 'ios_app' | 'desktop_app';
export type VaultPasskeyBrowserFamily = 'safari' | 'chrome' | 'edge' | 'firefox' | 'ios_app' | 'desktop_app' | 'other';

export type VaultPasskeyUnlockDiagnosticPayload = {
  outcome_code: VaultPasskeyUnlockDiagnosticCode;
  device_class: VaultPasskeyDeviceClass;
  source_surface: VaultPasskeySourceSurface;
  browser_family: VaultPasskeyBrowserFamily;
  os_version: string;
  browser_version: string;
};

// Keep this allowlist in sync with the UI server. Sandbox errors may carry arbitrary text.
const codes = new Set([
  'authorization_cancelled', 'authorization_popup_blocked', 'authorization_window_closed',
  'authorization_window_timeout', 'passkey_cancelled', 'passkey_prf_mismatch',
  'passkey_prf_unavailable', 'passkey_uv_missing', 'passkey_wrong_credential',
  'sandbox_ready_timeout', 'sandbox_request_timeout', 'sandbox_unavailable',
  'seal_failed', 'setup_failed', 'setup_popup_blocked', 'setup_window_closed', 'setup_window_timeout', 'unlock_failed',
]);

const UNLOCK_DIAGNOSTIC_CODES: ReadonlySet<string> = new Set<VaultPasskeyUnlockDiagnosticCode>([
  'passkey_wrong_credential',
  'passkey_uv_missing',
  'passkey_prf_mismatch',
  'passkey_cancelled',
  'passkey_prf_unavailable',
  'unlock_failed',
]);

const ASCII_VERSION_SEGMENT = /^[0-9]{1,3}$/;
const NATIVE_DESCRIBE_TIMEOUT_MS = 300;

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

function detectOsVersionSync(surface: VaultPasskeySourceSurface): string {
  if (surface === 'web') return 'unknown';
  if (surface === 'desktop_app') {
    return normalizeDiagnosticVersion(readDeviceStringField(desktopDeviceDescription(), 'system_version'));
  }
  const ua = typeof navigator !== 'undefined' ? (navigator.userAgent || '') : '';
  const iosUa = /(?:iPhone |CPU )OS ([0-9]{1,3}(?:_[0-9]{1,3}){0,2})/i.exec(ua);
  return iosUa ? normalizeDiagnosticVersion(iosUa[1].replace(/_/g, '.')) : 'unknown';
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
 * Best-effort, closed-schema local diagnostic log when a Protected Vault unlock fails on any
 * surface (web, iOS App, Desktop App). Sends ONLY closed enum values and bounded numeric versions
 * — never raw User-Agent, credential IDs, keys, salts, PRF bytes, or exception text.
 */
export function reportVaultPasskeyUnlockFailure(errorCode: string | undefined): void {
  try {
    if (!errorCode || !UNLOCK_DIAGNOSTIC_CODES.has(errorCode)) return;
    const outcome_code = errorCode as VaultPasskeyUnlockDiagnosticCode;
    const source_surface = detectSourceSurface();
    const device_class = detectDeviceClass(source_surface);
    const { browser_family, browser_version } = detectBrowser(source_surface);
    const os_version = detectOsVersionSync(source_surface);
    const basePayload: VaultPasskeyUnlockDiagnosticPayload = {
      outcome_code,
      device_class,
      source_surface,
      browser_family,
      os_version,
      browser_version,
    };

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
