export type InstanceRole = 'owner' | 'member' | 'viewer';

export type InstanceCapabilities = {
  is_instance_owner: boolean;
  can_read_instance: boolean;
  can_chat: boolean;
  can_manage_projects: boolean;
  can_manage_agents: boolean;
  can_manage_instance: boolean;
  can_manage_access_members: boolean;
  can_use_agents: boolean;
  can_use_skills: boolean;
  can_use_vault_secrets: boolean;
  can_use_show_pages: boolean;
  can_use_terminal_files: boolean;
  can_use_terminal: boolean;
  can_use_files: boolean;
  can_use_system: boolean;
  /** Spending a Model Hub subscription's reset cards: the Owner only. */
  can_use_model_hub_reset_cards: boolean;
};

export type InstanceKind = 'personal' | 'organization';
export type RemoteAuthorizationState = 'current' | 'revoked' | 'unavailable';

export type SessionInfo =
  | {
      remote: false;
      instance_kind: InstanceKind | null;
      instance_role?: 'owner';
      capabilities?: InstanceCapabilities;
      author_id?: string | null;
      home_mark?: string;
      revise_latest?: boolean;
      letters?: boolean;
    }
  | { remote: true; authenticated: false; authorization_refresh_required?: boolean }
  | {
      remote: true;
      authenticated: true;
      email: string;
      sub?: string;
      instance_kind: InstanceKind | null;
      authorization_state: 'revoked' | 'unavailable';
    }
  | {
      remote: true;
      authenticated: true;
      email: string;
      sub?: string;
      instance_kind: InstanceKind | null;
      instance_role: InstanceRole;
      capabilities: InstanceCapabilities;
      authorization_state: 'current';
      author_id?: string | null;
      /** Fixed-label digest of this Avibe's instance_id, emitted ONLY on current sessions. */
      home_mark?: string;
      /** Whether the Avibe is this reader's own (`AuthorizationContext.owns_instance`), not one they
       *  were given a role on. Absent from a session kept by an earlier version. */
      owns_instance?: boolean;
      /** When the server says this browser's session cookie expires (Unix
       *  seconds), for instances that report it. */
      session_expires_at?: number;
      /** A digest of what this reader may read (``lib/accessDigest``), for
       *  servers that report it. */
      access_digest?: string;
      /** True when the instance owner enabled the experimental revise-latest switch. */
      revise_latest?: boolean;
      /** True when this reader is the owner and letters are released, paired or not. */
      letters?: boolean;
    };

export const DENIED_INSTANCE_CAPABILITIES: InstanceCapabilities = {
  is_instance_owner: false,
  can_read_instance: false,
  can_chat: false,
  can_manage_projects: false,
  can_manage_agents: false,
  can_manage_instance: false,
  can_manage_access_members: false,
  can_use_agents: false,
  can_use_skills: false,
  can_use_vault_secrets: false,
  can_use_show_pages: false,
  can_use_terminal_files: false,
  can_use_terminal: false,
  can_use_files: false,
  can_use_system: false,
  can_use_model_hub_reset_cards: false,
};

export const OWNER_INSTANCE_CAPABILITIES: InstanceCapabilities = Object.fromEntries(
  Object.keys(DENIED_INSTANCE_CAPABILITIES).map((key) => [key, true]),
) as InstanceCapabilities;

export const canCreateLocalProject = (capabilities: InstanceCapabilities): boolean =>
  capabilities.can_manage_projects && capabilities.can_use_files;

const isRecord = (value: unknown): value is Record<string, unknown> =>
  typeof value === 'object' && value !== null && !Array.isArray(value);

const normalizeCapabilities = (value: Record<string, unknown>): InstanceCapabilities =>
  Object.fromEntries(
    Object.keys(DENIED_INSTANCE_CAPABILITIES).map((key) => [key, value[key] === true]),
  ) as InstanceCapabilities;

const normalizeInstanceKind = (value: unknown): InstanceKind | null =>
  value === 'personal' || value === 'organization' ? value : null;

// The principal the server writes this browser's Chat rows as, or nothing.
const authorIdField = (value: unknown): { author_id?: string } =>
  typeof value === 'string' && value.trim() ? { author_id: value.trim() } : {};

const homeMarkField = (value: unknown): { home_mark?: string } =>
  typeof value === 'string' && value.trim() ? { home_mark: value.trim() } : {};

export const normalizeSessionInfo = (value: unknown): SessionInfo => {
  if (!isRecord(value)) return { remote: true, authenticated: false };

  if (value.remote === false) {
    return {
      remote: false,
      instance_kind: normalizeInstanceKind(value.instance_kind),
      instance_role: 'owner',
      capabilities: OWNER_INSTANCE_CAPABILITIES,
      ...authorIdField(value.author_id),
      ...homeMarkField(value.home_mark),
      ...(value.revise_latest === true ? { revise_latest: true } : {}),
      ...(value.letters === true ? { letters: true } : {}),
    };
  }

  if (value.remote !== true || value.authenticated !== true) {
    return {
      remote: true,
      authenticated: false,
      ...(value.authorization_refresh_required === true
        ? { authorization_refresh_required: true }
        : {}),
    };
  }

  if (value.authorization_state === 'revoked' || value.authorization_state === 'unavailable') {
    return {
      remote: true,
      authenticated: true,
      email: typeof value.email === 'string' ? value.email : '',
      ...(typeof value.sub === 'string' ? { sub: value.sub } : {}),
      instance_kind: normalizeInstanceKind(value.instance_kind),
      authorization_state: value.authorization_state,
    };
  }

  const rawCapabilities = isRecord(value.capabilities) ? value.capabilities : null;
  // Releases before instance roles treated every authenticated remote user as
  // the instance owner and did not return a capabilities object.
  const capabilities = rawCapabilities
    ? normalizeCapabilities(rawCapabilities)
    : OWNER_INSTANCE_CAPABILITIES;
  const instanceRole: InstanceRole =
    value.instance_role === 'owner' ||
    value.instance_role === 'member' ||
    value.instance_role === 'viewer'
      ? value.instance_role
      : value.instance_role === 'editor'
        ? 'member'
        : rawCapabilities && !capabilities.is_instance_owner
          ? 'viewer'
          : 'owner';

  return {
    remote: true,
    authenticated: true,
    email: typeof value.email === 'string' ? value.email : '',
    ...(typeof value.sub === 'string' ? { sub: value.sub } : {}),
    instance_kind: normalizeInstanceKind(value.instance_kind),
    instance_role: instanceRole,
    capabilities,
    authorization_state: 'current',
    ...authorIdField(value.author_id),
    ...homeMarkField(value.home_mark),
    ...(typeof value.owns_instance === 'boolean' ? { owns_instance: value.owns_instance } : {}),
    ...(typeof value.session_expires_at === 'number' && Number.isFinite(value.session_expires_at)
      ? { session_expires_at: value.session_expires_at }
      : {}),
    ...(typeof value.access_digest === 'string' && value.access_digest ? { access_digest: value.access_digest } : {}),
    ...(value.revise_latest === true ? { revise_latest: true } : {}),
    ...(value.letters === true ? { letters: true } : {}),
  };
};
