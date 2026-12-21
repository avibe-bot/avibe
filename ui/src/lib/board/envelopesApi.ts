// Client for the message-envelope inbox endpoints (E2, behind `session-whiteboard`).
// Intentionally free of i18n keys so data modules stay surface-agnostic.
import { apiFetch } from '@/lib/apiFetch';

import type { EnvelopeExpects, EnvelopeRow, EnvelopesResponse, EnvelopeWhen } from './types';

export const ENVELOPES_PATH = '/api/inbox/envelopes';
export const MAX_ENVELOPE_BUTTONS = 8;

export class EnvelopesApiError extends Error {
  readonly code: string;
  readonly status: number;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'EnvelopesApiError';
    this.code = code;
    this.status = status;
  }
}

type RawObject = Record<string, unknown>;

function optionalString(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function normalizeExpects(value: unknown): EnvelopeExpects {
  return value === 'read' ? 'read' : 'reply';
}

function normalizeWhen(value: unknown): EnvelopeWhen {
  if (value === 'blocked' || value === 'today' || value === 'whenever') return value;
  return 'whenever';
}

function normalizeButtons(value: unknown): string[] {
  if (!Array.isArray(value)) return [];
  const result: string[] = [];
  for (const item of value) {
    if (typeof item === 'string' && item.trim().length > 0) {
      result.push(item);
      if (result.length >= MAX_ENVELOPE_BUTTONS) break;
    }
  }
  return result;
}

export function normalizeEnvelopeRow(raw: unknown): EnvelopeRow | null {
  if (!raw || typeof raw !== 'object') return null;
  const obj = raw as RawObject;
  const messageId = optionalString(obj.message_id);
  const sessionId = optionalString(obj.session_id);
  const subject = optionalString(obj.subject);
  const createdAt = optionalString(obj.created_at);
  if (!messageId || !sessionId || !subject || !createdAt) return null;

  return {
    message_id: messageId,
    session_id: sessionId,
    session_title: optionalString(obj.session_title),
    lane_bot_handle: optionalString(obj.lane_bot_handle),
    bot_handle: optionalString(obj.bot_handle),
    dispatched_by_session_id: optionalString(obj.dispatched_by_session_id),
    dispatched_by_title: optionalString(obj.dispatched_by_title),
    subject,
    expects: normalizeExpects(obj.expects),
    when: normalizeWhen(obj.when),
    created_at: createdAt,
    answered_at: optionalString(obj.answered_at),
    buttons: normalizeButtons(obj.buttons),
    chosen: optionalString(obj.chosen),
    ...(typeof obj.revision === 'string' && obj.revision.length > 0
      ? { revision: obj.revision }
      : {}),
  };
}

function extractErrorCode(payload: RawObject | null, status: number): string {
  if (typeof payload?.code === 'string' && payload.code) return payload.code;
  if (typeof payload?.error === 'string' && payload.error) return payload.error;
  if (payload?.error && typeof payload.error === 'object') {
    const nested = (payload.error as RawObject).code;
    if (typeof nested === 'string' && nested) return nested;
  }
  return `http_${status}`;
}

export type ReopenEnvelopeResult =
  | { ok: true }
  | { ok: false; reason: 'author_closed' };

export interface LocalEnvelopeMutation {
  messageId: string;
  action: 'dismiss' | 'reopen' | 'answer';
}

type LocalEnvelopeMutationListener = (event: LocalEnvelopeMutation) => void;

const localEnvelopeMutationListeners = new Set<LocalEnvelopeMutationListener>();

export function notifyLocalEnvelopeMutation(event: LocalEnvelopeMutation): void {
  for (const listener of [...localEnvelopeMutationListeners]) {
    listener(event);
  }
}

/**
 * Subscribe to server-confirmed local envelope dismiss/reopen mutations in this tab so
 * `useBoard` and `useArmedReply` refresh immediately without waiting for SSE.
 */
export function subscribeLocalEnvelopeMutation(
  listener: LocalEnvelopeMutationListener,
): () => void {
  localEnvelopeMutationListeners.add(listener);
  return () => {
    localEnvelopeMutationListeners.delete(listener);
  };
}

export const envelopesApi = {
  /**
   * Read open envelopes. Treats HTTP 404, HTTP 403, or `{ enabled: false }` as feature off;
   * treats a missing `enabled` field as on when `rows` arrives.
   */
  list: async (signal?: AbortSignal): Promise<EnvelopesResponse> => {
    const response = await apiFetch(ENVELOPES_PATH, { signal });
    if (response.status === 404 || response.status === 403) {
      return { enabled: false, rows: [], truncated: false };
    }
    const payload = (await response.json().catch(() => null)) as RawObject | null;
    if (!response.ok) {
      throw new EnvelopesApiError(extractErrorCode(payload, response.status), response.status);
    }
    if (!payload || payload.enabled === false) {
      return { enabled: false, rows: [], truncated: false };
    }
    if (!Array.isArray(payload.rows)) {
      return { enabled: false, rows: [], truncated: false };
    }
    const rows: EnvelopeRow[] = [];
    for (const item of payload.rows) {
      const normalized = normalizeEnvelopeRow(item);
      if (normalized) rows.push(normalized);
    }
    return {
      enabled: true,
      rows,
      truncated: payload.truncated === true,
    };
  },

  dismiss: async (messageId: string): Promise<void> => {
    const response = await apiFetch(
      `${ENVELOPES_PATH}/${encodeURIComponent(messageId)}/dismiss`,
      { method: 'POST' },
    );
    if (!response.ok) {
      const payload = (await response.json().catch(() => null)) as RawObject | null;
      throw new EnvelopesApiError(extractErrorCode(payload, response.status), response.status);
    }
    notifyLocalEnvelopeMutation({ messageId, action: 'dismiss' });
  },

  reopen: async (messageId: string): Promise<ReopenEnvelopeResult> => {
    const response = await apiFetch(
      `${ENVELOPES_PATH}/${encodeURIComponent(messageId)}/reopen`,
      { method: 'POST' },
    );
    const payload = (await response.json().catch(() => null)) as RawObject | null;
    if (response.status === 409) {
      const code = extractErrorCode(payload, response.status);
      if (code === 'author_closed') {
        notifyLocalEnvelopeMutation({ messageId, action: 'dismiss' });
        return { ok: false, reason: 'author_closed' };
      }
      throw new EnvelopesApiError(code, response.status);
    }
    if (!response.ok) {
      throw new EnvelopesApiError(extractErrorCode(payload, response.status), response.status);
    }
    notifyLocalEnvelopeMutation({ messageId, action: 'reopen' });
    return { ok: true };
  },
};
