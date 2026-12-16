// Settings › Experimental › Source filter: master switch, mode switch (simple vs
// scripts), simple-mode config, session scope, candidate session lookup, hook
// script status, and bounded rewrite log API
// (`docs/plans/vibey-source-filter-hooks.md`,
//  `docs/plans/vibey-source-filter-session-whitelist.md`,
//  `docs/plans/vibey-source-filter-simple-mode.md`).
// Owner-only: scripts and rewrite models run on this machine.
import { apiFetch } from '@/lib/apiFetch';

export const SOURCE_FILTER_HOOKS = ['before_search', 'after_search', 'before_fetch', 'after_fetch', 'after_read', 'after_bash'] as const;
export type SourceFilterHookName = (typeof SOURCE_FILTER_HOOKS)[number];

export const SOURCE_FILTER_MODES = ['simple', 'scripts'] as const;
export type SourceFilterMode = (typeof SOURCE_FILTER_MODES)[number];

export const SOURCE_FILTER_SIMPLE_TOOLS = ['web_search', 'web_fetch', 'x_search', 'read', 'bash'] as const;
export type SourceFilterSimpleTool = (typeof SOURCE_FILTER_SIMPLE_TOOLS)[number];

export type SourceFilterFailurePolicy = 'block' | 'pass';

export const SOURCE_FILTER_PROMPT_MAX_LENGTH = 2000;

export type SourceFilterSimpleConfig = {
  tools: SourceFilterSimpleTool[];
  model: string;
  effort: string | null;
  prompt: string;
  on_failure: SourceFilterFailurePolicy;
};

export type SourceFilterSimplePatch = Partial<SourceFilterSimpleConfig>;

export type SourceFilterHookLastBlock = {
  tool: string;
  at: string;
  reason: string;
};

export type SourceFilterHook = {
  found: boolean;
  /** The last run that failed and blocked its call, until the script next runs cleanly. ISO time. */
  last_failure: { at: string; reason: string } | null;
  /** The latest call this script blocked (in memory only; cleared on restart). ISO time. */
  last_block: SourceFilterHookLastBlock | null;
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
  /** Live runtime status; present on recent backends for running-session checks. */
  agent_status?: 'idle' | 'running' | 'failed';
  /** Present and true only when this Session's context has been rewritten. */
  context_edited?: boolean;
  /** Eligibility fact (usable active Vibey session), not whether currently selected. */
  selectable: boolean;
  inactive_reason: SourceFilterInactiveReason | null;
};

export type SourceFilterStatus = {
  enabled: boolean;
  mode: SourceFilterMode;
  simple: SourceFilterSimpleConfig;
  simple_ready: boolean;
  x_search_supported: boolean;
  dir: string;
  hooks: Record<SourceFilterHookName, SourceFilterHook>;
  scope: SourceFilterScope;
  session_ids: string[];
  selected_sessions: SourceFilterSessionEntry[];
  selected_count: number;
  eligible_count: number;
};

export type SourceFilterPatch =
  | { enabled: boolean; scope?: SourceFilterScope; session_ids?: string[]; mode?: SourceFilterMode; simple?: SourceFilterSimplePatch }
  | { enabled?: boolean; scope: SourceFilterScope; session_ids?: string[]; mode?: SourceFilterMode; simple?: SourceFilterSimplePatch }
  | { enabled?: boolean; scope?: SourceFilterScope; session_ids: string[]; mode?: SourceFilterMode; simple?: SourceFilterSimplePatch }
  | { enabled?: boolean; scope?: SourceFilterScope; session_ids?: string[]; mode: SourceFilterMode; simple?: SourceFilterSimplePatch }
  | { enabled?: boolean; scope?: SourceFilterScope; session_ids?: string[]; mode?: SourceFilterMode; simple: SourceFilterSimplePatch };

export type SourceFilterSessionsPage = {
  sessions: SourceFilterSessionEntry[];
  next_page: number | null;
};

export type RewriteLogOutcome = 'rewritten' | 'unchanged' | 'failed_blocked' | 'failed_passed';

export type RewriteLogReason = 'timeout' | 'refused' | 'invalid_reply' | 'unavailable' | 'request_failed';

export type RewriteLogMetadata = {
  id: string;
  created_at: string;
  tool: SourceFilterSimpleTool;
  hook: string;
  session_id: string;
  turn_id: string | null;
  call_ref: string | null;
  model: string;
  effort: string | null;
  elapsed_ms: number;
  outcome: RewriteLogOutcome;
  reason: RewriteLogReason | null;
  usage: { input_tokens?: number | null; output_tokens?: number | null } | null;
  truncated: boolean;
};

export type RewriteLogEntry = RewriteLogMetadata & {
  original_text: string;
  rewritten_text: string | null;
};

export type RewriteLogListPage = {
  contract_version: number;
  entries: RewriteLogMetadata[];
  next_cursor: string | null;
  count: number;
  bytes: number;
  max_entries: number;
  max_days: number;
};

export type RewriteLogByCallResult = {
  entry: RewriteLogMetadata | null;
  match: 'exact' | 'approximate' | null;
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
const LOG_PATH = `${PATH}/log`;

const DEFAULT_SIMPLE_CONFIG: SourceFilterSimpleConfig = {
  tools: ['web_search', 'web_fetch'],
  model: '',
  effort: null,
  prompt: '',
  on_failure: 'block',
};

const SIMPLE_TOOL_SET = new Set<string>(SOURCE_FILTER_SIMPLE_TOOLS);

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

type RawLogResponse = {
  ok?: boolean;
  error?: string;
  code?: string;
  contract_version?: number;
  entries?: RewriteLogMetadata[];
  entry?: RewriteLogEntry | RewriteLogMetadata | null;
  match?: 'exact' | 'approximate' | null;
  next_cursor?: string | null;
  count?: number;
  bytes?: number;
  max_entries?: number;
  max_days?: number;
  deleted?: number;
};

function normalizeSimpleConfig(raw: unknown): SourceFilterSimpleConfig {
  if (!raw || typeof raw !== 'object') return { ...DEFAULT_SIMPLE_CONFIG, tools: [...DEFAULT_SIMPLE_CONFIG.tools] };
  const record = raw as Record<string, unknown>;
  const tools = Array.isArray(record.tools)
    ? record.tools.filter((tool): tool is SourceFilterSimpleTool => typeof tool === 'string' && SIMPLE_TOOL_SET.has(tool))
    : [...DEFAULT_SIMPLE_CONFIG.tools];
  const model = typeof record.model === 'string' ? record.model : '';
  const effort = typeof record.effort === 'string' && record.effort.trim() ? record.effort : null;
  const prompt = typeof record.prompt === 'string' ? record.prompt : '';
  const on_failure: SourceFilterFailurePolicy = record.on_failure === 'pass' ? 'pass' : 'block';
  return { tools, model, effort, prompt, on_failure };
}

export function isSimpleConfigReady(simple: SourceFilterSimpleConfig): boolean {
  return simple.tools.length > 0 && simple.model.trim().length > 0 && simple.prompt.trim().length > 0;
}

function normalizeLastFailure(raw: unknown): { at: string; reason: string } | null {
  if (!raw || typeof raw !== 'object') return null;
  const record = raw as Record<string, unknown>;
  if (typeof record.at !== 'string' || !record.at.trim()) return null;
  const reason = typeof record.reason === 'string' ? record.reason : '';
  return { at: record.at, reason };
}

function normalizeLastBlock(raw: unknown): SourceFilterHookLastBlock | null {
  if (!raw || typeof raw !== 'object') return null;
  const record = raw as Record<string, unknown>;
  const tool = typeof record.tool === 'string' ? record.tool.trim() : '';
  const at = typeof record.at === 'string' ? record.at.trim() : '';
  if (!tool || !at) return null;
  const reason = typeof record.reason === 'string' ? record.reason : '';
  return { tool, at, reason };
}

function normalizeHooks(raw: unknown): Record<SourceFilterHookName, SourceFilterHook> {
  const source = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {};
  const hooks = {} as Record<SourceFilterHookName, SourceFilterHook>;
  for (const name of SOURCE_FILTER_HOOKS) {
    const entry = source[name];
    const record = entry && typeof entry === 'object' ? (entry as Record<string, unknown>) : {};
    hooks[name] = {
      found: Boolean(record.found),
      last_failure: normalizeLastFailure(record.last_failure),
      last_block: normalizeLastBlock(record.last_block),
    };
  }
  return hooks;
}

function readStatus(response: Response, payload: RawStatusPayload | null): SourceFilterStatus {
  if (!response.ok || !payload || payload.ok === false) {
    throw new SourceFilterApiError(payload?.code ?? payload?.error ?? `http_${response.status}`, response.status);
  }
  const enabled = Boolean(payload.enabled);
  const mode: SourceFilterMode = payload.mode === 'simple' || payload.mode === 'scripts'
    ? payload.mode
    : (enabled ? 'scripts' : 'simple');
  const simple = normalizeSimpleConfig(payload.simple);
  const simple_ready = typeof payload.simple_ready === 'boolean'
    ? payload.simple_ready
    : isSimpleConfigReady(simple);
  const x_search_supported = Boolean(payload.x_search_supported);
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
    mode,
    simple,
    simple_ready,
    x_search_supported,
    dir,
    hooks: normalizeHooks(payload.hooks),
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

async function parseLogPayload(response: Response): Promise<RawLogResponse> {
  const payload = (await response.json().catch(() => null)) as RawLogResponse | null;
  if (!response.ok || !payload || payload.ok === false) {
    throw new SourceFilterApiError(payload?.code ?? payload?.error ?? `http_${response.status}`, response.status);
  }
  return payload;
}

const statusChangeListeners = new Set<(status: SourceFilterStatus) => void>();

/** Subscribe to committed Settings › Source filter mutations (used by retained ChatPage). */
export function onSourceFilterStatusChanged(listener: (status: SourceFilterStatus) => void): () => void {
  statusChangeListeners.add(listener);
  return () => {
    statusChangeListeners.delete(listener);
  };
}

function notifySourceFilterStatusChanged(status: SourceFilterStatus): void {
  for (const listener of statusChangeListeners) {
    listener(status);
  }
}

export const sourceFilterApi = {
  get: async (): Promise<SourceFilterStatus> => parseStatus(await apiFetch(PATH)),
  /** Sends only the supplied subset of `{ enabled, scope, session_ids, mode, simple }`. */
  update: async (patch: SourceFilterPatch): Promise<SourceFilterStatus> => {
    const body: Record<string, unknown> = {};
    if (patch.enabled !== undefined) body.enabled = patch.enabled;
    if (patch.scope !== undefined) body.scope = patch.scope;
    if (patch.session_ids !== undefined) body.session_ids = patch.session_ids;
    if (patch.mode !== undefined) body.mode = patch.mode;
    if (patch.simple !== undefined) body.simple = patch.simple;
    const next = await parseStatus(await apiFetch(PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    }));
    notifySourceFilterStatusChanged(next);
    return next;
  },
  setEnabled: async (enabled: boolean, mode?: SourceFilterMode): Promise<SourceFilterStatus> => (
    mode !== undefined
      ? sourceFilterApi.update({ enabled, mode })
      : sourceFilterApi.update({ enabled })
  ),
  setMode: async (mode: SourceFilterMode): Promise<SourceFilterStatus> => sourceFilterApi.update({ mode }),
  setSimple: async (simple: SourceFilterSimplePatch): Promise<SourceFilterStatus> => sourceFilterApi.update({ simple }),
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

export const sourceFilterLogApi = {
  list: async (params: {
    outcome?: RewriteLogOutcome;
    sessionId?: string;
    tool?: SourceFilterSimpleTool;
    limit?: number;
    cursor?: string;
    signal?: AbortSignal;
  } = {}): Promise<RewriteLogListPage> => {
    const search = new URLSearchParams();
    if (params.outcome) search.set('outcome', params.outcome);
    if (params.sessionId) search.set('session_id', params.sessionId);
    if (params.tool) search.set('tool', params.tool);
    if (typeof params.limit === 'number') search.set('limit', String(params.limit));
    if (params.cursor) search.set('cursor', params.cursor);
    const qs = search.toString();
    const payload = await parseLogPayload(await apiFetch(qs ? `${LOG_PATH}?${qs}` : LOG_PATH, { signal: params.signal }));
    return {
      contract_version: typeof payload.contract_version === 'number' ? payload.contract_version : 1,
      entries: Array.isArray(payload.entries) ? payload.entries : [],
      next_cursor: typeof payload.next_cursor === 'string' ? payload.next_cursor : null,
      count: typeof payload.count === 'number' ? payload.count : 0,
      bytes: typeof payload.bytes === 'number' ? payload.bytes : 0,
      max_entries: typeof payload.max_entries === 'number' ? payload.max_entries : 200,
      max_days: typeof payload.max_days === 'number' ? payload.max_days : 7,
    };
  },
  detail: async (entryId: string, signal?: AbortSignal): Promise<RewriteLogEntry> => {
    const payload = await parseLogPayload(await apiFetch(`${LOG_PATH}/${encodeURIComponent(entryId)}`, { signal }));
    if (!payload.entry || typeof (payload.entry as RewriteLogEntry).original_text !== 'string') {
      throw new SourceFilterApiError('not_found_error', 404);
    }
    return payload.entry as RewriteLogEntry;
  },
  byCall: async (params: {
    sessionId: string;
    callRef?: string;
    tool?: SourceFilterSimpleTool;
    at?: string;
    signal?: AbortSignal;
  }): Promise<RewriteLogByCallResult> => {
    const search = new URLSearchParams();
    search.set('session_id', params.sessionId);
    if (params.callRef) search.set('call_ref', params.callRef);
    // Backend requires `tool` and `at` to appear together or both be omitted.
    if (params.tool && params.at) {
      search.set('tool', params.tool);
      search.set('at', params.at);
    }
    const payload = await parseLogPayload(
      await apiFetch(`${LOG_PATH}/by-call?${search.toString()}`, { signal: params.signal }),
    );
    return {
      entry: (payload.entry as RewriteLogMetadata | null) ?? null,
      match: payload.match === 'exact' || payload.match === 'approximate' ? payload.match : null,
    };
  },
  deleteOne: async (entryId: string): Promise<number> => {
    const payload = await parseLogPayload(
      await apiFetch(`${LOG_PATH}/${encodeURIComponent(entryId)}`, { method: 'DELETE' }),
    );
    return typeof payload.deleted === 'number' ? payload.deleted : 0;
  },
  clearAll: async (): Promise<number> => {
    const payload = await parseLogPayload(await apiFetch(LOG_PATH, { method: 'DELETE' }));
    return typeof payload.deleted === 'number' ? payload.deleted : 0;
  },
};

export function isSimpleSourceFilterActiveForStatus(
  status: SourceFilterStatus | null | undefined,
  sessionId: string,
): boolean {
  if (!status || !sessionId) return false;
  if (!status.enabled || status.mode !== 'simple' || !status.simple_ready) return false;
  if (status.scope === 'all') return true;
  return status.scope === 'selected' && status.session_ids.includes(sessionId);
}

/**
 * Pure check over the cached session bootstrap / config payload: true ONLY when
 * simple-mode source filtering is turned on, configured with tools+model+prompt,
 * and applies to `sessionId`. Used by the chat surface so turned-off, scripts-mode,
 * or non-owner sessions issue zero rewrite-log HTTP requests.
 */
export function isSimpleSourceFilterActiveForSession(config: unknown, sessionId: string): boolean {
  if (!config || typeof config !== 'object' || !sessionId) return false;
  const modelHub = (config as Record<string, unknown>).model_hub;
  if (!modelHub || typeof modelHub !== 'object') return false;
  const hostedTools = (modelHub as Record<string, unknown>).hosted_tools;
  if (!hostedTools || typeof hostedTools !== 'object') return false;
  const webSearch = (hostedTools as Record<string, unknown>).web_search;
  if (!webSearch || typeof webSearch !== 'object') return false;
  const policy = (webSearch as Record<string, unknown>).source_filter_policy;
  if (!policy || typeof policy !== 'object') return false;
  const record = policy as Record<string, unknown>;
  if (record.enabled !== true || record.mode !== 'simple') return false;
  const simple = normalizeSimpleConfig(record.simple);
  if (!isSimpleConfigReady(simple)) return false;
  if (record.scope === 'all') return true;
  if (record.scope === 'selected') {
    return Array.isArray(record.session_ids) && record.session_ids.includes(sessionId);
  }
  return false;
}

/** Format byte size compactly for the rewrite log summary (e.g. `3.2 MB`, `480 KB`). */
export function formatRewriteLogBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

/** Normalize local or hosted tool names to the 5 simple-mode rewrite tools. */
export function normalizeSimpleRewriteTool(rawName: string | null | undefined): SourceFilterSimpleTool | null {
  if (!rawName) return null;
  const normalized = rawName.trim().toLowerCase();
  if (normalized === 'web_search') return 'web_search';
  if (normalized === 'web_fetch') return 'web_fetch';
  if (normalized === 'x_search') return 'x_search';
  if (normalized === 'read' || normalized === 'read_file' || normalized === 'file_read') return 'read';
  if (
    normalized === 'bash'
    || normalized === 'shell'
    || normalized === 'powershell'
    || normalized === 'run_command'
    || normalized === 'exec'
  ) {
    return 'bash';
  }
  return null;
}

/** The public guide: the protocol, the files and examples. */
export const sourceFilterGuideUrl = (language: string): string => (
  language.startsWith('zh')
    ? 'https://docs.avibe.bot/zh/concepts/source-filter'
    : 'https://docs.avibe.bot/concepts/source-filter'
);
