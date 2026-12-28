import { LEGACY_SETTINGS_REDIRECTS } from './settingsRoutes';
import { AGENT_BACKENDS } from './agentBackends';

const STORAGE_KEY = 'avibe.pwa.last-route.v1';

type ReadableStorage = Pick<Storage, 'getItem'>;
type WritableStorage = Pick<Storage, 'setItem'>;

const RESTORABLE_EXACT_PATHS = new Set([
  '/',
  '/inbox',
  '/search',
  '/agents',
  '/contacts',
  '/skills',
  '/harness',
  '/vaults',
  '/projects',
  '/archived',
  '/apps/files',
  '/apps/terminal',
  '/apps/editor',
  '/apps/library',
  '/apps/models',
  '/settings',
  '/settings/general',
  '/settings/notifications',
  '/settings/appearance',
  '/settings/account',
  '/settings/shortcuts',
  '/settings/service',
  '/settings/platforms',
  '/settings/platforms/groups',
  '/settings/platforms/users',
  '/settings/remote-access',
  '/settings/remote-access/activity',
  '/settings/remote-access/connection',
  '/settings/backends',
  ...AGENT_BACKENDS.map((backend) => backend.settingsRoute),
  '/settings/models',
  '/settings/dependencies',
  '/settings/messages',
  '/settings/diagnostics',
  '/settings/diagnostics/logs',
  '/settings/access',
  '/settings/experimental',
  '/settings/experimental/source-filter',
  '/settings/experimental/source-filter/log',
  '/settings/experimental/source-filter/context',
  '/settings/experimental/voicebox',
  '/settings/experimental/topics',
]);

const RESTORABLE_DYNAMIC_PATHS = [
  /^\/chat\/[^/]+$/,
  /^\/contacts\/[^/]+$/,
  /^\/balance\/[^/]+$/,
  /^\/topics\/[^/]+$/,
  /^\/apps\/show\/[^/]+$/,
  /^\/settings\/experimental\/source-filter\/log\/[^/]+$/,
  /^\/settings\/experimental\/source-filter\/context\/[^/]+$/,
];
const LEGACY_DESTINATIONS = new Map(LEGACY_SETTINGS_REDIRECTS.map(({ from, to }) => [from, to]));

export function normalizeRestorablePwaPath(value: unknown): string | null {
  if (typeof value !== 'string' || !value.startsWith('/')) return null;

  try {
    const base = new URL('https://avibe.local');
    const parsed = new URL(value, base);
    if (parsed.origin !== base.origin) return null;

    // Use the router's compatibility declaration, then apply the same safety
    // policy to its destination. Persist only canonical paths, never URL state.
    const destination = LEGACY_DESTINATIONS.get(parsed.pathname);
    if (destination !== undefined && !destination.startsWith('/')) return null;
    const canonical = destination === undefined ? parsed : new URL(destination, base);
    if (canonical.origin !== base.origin) return null;
    const { pathname } = canonical;
    const restorable =
      RESTORABLE_EXACT_PATHS.has(pathname) ||
      RESTORABLE_DYNAMIC_PATHS.some((pattern) => pattern.test(pathname));
    return restorable ? pathname : null;
  } catch {
    return null;
  }
}

// A launch target (a remembered page, or a tapped notification's handoff) keeps
// its query and fragment: a notification carries its message anchor and marker
// there. Its path must still be one this app restores.
export function normalizePwaLaunchTarget(value: unknown): string | null {
  const pathname = normalizeRestorablePwaPath(value);
  if (!pathname || typeof value !== 'string') return null;
  const { search, hash } = new URL(value, 'https://avibe.local');
  return pathname + search + hash;
}

export function readLastPwaPath(storage?: ReadableStorage): string | null {
  try {
    const target = storage ?? (typeof window !== 'undefined' ? window.localStorage : undefined);
    return target ? normalizeRestorablePwaPath(target.getItem(STORAGE_KEY)) : null;
  } catch {
    return null;
  }
}

export function writeLastPwaPath(pathname: string, storage?: WritableStorage): void {
  const normalized = normalizeRestorablePwaPath(pathname);
  if (!normalized) return;

  try {
    const target = storage ?? (typeof window !== 'undefined' ? window.localStorage : undefined);
    target?.setItem(STORAGE_KEY, normalized);
  } catch {
    // Route persistence is best-effort in private browsing and restricted storage contexts.
  }
}

interface PwaLaunchLocation {
  pathname: string;
  search: string;
  hash: string;
}

export function resolvePwaLaunchPath(
  standalone: boolean,
  location: PwaLaunchLocation,
  rememberedPath: unknown,
): string | null {
  if (!standalone || location.pathname !== '/' || location.search || location.hash) return null;

  const target = normalizePwaLaunchTarget(rememberedPath);
  return target && normalizeRestorablePwaPath(target) !== '/' ? target : null;
}

export function shouldRestorePwaLaunch(
  restorePath: string | null,
  launchLocationKey: string,
  location: { pathname: string; key: string },
): boolean {
  return Boolean(restorePath) && location.key === launchLocationKey && location.pathname === '/';
}
