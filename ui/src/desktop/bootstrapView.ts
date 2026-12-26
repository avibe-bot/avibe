/**
 * Pure presentation logic for the desktop bootstrap card (`desktop/index.html`).
 *
 * Mirrors `BootstrapStatus` in `desktop/runtime-host/src/status.rs`. The Rust
 * side owns every status value; this module maps it to the card's visible state.
 * ui/design: desktop/bootstrap/*
 */

export type BootstrapPhase = 'probing' | 'starting' | 'ready' | 'failed';

export type PlainNoticeCode =
  | 'preparing'
  | 'probing'
  | 'adopted'
  | 'starting'
  | 'database_migrating'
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
  | 'external_service_unavailable'
  | 'database_migration_timeout'
  | 'workbench_navigation_failed'
  | 'database_disk_full'
  | 'database_disk_full_unconfirmed'
  | 'interrupted_first_start'
  | 'takeover_stopping'
  | 'takeover_starting'
  | 'takeover_updating_cli'
  | 'takeover_rolling_back'
  | 'takeover_recovering';

export type StructuredNoticeCode =
  | 'registry_link_target_missing'
  | 'registry_unreadable'
  | 'registry_recovery_files_present'
  | 'registry_phase_unknown'
  | 'registry_busy'
  | 'partial_cut_waiting_for_recovery'
  | 'partial_cut_waiting_for_process'
  | 'partial_cut_record_conflict'
  | 'device_recovery_failed'
  | 'device_recovery_busy'
  | 'takeover_unrecovered_cli';

export type PlatformStructuredNoticeCode =
  | 'takeover_unrecovered_desktop'
  | 'takeover_unrecovered_reinstall';

export type DiskSpaceNoticeCode = 'insufficient_disk_space';

export type NoticeCode =
  | PlainNoticeCode
  | StructuredNoticeCode
  | PlatformStructuredNoticeCode
  | DiskSpaceNoticeCode;

export type BootstrapPlatform = 'macos' | 'linux' | 'windows';

export interface BootstrapNavigatorLike {
  readonly platform?: string;
  readonly userAgent?: string;
  readonly userAgentData?: { readonly platform?: string };
}

export interface BootstrapNotice {
  code: string;
  seconds?: number;
  pid?: number;
  label?: string;
  path?: string;
  need_bytes?: number;
  nothing_changed?: boolean;
  external_reconnect?: boolean;
}

export interface BootstrapStatus {
  phase: BootstrapPhase;
  origin: string;
  attempt: number;
  notice: BootstrapNotice;
  retryable: boolean;
}

export interface StructuredNoticeEntry {
  do: string;
  why: string;
}

export interface PlatformStructuredNoticeEntry extends StructuredNoticeEntry {
  doWindows: string;
}

export interface InsufficientDiskSpaceNoticeEntry extends StructuredNoticeEntry {
  whyUnconfirmed: string;
}

export type NoticeEntry = string | StructuredNoticeEntry;

export interface BootstrapCatalog {
  retry: string;
  installationHelp: string;
  notRunningTitle: string;
  shellUnavailable: string;
  slowStart: string;
  takeoverKeepOpen: string;
  genericFailure: string;
  notices: Record<PlainNoticeCode, string>
    & Record<StructuredNoticeCode, StructuredNoticeEntry>
    & Record<PlatformStructuredNoticeCode, PlatformStructuredNoticeEntry>
    & Record<DiskSpaceNoticeCode, InsufficientDiskSpaceNoticeEntry>;
}

export interface BootstrapViewOptions {
  slow?: boolean;
  unavailable?: boolean;
  supportEmail?: string;
  platform?: BootstrapPlatform;
}

export type BootstrapMessagePart =
  | { kind: 'text'; text: string }
  | { kind: 'mail'; email: string }
  | { kind: 'command'; text: string }
  | { kind: 'nowrap'; text: string };

export interface BootstrapCardView {
  phase: BootstrapPhase;
  message: string;
  messageParts: readonly BootstrapMessagePart[];
  /** Secondary text under the body: slow-start hint while starting, or refusal reason ("why"). */
  hint: string | null;
  hintParts: readonly BootstrapMessagePart[];
  showHint: boolean;
  showTrack: boolean;
  /** Mono line: refusal process (`label (PID pid)`) or database path, otherwise validated loopback origin on failures. */
  origin: string | null;
  showRetry: boolean;
  showHelp: boolean;
  showActions: boolean;
  documentTitle: string;
}

export const DEFAULT_SUPPORT_EMAIL = 'support@avibe.bot';

/**
 * Canonical public Unix (macOS / Linux) command-line install command from
 * `avibe-docs/get-started/install.mdx`, `docs/INSTALL_FOR_AI.md`, and
 * `.github/workflows/installer-guard.yml`.
 */
export const INSTALL_SCRIPT_COMMAND = 'curl -fsSL https://avibe.bot/install.sh | bash';

/**
 * Canonical public Windows PowerShell install command from
 * `avibe-docs/get-started/install.mdx`, `docs/INSTALL_FOR_AI.md`, `README.md`,
 * and `.github/workflows/installer-guard.yml`.
 */
export const WINDOWS_INSTALL_SCRIPT_COMMAND = 'irm https://avibe.bot/install.ps1 | iex';

function classifyPlatformToken(raw: string | undefined): BootstrapPlatform | undefined {
  const value = raw?.trim();
  if (!value) return undefined;
  if (/^win(?:dows|32|64|ce)?\b/i.test(value)) return 'windows';
  if (/^(?:mac|darwin)/i.test(value)) return 'macos';
  if (/^linux\b/i.test(value)) return 'linux';
  return undefined;
}

function classifyUserAgent(raw: string | undefined): BootstrapPlatform | undefined {
  const value = raw?.trim();
  if (!value) return undefined;
  if (/\b(?:windows|win32|win64)\b/i.test(value)) return 'windows';
  if (/\b(?:macintosh|mac os x|macos|darwin)\b/i.test(value)) return 'macos';
  if (/\blinux\b/i.test(value)) return 'linux';
  return undefined;
}

/**
 * Classify the host desktop OS from the WebView's `navigator` fields.
 * Prefers `userAgentData.platform` (WebView2 on Windows), then `platform`,
 * then `userAgent`. Returns `undefined` when unknown so callers fall back to
 * the macOS/Linux defaults.
 */
export function selectBootstrapPlatform(nav?: BootstrapNavigatorLike | null): BootstrapPlatform | undefined {
  return (
    classifyPlatformToken(nav?.userAgentData?.platform)
    ?? classifyPlatformToken(nav?.platform)
    ?? classifyUserAgent(nav?.userAgent)
  );
}

/** Canonical public command-line install command for the given platform. */
export function installScriptCommand(platform?: BootstrapPlatform): string {
  return platform === 'windows' ? WINDOWS_INSTALL_SCRIPT_COMMAND : INSTALL_SCRIPT_COMMAND;
}

const MAIL_SUPPORT_TOKEN = '<mail>{{support}}</mail>';
const INLINE_UNBROKEN_PATTERN = /\b(vibe (?:status|start|stop|restart|upgrade))|\b(\d+(?:\.\d+)? GB)\b/g;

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
  'database_migrating',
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
  'external_service_unavailable',
  'database_migration_timeout',
  'workbench_navigation_failed',
  'database_disk_full',
  'database_disk_full_unconfirmed',
  'interrupted_first_start',
  'registry_link_target_missing',
  'registry_unreadable',
  'registry_recovery_files_present',
  'registry_phase_unknown',
  'registry_busy',
  'partial_cut_waiting_for_recovery',
  'partial_cut_waiting_for_process',
  'partial_cut_record_conflict',
  'device_recovery_failed',
  'device_recovery_busy',
  'insufficient_disk_space',
  'takeover_stopping',
  'takeover_starting',
  'takeover_updating_cli',
  'takeover_rolling_back',
  'takeover_recovering',
  'takeover_unrecovered_cli',
  'takeover_unrecovered_desktop',
  'takeover_unrecovered_reinstall',
]);

const TAKEOVER_RUNNING_NOTICE_CODES: ReadonlySet<string> = new Set([
  'takeover_stopping',
  'takeover_starting',
  'takeover_updating_cli',
  'takeover_rolling_back',
  'takeover_recovering',
]);

const TENTH_GB_BYTES = 100_000_000;

/**
 * Decimal GB rounded up to one decimal place: ceil(need_bytes / 100_000_000) / 10.
 * Uses integer remainder arithmetic so exact multiples never drift under binary float division.
 */
function formatDiskSpaceNeedGb(needBytes: number): string {
  const remainder = needBytes % TENTH_GB_BYTES;
  const tenths = (needBytes - remainder) / TENTH_GB_BYTES + (remainder > 0 ? 1 : 0);
  const whole = Math.floor(tenths / 10);
  const frac = tenths % 10;
  return `${whole}.${frac} GB`;
}

const PATH_NOTICE_CODES: ReadonlySet<NoticeCode> = new Set([
  'interrupted_first_start',
  'registry_link_target_missing',
  'registry_unreadable',
  'registry_recovery_files_present',
]);

function isForbiddenPathCodeUnit(code: number): boolean {
  return (
    code < 0x20
    || (code >= 0x7f && code <= 0x9f)
    || code === 0x061c
    || code === 0x200e
    || code === 0x200f
    || (code >= 0x202a && code <= 0x202e)
    || (code >= 0x2066 && code <= 0x2069)
  );
}

function isValidPathValue(path: unknown): path is string {
  if (typeof path !== 'string' || path.length === 0) {
    return false;
  }
  for (let index = 0; index < path.length; index += 1) {
    if (isForbiddenPathCodeUnit(path.charCodeAt(index))) {
      return false;
    }
  }
  return true;
}

function interpolateSegment(segment: string, values: Record<string, string>): string {
  return segment.replace(/\{\{([a-zA-Z0-9_]+)\}\}/g, (match, key: string) =>
    Object.prototype.hasOwnProperty.call(values, key) ? (values[key] ?? match) : match,
  );
}

function pushTextWithUnbrokenTokens(parts: BootstrapMessagePart[], text: string): void {
  let cursor = 0;
  for (const match of text.matchAll(INLINE_UNBROKEN_PATTERN)) {
    const start = match.index ?? 0;
    if (start > cursor) {
      parts.push({ kind: 'text', text: text.slice(cursor, start) });
    }
    parts.push({ kind: match[1] ? 'command' : 'nowrap', text: match[0] });
    cursor = start + match[0].length;
  }
  if (cursor < text.length) {
    parts.push({ kind: 'text', text: text.slice(cursor) });
  }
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
      pushTextWithUnbrokenTokens(parts, text);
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

interface ResolvedNotice {
  messageParts: readonly BootstrapMessagePart[];
  hintParts: readonly BootstrapMessagePart[];
  /** Optional mono-line detail (process or path) that replaces the loopback address on refused starts. */
  detail: string | null;
}

function renderNoticeEntry(
  entry: NoticeEntry,
  values: Record<string, string>,
  supportEmail: string,
  detail: string | null = null,
): ResolvedNotice {
  if (typeof entry === 'string') {
    return {
      messageParts: renderTemplateParts(entry, values, supportEmail),
      hintParts: [],
      detail,
    };
  }
  return {
    messageParts: renderTemplateParts(entry.do, values, supportEmail),
    hintParts: renderTemplateParts(entry.why, values, supportEmail),
    detail,
  };
}

function resolveNotice(
  notice: BootstrapNotice,
  catalog: BootstrapCatalog,
  supportEmail = DEFAULT_SUPPORT_EMAIL,
  platform?: BootstrapPlatform,
): ResolvedNotice {
  if (!NOTICE_CODES.has(notice.code)) {
    return { messageParts: plainParts(catalog.genericFailure), hintParts: [], detail: null };
  }
  const code = notice.code as NoticeCode;
  const entry = catalog.notices[code];
  if (code === 'ready_timeout') {
    if (!Number.isSafeInteger(notice.seconds) || (notice.seconds ?? -1) < 0) {
      return { messageParts: plainParts(catalog.genericFailure), hintParts: [], detail: null };
    }
    return renderNoticeEntry(entry, { seconds: String(notice.seconds) }, supportEmail);
  }
  if (code === 'partial_cut_waiting_for_process') {
    const validPid = Number.isSafeInteger(notice.pid) && (notice.pid ?? 0) > 0;
    const validLabel = typeof notice.label === 'string' && VALID_BLOCKER_LABELS.has(notice.label);
    if (!validPid || !validLabel) {
      return renderNoticeEntry(catalog.notices.partial_cut_waiting_for_recovery, {}, supportEmail);
    }
    return renderNoticeEntry(entry, {}, supportEmail, `${notice.label as string} (PID ${notice.pid})`);
  }
  if (code === 'insufficient_disk_space') {
    if (
      !Number.isSafeInteger(notice.need_bytes)
      || (notice.need_bytes ?? 0) <= 0
      || !isValidPathValue(notice.path)
    ) {
      return { messageParts: plainParts(catalog.genericFailure), hintParts: [], detail: null };
    }
    const diskEntry = catalog.notices.insufficient_disk_space;
    const why = notice.nothing_changed === true ? diskEntry.why : diskEntry.whyUnconfirmed;
    return renderNoticeEntry(
      { do: diskEntry.do, why },
      { need: formatDiskSpaceNeedGb(notice.need_bytes as number) },
      supportEmail,
      notice.path,
    );
  }
  if (PATH_NOTICE_CODES.has(code)) {
    if (!isValidPathValue(notice.path)) {
      return { messageParts: plainParts(catalog.genericFailure), hintParts: [], detail: null };
    }
    return renderNoticeEntry(entry, {}, supportEmail, notice.path);
  }
  if (
    code === 'takeover_unrecovered_cli'
    || code === 'takeover_unrecovered_desktop'
    || code === 'takeover_unrecovered_reinstall'
  ) {
    const structured = catalog.notices[code];
    const actionTemplate = (
      code === 'takeover_unrecovered_desktop' || code === 'takeover_unrecovered_reinstall'
    ) && platform === 'windows'
      ? catalog.notices[code].doWindows
      : structured.do;
    const messageParts = renderTemplateParts(actionTemplate, {}, supportEmail);
    // Keep each Chinese sentence on its own line, matching `ui/design: desktop/takeover/unrecovered`.
    const cjkSentences = structured.why.split(/(?<=。)/).filter((part) => part.length > 0);
    const hintParts = cjkSentences.length > 1
      ? cjkSentences.map((sentence): BootstrapMessagePart => ({ kind: 'nowrap', text: sentence }))
      : renderTemplateParts(structured.why, {}, supportEmail);
    const detail = code === 'takeover_unrecovered_reinstall' ? installScriptCommand(platform) : null;
    return { messageParts, hintParts, detail };
  }
  return renderNoticeEntry(entry, {}, supportEmail);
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
 * Structured device-start refusals render action ("do") in the body, cause
 * ("why") in the secondary line, and any validated process or database path on
 * the mono line in place of the loopback address.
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
      hint: null,
      hintParts: [],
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
    const preparing = catalog.notices.preparing;
    const messageParts = plainParts(preparing);
    const hintParts = slow ? plainParts(catalog.slowStart) : [];
    return {
      phase: 'probing',
      message: preparing,
      messageParts,
      hint: slow ? catalog.slowStart : null,
      hintParts,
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
  const fallbackOrigin = isFailed && trimmedOrigin.length > 0 ? trimmedOrigin : null;
  const showRetry = isFailed && status.retryable;
  const showHelp = isFailed && showInstallHelp(status.notice);
  // Still starting while the service updates its database: the same first
  // line, and the second line, once the wait is long, says why and what to do.
  const migrating = status.notice.code === 'database_migrating';
  const takeoverRunning = TAKEOVER_RUNNING_NOTICE_CODES.has(status.notice.code);
  const externalReconnect = status.notice.external_reconnect === true;
  const resolved = migrating
    ? renderNoticeEntry(catalog.notices.starting, {}, supportEmail)
    : resolveNotice(status.notice, catalog, supportEmail, options.platform);
  const showSlow = slow && status.phase !== 'failed' && status.phase !== 'ready' && (!externalReconnect || migrating);
  const hintParts = resolved.hintParts.length > 0
    ? resolved.hintParts
    : takeoverRunning
      ? plainParts(catalog.takeoverKeepOpen)
      : showSlow
        ? plainParts(migrating ? catalog.notices.database_migrating : catalog.slowStart)
        : [];
  const hint = hintParts.length > 0 ? joinParts(hintParts) : null;
  const origin = isFailed ? (resolved.detail ?? fallbackOrigin) : null;

  return {
    phase: status.phase,
    message: joinParts(resolved.messageParts),
    messageParts: resolved.messageParts,
    hint,
    hintParts,
    showHint: hintParts.length > 0,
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
