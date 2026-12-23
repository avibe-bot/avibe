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
export const TOPIC_LIST_PUT_TIMEOUT_MS = 30_000;
const TOPIC_LIST_GET_TIMEOUT_MS = 30_000;

type RawObject = Record<string, unknown>;

function raceWithAbort<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) {
    promise.catch(() => undefined);
    return Promise.reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => {
      promise.catch(() => undefined);
      reject(signal.reason ?? new DOMException('request aborted', 'AbortError'));
    };
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener('abort', onAbort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener('abort', onAbort);
        reject(error);
      },
    );
  });
}

async function runWithTimeout<T>(
  timeoutMs: number,
  callerSignal: AbortSignal | undefined,
  run: (signal: AbortSignal) => Promise<T>,
): Promise<T> {
  if (callerSignal?.aborted) {
    throw callerSignal.reason ?? new DOMException('request aborted', 'AbortError');
  }
  const controller = new AbortController();
  const onCallerAbort = () => {
    controller.abort(callerSignal?.reason ?? new DOMException('request aborted', 'AbortError'));
  };
  callerSignal?.addEventListener('abort', onCallerAbort, { once: true });
  const timer = globalThis.setTimeout(() => {
    controller.abort(new DOMException(`Request timed out after ${timeoutMs}ms`, 'TimeoutError'));
  }, timeoutMs);
  try {
    return await raceWithAbort(run(controller.signal), controller.signal);
  } finally {
    globalThis.clearTimeout(timer);
    callerSignal?.removeEventListener('abort', onCallerAbort);
  }
}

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
  get: async (signal?: AbortSignal): Promise<TopicListSettingStatus> => runWithTimeout(
    TOPIC_LIST_GET_TIMEOUT_MS,
    signal,
    async (requestSignal) => {
      // Bypass apiFetch's in-flight GET dedupe so reads after a save or event
      // never join a stale GET that started earlier.
      const response = await apiFetch(TOPIC_LIST_SETTING_PATH, {
        cache: 'no-store',
        signal: requestSignal,
      });
      return parseStatusOrThrow(response);
    },
  ),
  setEnabled: async (
    enabled: boolean,
    options?: { signal?: AbortSignal; timeoutMs?: number },
  ): Promise<TopicListSettingStatus> => runWithTimeout(
    options?.timeoutMs ?? TOPIC_LIST_PUT_TIMEOUT_MS,
    options?.signal,
    async (requestSignal) => {
      const response = await apiFetch(TOPIC_LIST_SETTING_PATH, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled }),
        signal: requestSignal,
      });
      return parseStatusOrThrow(response);
    },
  ),
};
