// Owner-only API client for Settings › Experimental › Topics (`experimental.topic-list`).
// Kept free of i18n keys so Settings and shared runtime code can import it without
// crossing avibe-locale-surfaces bundle boundaries.
import { apiFetch } from '@/lib/apiFetch';

export type TopicListSettingStatus = {
  enabled: boolean;
};

export type TopicListSettingErrorCode =
  | 'not_owner'
  | 'invalid_payload'
  | 'unavailable';

export class TopicListSettingApiError extends Error {
  readonly code: TopicListSettingErrorCode | string;
  readonly status: number;

  constructor(code: TopicListSettingErrorCode | string, status: number) {
    super(code);
    this.name = 'TopicListSettingApiError';
    this.code = code;
    this.status = status;
  }
}

export const TOPIC_LIST_SETTING_PATH = '/api/settings/experimental/topic-list';

type RawObject = Record<string, unknown>;

async function parseStatusOrThrow(response: Response): Promise<TopicListSettingStatus> {
  const payload = (await response.json().catch(() => null)) as RawObject | null;
  if (!response.ok || !payload || payload.ok === false) {
    const code =
      (typeof payload?.code === 'string' && payload.code)
      || (typeof payload?.error === 'string' && payload.error)
      || (response.status === 503 ? 'unavailable' : `http_${response.status}`);
    throw new TopicListSettingApiError(code, response.status);
  }
  if (typeof payload.enabled !== 'boolean') {
    throw new TopicListSettingApiError('unavailable', 500);
  }
  return { enabled: payload.enabled };
}

export const topicListSettingApi = {
  get: async (signal?: AbortSignal): Promise<TopicListSettingStatus> => {
    const response = await apiFetch(TOPIC_LIST_SETTING_PATH, { signal });
    return parseStatusOrThrow(response);
  },
  setEnabled: async (enabled: boolean): Promise<TopicListSettingStatus> => {
    const response = await apiFetch(TOPIC_LIST_SETTING_PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    return parseStatusOrThrow(response);
  },
};
