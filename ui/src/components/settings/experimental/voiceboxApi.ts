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
  model: string;
};

export type VoiceboxModel = { id: string; name: string };

/** The selected model's plugin on the computer running Avibe. `shipped`: inside Desktop, turned on
 *  by installing; `download`: fetched from Avibe's pinned release. */
export type VoiceboxPlugin = {
  state: 'installed' | 'missing' | 'unsupported';
  source: 'shipped' | 'download' | null;
  version: string | null;
  download_size: number | null;
};

/** What every answer carries, whatever the plugin's state. */
export type VoiceboxCommon = {
  enabled: boolean;
  model: string;
  models: VoiceboxModel[];
  host_name: string;
  plugin: VoiceboxPlugin;
  bots: VoiceboxBot[];
};

export type VoiceboxStatus =
  | ({ installed: false; reason: 'missing' | 'outdated' | null } & VoiceboxCommon)
  | ({
    installed: true;
    state_unavailable: boolean;
    running: boolean;
    paired: boolean;
    binding: VoiceboxBinding | null;
    ota_address: string | null;
    can_unpair: boolean;
  } & VoiceboxCommon);

export type VoiceboxInstallStep = 'download' | 'verify' | 'enable';
export type VoiceboxInstallJob = {
  job_id: string;
  status: 'running' | 'succeeded' | 'failed';
  step: VoiceboxInstallStep | null;
  error: string | null;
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
  return {
    binding_id: raw.binding_id,
    device_id: raw.device_id,
    bot: raw.bot,
    confirmed: raw.confirmed === true,
    model: typeof raw.model === 'string' ? raw.model : '',
  };
}

function asModels(value: unknown): VoiceboxModel[] {
  return Array.isArray(value)
    ? value.filter((model): model is VoiceboxModel => typeof model?.id === 'string' && typeof model?.name === 'string')
    : [];
}

function asPlugin(value: unknown): VoiceboxPlugin {
  const raw = (value && typeof value === 'object' ? value : {}) as Record<string, unknown>;
  const state = raw.state === 'installed' || raw.state === 'unsupported' ? raw.state : 'missing';
  return {
    state,
    source: raw.source === 'shipped' || raw.source === 'download' ? raw.source : null,
    version: typeof raw.version === 'string' ? raw.version : null,
    download_size: typeof raw.download_size === 'number' ? raw.download_size : null,
  };
}

function asJob(value: unknown): VoiceboxInstallJob {
  const raw = (value && typeof value === 'object' ? value : {}) as Record<string, unknown>;
  const step = raw.step === 'download' || raw.step === 'verify' || raw.step === 'enable' ? raw.step : null;
  const status = raw.status === 'succeeded' || raw.status === 'failed' ? raw.status : 'running';
  return {
    job_id: typeof raw.job_id === 'string' ? raw.job_id : '',
    status,
    step,
    error: typeof raw.error === 'string' ? raw.error : null,
  };
}

async function payloadOf(response: Response): Promise<RawPayload> {
  const payload = (await response.json().catch(() => null)) as RawPayload | null;
  if (!response.ok || !payload || payload.ok === false) {
    throw new VoiceboxApiError(
      payload?.error ?? `http_${response.status}`,
      response.status,
      typeof payload?.retry_after === 'number' ? payload.retry_after : null,
    );
  }
  return payload;
}

async function parse(response: Response): Promise<VoiceboxStatus> {
  const payload = await payloadOf(response);
  const models = asModels(payload.models);
  const common: VoiceboxCommon = {
    enabled: payload.enabled === true,
    model: typeof payload.model === 'string' ? payload.model : (models[0]?.id ?? ''),
    models,
    host_name: typeof payload.host_name === 'string' ? payload.host_name : '',
    plugin: asPlugin(payload.plugin),
    bots: asBots(payload.bots),
  };
  if (payload.installed !== true) {
    const reason = payload.reason === 'missing' || payload.reason === 'outdated' ? payload.reason : null;
    return { installed: false, reason, ...common };
  }
  return {
    installed: true,
    state_unavailable: payload.state_unavailable === true,
    running: payload.running === true,
    paired: payload.paired === true,
    binding: asBinding(payload.binding),
    ota_address: typeof payload.ota_address === 'string' ? payload.ota_address : null,
    can_unpair: payload.can_unpair === true,
    ...common,
  };
}

const request = (path: string, method: string, body: Record<string, unknown>) =>
  apiFetch(`${PATH}${path}`, {
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });

const send = async (path: string, method: string, body: Record<string, unknown>) => parse(await request(path, method, body));

/** Every call names the hardware model the page shows; omitted, the server uses its default model. */
const withModel = (body: Record<string, string>, model?: string) => (model ? { ...body, model } : body);

export const voiceboxApi = {
  get: async (model?: string): Promise<VoiceboxStatus> =>
    parse(await apiFetch(model ? `${PATH}?model=${encodeURIComponent(model)}` : PATH)),
  setEnabled: (enabled: boolean) => send('/enabled', 'PUT', { enabled }),
  setListener: (action: 'start' | 'stop', model?: string) => send('/listener', 'POST', withModel({ action }, model)),
  bind: (code: string, botId: string, model?: string) => send('/bind', 'POST', withModel({ code, bot_id: botId }, model)),
  target: (botId: string, model?: string) => send('/target', 'POST', withModel({ bot_id: botId }, model)),
  unpair: (bindingId: string, model?: string) => send('/pairing', 'DELETE', withModel({ binding_id: bindingId }, model)),
  reset: (model?: string) => send('/reset', 'POST', withModel({ confirm: 'reset' }, model)),
  installPlugin: async (model?: string): Promise<VoiceboxInstallJob> =>
    asJob((await payloadOf(await request('/plugin', 'POST', withModel({ action: 'install' }, model)))).job),
  pluginJob: async (jobId: string): Promise<VoiceboxInstallJob> =>
    asJob((await payloadOf(await apiFetch(`${PATH}/plugin/${encodeURIComponent(jobId)}`))).job),
  uninstallPlugin: (model?: string) => send('/plugin', 'POST', withModel({ action: 'uninstall' }, model)),
};
