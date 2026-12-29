const matchesRoute = (pathname: string, route: string): boolean =>
  pathname === route || pathname.startsWith(`${route}/`);

/**
 * Where Settings opens when there is no section to resume: a first visit, a
 * device whose storage refused the write, or a remembered section that has
 * since been retired or put out of this visitor's reach. General is readable by
 * every role, so the fallback needs no capability check of its own — the resume
 * does, and the settings resume helper applies it. Explicit deep links stay
 * authoritative over both.
 */
export const SETTINGS_LANDING_PATH = '/settings/general';

/**
 * Destinations that require instance management capability (`can_manage_instance`).
 * Messages settings are deliberately absent: the page has its own field-level
 * control-plane handling.
 */
export const OWNER_ONLY_ROUTES = [
  '/apps/models',
  '/settings/computer-use',
  '/settings/service',
  '/settings/platforms',
  // 「设备」 and its activity list are every signed-in person's own-device pages;
  // how this Avibe is reached stays instance-managed.
  '/settings/remote-access/connection',
  '/settings/backends',
  '/settings/models',
  '/settings/dependencies',
  '/settings/diagnostics',
  // Experiments except Voicebox are Member-managed; Voicebox stays Owner-only below.
  '/settings/experimental',
  '/admin/dashboard',
  '/admin/remote-access',
  '/admin/groups',
  '/admin/users',
  '/admin/logs',
  '/admin/settings/service',
  '/admin/settings/platforms',
  '/admin/settings/backends',
  '/admin/settings/models',
  '/admin/settings/dependencies',
  '/admin/settings/diagnostics',
  '/admin/settings/logs',
] as const;

/**
 * Destinations that require the Instance Owner (`is_instance_owner`), not
 * merely instance management (`can_manage_instance`). Voice hardware pairing
 * stays Owner-only on the server.
 */
export const INSTANCE_OWNER_ONLY_ROUTES = [
  '/settings/experimental/voicebox',
] as const;

export const isOwnerOnlyPath = (pathname: string): boolean =>
  OWNER_ONLY_ROUTES.some((route) => matchesRoute(pathname, route));

export const isInstanceOwnerOnlyPath = (pathname: string): boolean =>
  INSTANCE_OWNER_ONLY_ROUTES.some((route) => matchesRoute(pathname, route));
