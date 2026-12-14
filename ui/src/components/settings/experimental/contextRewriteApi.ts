// Owner-only Vibey context rewrite API client (docs/plans/vibey-context-rewrite.md).
// Kept free of i18n keys so both chat and settings bundles can import it cleanly.
// Never logs, caches, or persists context bodies outside active component memory.
import { apiFetch } from '@/lib/apiFetch';

export type ContextRewriteErrorCode =
  | 'not_owner'
  | 'feature_off'
  | 'not_found'
  | 'not_vibey'
  | 'archived'
  | 'busy'
  | 'stale_head'
  | 'needs_restore_points'
  | 'locked_block'
  | 'invalid_change'
  | 'limit'
  | 'invalid_payload'
  | 'unavailable';

export type ContextRewriteSettingStatus = {
  enabled: boolean;
};

export type ContextBlockKind = 'system' | 'memo' | 'user' | 'assistant' | 'tool';
export type ContextSystemOrigin = 'builtin' | 'person';
export type ContextSystemSourceKind =
  | 'instruction_file'
  | 'skills_catalog'
  | 'mcp_catalog'
  | 'agent_instructions';

export type ContextRewriteBlock = {
  id: string;
  kind: ContextBlockKind;
  editable: boolean;
  locked: boolean;
  preview: string;
  chars: number;
  estimated_tokens: number;
  // System blocks only
  label?: string;
  hint?: string;
  source_path?: string | null;
  origin?: ContextSystemOrigin;
  source_kind?: ContextSystemSourceKind | null;
  global_file?: boolean;
  // Conversation blocks only
  tools?: string[];
};

export type ContextRewritePart =
  | { type: 'text'; role: string; text: string; editable: boolean; edit_text?: string }
  | { type: 'image' }
  | { type: 'call'; name: string; arguments: unknown }
  | { type: 'hosted'; name: string }
  | { type: 'result_end'; name: string };

export type ContextRewriteListResponse = {
  ok: true;
  base_head: string;
  version_id: string | null;
  restore_points_enabled: boolean;
  save_enabled: boolean;
  blocks: ContextRewriteBlock[];
  count: number;
  next_offset: number | null;
};

export type ContextRewriteDetailResponse = {
  ok: true;
  base_head: string;
  version_id: string | null;
  restore_points_enabled: boolean;
  save_enabled: boolean;
  id: string;
  kind: ContextBlockKind;
  text?: string;
  parts?: ContextRewritePart[];
};

export type ContextRewriteChange =
  | { op: 'delete'; id: string }
  | { op: 'replace'; id: string; part: number; text: string }
  | { op: 'insert'; before: string | null; role: 'user' | 'assistant'; text: string };

export type ContextRewriteWarning =
  | { code: 'adjacent_role'; index: number; role: string }
  | { code: 'assistant_reasoning_dropped'; id: string };

export type ContextRewritePreviewResponse = {
  ok: true;
  base_head: string;
  version_id: string | null;
  restore_points_enabled: boolean;
  save_enabled: boolean;
  tokens: number;
  cost_usd: number | null;
  warnings: ContextRewriteWarning[];
};

export type ContextRewriteSaveResponse = {
  ok: true;
  base_head: string;
  version_id: string | null;
  context_seq: number;
  saved_point_id: string;
  context_edited: true;
};

export class ContextRewriteApiError extends Error {
  readonly code: ContextRewriteErrorCode | string;
  readonly status: number;

  constructor(code: ContextRewriteErrorCode | string, status: number) {
    super(code);
    this.name = 'ContextRewriteApiError';
    this.code = code;
    this.status = status;
  }
}

const SETTING_PATH = '/api/settings/experimental/context-rewrite';
const sessionContextPath = (sessionId: string, action: 'list' | 'detail' | 'preview-edit' | 'save') =>
  `/api/sessions/${encodeURIComponent(sessionId)}/context-rewrite/${action}`;

type RawObject = Record<string, unknown>;

async function parseJson(response: Response): Promise<RawObject> {
  const payload = (await response.json().catch(() => null)) as RawObject | null;
  if (!response.ok || !payload || payload.ok === false) {
    const code = typeof payload?.code === 'string' && payload.code.trim()
      ? payload.code.trim()
      : (response.status === 403 ? 'not_owner' : response.status === 404 ? 'not_found' : 'unavailable');
    throw new ContextRewriteApiError(code, response.status);
  }
  return payload;
}

function parseSettingStatus(payload: RawObject): ContextRewriteSettingStatus {
  if (typeof payload.enabled !== 'boolean') {
    throw new ContextRewriteApiError('unavailable', 500);
  }
  return { enabled: payload.enabled };
}

type SettingListener = (status: ContextRewriteSettingStatus) => void;
const settingListeners = new Set<SettingListener>();
let cachedContextRewriteEnabled = false;

export function getCachedContextRewriteEnabled(): boolean {
  return cachedContextRewriteEnabled;
}

export function onContextRewriteSettingChanged(listener: SettingListener): () => void {
  settingListeners.add(listener);
  return () => {
    settingListeners.delete(listener);
  };
}

function notifyContextRewriteSettingChanged(status: ContextRewriteSettingStatus): void {
  cachedContextRewriteEnabled = status.enabled;
  for (const listener of settingListeners) {
    try {
      listener(status);
    } catch {
      // One subscriber failing never breaks the setting save or siblings.
    }
  }
}

export const contextRewriteSettingApi = {
  get: async (signal?: AbortSignal): Promise<ContextRewriteSettingStatus> => {
    const response = await apiFetch(SETTING_PATH, { signal });
    const next = parseSettingStatus(await parseJson(response));
    cachedContextRewriteEnabled = next.enabled;
    return next;
  },

  setEnabled: async (enabled: boolean): Promise<ContextRewriteSettingStatus> => {
    const response = await apiFetch(SETTING_PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    const next = parseSettingStatus(await parseJson(response));
    notifyContextRewriteSettingChanged(next);
    return next;
  },
};

export const contextRewriteApi = {
  list: async (
    sessionId: string,
    params: { offset?: number; limit?: number; query?: string; base_head?: string } = {},
    signal?: AbortSignal,
  ): Promise<ContextRewriteListResponse> => {
    const body: RawObject = {};
    if (typeof params.offset === 'number') body.offset = params.offset;
    if (typeof params.limit === 'number') body.limit = params.limit;
    if (typeof params.query === 'string' && params.query.length > 0) body.query = params.query;
    if (typeof params.base_head === 'string' && params.base_head.length > 0) body.base_head = params.base_head;
    const response = await apiFetch(sessionContextPath(sessionId, 'list'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
    return (await parseJson(response)) as unknown as ContextRewriteListResponse;
  },

  detail: async (
    sessionId: string,
    id: string,
    baseHead?: string,
    signal?: AbortSignal,
  ): Promise<ContextRewriteDetailResponse> => {
    const body: RawObject = { id };
    if (baseHead) body.base_head = baseHead;
    const response = await apiFetch(sessionContextPath(sessionId, 'detail'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
    return (await parseJson(response)) as unknown as ContextRewriteDetailResponse;
  },

  previewEdit: async (
    sessionId: string,
    changes: ContextRewriteChange[],
    baseHead?: string,
    signal?: AbortSignal,
  ): Promise<ContextRewritePreviewResponse> => {
    const body: RawObject = { changes };
    if (baseHead) body.base_head = baseHead;
    const response = await apiFetch(sessionContextPath(sessionId, 'preview-edit'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal,
    });
    return (await parseJson(response)) as unknown as ContextRewritePreviewResponse;
  },

  save: async (
    sessionId: string,
    baseHead: string,
    changes: ContextRewriteChange[],
    signal?: AbortSignal,
  ): Promise<ContextRewriteSaveResponse> => {
    const response = await apiFetch(sessionContextPath(sessionId, 'save'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      // System blocks are read-only; save payload is strictly { base_head, changes }.
      body: JSON.stringify({ base_head: baseHead, changes }),
      signal,
    });
    return (await parseJson(response)) as unknown as ContextRewriteSaveResponse;
  },
};
