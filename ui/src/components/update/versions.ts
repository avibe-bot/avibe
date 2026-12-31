import type { DesktopRemoteUpdateRequest, SelfUpdateBlock, UpdateSnapshot } from './types';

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

const TERMINAL_REMOTE_PHASES = ['completed', 'failed', 'declined', 'expired'];

/** Bounded reconnect window while a restarting desktop-managed host does not answer. */
export const RECONNECT_LIMIT_MS = 120_000;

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

/** An install or its restart is under way on this Avibe: an install reported in `install` (standalone
 *  Runtime or host-started desktop install), a program layer change, or a desktop-managed host's unsettled `remote_request`. */
export function installRunning(info: UpdateSnapshot | null | undefined): boolean {
  if (!info) return false;
  if (info.install) return true;
  if (info.program_layer?.change === 'changing') return true;
  // Every phase before the request settles, the host's check and its wait for someone there included.
  return Boolean(info.remote_request && !remoteRequestSettled(info.remote_request, info.current));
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
