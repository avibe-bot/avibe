import type {
  DesktopRemoteUpdateRequest,
  PythonRequirement,
  PythonRequirementInstaller,
  SelfUpdateBlock,
  UpdateSnapshot,
} from './types';

// Version helpers every update surface shares. The desktop app stamps SemVer
// (`3.1.2-rc.3`) and the Runtime reports PEP 440 (`3.1.2rc3`); surfaces show
// and compare the PEP 440 form so the same release reads the same everywhere.

const PEP440 = /^v?(\d+(?:\.\d+)*)(?:[-_.]?(a|b|c|rc|alpha|beta|pre|preview)[-_.]?(\d*))?(?:[-_.]?(post|rev|r)[-_.]?(\d*))?(?:[-_.]?(dev)[-_.]?(\d*))?(?:\+([a-z0-9]+(?:[-_.][a-z0-9]+)*))?$/;
const PRE_RELEASE: Record<string, string> = { alpha: 'a', beta: 'b', c: 'rc', pre: 'rc', preview: 'rc' };

export function normalizeVersion(value: string): string {
  const version = value.trim().toLowerCase();
  const match = PEP440.exec(version);
  if (!match) return version;
  const [, release, pre, preNumber, post, postNumber, dev, devNumber, local] = match;
  return [
    release,
    pre ? `${PRE_RELEASE[pre] ?? pre}${preNumber || '0'}` : '',
    post ? `.post${postNumber || '0'}` : '',
    dev ? `.dev${devNumber || '0'}` : '',
    local ? `+${local.replace(/[-_]/g, '.')}` : '',
  ].join('');
}

/** Whether the value is a version this normalizer recognizes. */
export function isVersion(value: string): boolean {
  return PEP440.test(value.trim().toLowerCase());
}

/** A version (in the PEP 440 form above) is a pre-release when it has a pre or dev segment. */
export function isPrereleaseVersion(version: string): boolean {
  const match = PEP440.exec(version);
  return Boolean(match && (match[2] || match[6]));
}

/** Whether `version`'s release (X.Y.Z, before any pre-release) precedes `other`'s. */
export function releasePrecedes(version: string, other: string): boolean {
  const release = (value: string) => (PEP440.exec(value)?.[1] ?? '').split('.').map(Number);
  const [a, b] = [release(version), release(other)];
  for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
    const difference = (a[index] ?? 0) - (b[index] ?? 0);
    if (difference) return difference < 0;
  }
  return false;
}

const LAYER_POST = /^(.+?)\.post(\d+)$/;

/** Whether a version string names a program layer (`.post<number>`). */
export function isLayerVersion(version: string): boolean {
  return LAYER_POST.test(normalizeVersion(version));
}

/** Display form of a version: a program layer `3.3.0rc11.post7305` reads `3.3.0rc11 · 7305`;
 *  versions without `.post` are unchanged. */
export function formatVersion(version: string): string {
  const match = LAYER_POST.exec(normalizeVersion(version));
  return match ? `${match[1]} · ${match[2]}` : version;
}

/** Release candidates are published as GitHub-only `gh-vX.Y.ZrcN` tags (docs/release.md). */
export function releaseTag(version: string): string {
  const normalized = normalizeVersion(version);
  return isPrereleaseVersion(normalized) ? `gh-v${normalized}` : `v${normalized}`;
}

export function releaseNotesUrl(version: string): string {
  return `https://github.com/avibe-bot/avibe/releases/tag/${encodeURIComponent(releaseTag(version))}`;
}

/** PEP 440 order of two versions: negative when `a` precedes `b`; null when either does not parse. */
export function compareVersions(a: string, b: string): number | null {
  const key = (value: string) => {
    const match = PEP440.exec(normalizeVersion(value));
    const [, release, pre, preNumber, post, postNumber, dev, devNumber] = match ?? [];
    // Without a release segment there is no version to order.
    if (!release) return null;
    const parts = release.split('.').map(Number);
    while (parts.length > 1 && parts[parts.length - 1] === 0) parts.pop();
    const rank = pre ? ['a', 'b', 'rc'].indexOf(PRE_RELEASE[pre] ?? pre) : (dev && !post ? -1 : 3);
    return { parts, order: [rank, Number(preNumber || 0), post ? Number(postNumber || 0) : -1, dev ? Number(devNumber || 0) : Infinity] };
  };
  const [x, y] = [key(a), key(b)];
  if (!x || !y) return null;
  for (let index = 0; index < Math.max(x.parts.length, y.parts.length); index += 1) {
    const difference = (x.parts[index] ?? -1) - (y.parts[index] ?? -1);
    if (difference) return difference;
  }
  // Both orders have the same four fields; compare them pairwise.
  for (const [index, left] of x.order.entries()) {
    const right = y.order[index];
    if (right !== undefined && left !== right) return left < right ? -1 : 1;
  }
  return 0;
}

/** A standalone Runtime's unprompted version reads leave silent releases out (docs/release.md); the user's own
 *  check finds them. That check's offer stands over later reads while the Runtime runs the same version on the
 *  same channel, unless a read offers a newer release; the next check replaces it. */
export function keepCheckedOffer<T extends UpdateSnapshot>(read: T, checked: UpdateSnapshot | null): T {
  if (!checked?.has_update || !checked.latest || read.managed_by
    || normalizeVersion(read.current) !== normalizeVersion(checked.current)
    || (read.prereleases ?? null) !== (checked.prereleases ?? null)) {
    return read;
  }
  if (read.has_update && read.latest && !((compareVersions(checked.latest, read.latest) ?? 0) > 0)) return read;
  return { ...read, latest: checked.latest, has_update: true };
}

/** The user's own check failed. The quiet reads around it do not say that they could not read a list, and the panel
 *  would call that the latest version. So the failure stands until a check succeeds, something is offered, or the
 *  running version or the channel is another. It never takes an offer away. */
export function keepFailedCheck<T extends UpdateSnapshot>(read: T, failed: UpdateSnapshot | null): T {
  if (!failed || read.has_update || read.managed_by
    || normalizeVersion(read.current) !== normalizeVersion(failed.current)
    || (read.prereleases ?? null) !== (failed.prereleases ?? null)) {
    return read;
  }
  return { ...read, error: read.error ?? 'update_check_failed' };
}

const TERMINAL_REMOTE_PHASES = ['completed', 'failed', 'declined', 'expired'];

/** Bounded reconnect window while a restarting desktop-managed host does not answer. */
export const RECONNECT_LIMIT_MS = 120_000;

/** The version the desktop app counts by for a snapshot: `program_layer.sealed_version`
 *  while a program layer is active, else `current`. */
export function appVersionOf(
  info: Pick<UpdateSnapshot, 'current' | 'program_layer'> | null | undefined,
): string {
  if (!info) return '';
  if (info.program_layer?.active && info.program_layer.sealed_version) {
    return info.program_layer.sealed_version;
  }
  return info.current;
}

/** A remote install request has ended: failed, declined, expired, or completed and confirmed by the running version. */
export function remoteRequestSettled(request: DesktopRemoteUpdateRequest | null | undefined, current: string): boolean {
  return Boolean(request && TERMINAL_REMOTE_PHASES.includes(request.phase)
    && (request.phase !== 'completed' || normalizeVersion(current) === normalizeVersion(request.target)));
}

/** Whether a ready program layer is offered over any desktop app update:
 *  the layer wins unless the app's offered version is strictly newer. */
export function layerBeatsAppOffer(
  readyVersion: string | null | undefined,
  appOfferVersion: string | null | undefined,
): boolean {
  if (!readyVersion) return false;
  if (!appOfferVersion) return true;
  return (compareVersions(appOfferVersion, readyVersion) ?? 0) <= 0;
}

/** Single decision for whether a ready program layer is offered over the desktop app's state. */
export function isProgramLayerOffered({
  readyVersion,
  appInstallActive,
  appUpdateFailed,
  localRemoteRequest,
  appAvailableVersion,
}: {
  readyVersion: string | null | undefined;
  appInstallActive: boolean;
  appUpdateFailed: boolean;
  localRemoteRequest: boolean;
  appAvailableVersion: string | null | undefined;
}): boolean {
  if (!readyVersion || appInstallActive || appUpdateFailed || localRemoteRequest) return false;
  return layerBeatsAppOffer(readyVersion, appAvailableVersion);
}

/** What both readings of a desktop-relayed snapshot (`modelFromDesktopRelay`, `relayAppOfferState`) start from. */
export function relayRequestFacts(info: UpdateSnapshot) {
  const latest = info.latest ? normalizeVersion(info.latest) : null;
  const request = info.remote_request;
  const settled = remoteRequestSettled(request, appVersionOf(info));
  const completedTarget = request?.phase === 'completed'
    && settled
    && latest === normalizeVersion(request.target);
  const hasUpdate = info.has_update && Boolean(latest) && !completedTarget;
  // A settled request stops describing the host once a later check has spoken,
  // or once the host offers a different release than the one it installed.
  const superseded = Boolean(request && settled && (
    (info.checked_at && Date.parse(info.checked_at) > Date.parse(request.updated_at))
    || (request.phase === 'completed' && hasUpdate && latest !== normalizeVersion(request.target))
  ));
  // A check or a setting change asked of the host, until a later check speaks for it.
  const control = info.control_request;
  const controlSettled = Boolean(control && control.phase !== 'checking'
    && !(info.checked_at && Date.parse(info.checked_at) > Date.parse(control.updated_at)));
  // Turning automatic updates on or off checks nothing; a check, or a channel change, does.
  const controlChecks = control?.phase === 'checking' && control.action !== 'auto_update';
  // The relay reports any live request as `checking`; an automatic-updates change is not a check.
  const hostChecks = info.phase === 'checking' && !(control?.phase === 'checking' && control.action === 'auto_update');
  return { latest, request, settled, hasUpdate, superseded, control, controlSettled, controlChecks, hostChecks };
}

/** Summarizes the desktop-relay app-update state so VersionBadge makes the exact same offer decision
 *  as `modelFromDesktopRelay` without eagerly importing `updatePanelModel.ts` on the first screen.
 *  The parity table test in `updatePanelModel.test.ts` holds this helper in lockstep with `modelFromDesktopRelay`. */
export function relayAppOfferState(
  info: UpdateSnapshot,
  view: {
    requesting: boolean;
    error: string | null;
    timedOut: boolean;
    disconnected: boolean;
    installTimedOut?: boolean;
    migrating?: boolean;
  },
): { appInstallActive: boolean; appUpdateFailed: boolean; appAvailableVersion: string | null } {
  const {
    latest, request, settled, hasUpdate, superseded, control, controlSettled, controlChecks, hostChecks,
  } = relayRequestFacts(info);
  const controlKind: 'checking' | 'check-failed' | 'update-failed' | null = controlChecks || hostChecks
    ? 'checking'
    : controlSettled && control && (control.phase === 'failed' || control.phase === 'expired')
      ? control.error_code === 'update_in_progress'
        ? 'update-failed'
        : control.action === 'check' ? 'check-failed' : 'update-failed'
      : null;

  if (view.migrating) return { appInstallActive: true, appUpdateFailed: false, appAvailableVersion: null };
  if (info.install) {
    return view.installTimedOut
      ? { appInstallActive: false, appUpdateFailed: true, appAvailableVersion: null }
      : { appInstallActive: true, appUpdateFailed: false, appAvailableVersion: null };
  }

  const remoteKind: 'in-flight' | 'checking' | 'updated' | 'update-failed' | null = (() => {
    if (superseded && !view.requesting && !view.error) return null;
    if (view.requesting) return 'in-flight';
    if (view.error) return 'update-failed';
    if (!request) return null;
    if (view.timedOut) return 'update-failed';
    if (view.disconnected || request.phase === 'restarting') return 'in-flight';
    switch (request.phase) {
      case 'requested':
      case 'acknowledged':
      case 'awaiting_host':
      case 'downloading':
      case 'installing': return 'in-flight';
      case 'checking': return 'checking';
      case 'completed': return settled ? 'updated' : 'in-flight';
      case 'failed':
      case 'declined':
      case 'expired': return 'update-failed';
    }
    return null;
  })();

  const controlFirst = Boolean(controlKind && control
    && (!request || Date.parse(control.updated_at) >= Date.parse(request.updated_at)));
  const activeKind = (controlFirst ? controlKind : null) ?? remoteKind ?? controlKind;
  if (activeKind === 'in-flight') return { appInstallActive: true, appUpdateFailed: false, appAvailableVersion: null };
  if (activeKind === 'update-failed') return { appInstallActive: false, appUpdateFailed: true, appAvailableVersion: null };
  if (activeKind !== null) return { appInstallActive: false, appUpdateFailed: false, appAvailableVersion: null };
  return {
    appInstallActive: false,
    appUpdateFailed: false,
    appAvailableVersion: hasUpdate && latest ? latest : null,
  };
}

/** An install or its restart is under way on this Avibe: an install reported in `install` (standalone
 *  Runtime or host-started desktop install), a program layer change, or a desktop-managed host's unsettled `remote_request`. */
export function installRunning(info: UpdateSnapshot | null | undefined): boolean {
  if (!info) return false;
  if (info.install) return true;
  if (info.program_layer?.change === 'changing') return true;
  // Every phase before the request settles, the host's check and its wait for someone there included.
  return Boolean(info.remote_request && !remoteRequestSettled(info.remote_request, appVersionOf(info)));
}

const SELF_UPDATE_BLOCK_CODES = new Set(['windows_pip_install']);

/** Single predicate for whether an update snapshot carries an active self-update block.
 *  A block counts only when it has a non-blank message (kept verbatim, without trimming). */
export function activeSelfUpdateBlock(
  info: Pick<UpdateSnapshot, 'self_update_block'> | null | undefined,
): SelfUpdateBlock | null {
  const block = info?.self_update_block;
  if (!block || typeof block.message !== 'string' || !block.message.trim()) return null;
  const code = typeof block.code === 'string' && block.code.trim() ? block.code.trim() : 'self_update_blocked';
  return { code, message: block.message };
}

/** Extract a self-update block from a `POST /api/upgrade` refusal payload.
 *  Accepts the known refusal code or a code the page's own snapshot already carried; any other
 *  refusal code falls through to the existing "Update failed" handling as a safety allowlist. */
export function selfUpdateBlockFromUpgradeResult(
  result: { ok: boolean; code?: string; message?: string } | null | undefined,
  snapshotBlockCode?: string | null,
): SelfUpdateBlock | null {
  if (!result || result.ok) return null;
  if (typeof result.code !== 'string') return null;
  const known = SELF_UPDATE_BLOCK_CODES.has(result.code);
  const matchesSnapshot = typeof snapshotBlockCode === 'string'
    && snapshotBlockCode.trim() !== ''
    && result.code === snapshotBlockCode.trim();
  if (!known && !matchesSnapshot) return null;
  if (typeof result.message !== 'string' || !result.message.trim()) return null;
  return { code: result.code, message: result.message };
}

const PYTHON_VERSION = /^(?:0|[1-9]\d{0,2})\.(?:0|[1-9]\d{0,2})(?:\.(?:0|[1-9]\d{0,2}))?$/;

/** Official stable installer commands from `docs/UPGRADING.md`. Never taken from server payloads. */
export const OFFICIAL_STABLE_INSTALL_COMMANDS: Readonly<Record<PythonRequirementInstaller, string>> = {
  posix: "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'",
  powershell: 'irm https://avibe.bot/install.ps1 | iex',
};

function parsePythonVersionTuple(value: unknown): readonly [number, number, number] | null {
  if (typeof value !== 'string' || !PYTHON_VERSION.test(value)) return null;
  const [major = 0, minor = 0, patch = 0] = value.split('.').map(Number);
  return [major, minor, patch];
}

function comparePythonVersionTuples(
  a: readonly [number, number, number],
  b: readonly [number, number, number],
): number {
  if (a[0] !== b[0]) return a[0] - b[0];
  if (a[1] !== b[1]) return a[1] - b[1];
  return a[2] - b[2];
}

/** Strictly parse a Python-version upgrade requirement from `POST /api/upgrade`.
 *  Any missing, malformed, or out-of-allowlist field returns `null` so callers fall back
 *  to the unchanged generic install-failure UI. */
export function pythonRequirementFromUpgradeResult(
  result: {
    ok?: unknown;
    restarting?: unknown;
    upgrade_result?: { state?: unknown } | null;
    install_failure?: unknown;
    python_requirement?: unknown;
  } | null | undefined,
): PythonRequirement | null {
  if (!result || result.ok !== false || result.restarting !== false) return null;
  if (result.upgrade_result?.state !== 'install_failed') return null;
  if (result.install_failure !== 'python_version') return null;
  const raw = result.python_requirement;
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
  const record = raw as Record<string, unknown>;
  if (
    !Object.prototype.hasOwnProperty.call(record, 'current')
    || !Object.prototype.hasOwnProperty.call(record, 'minimum')
    || !Object.prototype.hasOwnProperty.call(record, 'installer')
  ) {
    return null;
  }
  const { current, minimum, installer } = record;
  const currentTuple = parsePythonVersionTuple(current);
  const minimumTuple = parsePythonVersionTuple(minimum);
  if (!currentTuple || !minimumTuple) return null;
  if (comparePythonVersionTuples(currentTuple, minimumTuple) >= 0) return null;
  if (installer !== 'posix' && installer !== 'powershell' && installer !== null) return null;
  return {
    current: current as string,
    minimum: minimum as string,
    installer,
  };
}
