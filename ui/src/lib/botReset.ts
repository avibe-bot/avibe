import { apiFetch } from './apiFetch';
import { isBotSessionId } from './bots';
import { isBackendFailureNotice, isConversationResetNotice } from './chatMessageTypes';
import type { TurnProvenance } from '../components/settings/models/types';

/**
 * Explicit model safety/refusal failure kinds from Turn provenance
 * (`terminal_error.error_kind`). Never infer safety refusal from message text
 * or generic HTTP 400/403 status codes.
 */
export const SAFETY_REFUSAL_ERROR_KINDS: ReadonlySet<string> = new Set([
  'refusal',
  'safety',
]);

export function isSafetyRefusalErrorKind(kind: unknown): boolean {
  return typeof kind === 'string' && SAFETY_REFUSAL_ERROR_KINDS.has(kind);
}

export function isSafetyRefusalProvenance(record: TurnProvenance | null | undefined): boolean {
  const terminal = record?.terminal_error as { error_kind?: unknown } | null | undefined;
  return isSafetyRefusalErrorKind(terminal?.error_kind);
}

/**
 * Failures whose sentence offers a partner the reset (`RESET_HELPS` in modules/agents/vibey/errors.py). No source
 * failed then, so the Turn's provenance does not name them; the notice row itself does.
 */
const RESET_ERROR_KINDS: ReadonlySet<unknown> = new Set(['TranscriptError']);

export function resetHelps(message: { metadata?: Record<string, unknown> | null }): boolean {
  return RESET_ERROR_KINDS.has(message.metadata?.error_kind);
}

/**
 * Whether a transcript row represents a failed Turn that may carry the
 * in-transcript Reset action (subject to its recorded error kind).
 * Covers both `backend_failure` notify rows and failed final `error` rows
 * emitted by Vibey when a model refusal/safety stop ends a completed response.
 */
export function isResettableFailureRow(message: {
  type: string;
  author: string;
  source?: string | null;
  metadata?: Record<string, unknown> | null;
}): boolean {
  if (message.metadata?.detached || message.metadata?.replayed) return false;
  if (isBackendFailureNotice(message)) return true;
  return message.type === 'error' && message.author === 'agent';
}

/**
 * Index of the only failure row eligible to show a Reset button:
 * the latest failed-Turn row (`backend_failure` notify or failed final `error`),
 * and ONLY when no `conversation_reset` divider follows it. Older failures stay
 * inert and fire no provenance fetch.
 */
export function latestResettableFailureIndex(
  messages: ReadonlyArray<{
    type: string;
    author: string;
    source?: string | null;
    metadata?: Record<string, unknown> | null;
  }>,
): number {
  for (let i = messages.length - 1; i >= 0; i -= 1) {
    const message = messages[i];
    if (isConversationResetNotice(message)) return -1;
    if (isResettableFailureRow(message)) return i;
  }
  return -1;
}

/**
 * Whether a Bot's permanent Session supports conversation reset in the UI.
 * Hidden for ordinary Sessions and where the backend is known to be unsupported
 * (either statically via non-Vibey backend or dynamically after a 409 refusal).
 */
export function isBotResetSupported(
  session: {
    id: string;
    person_id?: string | null;
    agent_backend?: string | null;
    agent_name?: string | null;
    metadata?: { kind?: unknown } | null;
  } | null | undefined,
  agents: ReadonlyArray<{ name: string; backend: string }>,
  unsupportedSessionIds?: ReadonlySet<string> | null,
): boolean {
  if (!session || !(isBotSessionId(session.person_id ?? session.id) || session.metadata?.kind === 'bot')) return false;
  if (unsupportedSessionIds?.has(session.id)) return false;
  const resolvedBackend =
    session.agent_backend
    || (session.agent_name ? agents.find((agent) => agent.name === session.agent_name)?.backend ?? null : null);
  if (resolvedBackend && resolvedBackend !== 'vibey') return false;
  return true;
}

export type ResetConversationFailureReason =
  | 'unauthorized'
  | 'forbidden'
  | 'not_found'
  | 'unsupported'
  | 'point_busy'
  | 'failed';

export type ResetConversationResult =
  | {
      ok: true;
      session_id: string;
      message_id: string;
      reset_at: string;
    }
  | {
      ok: false;
      status: number | null;
      code: string | null;
      reason: ResetConversationFailureReason;
    };

const UNSUPPORTED_RESET_CODES = new Set([
  'session_reset_not_bot',
  'session_reset_unsupported_backend',
]);

function readErrorCode(body: unknown): string | null {
  if (!body || typeof body !== 'object') return null;
  const record = body as Record<string, unknown>;
  if (typeof record.code === 'string' && record.code) return record.code;
  if (record.detail && typeof record.detail === 'object') {
    const detail = record.detail as Record<string, unknown>;
    if (typeof detail.code === 'string' && detail.code) return detail.code;
  }
  if (typeof record.error === 'string' && record.error) return record.error;
  return null;
}

export async function requestResetConversation(sessionId: string): Promise<ResetConversationResult> {
  let response: Response;
  try {
    response = await apiFetch(`/api/sessions/${encodeURIComponent(sessionId)}/reset`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  } catch {
    return { ok: false, status: null, code: null, reason: 'failed' };
  }

  const body = await response.json().catch(() => null);
  if (response.ok) {
    const payload = body && typeof body === 'object' ? (body as Record<string, unknown>) : null;
    if (
      payload?.ok === true
      && typeof payload.session_id === 'string'
      && typeof payload.message_id === 'string'
      && typeof payload.reset_at === 'string'
    ) {
      return {
        ok: true,
        session_id: payload.session_id,
        message_id: payload.message_id,
        reset_at: payload.reset_at,
      };
    }
    return { ok: false, status: response.status, code: null, reason: 'failed' };
  }

  const code = readErrorCode(body);
  if (response.status === 401) {
    return { ok: false, status: 401, code, reason: 'unauthorized' };
  }
  if (response.status === 403) {
    return { ok: false, status: 403, code, reason: 'forbidden' };
  }
  if (response.status === 404) {
    return { ok: false, status: 404, code, reason: 'not_found' };
  }
  if (response.status === 409 && code && UNSUPPORTED_RESET_CODES.has(code)) {
    return { ok: false, status: 409, code, reason: 'unsupported' };
  }
  if (response.status === 409 && code === 'session_reset_point_busy') {
    return { ok: false, status: 409, code, reason: 'point_busy' };
  }
  return { ok: false, status: response.status, code, reason: 'failed' };
}

export type ResetConversationErrorKey =
  | 'bots.conversation.resetError.unauthorized'
  | 'bots.conversation.resetError.forbidden'
  | 'bots.conversation.resetError.notFound'
  | 'bots.conversation.resetError.unsupported'
  | 'bots.conversation.resetError.pointBusy'
  | 'bots.conversation.resetError.failed';

export function resetConversationErrorKey(reason: ResetConversationFailureReason): ResetConversationErrorKey {
  switch (reason) {
    case 'unauthorized':
      return 'bots.conversation.resetError.unauthorized';
    case 'forbidden':
      return 'bots.conversation.resetError.forbidden';
    case 'not_found':
      return 'bots.conversation.resetError.notFound';
    case 'unsupported':
      return 'bots.conversation.resetError.unsupported';
    case 'point_busy':
      return 'bots.conversation.resetError.pointBusy';
    default:
      return 'bots.conversation.resetError.failed';
  }
}
