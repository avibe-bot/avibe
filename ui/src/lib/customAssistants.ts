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
  | 'connection_failed';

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

function normalizeTrialResult(raw: unknown): TrialResult {
  const obj = isRecord(raw) ? raw : {};
  const signIn = obj.sign_in === 'usable' || obj.sign_in === 'needs_sign_in' || obj.sign_in === 'unknown'
    ? obj.sign_in
    : 'unknown';
  return {
    can_converse: Boolean(obj.can_converse),
    can_resume: typeof obj.can_resume === 'boolean' ? obj.can_resume : null,
    offers_models: typeof obj.offers_models === 'boolean' ? obj.offers_models : null,
    sign_in: signIn,
    error: typeof obj.error === 'string' ? (obj.error as TrialErrorKey) : null,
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
    let message = `Request failed (${response.status})`;
    try {
      const errBody = await response.json();
      if (isRecord(errBody) && typeof errBody.message === 'string' && errBody.message) {
        message = errBody.message;
      } else if (isRecord(errBody) && typeof errBody.error === 'string' && errBody.error) {
        message = errBody.error;
      }
    } catch {
      // Ignore unparseable error bodies.
    }
    throw new Error(message);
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
