// Settings › Experimental › Voice hardware: the Owner-only host API over the optional plugin's
// code-pairing contract (docs/plans/cores3-experimental-settings.md, voicebox-pairing-v2.md).
// No response carries a device key, credential or pairing code; the browser never names a device.
import { apiFetch } from '@/lib/apiFetch';

export type VoiceboxBot = { id: string; name: string };

export type VoiceboxBinding = {
  binding_id: string;
  device_id: string;
  bot: string;
  confirmed: boolean;
};

export type VoiceboxStatus =
  | { installed: false; reason: 'missing' | 'outdated' | null; bots: VoiceboxBot[] }
  | {
    installed: true;
    state_unavailable: boolean;
    running: boolean;
    paired: boolean;
    binding: VoiceboxBinding | null;
    ota_address: string | null;
    can_unpair: boolean;
    bots: VoiceboxBot[];
  };

export class VoiceboxApiError extends Error {
  readonly status: number;
  readonly code: string;
  readonly retryAfter: number | null;

  constructor(code: string, status: number, retryAfter: number | null = null) {
    super(code);
    this.name = 'VoiceboxApiError';
    this.code = code;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

const PATH = '/api/settings/experimental/voicebox';

type RawPayload = Record<string, unknown> & { ok?: boolean; error?: string; retry_after?: number };

function asBots(value: unknown): VoiceboxBot[] {
  return Array.isArray(value)
    ? value.filter((bot): bot is VoiceboxBot => typeof bot?.id === 'string' && typeof bot?.name === 'string')
    : [];
}

function asBinding(value: unknown): VoiceboxBinding | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (typeof raw.binding_id !== 'string' || typeof raw.device_id !== 'string' || typeof raw.bot !== 'string') {
    return null;
  }
  return { binding_id: raw.binding_id, device_id: raw.device_id, bot: raw.bot, confirmed: raw.confirmed === true };
}

async function parse(response: Response): Promise<VoiceboxStatus> {
  const payload = (await response.json().catch(() => null)) as RawPayload | null;
  if (!response.ok || !payload || payload.ok === false) {
    throw new VoiceboxApiError(
      payload?.error ?? `http_${response.status}`,
      response.status,
      typeof payload?.retry_after === 'number' ? payload.retry_after : null,
    );
  }
  const bots = asBots(payload.bots);
  if (payload.installed !== true) {
    const reason = payload.reason === 'missing' || payload.reason === 'outdated' ? payload.reason : null;
    return { installed: false, reason, bots };
  }
  return {
    installed: true,
    state_unavailable: payload.state_unavailable === true,
    running: payload.running === true,
    paired: payload.paired === true,
    binding: asBinding(payload.binding),
    ota_address: typeof payload.ota_address === 'string' ? payload.ota_address : null,
    can_unpair: payload.can_unpair === true,
    bots,
  };
}

const send = async (path: string, method: string, body: Record<string, string>) =>
  parse(await apiFetch(`${PATH}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  }));

export const voiceboxApi = {
  get: async (): Promise<VoiceboxStatus> => parse(await apiFetch(PATH)),
  setListener: (action: 'start' | 'stop') => send('/listener', 'POST', { action }),
  bind: (code: string, botId: string) => send('/bind', 'POST', { code, bot_id: botId }),
  target: (botId: string) => send('/target', 'POST', { bot_id: botId }),
  unpair: (bindingId: string) => send('/pairing', 'DELETE', { binding_id: bindingId }),
  reset: () => send('/reset', 'POST', { confirm: 'reset' }),
};
