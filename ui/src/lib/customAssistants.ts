import { apiFetch } from './apiFetch';

export type CustomAssistantCapabilities = {
  can_resume: boolean;
  offers_models: boolean;
};

export type CustomAssistant = {
  id: string;
  name: string;
  command: string;
  enabled: boolean;
  capabilities: CustomAssistantCapabilities;
};

export type TrialSignInStatus = 'usable' | 'needs_sign_in' | 'unknown';

export type TrialErrorKey =
  | 'command_not_found'
  | 'unsupported_protocol'
  | 'session_failed'
  | 'incomplete_response'
  | 'empty_response'
  | 'reply_too_large'
  | 'timed_out'
  | 'needs_sign_in'
  | 'connection_failed'
  | 'invalid_command'
  | 'trial_busy'
  | 'trial_expired';

export type AssistantHttpErrorKey = 'invalid_command' | 'trial_busy' | 'trial_expired';

const KNOWN_TRIAL_ERROR_KEYS: ReadonlySet<string> = new Set<TrialErrorKey>([
  'command_not_found',
  'unsupported_protocol',
  'session_failed',
  'incomplete_response',
  'empty_response',
  'reply_too_large',
  'timed_out',
  'needs_sign_in',
  'connection_failed',
  'invalid_command',
  'trial_busy',
  'trial_expired',
]);

const KNOWN_HTTP_ERROR_KEYS: ReadonlySet<string> = new Set<AssistantHttpErrorKey>([
  'invalid_command',
  'trial_busy',
  'trial_expired',
]);

export class AssistantApiError extends Error {
  readonly status: number;
  readonly errorKey: AssistantHttpErrorKey | null;
  readonly persisted: boolean;
  readonly assistantId: string | null;

  constructor(
    status: number,
    errorKey: AssistantHttpErrorKey | null,
    options?: { persisted?: boolean; assistantId?: string | null },
  ) {
    super(`Assistant request failed (${status})`);
    this.name = 'AssistantApiError';
    this.status = status;
    this.errorKey = errorKey;
    this.persisted = options?.persisted === true;
    this.assistantId =
      typeof options?.assistantId === 'string' && options.assistantId.trim()
        ? options.assistantId.trim()
        : null;
  }
}

export type TrialProgressEvent = {
  type: 'progress';
  can_resume: boolean | null;
  offers_models: boolean | null;
  sign_in: 'unknown';
};

export type TrialResult = {
  can_converse: boolean;
  can_resume: boolean | null;
  offers_models: boolean | null;
  sign_in: TrialSignInStatus;
  error: TrialErrorKey | null;
  command_name: string | null;
  reply: string | null;
  duration_ms: number;
  trial_id: string | null;
};

export function formatTrialDuration(durationMs: number): string {
  if (!Number.isFinite(durationMs) || durationMs <= 0) return '0.1s';
  if (durationMs < 1000) return `${Math.round(durationMs)}ms`;
  return `${(durationMs / 1000).toFixed(1)}s`;
}

export function isTrialMessageOnlyError(error: TrialErrorKey | null | undefined): boolean {
  return error === 'incomplete_response' || error === 'empty_response' || error === 'reply_too_large';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null;
}

/**
 * Parse a non-2xx JSON body from `/api/settings/assistants*` into a known UI
 * error key, or `null` when missing or unrecognized. Raw server keys are never
 * surfaced verbatim to the user.
 */
export function parseAssistantErrorKey(body: unknown): AssistantHttpErrorKey | null {
  if (!isRecord(body)) return null;
  const raw = typeof body.error === 'string' ? body.error.trim() : '';
  if (raw === 'trial_required') return 'trial_expired';
  if (KNOWN_HTTP_ERROR_KEYS.has(raw)) {
    return raw as AssistantHttpErrorKey;
  }
  return null;
}

export function assistantErrorKeyFrom(err: unknown): AssistantHttpErrorKey | null {
  if (err instanceof AssistantApiError) return err.errorKey;
  if (isRecord(err)) {
    if (typeof err.errorKey === 'string' && KNOWN_HTTP_ERROR_KEYS.has(err.errorKey)) {
      return err.errorKey as AssistantHttpErrorKey;
    }
    if ('payload' in err) {
      const fromPayload = parseAssistantErrorKey(err.payload);
      if (fromPayload) return fromPayload;
    }
    return parseAssistantErrorKey(err);
  }
  return null;
}

export function isPersistedAssistantError(err: unknown): boolean {
  if (err instanceof AssistantApiError) return err.persisted;
  if (isRecord(err)) {
    if (err.persisted === true) return true;
    if ('payload' in err && isRecord(err.payload) && err.payload.persisted === true) {
      return true;
    }
  }
  return false;
}

export function persistedAssistantIdFrom(err: unknown): string | null {
  if (err instanceof AssistantApiError) return err.assistantId;
  if (isRecord(err)) {
    const direct = typeof err.assistantId === 'string'
      ? err.assistantId
      : typeof err.id === 'string'
        ? err.id
        : '';
    if (direct.trim()) return direct.trim();
    if ('payload' in err && isRecord(err.payload) && typeof err.payload.id === 'string' && err.payload.id.trim()) {
      return err.payload.id.trim();
    }
  }
  return null;
}

export async function parseAssistantResponseError(response: Response): Promise<AssistantApiError> {
  let errorKey: AssistantHttpErrorKey | null = null;
  let persisted = false;
  let assistantId: string | null = null;
  try {
    const body = await response.json();
    errorKey = parseAssistantErrorKey(body);
    if (isRecord(body)) {
      persisted = body.persisted === true;
      assistantId = typeof body.id === 'string' && body.id.trim() ? body.id.trim() : null;
    }
  } catch {
    // Ignore empty or non-JSON error bodies so callers fall back cleanly.
  }
  return new AssistantApiError(response.status, errorKey, { persisted, assistantId });
}

export async function mutateCustomAssistantJson<T>(
  path: string,
  init: RequestInit,
): Promise<T> {
  const response = await apiFetch(path, init);
  if (!response.ok) {
    throw await parseAssistantResponseError(response);
  }
  return (await response.json()) as T;
}

function normalizeTrialResult(raw: unknown): TrialResult {
  const obj = isRecord(raw) ? raw : {};
  const signIn = obj.sign_in === 'usable' || obj.sign_in === 'needs_sign_in' || obj.sign_in === 'unknown'
    ? obj.sign_in
    : 'unknown';
  const rawError = typeof obj.error === 'string' && obj.error.trim() ? obj.error.trim() : null;
  const error: TrialErrorKey | null = rawError
    ? (KNOWN_TRIAL_ERROR_KEYS.has(rawError) ? (rawError as TrialErrorKey) : 'connection_failed')
    : null;
  return {
    can_converse: Boolean(obj.can_converse),
    can_resume: typeof obj.can_resume === 'boolean' ? obj.can_resume : null,
    offers_models: typeof obj.offers_models === 'boolean' ? obj.offers_models : null,
    sign_in: signIn,
    error,
    command_name: typeof obj.command_name === 'string' ? obj.command_name : null,
    reply: typeof obj.reply === 'string' ? obj.reply : null,
    duration_ms: typeof obj.duration_ms === 'number' ? obj.duration_ms : 0,
    trial_id: typeof obj.trial_id === 'string' ? obj.trial_id : null,
  };
}

function handleNdjsonLine(
  line: string,
  onProgress?: (event: TrialProgressEvent) => void,
): TrialResult | null {
  const trimmed = line.trim();
  if (!trimmed) return null;
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return null;
  }
  if (!isRecord(parsed)) return null;
  if (parsed.type === 'progress') {
    onProgress?.({
      type: 'progress',
      can_resume: typeof parsed.can_resume === 'boolean' ? parsed.can_resume : null,
      offers_models: typeof parsed.offers_models === 'boolean' ? parsed.offers_models : null,
      sign_in: 'unknown',
    });
    return null;
  }
  if (parsed.type === 'done' && isRecord(parsed.result)) {
    return normalizeTrialResult(parsed.result);
  }
  // Fallback if server emitted a bare TrialResult object on a line.
  if ('can_converse' in parsed || 'error' in parsed) {
    return normalizeTrialResult(parsed);
  }
  return null;
}

/**
 * Call `POST /api/settings/assistants/trial` requesting NDJSON progress streaming
 * (`Accept: application/x-ndjson, application/json`) so capability rows arrive as
 * the backend learns them, while remaining compatible with plain JSON responses.
 */
export async function streamAssistantTrial(
  payload: { command: string; message: string },
  options?: { onProgress?: (event: TrialProgressEvent) => void; signal?: AbortSignal },
): Promise<TrialResult> {
  const response = await apiFetch('/api/settings/assistants/trial', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/x-ndjson, application/json',
    },
    body: JSON.stringify(payload),
    signal: options?.signal,
  });

  if (!response.ok) {
    throw await parseAssistantResponseError(response);
  }

  const contentType = (response.headers.get('content-type') || '').toLowerCase();
  if (!contentType.includes('ndjson') || !response.body) {
    const json = await response.json();
    if (isRecord(json) && json.type === 'done' && isRecord(json.result)) {
      return normalizeTrialResult(json.result);
    }
    return normalizeTrialResult(json);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finalResult: TrialResult | null = null;

  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let newlineIdx = buffer.indexOf('\n');
      while (newlineIdx !== -1) {
        const line = buffer.slice(0, newlineIdx);
        buffer = buffer.slice(newlineIdx + 1);
        const maybeDone = handleNdjsonLine(line, options?.onProgress);
        if (maybeDone) finalResult = maybeDone;
        newlineIdx = buffer.indexOf('\n');
      }
    }
    buffer += decoder.decode();
    if (buffer.trim()) {
      const maybeDone = handleNdjsonLine(buffer, options?.onProgress);
      if (maybeDone) finalResult = maybeDone;
    }
  } finally {
    reader.releaseLock();
  }

  if (!finalResult) {
    return {
      can_converse: false,
      can_resume: null,
      offers_models: null,
      sign_in: 'unknown',
      error: 'connection_failed',
      command_name: null,
      reply: null,
      duration_ms: 0,
      trial_id: null,
    };
  }
  return finalResult;
}
