// Settings › Experimental › Bots reply while working: instance-wide opt-in for
// Bots to send a non-terminal reply while a Turn keeps running. Owner-only,
// using the same fetch/auth boundary as source-filter.
import { apiFetch } from '@/lib/apiFetch';

export type BotRepliesStatus = {
  enabled: boolean;
};

export class BotRepliesApiError extends Error {
  readonly status: number;
  readonly code: string;

  constructor(code: string, status: number) {
    super(code);
    this.name = 'BotRepliesApiError';
    this.code = code;
    this.status = status;
  }
}

const PATH = '/api/settings/experimental/bot-replies';

type RawBotRepliesPayload = {
  enabled?: unknown;
  ok?: boolean;
  error?: string;
  code?: string;
};

async function parseStatus(response: Response): Promise<BotRepliesStatus> {
  const payload = (await response.json().catch(() => null)) as RawBotRepliesPayload | null;
  if (!response.ok || !payload || payload.ok === false || typeof payload.enabled !== 'boolean') {
    throw new BotRepliesApiError(payload?.code ?? payload?.error ?? `http_${response.status}`, response.status);
  }
  return { enabled: payload.enabled };
}

export const botRepliesApi = {
  get: async (): Promise<BotRepliesStatus> => parseStatus(await apiFetch(PATH)),
  setEnabled: async (enabled: boolean): Promise<BotRepliesStatus> =>
    parseStatus(await apiFetch(PATH, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled }),
    })),
};
