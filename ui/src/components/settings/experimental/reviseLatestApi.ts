// Owner-only API client for Settings › Experimental › Rewrite the last message
// (`experimental.revise-latest`). Kept free of i18n keys so Settings and shared
// runtime code can import it without crossing avibe-locale-surfaces boundaries.
import { apiFetch } from '@/lib/apiFetch';

export type ReviseLatestSettingStatus = {
  enabled: boolean;
};

export class ReviseLatestApiError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'ReviseLatestApiError';
    this.code = code;
    this.status = status;
  }
}

export const REVISE_LATEST_SETTING_PATH = '/api/settings/experimental/revise-latest';

type RawObject = Record<string, unknown>;

async function parseStatusOrThrow(response: Response): Promise<ReviseLatestSettingStatus> {
  const payload = (await response.json().catch(() => null)) as RawObject | null;
  if (!response.ok || !payload || payload.ok === false) {
    const code =
      (typeof payload?.code === 'string' && payload.code)
      || (typeof payload?.error === 'string' && payload.error)
      || (response.status === 503 ? 'unavailable' : `http_${response.status}`);
    throw new ReviseLatestApiError(code, response.status);
  }
  if (typeof payload.enabled !== 'boolean') {
    throw new ReviseLatestApiError('unavailable', 500);
  }
  return { enabled: payload.enabled };
}

/** True when a PUT failure did not prove the server refused the write (e.g. 503
 *  unavailable or a dropped network response), so the setting and session must
 *  be read again to reconcile with server truth. */
export function isUnclearReviseLatestSaveError(cause: unknown): boolean {
  if (cause instanceof ReviseLatestApiError) {
    if (
      cause.status === 400
      || cause.status === 403
      || cause.code === 'invalid_payload'
      || cause.code === 'not_owner'
    ) {
      return false;
    }
    return cause.status >= 500 || cause.code === 'unavailable';
  }
  return true;
}

export const reviseLatestSettingApi = {
  get: async (signal?: AbortSignal): Promise<ReviseLatestSettingStatus> => {
    const response = await apiFetch(REVISE_LATEST_SETTING_PATH, { cache: 'no-store', signal });
    return parseStatusOrThrow(response);
  },
  setEnabled: async (enabled: boolean): Promise<ReviseLatestSettingStatus> => {
    const response = await apiFetch(REVISE_LATEST_SETTING_PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    return parseStatusOrThrow(response);
  },
};
