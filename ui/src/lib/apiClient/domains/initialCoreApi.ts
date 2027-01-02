import { selectApiErrorFields } from '../../../context/apiErrorParse';
import type { AgentBackendId } from '../../agentBackends';
import { apiFetch, withApiDeadline } from '../../apiFetch';
import { blockBootSessionRecording, settleSignOutBootSession } from '../../bootSession';
import {
  parseBot,
  parseBotLimit,
  parseMainBotUnavailable,
  type Bot,
  type BotLimit,
  type MainBotUnavailableCode,
} from '../../bots';
import type { ConfigMutation } from '../../configMutations';
import {
  beginBrowserVersionRead,
  observeBrowserVersionRestartHint,
  registerBrowserVersionCacheDropper,
} from '../../deviceLinkState';
import { parseHomePreferences, type HomePreferences } from '../../homePreferences';
import { forgetLocalSnapshots } from '../../localSnapshots';
import { parseNotificationPreferences, type NotificationPreferences } from '../../notificationPreferences';
import type { SessionInfo } from '../../sessionInfo';
import { getExistingWebPushSubscription, getWebPushDeviceId } from '../../webPushIdentity';
import { ApiError, CONFIG_CACHE_TTL_MS, type ApiTransport } from '../transport';
import type {
  BackendConnectionState,
  DockResponse,
  MacOSLoginSessionStatus,
  PendingDeviceRequest,
  RemoteAccessStatus,
  VaultRequest,
  VersionInfo,
  VibeAgentBrief,
  WorkbenchPrefs,
} from '../types';

/**
 * Initial-load API methods used by AuthGuard, AppShell, and the Workbench home (`/`).
 * Keeping them in one lightweight module lets ApiContext defer the heavy Settings,
 * Vault, Model Hub, Harness, Show Pages, System Ops, and Bots/Agents CRUD domains
 * until a lazy page or action actually calls them, while the full domain factories
 * reuse these exact helpers with zero duplicated logic.
 */

export interface AgentActivityConfigMutationQueue {
  enqueue: <T>(run: () => Promise<T>) => Promise<T>;
  waitForIdle: () => Promise<void>;
}

/**
 * Matches mutations that change `ui` or `ui.show_agent_activity`. Kept alongside
 * the initial queue so `ApiContext` can serialize Agent Activity writes before
 * the deferred `settingsApi` chunk finishes loading.
 */
export function touchesAgentActivityConfig(mutations: readonly ConfigMutation[]): boolean {
  return mutations.some((mutation) => (
    mutation.kind === 'set'
    && mutation.path.length <= 2
    && mutation.path.every((part, index) => part === ['ui', 'show_agent_activity'][index])
  ));
}

// Agent Activity is global across chat routes. Keep its writes ordered for the
// provider lifetime without making unrelated runtime-backed config saves block
// chat, and let ChatPage's bootstrap fence settle immediately when idle without
// loading the deferred settingsApi chunk.
export function createAgentActivityConfigMutationQueue(): AgentActivityConfigMutationQueue {
  let tail: Promise<unknown> = Promise.resolve();
  return {
    enqueue: <T>(run: () => Promise<T>): Promise<T> => {
      const mutation = tail.catch(() => undefined).then(run);
      tail = mutation;
      return mutation;
    },
    waitForIdle: async (): Promise<void> => {
      // Include writes appended while the current tail is settling; return only
      // when the provider's Agent Activity queue is actually idle.
      while (true) {
        const pending = tail;
        await pending.catch(() => undefined);
        if (pending === tail) return;
      }
    },
  };
}

export function createInitialSettingsApi(
  transport: ApiTransport,
  options?: { agentActivityQueue?: AgentActivityConfigMutationQueue },
) {
  const {
    getJson,
    getCachedJson,
    requestJson,
    deleteReadCacheKey,
    onConfigChanged,
  } = transport;
  const agentActivityQueue = options?.agentActivityQueue ?? createAgentActivityConfigMutationQueue();

  return {
    getConfig: (options?: { cache?: boolean }) => (options?.cache === false
      ? getJson('/api/config')
      : getCachedJson('/api/config', CONFIG_CACHE_TTL_MS)),
    onConfigChanged,
    waitForAgentActivityConfigMutations: (): Promise<void> => agentActivityQueue.waitForIdle(),
    getNotificationPreferences: async (): Promise<NotificationPreferences> => {
      const path = '/api/notifications/preferences';
      const preferences = parseNotificationPreferences(await getJson(path, { handleError: false }));
      if (!preferences) throw new ApiError(`Request failed: ${path}`, 0, null);
      return preferences;
    },
    getHomePreferences: async (): Promise<HomePreferences> => {
      const path = '/api/home/preferences';
      const preferences = parseHomePreferences(await getJson(path, { handleError: false }));
      if (!preferences) throw new ApiError(`Request failed: ${path}`, 0, null);
      return preferences;
    },
    getDock: (): Promise<DockResponse> => getJson<DockResponse>('/api/dock'),
    getWorkbenchPrefs: (): Promise<WorkbenchPrefs> =>
      getCachedJson<WorkbenchPrefs>('/api/workbench/prefs', 5_000),
    setFastModeDefault: async (enabled: boolean): Promise<WorkbenchPrefs> => {
      const { payloadJson } = await requestJson<WorkbenchPrefs>(
        '/api/workbench/prefs',
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ fast_mode_default: enabled }),
        },
        'PUT /api/workbench/prefs',
        { handleError: false, clearCache: false },
      );
      deleteReadCacheKey('/api/workbench/prefs');
      return payloadJson;
    },
  };
}

export type InitialSettingsApi = ReturnType<typeof createInitialSettingsApi>;

export function createInitialSystemApi({
  transport,
  readAuthSession,
}: {
  transport: ApiTransport;
  readAuthSession: (opts?: { quiet?: boolean }) => Promise<SessionInfo>;
}) {
  const { getJson, getCachedJson, postJson } = transport;
  registerBrowserVersionCacheDropper(() => transport.deleteReadCacheKey('/api/version'));
  return {
    getVersion: (
      options?: { cache?: boolean; background?: boolean; signal?: AbortSignal },
    ): Promise<VersionInfo> => {
      const seq = beginBrowserVersionRead();
      const uncached = Boolean(options?.background || options?.cache === false);
      const request = options?.background
        ? withApiDeadline(10_000, options.signal, async (signal) => {
          const response = await apiFetch('/api/version', { signal, unanswered: 'fail' });
          // Reconnect failures belong to the update status, not repeated toasts.
          if (!response.ok) throw new ApiError('Version read unavailable', response.status, null);
          const payload = await response.json();
          if (typeof payload?.current !== 'string') throw new Error('Invalid version response');
          return payload as VersionInfo;
        })
        // Asked for anew, it is a press or a check with its own next tries.
        : getCachedJson<VersionInfo>('/api/version', 10_000, uncached ? { ...options, unanswered: 'fail' } : options);
      return request.then((payload) => {
        observeBrowserVersionRestartHint(payload, seq, { dropCache: uncached });
        return payload;
      });
    },
    remoteAccessStatus: (opts?: { unanswered?: 'fail' }): Promise<RemoteAccessStatus> =>
      getJson<RemoteAccessStatus>('/api/remote-access/status', opts),
    getAuthSession: (): Promise<SessionInfo> => readAuthSession(),
    /** `account`: the sign-in at avibe.bot that this browser came with ends as well. `goesOn`: this page can go by avibe.bot for
     *  that, and `go` says where, if it has to. */
    signOut: async (account = false, goesOn = false): Promise<{ ok: boolean; go?: string }> => {
      // Before the request, so a failed logout leaves nothing of this reader on
      // the device: no boot session for the next cold start (and no guard check
      // still in flight may record one again), and no local snapshots (a write
      // the Inbox still has scheduled must not put them back).
      blockBootSessionRecording();
      try {
        await forgetLocalSnapshots();
        let endpoint: string | undefined;
        try {
          endpoint = (await getExistingWebPushSubscription())?.endpoint;
        } catch {
          // Logout remains authoritative when Push APIs are unavailable.
        }
        return await postJson<{ ok: boolean; go?: string }>('/auth/logout', {
          ...(account ? { account } : {}),
          ...(goesOn ? { goes_on: true } : {}),
          device_id: await getWebPushDeviceId(),
          ...(endpoint ? { endpoint } : {}),
        });
      } finally {
        // Again once the request settles: anything another tab started while it
        // was out may have answered meanwhile (see settleSignOutBootSession).
        settleSignOutBootSession();
        await forgetLocalSnapshots();
      }
    },
  };
}

export type InitialSystemApi = ReturnType<typeof createInitialSystemApi>;

export function createInitialModelsApi(transport: ApiTransport) {
  const { getJson } = transport;
  return {
    getMacOSLoginSessionStatus: (): Promise<MacOSLoginSessionStatus> =>
      getJson<MacOSLoginSessionStatus>('/api/macos/login-session', { quiet: true }),
    getBackendConnection: (name: AgentBackendId): Promise<BackendConnectionState> =>
      getJson<BackendConnectionState>(`/api/backend/${encodeURIComponent(name)}/connection`),
  };
}

export type InitialModelsApi = ReturnType<typeof createInitialModelsApi>;

export function createInitialVaultApi(transport: ApiTransport) {
  const { getCachedJson } = transport;
  return {
    getVaultRequests: (
      params?: { status?: string; type?: string; limit?: number; session?: string },
      opts?: { handleError?: boolean; quiet?: boolean },
    ): Promise<{ ok: boolean; requests: VaultRequest[] }> => {
      const search = new URLSearchParams();
      if (params?.status) search.set('status', params.status);
      if (params?.type) search.set('type', params.type);
      if (params?.limit) search.set('limit', String(params.limit));
      if (params?.session) search.set('session', params.session);
      const qs = search.toString();
      return getCachedJson(qs ? `/api/vault/requests?${qs}` : '/api/vault/requests', 1500, opts);
    },
    getPendingDeviceRequests: (
      opts?: { handleError?: boolean; quiet?: boolean },
    ): Promise<{ requests: PendingDeviceRequest[] }> =>
      getCachedJson('/api/devices/requests/pending', 1500, opts),
  };
}

export type InitialVaultApi = ReturnType<typeof createInitialVaultApi>;

export function createInitialBotsAgentsApi(transport: ApiTransport) {
  const { getJson, getCachedJson, requestJson } = transport;
  return {
    listBots: async (params?: { cache?: boolean }): Promise<{
      bots: Bot[];
      limit: BotLimit | null;
      main_bot_unavailable?: MainBotUnavailableCode | null;
    }> => {
      const payload = params?.cache === false
        ? await (async () => {
          const { res, payloadJson } = await requestJson<Record<string, unknown>>(
            '/api/bots',
            { method: 'GET' },
            '/api/bots',
            { handleError: false },
          );
          if (!res.ok || payloadJson?.ok === false) {
            const parsed = payloadJson && typeof payloadJson === 'object'
              ? selectApiErrorFields(payloadJson, `Request failed: /api/bots (${res.status})`)
              : null;
            throw new ApiError(parsed?.fallback ?? `Request failed: /api/bots (${res.status})`, res.status, parsed?.code ?? null);
          }
          return payloadJson;
        })()
        : await getCachedJson<Record<string, unknown>>('/api/bots', 1500, { handleError: false });
      if (!payload || payload.ok === false || !Array.isArray(payload.bots)) {
        const parsed = payload ? selectApiErrorFields(payload, 'Request failed: /api/bots') : null;
        throw new ApiError(parsed?.fallback ?? 'Request failed: /api/bots', 0, parsed?.code ?? null);
      }
      const mainBotUnavailable = parseMainBotUnavailable(payload.main_bot_unavailable);
      return {
        bots: (payload.bots as unknown[]).map(parseBot).filter((bot): bot is Bot => bot !== null),
        limit: parseBotLimit(payload.limit),
        ...(mainBotUnavailable ? { main_bot_unavailable: mainBotUnavailable } : {}),
      };
    },
    listVibeAgents: (params?: {
      backend?: string;
      includeDisabled?: boolean;
      includeArchived?: boolean;
      cache?: boolean;
      quiet?: boolean;
    }): Promise<{ ok: boolean; agents: VibeAgentBrief[]; default_agent_name: string | null }> => {
      const search = new URLSearchParams();
      if (params?.backend) search.set('backend', params.backend);
      if (params?.includeDisabled) search.set('include_disabled', '1');
      if (params?.includeArchived) search.set('include_archived', '1');
      const qs = search.toString();
      const path = qs ? `/api/agents?${qs}` : '/api/agents';
      const opts = params?.quiet ? { quiet: true } : undefined;
      return params?.cache === false ? getJson(path, opts) : getCachedJson(path, 5_000, opts);
    },
  };
}

export type InitialBotsAgentsApi = ReturnType<typeof createInitialBotsAgentsApi>;
