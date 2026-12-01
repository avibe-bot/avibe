/**
 * Pure presentation logic for the desktop bootstrap card (`desktop/index.html`).
 *
 * Mirrors `BootstrapStatus` in `desktop/runtime-host/src/status.rs`. The Rust
 * side owns every status value; this module maps it to the card's visible state.
 * ui/design: desktop/bootstrap/*
 */

export type BootstrapPhase = 'probing' | 'starting' | 'ready' | 'failed';

export type NoticeCode =
  | 'preparing'
  | 'probing'
  | 'adopted'
  | 'starting'
  | 'ready'
  | 'invalid_origin'
  | 'runtime_not_found'
  | 'runtime_install_failed'
  | 'runtime_discovery_failed'
  | 'runtime_spawn_failed'
  | 'runtime_stopped'
  | 'runtime_ownership_lost'
  | 'runtime_stop_failed'
  | 'launcher_exited'
  | 'ready_timeout'
  | 'workbench_navigation_failed'
  | 'database_disk_full'
  | 'database_disk_full_unconfirmed';

export interface BootstrapNotice {
  code: string;
  seconds?: number;
}

export interface BootstrapStatus {
  phase: BootstrapPhase;
  origin: string;
  attempt: number;
  notice: BootstrapNotice;
  retryable: boolean;
}

export interface BootstrapCatalog {
  retry: string;
  installationHelp: string;
  notRunningTitle: string;
  shellUnavailable: string;
  slowStart: string;
  genericFailure: string;
  notices: Record<NoticeCode, string>;
}

export interface BootstrapViewOptions {
  slow?: boolean;
  unavailable?: boolean;
}

export interface BootstrapCardView {
  phase: BootstrapPhase;
  message: string;
  showHint: boolean;
  showTrack: boolean;
  /** Validated local loopback origin, shown only on failure states that have one. */
  origin: string | null;
  showRetry: boolean;
  showHelp: boolean;
  showActions: boolean;
  documentTitle: string;
}

export const NOTICE_CODES: ReadonlySet<string> = new Set<NoticeCode>([
  'preparing',
  'probing',
  'adopted',
  'starting',
  'ready',
  'invalid_origin',
  'runtime_not_found',
  'runtime_install_failed',
  'runtime_discovery_failed',
  'runtime_spawn_failed',
  'runtime_stopped',
  'runtime_ownership_lost',
  'runtime_stop_failed',
  'launcher_exited',
  'ready_timeout',
  'workbench_navigation_failed',
  'database_disk_full',
  'database_disk_full_unconfirmed',
]);

export function selectLocale(languages: readonly string[]): 'en' | 'zh' {
  for (const language of languages) {
    const normalized = language.toLowerCase();
    if (normalized.startsWith('zh')) {
      return 'zh';
    }
    if (normalized.startsWith('en')) {
      return 'en';
    }
  }
  return 'en';
}

export function localizeNotice(notice: BootstrapNotice, catalog: BootstrapCatalog): string {
  if (!NOTICE_CODES.has(notice.code)) {
    return catalog.genericFailure;
  }
  const code = notice.code as NoticeCode;
  const template = catalog.notices[code];
  if (code !== 'ready_timeout') {
    return template;
  }
  if (!Number.isSafeInteger(notice.seconds) || (notice.seconds ?? -1) < 0) {
    return catalog.genericFailure;
  }
  return template.replace('{{seconds}}', String(notice.seconds));
}

export function showInstallHelp(notice: BootstrapNotice): boolean {
  return (
    notice.code === 'runtime_not_found'
    || notice.code === 'runtime_discovery_failed'
    || notice.code === 'launcher_exited'
  );
}

/**
 * Derive what the bootstrap card renders from the latest native status.
 *
 * The local loopback address is hidden while starting, probing, or handing off
 * to the Workbench — a user does not need to read `127.0.0.1:port` on startup.
 * It is shown only in failure states that carry a validated origin, where it
 * supports diagnosis and anchors copy such as `runtime_ownership_lost`.
 */
export function projectBootstrapCard(
  status: BootstrapStatus | null,
  catalog: BootstrapCatalog,
  options: BootstrapViewOptions = {},
): BootstrapCardView {
  const slow = Boolean(options.slow);
  if (options.unavailable) {
    return {
      phase: 'failed',
      message: catalog.shellUnavailable,
      showHint: false,
      showTrack: false,
      origin: null,
      showRetry: false,
      showHelp: false,
      showActions: false,
      documentTitle: catalog.notRunningTitle,
    };
  }
  if (!status) {
    return {
      phase: 'probing',
      message: catalog.notices.preparing,
      showHint: slow,
      showTrack: true,
      origin: null,
      showRetry: false,
      showHelp: false,
      showActions: false,
      documentTitle: 'Avibe',
    };
  }

  const isFailed = status.phase === 'failed';
  const trimmedOrigin = status.origin.trim();
  const origin = isFailed && trimmedOrigin.length > 0 ? trimmedOrigin : null;
  const showRetry = isFailed && status.retryable;
  const showHelp = isFailed && showInstallHelp(status.notice);

  return {
    phase: status.phase,
    message: localizeNotice(status.notice, catalog),
    showHint: slow && status.phase !== 'failed' && status.phase !== 'ready',
    // The Runtime is either coming up or it is not; a determinate bar would be a
    // lie, and a bar after failure would suggest work is still happening.
    showTrack: !isFailed,
    origin,
    showRetry,
    showHelp,
    showActions: showRetry || showHelp,
    documentTitle: isFailed ? catalog.notRunningTitle : 'Avibe',
  };
}
