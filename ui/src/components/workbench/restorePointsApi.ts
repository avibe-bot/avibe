// Owner-only Vibey restore points API client (docs/plans/vibey-restore-points.md).
// Intentionally free of i18n keys so both Settings › Experimental and ChatPage
// can import it without crossing avibe-locale-surfaces bundle boundaries.
import { apiFetch } from '@/lib/apiFetch';

export type RestorePointKind = 'manual' | 'auto_before_edit' | 'auto_before_return';

export type RestorePointTargetDescriptor = {
  kind: RestorePointKind;
  label: string | null;
  created_at: string;
};

export type RestorePointLabelParams = {
  target?: RestorePointTargetDescriptor;
  target_params?: RestorePointTargetDescriptor | null;
};

export type RestorePointEntry = {
  id: string;
  label: string | null;
  label_params?: RestorePointLabelParams;
  created_at: string;
  kind: RestorePointKind;
  version_id: string;
  tokens: number;
  bytes: number;
  current: boolean;
};

export type RestorePointsSettingStatus = {
  enabled: boolean;
  /** True only when the backend exposes callable in-place return (dormant until B3). */
  return_available: boolean;
};

export type RestorePointsListResponse = {
  points: RestorePointEntry[];
  present_is_point: boolean;
  busy_reason: string | null;
  /** Optional server-provided return availability; absence is treated as false. */
  return_available: boolean;
};

export type RestorePointPreviewReturn = {
  present_is_point: boolean;
  busy_reason: string | null;
  messages_removed: number;
  /** In how many of the partner's topics something was said after the point; null for who has none. */
  topics_forgotten: number | null;
  tokens: number;
  cost_usd: number | null;
};

export type RestorePointReturnResult = {
  point_id: string;
  saved_point_id: string | null;
  context_seq: number;
  points: RestorePointEntry[];
  present_is_point: boolean;
  busy_reason: string | null;
};

export type RestorePointErrorCode =
  | 'limit'
  | 'feature_off'
  | 'busy'
  | 'stale_head'
  | 'unavailable'
  | 'archived'
  | 'not_found'
  | 'not_vibey'
  | 'not_owner'
  | 'invalid_payload';

export const RESTORE_POINT_LABEL_MAX_LENGTH = 160;

export class RestorePointsApiError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'RestorePointsApiError';
    this.code = code;
    this.status = status;
  }
}

const SETTING_PATH = '/api/settings/experimental/restore-points';
const sessionPointsPath = (sessionId: string) => `/api/sessions/${encodeURIComponent(sessionId)}/restore-points`;

type RawObject = Record<string, unknown>;

async function parseJsonOrThrow(response: Response): Promise<RawObject> {
  const payload = (await response.json().catch(() => null)) as RawObject | null;
  if (!response.ok || !payload || payload.ok === false) {
    const code =
      (typeof payload?.code === 'string' && payload.code)
      || (typeof payload?.error === 'string' && payload.error)
      || (response.status === 503 ? 'unavailable' : `http_${response.status}`);
    throw new RestorePointsApiError(code, response.status);
  }
  return payload;
}

function parseSettingStatus(payload: RawObject): RestorePointsSettingStatus {
  if (typeof payload.enabled !== 'boolean') {
    throw new RestorePointsApiError('unavailable', 500);
  }
  return {
    enabled: payload.enabled,
    return_available: payload.return_available === true,
  };
}

// In-memory pub-sub so toggling the switch in Settings › Experimental updates
// any retained ChatPage immediately without issuing extra HTTP requests.
type SettingListener = (status: RestorePointsSettingStatus) => void;
const settingListeners = new Set<SettingListener>();

export function onRestorePointsSettingChanged(listener: SettingListener): () => void {
  settingListeners.add(listener);
  return () => {
    settingListeners.delete(listener);
  };
}

function notifyRestorePointsSettingChanged(status: RestorePointsSettingStatus): void {
  for (const listener of settingListeners) {
    try {
      listener(status);
    } catch {
      // Never let one subscriber break others.
    }
  }
}

export const restorePointsSettingApi = {
  get: async (signal?: AbortSignal): Promise<RestorePointsSettingStatus> => {
    const payload = await parseJsonOrThrow(await apiFetch(SETTING_PATH, { signal }));
    return parseSettingStatus(payload);
  },
  setEnabled: async (enabled: boolean): Promise<RestorePointsSettingStatus> => {
    const payload = await parseJsonOrThrow(
      await apiFetch(SETTING_PATH, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
      }),
    );
    const next = parseSettingStatus(payload);
    notifyRestorePointsSettingChanged(next);
    return next;
  },
};

export const restorePointsApi = {
  list: async (sessionId: string, signal?: AbortSignal): Promise<RestorePointsListResponse> => {
    const payload = await parseJsonOrThrow(await apiFetch(sessionPointsPath(sessionId), { signal }));
    return {
      points: Array.isArray(payload.points) ? (payload.points as RestorePointEntry[]) : [],
      present_is_point: payload.present_is_point === true,
      busy_reason: typeof payload.busy_reason === 'string' ? payload.busy_reason : null,
      return_available: payload.return_available === true,
    };
  },

  create: async (sessionId: string, label?: string | null): Promise<{ point_id: string }> => {
    const body: Record<string, unknown> = label ? { label } : {};
    const payload = await parseJsonOrThrow(
      await apiFetch(sessionPointsPath(sessionId), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }),
    );
    return { point_id: typeof payload.point_id === 'string' ? payload.point_id : '' };
  },

  rename: async (sessionId: string, pointId: string, label: string): Promise<{ point_id: string }> => {
    const payload = await parseJsonOrThrow(
      await apiFetch(`${sessionPointsPath(sessionId)}/${encodeURIComponent(pointId)}`, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ label }),
      }),
    );
    return { point_id: typeof payload.point_id === 'string' ? payload.point_id : pointId };
  },

  remove: async (sessionId: string, pointId: string): Promise<{ point_id: string }> => {
    const payload = await parseJsonOrThrow(
      await apiFetch(`${sessionPointsPath(sessionId)}/${encodeURIComponent(pointId)}`, {
        method: 'DELETE',
      }),
    );
    return { point_id: typeof payload.point_id === 'string' ? payload.point_id : pointId };
  },

  previewReturn: async (
    sessionId: string,
    pointId: string,
    signal?: AbortSignal,
  ): Promise<RestorePointPreviewReturn> => {
    const payload = await parseJsonOrThrow(
      await apiFetch(`${sessionPointsPath(sessionId)}/preview-return`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ point_id: pointId }),
        signal,
      }),
    );
    return {
      present_is_point: payload.present_is_point === true,
      busy_reason: typeof payload.busy_reason === 'string' ? payload.busy_reason : null,
      messages_removed: typeof payload.messages_removed === 'number' ? payload.messages_removed : 0,
      topics_forgotten: typeof payload.topics_forgotten === 'number' ? payload.topics_forgotten : null,
      tokens: typeof payload.tokens === 'number' ? payload.tokens : 0,
      cost_usd: typeof payload.cost_usd === 'number' && Number.isFinite(payload.cost_usd) ? payload.cost_usd : null,
    };
  },

  /** Dormant until the backend exposes return_available: true (B2/B3). */
  returnToPoint: async (
    sessionId: string,
    pointId: string,
    savePresent: boolean,
  ): Promise<RestorePointReturnResult> => {
    const payload = await parseJsonOrThrow(
      await apiFetch(`${sessionPointsPath(sessionId)}/return`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ point_id: pointId, save_present: savePresent }),
      }),
    );
    return {
      point_id: typeof payload.point_id === 'string' ? payload.point_id : pointId,
      saved_point_id: typeof payload.saved_point_id === 'string' ? payload.saved_point_id : null,
      context_seq: typeof payload.context_seq === 'number' ? payload.context_seq : 0,
      points: Array.isArray(payload.points) ? (payload.points as RestorePointEntry[]) : [],
      present_is_point: payload.present_is_point === true,
      busy_reason: typeof payload.busy_reason === 'string' ? payload.busy_reason : null,
    };
  },
};

export function validateRestorePointLabel(raw: string): string | null {
  const trimmed = raw.trim();
  if (!trimmed || trimmed.length > RESTORE_POINT_LABEL_MAX_LENGTH) return null;
  for (let i = 0; i < trimmed.length; i += 1) {
    const code = trimmed.charCodeAt(i);
    if (code < 32 || code === 127) return null;
  }
  return trimmed;
}
