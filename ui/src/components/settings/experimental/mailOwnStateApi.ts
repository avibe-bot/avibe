// Owner-only wire client for Settings › Experimental › Letters between Bots
// (contract-own-state.md section 7): switch state, own-Avibe line, new-key decision,
// and avault authorization (reusing the Vaults page's route).
import type { AvaultAuthorizationStatus } from '@/context/ApiContext';
import { apiFetch } from '@/lib/apiFetch';

export type MailOwnStateLine =
  | 'pair'
  | 'pair_again'
  | 'not_offered'
  | 'allow'
  | 'unreadable'
  | 'key_gone'
  | 'letters_left';

export type MailOwnStateResult = 'unchanged' | null;

export interface MailOwnState {
  enabled: boolean;
  line: MailOwnStateLine | null;
  seen: string | null;
  working: boolean;
  result: MailOwnStateResult;
}

export type MailNewKeyOutcome =
  | { kind: 'accepted' }
  | { kind: 'conflict' }
  | { kind: 'later' };

/** A gateway status (Cloudflare edge, reverse proxy) where Avibe itself did not answer. */
export const isGatewayStatus = (status: number): boolean =>
  (status >= 502 && status <= 504) || (status >= 520 && status <= 530);

/** Raised when the request left and Avibe itself did not return a valid answer (outcome unknown). */
export class MailOwnStateLostAnswerError extends Error {
  constructor() {
    super('lost_answer');
    this.name = 'MailOwnStateLostAnswerError';
  }
}

export class MailOwnStateApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'MailOwnStateApiError';
    this.code = code;
    this.status = status;
  }
}

const MAILBOX_SETTING_PATH = '/api/settings/experimental/mailbox';
const MAILBOX_NEW_KEY_PATH = '/api/settings/experimental/mailbox/new-key';
const AVAULT_AUTH_PATH = '/api/vault/avault-authorization';

const KNOWN_LINES = new Set<string>([
  'pair',
  'pair_again',
  'not_offered',
  'allow',
  'unreadable',
  'key_gone',
  'letters_left',
]);

type RawObject = Record<string, unknown>;

function parseMailOwnState(payload: RawObject | null): MailOwnState {
  // Require our exact contract fields (`enabled`, `line`, `working`) so a foreign 200
  // (HTML login/proxy page or unrelated JSON object) is never mistaken for switch=off.
  if (
    !payload
    || typeof payload.enabled !== 'boolean'
    || !('line' in payload)
    || (payload.line !== null && typeof payload.line !== 'string')
    || typeof payload.working !== 'boolean'
  ) {
    throw new MailOwnStateLostAnswerError();
  }
  const rawLine = payload.line;
  const line: MailOwnStateLine | null =
    typeof rawLine === 'string' && KNOWN_LINES.has(rawLine) ? (rawLine as MailOwnStateLine) : null;
  const seen = typeof payload.seen === 'string' && payload.seen.length > 0 ? payload.seen : null;
  const working = payload.working;
  const result: MailOwnStateResult = payload.result === 'unchanged' ? 'unchanged' : null;
  return {
    enabled: payload.enabled,
    line,
    seen,
    working,
    result,
  };
}

async function readJson(response: Response): Promise<RawObject | null> {
  const parsed: unknown = await response.json().catch(() => null);
  return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as RawObject) : null;
}

function errorCodeOf(payload: RawObject | null, status: number): string {
  if (typeof payload?.error === 'string' && payload.error.trim()) return payload.error.trim();
  if (typeof payload?.code === 'string' && payload.code.trim()) return payload.code.trim();
  if (status === 403) return 'not_owner';
  if (status === 409) return 'conflict';
  return 'unavailable';
}

function isGatewayWithoutInstanceError(status: number, payload: RawObject | null): boolean {
  if (!isGatewayStatus(status)) return false;
  // Instance refusals carry a string `error` or `code` (e.g. 503 {"error": "later"});
  // Cloudflare HTML or numeric error_code JSON has neither -> Avibe itself did not answer.
  return typeof payload?.error !== 'string' && typeof payload?.code !== 'string';
}

/**
 * Whether this page was loaded from loopback (127.0.0.1, localhost, [::1], ::1).
 * Combined with `!remote`, tells the UI whether the browser is on the Mac running Avibe.
 */
export function isLoopbackPageHost(hostname?: string): boolean {
  const host = (hostname ?? (typeof window !== 'undefined' ? window.location.hostname : '')).trim().toLowerCase();
  return (
    host === 'localhost'
    || host === '::1'
    || host === '[::1]'
    || /^127(?:\.\d{1,3}){3}$/.test(host)
  );
}

export const mailOwnStateApi = {
  get: async (signal?: AbortSignal): Promise<MailOwnState> => {
    const response = await apiFetch(MAILBOX_SETTING_PATH, { signal });
    const payload = await readJson(response);
    if (!response.ok) {
      if (isGatewayWithoutInstanceError(response.status, payload)) {
        throw new MailOwnStateLostAnswerError();
      }
      throw new MailOwnStateApiError(errorCodeOf(payload, response.status), response.status);
    }
    return parseMailOwnState(payload);
  },

  setEnabled: async (enabled: boolean): Promise<MailOwnState> => {
    const response = await apiFetch(MAILBOX_SETTING_PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    });
    const payload = await readJson(response);
    if (!response.ok) {
      if (isGatewayWithoutInstanceError(response.status, payload)) {
        throw new MailOwnStateLostAnswerError();
      }
      throw new MailOwnStateApiError(errorCodeOf(payload, response.status), response.status);
    }
    return parseMailOwnState(payload);
  },

  requestNewKey: async (seen: string): Promise<MailNewKeyOutcome> => {
    const response = await apiFetch(MAILBOX_NEW_KEY_PATH, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ seen }),
    });
    const payload = await readJson(response);
    if (response.status === 202) {
      if (!payload) throw new MailOwnStateLostAnswerError();
      return { kind: 'accepted' };
    }
    if (response.status === 409) {
      if (!payload) throw new MailOwnStateLostAnswerError();
      return { kind: 'conflict' };
    }
    if (response.status === 503 && payload?.error === 'later') {
      return { kind: 'later' };
    }
    if (isGatewayWithoutInstanceError(response.status, payload)) {
      throw new MailOwnStateLostAnswerError();
    }
    throw new MailOwnStateApiError(errorCodeOf(payload, response.status), response.status);
  },

  getAvaultAuthorization: async (signal?: AbortSignal): Promise<AvaultAuthorizationStatus> => {
    const response = await apiFetch(AVAULT_AUTH_PATH, { signal });
    const payload = await readJson(response);
    if (!response.ok || !payload) {
      throw new MailOwnStateApiError(errorCodeOf(payload, response.status), response.status);
    }
    return payload as unknown as AvaultAuthorizationStatus;
  },

  authorizeAvault: async (): Promise<AvaultAuthorizationStatus> => {
    const response = await apiFetch(AVAULT_AUTH_PATH, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
    const payload = await readJson(response);
    if (!response.ok || !payload) {
      throw new MailOwnStateApiError(errorCodeOf(payload, response.status), response.status);
    }
    return payload as unknown as AvaultAuthorizationStatus;
  },
};
