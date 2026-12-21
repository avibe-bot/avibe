// Shared coordination helpers for the CLI-to-Desktop Runtime take-over flow
// (ui/design: desktop/takeover/*). All state stays inside the mounted React
// host/setting components; these lightweight DOM events let Settings › General
// open the same Workbench ask dialog and refresh when status changes.

import type { TFunction } from 'i18next';
import { selectBootstrapPlatform, type BootstrapPlatform } from '../desktop/bootstrapView';
import type { DesktopTakeoverOutcome, DesktopTakeoverStatus } from './desktopShell';
import type { TranslationKey } from '../i18n/types';

export const OPEN_DESKTOP_TAKEOVER_EVENT = 'avibe:desktop-takeover-open';
export const DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT = 'avibe:desktop-takeover-status-changed';

/** Closed refusal code returned by the engine on unsupported platforms (Windows). */
export const UNSUPPORTED_PLATFORM_REFUSAL_CODE = 'unsupported_platform';

const DESKTOP_UNRECOVERED_STEPS = new Set([
  'start_bundled',
  'bundled_ready',
  'install_trampoline',
  'record_completed',
]);

const PRE_STOP_FAILED_STEPS = new Set(['precheck', 'journal_write']);

export function isTakeoverUnsupportedPlatform(status: DesktopTakeoverStatus | null | undefined): boolean {
  return status?.refusal_code === UNSUPPORTED_PLATFORM_REFUSAL_CODE;
}

export function requestDesktopTakeoverDialog(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(OPEN_DESKTOP_TAKEOVER_EVENT));
}

export function notifyDesktopTakeoverStatusChanged(): void {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT));
}

function stripLeadingV(version: string): string {
  return version.trim().replace(/^v/i, '');
}

function currentDesktopPlatform(): BootstrapPlatform | undefined {
  return typeof navigator === 'undefined' ? undefined : selectBootstrapPlatform(navigator);
}

/** Translation key for the restored-failure dialog copy, picked by desktop OS. */
export function failedRestoredTranslationKey(
  platform: BootstrapPlatform | undefined = currentDesktopPlatform(),
): TranslationKey {
  return platform === 'windows'
    ? 'desktopTakeover.dialog.failedRestoredWindows'
    : 'desktopTakeover.dialog.failedRestored';
}

/** Formats a refusal outcome discovered at press time into its localized sentence. */
export function formatRefusalOutcomeMessage(
  t: TFunction,
  outcome: DesktopTakeoverOutcome,
  platform: BootstrapPlatform | undefined = currentDesktopPlatform(),
): string {
  if (outcome.code === 'refused_newer_runtime') {
    const runtimeVersion = stripLeadingV(outcome.runtime_version);
    const appVersion = stripLeadingV(outcome.app_version);
    if (runtimeVersion && appVersion) {
      return t('desktopTakeover.dialog.refused.newerRuntime', { runtimeVersion, appVersion });
    }
    return t('desktopTakeover.dialog.refused.newerRuntimeNoVersions');
  }
  switch (outcome.code) {
    case 'refused_database_ahead':
      return t('desktopTakeover.dialog.refused.databaseAhead');
    case 'refused_version_check_unavailable':
      return t('desktopTakeover.dialog.refused.versionCheckUnavailable');
    case 'refused_database_check_unavailable':
      return t('desktopTakeover.dialog.refused.databaseCheckUnavailable');
    case 'refused_unverified_launcher':
      return t('desktopTakeover.dialog.refused.unverifiedLauncher');
    case 'refused_bundled_unavailable':
      return t('desktopTakeover.dialog.refused.bundledUnavailable');
    case 'refused_target_changed':
      return t('desktopTakeover.dialog.refused.targetChanged');
    case 'refused_pending_recovery':
      return t(
        platform === 'windows'
          ? 'desktopTakeover.dialog.refused.pendingRecoveryWindows'
          : 'desktopTakeover.dialog.refused.pendingRecovery',
      );
    default:
      return t('desktopTakeover.dialog.refused.generic');
  }
}

/** True when `failed_restored` occurred before any service stop (nothing was touched). */
export function isPreStopFailedRestored(outcome: Extract<DesktopTakeoverOutcome, { code: 'failed_restored' }>): boolean {
  return PRE_STOP_FAILED_STEPS.has(outcome.failed_step);
}

/** Fallback dialog copy if `failed_restore_incomplete` resolves while Workbench is still mounted.
 *  Uses the engine-provided `unrecovered_kind` discriminator so the dialog always agrees with the card. */
export function unrecoveredFallbackTranslationKey(
  outcome: Extract<DesktopTakeoverOutcome, { code: 'failed_restore_incomplete' }>,
  platform: BootstrapPlatform | undefined = currentDesktopPlatform(),
): TranslationKey {
  const isWindows = platform === 'windows';
  if (outcome.unrecovered_kind === 'reinstall_cli') {
    return isWindows
      ? 'desktopTakeover.dialog.unrecoveredReinstallWindows'
      : 'desktopTakeover.dialog.unrecoveredReinstall';
  }
  if (outcome.unrecovered_kind === 'desktop_reopen') {
    return isWindows
      ? 'desktopTakeover.dialog.unrecoveredDesktopWindows'
      : 'desktopTakeover.dialog.unrecoveredDesktop';
  }
  if (outcome.unrecovered_kind === 'cli_launcher_intact') {
    return isWindows
      ? 'desktopTakeover.dialog.unrecoveredCliWindows'
      : 'desktopTakeover.dialog.unrecoveredCli';
  }
  if (DESKTOP_UNRECOVERED_STEPS.has(outcome.failed_step)) {
    return isWindows
      ? 'desktopTakeover.dialog.unrecoveredDesktopWindows'
      : 'desktopTakeover.dialog.unrecoveredDesktop';
  }
  return isWindows
    ? 'desktopTakeover.dialog.unrecoveredCliWindows'
    : 'desktopTakeover.dialog.unrecoveredCli';
}

/** Maps a pre-check refusal code known in advance to its short Settings row reason key. */
export function settingsRefusalReasonKey(
  refusalCode: string,
  platform: BootstrapPlatform | undefined = currentDesktopPlatform(),
): TranslationKey {
  switch (refusalCode) {
    case 'newer_runtime':
      return 'desktopTakeover.settings.reasons.newerRuntime';
    case 'database_ahead':
      return 'desktopTakeover.settings.reasons.databaseAhead';
    case 'pending_recovery':
      return platform === 'windows'
        ? 'desktopTakeover.settings.reasons.pendingRecoveryWindows'
        : 'desktopTakeover.settings.reasons.pendingRecovery';
    case 'version_check_unavailable':
      return 'desktopTakeover.settings.reasons.versionCheckUnavailable';
    case 'database_check_unavailable':
      return 'desktopTakeover.settings.reasons.databaseCheckUnavailable';
    case 'unverified_launcher':
      return 'desktopTakeover.settings.reasons.unverifiedLauncher';
    default:
      return 'desktopTakeover.settings.reasons.generic';
  }
}
