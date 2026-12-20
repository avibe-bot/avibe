// Shared coordination helpers for the CLI-to-Desktop Runtime take-over flow
// (ui/design: desktop/takeover/*). All state stays inside the mounted React
// host/setting components; these lightweight DOM events let Settings › General
// open the same Workbench ask dialog and refresh when status changes.

import type { DesktopTakeoverOutcome, DesktopTakeoverStatus } from './desktopShell';
import type { TranslationKey } from '../i18n/types';

export const OPEN_DESKTOP_TAKEOVER_EVENT = 'avibe:desktop-takeover-open';
export const DESKTOP_TAKEOVER_STATUS_CHANGED_EVENT = 'avibe:desktop-takeover-status-changed';

/** Closed refusal code returned by the engine on unsupported platforms (Windows). */
export const UNSUPPORTED_PLATFORM_REFUSAL_CODE = 'unsupported_platform';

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

/** Maps a refusal outcome discovered at press time to its localized sentence key. */
export function refusalOutcomeTranslationKey(outcome: DesktopTakeoverOutcome): TranslationKey {
  switch (outcome.code) {
    case 'refused_database_ahead':
      return 'desktopTakeover.dialog.refused.databaseAhead';
    case 'refused_newer_runtime':
      return 'desktopTakeover.dialog.refused.newerRuntime';
    case 'refused_version_check_unavailable':
      return 'desktopTakeover.dialog.refused.versionCheckUnavailable';
    case 'refused_database_check_unavailable':
      return 'desktopTakeover.dialog.refused.databaseCheckUnavailable';
    case 'refused_unverified_launcher':
      return 'desktopTakeover.dialog.refused.unverifiedLauncher';
    case 'refused_bundled_unavailable':
      return 'desktopTakeover.dialog.refused.bundledUnavailable';
    case 'refused_target_changed':
      return 'desktopTakeover.dialog.refused.targetChanged';
    case 'refused_pending_recovery':
      return 'desktopTakeover.dialog.refused.pendingRecovery';
    default:
      return 'desktopTakeover.dialog.refused.generic';
  }
}

/** Maps a pre-check refusal code known in advance to its short Settings row reason key. */
export function settingsRefusalReasonKey(refusalCode: string): TranslationKey {
  switch (refusalCode) {
    case 'newer_runtime':
      return 'desktopTakeover.settings.reasons.newerRuntime';
    case 'pending_recovery':
      return 'desktopTakeover.settings.reasons.pendingRecovery';
    case 'version_check_unavailable':
      return 'desktopTakeover.settings.reasons.versionCheckUnavailable';
    default:
      return 'desktopTakeover.settings.reasons.generic';
  }
}
