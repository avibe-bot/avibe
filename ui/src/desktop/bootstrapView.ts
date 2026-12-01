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
  | 'database_disk_full_unconfirmed'
  | 'registry_link_target_missing'
  | 'registry_unreadable'
  | 'registry_recovery_files_present'
  | 'registry_phase_unknown'
  | 'registry_busy'
  | 'partial_cut_waiting_for_recovery'
  | 'partial_cut_waiting_for_process'
  | 'partial_cut_record_conflict';

export interface BootstrapNotice {
  code: string;
  seconds?: number;
  pid?: number;
  label?: string;
  path?: string;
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
  supportEmail?: string;
}

export type BootstrapMessagePart =
  | { kind: 'text'; text: string }
  | { kind: 'mail'; email: string };

export interface BootstrapCardView {
  phase: BootstrapPhase;
  message: string;
  messageParts: readonly BootstrapMessagePart[];
  showHint: boolean;
  showTrack: boolean;
  /** Validated local loopback origin, shown only on failure states that have one. */
  origin: string | null;
  showRetry: boolean;
  showHelp: boolean;
  showActions: boolean;
  documentTitle: string;
}

export const DEFAULT_SUPPORT_EMAIL = 'support@avibe.bot';

const MAIL_SUPPORT_TOKEN = '<mail>{{support}}</mail>';

/** Closed vocabulary of namable blocker process labels (excluding `* command unreadable`). */
export const VALID_BLOCKER_LABELS: ReadonlySet<string> = new Set([
  'python main.py',
  'python service_main.py',
  'python module main',
  'python module vibe.service_main',
  'python page server',
  'process main.py',
  'process service_main.py',
  'process module main',
  'process module vibe.service_main',
  'process page server',
]);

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
  'registry_link_target_missing',
  'registry_unreadable',
  'registry_recovery_files_present',
  'registry_phase_unknown',
  'registry_busy',
  'partial_cut_waiting_for_recovery',
  'partial_cut_waiting_for_process',
  'partial_cut_record_conflict',
]);

const PATH_NOTICE_CODES: ReadonlySet<NoticeCode> = new Set([
  'registry_link_target_missing',
  'registry_unreadable',
  'registry_recovery_files_present',
]);

function isValidPathValue(path: unknown): path is string {
  if (typeof path !== 'string' || path.length === 0) {
    return false;
  }
  for (let index = 0; index < path.length; index += 1) {
    const code = path.charCodeAt(index);
    if (code < 0x20 || (code >= 0x7f && code <= 0x9f)) {
      return false;
    }
  }
  return true;
}

function interpolateSegment(segment: string, values: Record<string, string>): string {
  let rendered = segment;
  for (const [key, value] of Object.entries(values)) {
    const token = `{{${key}}}`;
    if (rendered.includes(token)) {
      rendered = rendered.replaceAll(token, value);
    }
  }
  return rendered;
}

function renderTemplateParts(
  template: string,
  values: Record<string, string>,
  supportEmail: string,
): readonly BootstrapMessagePart[] {
  const pieces = template.split(MAIL_SUPPORT_TOKEN);
  const parts: BootstrapMessagePart[] = [];
  pieces.forEach((piece, index) => {
    if (index > 0) {
      parts.push({ kind: 'mail', email: supportEmail });
    }
    const text = interpolateSegment(piece, values);
    if (text.length > 0) {
      parts.push({ kind: 'text', text });
    }
  });
  return parts;
}

function joinParts(parts: readonly BootstrapMessagePart[]): string {
  return parts.map((part) => (part.kind === 'mail' ? part.email : part.text)).join('');
}

function plainParts(text: string): readonly BootstrapMessagePart[] {
  return text.length > 0 ? [{ kind: 'text', text }] : [];
}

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

export function localizeNoticeParts(
  notice: BootstrapNotice,
  catalog: BootstrapCatalog,
  supportEmail = DEFAULT_SUPPORT_EMAIL,
): readonly BootstrapMessagePart[] {
  if (!NOTICE_CODES.has(notice.code)) {
    return plainParts(catalog.genericFailure);
  }
  const code = notice.code as NoticeCode;
  const template = catalog.notices[code];
  if (code === 'ready_timeout') {
    if (!Number.isSafeInteger(notice.seconds) || (notice.seconds ?? -1) < 0) {
      return plainParts(catalog.genericFailure);
    }
    return renderTemplateParts(template, { seconds: String(notice.seconds) }, supportEmail);
  }
  if (code === 'partial_cut_waiting_for_process') {
    const validPid = Number.isSafeInteger(notice.pid) && (notice.pid ?? 0) > 0;
    const validLabel = typeof notice.label === 'string' && VALID_BLOCKER_LABELS.has(notice.label);
    if (!validPid || !validLabel) {
      return renderTemplateParts(
        catalog.notices.partial_cut_waiting_for_recovery,
        { support: supportEmail },
        supportEmail,
      );
    }
    return renderTemplateParts(
      template,
      { pid: String(notice.pid), label: notice.label as string, support: supportEmail },
      supportEmail,
    );
  }
  if (PATH_NOTICE_CODES.has(code)) {
    if (!isValidPathValue(notice.path)) {
      return plainParts(catalog.genericFailure);
    }
    return renderTemplateParts(template, { path: notice.path, support: supportEmail }, supportEmail);
  }
  return renderTemplateParts(template, { support: supportEmail }, supportEmail);
}

export function localizeNotice(
  notice: BootstrapNotice,
  catalog: BootstrapCatalog,
  supportEmail = DEFAULT_SUPPORT_EMAIL,
): string {
  return joinParts(localizeNoticeParts(notice, catalog, supportEmail));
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
  const supportEmail = options.supportEmail || DEFAULT_SUPPORT_EMAIL;
  if (options.unavailable) {
    const messageParts = plainParts(catalog.shellUnavailable);
    return {
      phase: 'failed',
      message: catalog.shellUnavailable,
      messageParts,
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
    const messageParts = plainParts(catalog.notices.preparing);
    return {
      phase: 'probing',
      message: catalog.notices.preparing,
      messageParts,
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
  const messageParts = localizeNoticeParts(status.notice, catalog, supportEmail);

  return {
    phase: status.phase,
    message: joinParts(messageParts),
    messageParts,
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
