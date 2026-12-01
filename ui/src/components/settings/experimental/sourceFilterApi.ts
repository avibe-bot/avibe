// Settings › Experimental › Source filter: master switch, session scope, whitelisted
// sessions, candidate session lookup, and hook script status
// (`docs/plans/vibey-source-filter-hooks.md`, `docs/plans/vibey-source-filter-session-whitelist.md`).
// Owner-only: the scripts run on this machine.
import { apiFetch } from '@/lib/apiFetch';

export const SOURCE_FILTER_HOOKS = ['before_search', 'after_search', 'before_fetch', 'after_fetch', 'after_read', 'after_bash'] as const;
export type SourceFilterHookName = (typeof SOURCE_FILTER_HOOKS)[number];

export type SourceFilterHook = {
  found: boolean;
  /** The last run that failed and blocked its call, until the script next runs cleanly. ISO time. */
  last_failure: { at: string; reason: string } | null;
};

export type SourceFilterScope = 'selected' | 'all';

export type SourceFilterSessionKind = 'project' | 'bot' | 'im' | 'background' | 'session';

export type SourceFilterSessionStatus = 'active' | 'archived' | 'unavailable';

export type SourceFilterInactiveReason = 'archived' | 'unsupported_backend' | 'unavailable';

export type SourceFilterSessionEntry = {
  id: string;
  title: string | null;
  backend: string | null;
  agent_name: string | null;
  kind: SourceFilterSessionKind;
  scope_id: string | null;
  scope_label: string | null;
  platform: string | null;
  last_active_at: string | null;
  visibility: 'foreground' | 'background' | null;
  status: SourceFilterSessionStatus;
  /** Eligibility fact (usable active Vibey session), not whether currently selected. */
  selectable: boolean;
  inactive_reason: SourceFilterInactiveReason | null;
};

export type SourceFilterStatus = {
  enabled: boolean;
  dir: string;
  hooks: Record<SourceFilterHookName, SourceFilterHook>;
  scope: SourceFilterScope;
  session_ids: string[];
  selected_sessions: SourceFilterSessionEntry[];
  selected_count: number;
  eligible_count: number;
};

export type SourceFilterPatch =
  | { enabled: boolean; scope?: SourceFilterScope; session_ids?: string[] }
  | { enabled?: boolean; scope: SourceFilterScope; session_ids?: string[] }
  | { enabled?: boolean; scope?: SourceFilterScope; session_ids: string[] };

export type SourceFilterSessionsPage = {
  sessions: SourceFilterSessionEntry[];
  next_page: number | null;
};

export class SourceFilterApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'SourceFilterApiError';
    this.code = code;
    this.status = status;
  }
}

const PATH = '/api/settings/experimental/source-filter';
const SESSIONS_PATH = `${PATH}/sessions`;

type RawStatusPayload = Partial<SourceFilterStatus> & {
  ok?: boolean;
  error?: string;
  code?: string;
  directory?: string;
};

type RawSessionsPayload = Partial<SourceFilterSessionsPage> & {
  ok?: boolean;
  error?: string;
  code?: string;
};

function readStatus(response: Response, payload: RawStatusPayload | null): SourceFilterStatus {
  if (!response.ok || !payload || payload.ok === false) {
    throw new SourceFilterApiError(payload?.code ?? payload?.error ?? `http_${response.status}`, response.status);
  }
  const enabled = Boolean(payload.enabled);
  const dir = typeof payload.dir === 'string' ? payload.dir : (payload.directory ?? '');
  const scope: SourceFilterScope = payload.scope === 'all' || payload.scope === 'selected'
    ? payload.scope
    : (enabled ? 'all' : 'selected');
  const session_ids = Array.isArray(payload.session_ids) ? payload.session_ids : [];
  const selected_sessions = Array.isArray(payload.selected_sessions) ? payload.selected_sessions : [];
  const selected_count = typeof payload.selected_count === 'number' ? payload.selected_count : session_ids.length;
  const eligible_count = typeof payload.eligible_count === 'number'
    ? payload.eligible_count
    : selected_sessions.filter((entry) => entry.selectable && entry.status === 'active' && entry.inactive_reason === null).length;
  return {
    enabled,
    dir,
    hooks: payload.hooks as Record<SourceFilterHookName, SourceFilterHook>,
    scope,
    session_ids,
    selected_sessions,
    selected_count,
    eligible_count,
  };
}

async function parseStatus(response: Response): Promise<SourceFilterStatus> {
  const payload = (await response.json().catch(() => null)) as RawStatusPayload | null;
  return readStatus(response, payload);
}

async function parseSessions(response: Response): Promise<SourceFilterSessionsPage> {
  const payload = (await response.json().catch(() => null)) as RawSessionsPayload | null;
  if (!response.ok || !payload || payload.ok === false) {
    throw new SourceFilterApiError(payload?.code ?? payload?.error ?? `http_${response.status}`, response.status);
  }
  return {
    sessions: Array.isArray(payload.sessions) ? payload.sessions : [],
    next_page: typeof payload.next_page === 'number' ? payload.next_page : null,
  };
}

export const sourceFilterApi = {
  get: async (): Promise<SourceFilterStatus> => parseStatus(await apiFetch(PATH)),
  /** Sends only the supplied subset of `{ enabled, scope, session_ids }` — never full stale state. */
  update: async (patch: SourceFilterPatch): Promise<SourceFilterStatus> => {
    const body: Record<string, unknown> = {};
    if (patch.enabled !== undefined) body.enabled = patch.enabled;
    if (patch.scope !== undefined) body.scope = patch.scope;
    if (patch.session_ids !== undefined) body.session_ids = patch.session_ids;
    return parseStatus(await apiFetch(PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }));
  },
  setEnabled: async (enabled: boolean): Promise<SourceFilterStatus> => sourceFilterApi.update({ enabled }),
  setScope: async (scope: SourceFilterScope): Promise<SourceFilterStatus> => sourceFilterApi.update({ scope }),
  setSessionIds: async (session_ids: string[]): Promise<SourceFilterStatus> => sourceFilterApi.update({ session_ids }),
  listSessions: async (params: {
    q?: string;
    includeBackground?: boolean;
    page?: number;
    limit?: number;
    signal?: AbortSignal;
  } = {}): Promise<SourceFilterSessionsPage> => {
    const search = new URLSearchParams();
    const trimmed = (params.q?.trim() ?? '').slice(0, 200);
    if (trimmed) search.set('q', trimmed);
    search.set('include_background', params.includeBackground ? 'true' : 'false');
    search.set('page', String(params.page ?? 1));
    search.set('limit', String(params.limit ?? 50));
    return parseSessions(await apiFetch(`${SESSIONS_PATH}?${search.toString()}`, { signal: params.signal }));
  },
};

/** The public guide: the protocol, the files and examples. */
export const sourceFilterGuideUrl = (language: string): string => (
  language.startsWith('zh')
    ? 'https://docs.avibe.bot/zh/concepts/source-filter'
    : 'https://docs.avibe.bot/concepts/source-filter'
);
