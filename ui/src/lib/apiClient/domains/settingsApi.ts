import { apiFetch } from '../../apiFetch';
import { configMutationsToPayload, type ConfigMutation } from '../../configMutations';
import { parseHomePreferences, type HomePreferences, type HomePreferencesPatch } from '../../homePreferences';
import { parseNotificationPreferences, type NotificationPreferences } from '../../notificationPreferences';
import { ApiError, type ApiTransport } from '../transport';
import {
  createAgentActivityConfigMutationQueue,
  createInitialSettingsApi,
  touchesAgentActivityConfig,
} from './initialCoreApi';
import type {
  DockResponse,
  PlatformConnectedAccount,
  PlatformConnectedAccountsResponse,
  ScopeSettingsPatchRequest,
  ScopeSettingsPatchResult,
  WebPushStatus,
  WebPushStatusPayload,
  WebPushSubscribeIntent,
  WebPushSubscriptionResult,
  WebPushTestResult,
  WorkbenchPrefs,
} from '../types';

export function createSettingsApi(
  transport: ApiTransport,
  options?: { queueAgentActivity?: boolean },
) {
  const {
    getJson,
    requestJson,
    postJson,
    deleteJson,
    patchJson,
    convergeConfig,
  } = transport;

  const queueAgentActivity = options?.queueAgentActivity !== false;
  const agentActivityQueue = createAgentActivityConfigMutationQueue();

  return {
    ...createInitialSettingsApi(transport, { agentActivityQueue }),
    getPlatformCatalog: () => getJson('/api/platforms'),
    getPlatformConnectedAccounts: async (): Promise<Record<string, PlatformConnectedAccount>> => {
      const res = await apiFetch('/api/platforms/connected-accounts');
      if (!res.ok) return {};
      const data = (await res.json()) as PlatformConnectedAccountsResponse | null;
      const raw = data?.platforms;
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return {};
      const accounts: Record<string, PlatformConnectedAccount> = {};
      for (const [platform, entry] of Object.entries(raw)) {
        const account = entry?.connected_account;
        if (
          account &&
          typeof account === 'object' &&
          typeof account.platform === 'string' &&
          typeof account.verified_at === 'string'
        ) {
          accounts[platform] = {
            platform: account.platform,
            verified_at: account.verified_at,
            ...(typeof account.workspace_name === 'string'
              ? { workspace_name: account.workspace_name }
              : {}),
            ...(typeof account.workspace_id === 'string'
              ? { workspace_id: account.workspace_id }
              : {}),
            ...(typeof account.bot_name === 'string'
              ? { bot_name: account.bot_name }
              : {}),
            ...(typeof account.bot_username === 'string'
              ? { bot_username: account.bot_username }
              : {}),
            ...(typeof account.bot_id === 'string'
              ? { bot_id: account.bot_id }
              : {}),
          };
        }
      }
      return accounts;
    },
    mutateConfig: (mutations: readonly ConfigMutation[]) => {
      const save = async () => {
        const config = await postJson('/api/config', configMutationsToPayload(mutations));
        convergeConfig(config);
        return config;
      };
      if (!queueAgentActivity || !touchesAgentActivityConfig(mutations)) return save();
      return agentActivityQueue.enqueue(save);
    },
    getSettings: (platform?: string) =>
      getJson(platform ? `/api/settings?platform=${encodeURIComponent(platform)}` : '/api/settings'),
    saveSettings: (payload: unknown, platform?: string) =>
      postJson('/api/settings', platform ? { ...(payload as Record<string, unknown>), platform } : payload),
    saveThreadSettings: (platform: string, channelId: string, threadId: string, settings: unknown) =>
      postJson('/api/settings/thread', {
        platform,
        channel_id: channelId,
        thread_id: threadId,
        settings,
      }),
    patchScopeSettings: (request: ScopeSettingsPatchRequest): Promise<ScopeSettingsPatchResult> =>
      patchJson<ScopeSettingsPatchResult>('/api/settings/scope', request, {
        expectedCodes: ['settings_conflict'],
      }),
    deleteThreadSettings: (platform: string, channelId: string, threadId: string) =>
      deleteJson(
        `/api/settings/thread?platform=${encodeURIComponent(platform)}&channel_id=${encodeURIComponent(channelId)}&thread_id=${encodeURIComponent(threadId)}`,
      ),
    getUsers: (platform?: string) =>
      getJson(platform ? `/api/users?platform=${encodeURIComponent(platform)}` : '/api/users', { quiet: true }),
    saveUsers: (payload: unknown, platform?: string) =>
      postJson('/api/users', platform ? { ...(payload as Record<string, unknown>), platform } : payload),
    toggleAdmin: (userId: string, isAdmin: boolean, platform?: string) =>
      postJson(
        `/api/users/${encodeURIComponent(userId)}/admin`,
        platform ? { is_admin: isAdmin, platform } : { is_admin: isAdmin },
      ),
    removeUser: (userId: string, platform?: string) =>
      deleteJson(
        platform
          ? `/api/users/${encodeURIComponent(userId)}?platform=${encodeURIComponent(platform)}`
          : `/api/users/${encodeURIComponent(userId)}`,
      ),
    updateNotificationPreferences: async (
      changes: Partial<NotificationPreferences>,
    ): Promise<NotificationPreferences> => {
      const path = '/api/notifications/preferences';
      const { res, payloadJson } = await requestJson(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(changes),
      });
      const saved = res.ok ? parseNotificationPreferences(payloadJson) : null;
      if (!saved) throw new ApiError(`Request failed: ${path} (${res.status})`, res.status, null);
      return saved;
    },
    updateHomePreferences: async (changes: HomePreferencesPatch): Promise<HomePreferences> => {
      const path = '/api/home/preferences';
      const { res, payloadJson } = await requestJson(path, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(changes),
      });
      const saved = res.ok ? parseHomePreferences(payloadJson) : null;
      if (!saved) throw new ApiError(`Request failed: ${path} (${res.status})`, res.status, null);
      return saved;
    },
    getWebPushStatus: (payload?: WebPushStatusPayload): Promise<WebPushStatus> =>
      payload
        ? postJson<WebPushStatus>('/api/web-push/status', payload)
        : getJson<WebPushStatus>('/api/web-push/status'),
    getWebPushVapidPublicKey: (): Promise<{ ok: boolean; public_key: string }> =>
      getJson<{ ok: boolean; public_key: string }>('/api/web-push/vapid-public-key'),
    subscribeWebPush: (
      subscription: PushSubscriptionJSON,
      deviceLabel?: string,
      deviceId?: string,
      previousEndpoints?: string[],
      backgroundRotation?: boolean,
      intent?: WebPushSubscribeIntent,
    ): Promise<WebPushSubscriptionResult> =>
      postJson<WebPushSubscriptionResult>('/api/web-push/subscriptions', {
        subscription,
        device_label: deviceLabel,
        device_id: deviceId,
        previous_endpoints: previousEndpoints,
        background_rotation: backgroundRotation,
        ...(intent === 'explicit_enable' ? { explicit_enable: true } : {}),
        ...(intent === 'binding_repair' ? { binding_repair: true } : {}),
      }),
    unsubscribeWebPush: (
      endpoint: string,
      deviceId?: string,
    ): Promise<{ ok: boolean; disabled: boolean }> =>
      deleteJson<{ ok: boolean; disabled: boolean }>('/api/web-push/subscriptions', {
        endpoint,
        device_id: deviceId,
      }),
    // `no_subscription`: this device's endpoint has no row on the instance yet; the
    // notification control says what that means instead of a raw error toast.
    sendWebPushTest: (
      payload?: { title?: string; body?: string; url?: string; endpoint?: string },
    ): Promise<WebPushTestResult> =>
      postJson<WebPushTestResult>('/api/web-push/test', payload ?? {}, {
        expectedCodes: ['no_subscription'],
      }),
    pinDockShowPage: (sessionId: string): Promise<DockResponse> =>
      postJson<DockResponse>('/api/dock/pins', { session_id: sessionId }),
    unpinDockShowPage: (sessionId: string): Promise<DockResponse> =>
      deleteJson<DockResponse>(`/api/dock/pins/${encodeURIComponent(sessionId)}`),
    setDockOrder: async (order: string[], known?: string[]): Promise<DockResponse> => {
      // Suppress the global error toast: a stale-reorder rejection (the server
      // rejects an order whose ``known`` baseline no longer matches its installed
      // set) is handled by the optimistic re-sync in DockContext, not a
      // user-facing error.
      const { payloadJson } = await requestJson<DockResponse>(
        '/api/dock/order',
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(known ? { order, known } : { order }),
        },
        'PUT /api/dock/order',
        { handleError: false },
      );
      return payloadJson;
    },
    setBackgroundWorkBannerEnabled: async (enabled: boolean): Promise<WorkbenchPrefs> => {
      const { payloadJson } = await requestJson<WorkbenchPrefs>(
        '/api/workbench/prefs',
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ background_work_banner_enabled: enabled }),
        },
        'PUT /api/workbench/prefs',
      );
      return payloadJson;
    },
    getBindCodes: () => getJson('/api/bind-codes', { quiet: true }),
    createBindCode: (type: string, expiresAt?: string) =>
      postJson('/api/bind-codes', { type, expires_at: expiresAt }),
    deleteBindCode: (code: string) =>
      deleteJson(`/api/bind-codes/${encodeURIComponent(code)}`),
    getFirstBindCode: () => getJson('/api/setup/first-bind-code'),
    slackAuthTest: (botToken?: string, proxyUrl?: string) =>
      postJson('/api/slack/auth_test', { bot_token: botToken, proxy_url: proxyUrl || undefined }),
    slackChannels: (botToken?: string, browseAll?: boolean, force?: boolean, includeNotReturned?: boolean) =>
      postJson('/api/slack/channels', {
        bot_token: botToken,
        browse_all: browseAll || false,
        force: force || false,
        include_not_returned: includeNotReturned || false,
      }, { quiet: true }),
    slackManifest: (): Promise<{ ok: boolean; manifest?: string; manifest_compact?: string; error?: string }> =>
      getJson<{ ok: boolean; manifest?: string; manifest_compact?: string; error?: string }>(
        '/api/slack/manifest',
      ),
    discordAuthTest: (botToken?: string, proxyUrl?: string) =>
      postJson('/api/discord/auth_test', { bot_token: botToken, proxy_url: proxyUrl || undefined }),
    discordGuilds: (botToken?: string) =>
      postJson('/api/discord/guilds', { bot_token: botToken }),
    discordChannels: (botToken: string | undefined, guildId: string, force?: boolean, includeNotReturned?: boolean) =>
      postJson('/api/discord/channels', {
        bot_token: botToken,
        guild_id: guildId,
        force: force || false,
        include_not_returned: includeNotReturned || false,
      }, { quiet: true }),
    telegramAuthTest: (botToken?: string, proxyUrl?: string) =>
      postJson('/api/telegram/auth_test', { bot_token: botToken, proxy_url: proxyUrl || undefined }),
    telegramChats: (includePrivate?: boolean, includeNotReturned?: boolean) =>
      postJson('/api/telegram/chats', {
        include_private: includePrivate || false,
        include_not_returned: includeNotReturned || false,
      }, { quiet: true }),
    larkAuthTest: (appId: string, appSecret?: string, domain?: string, proxyUrl?: string) =>
      postJson('/api/lark/auth_test', {
        app_id: appId,
        app_secret: appSecret,
        domain: domain || 'feishu',
        proxy_url: proxyUrl || undefined,
      }),
    larkChats: (
      appId: string,
      appSecret?: string,
      domain?: string,
      force?: boolean,
      includeNotReturned?: boolean,
      options?: { quiet?: boolean },
    ) =>
      postJson(
        '/api/lark/chats',
        {
          app_id: appId,
          app_secret: appSecret,
          domain: domain || 'feishu',
          force: force || false,
          include_not_returned: includeNotReturned || false,
        },
        options?.quiet ? { quiet: true } : undefined,
      ),
    deleteChannel: (platform: string, id: string, scopeType?: string) =>
      postJson('/api/channels/delete', { platform, id, scope_type: scopeType || 'channel' }),
    larkTempWsStart: (appId: string, appSecret?: string, domain?: string) =>
      postJson('/api/lark/temp_ws/start', {
        app_id: appId,
        app_secret: appSecret,
        domain: domain || 'feishu',
      }),
    larkTempWsStop: () => postJson('/api/lark/temp_ws/stop', {}),
    wechatStartLogin: () => postJson('/api/wechat/qr_login/start', {}),
    wechatPollLogin: (sessionKey: string, verifyCode?: string) =>
      postJson('/api/wechat/qr_login/poll', {
        session_key: sessionKey,
        verify_code: verifyCode || undefined,
      }),
  };
}

export type SettingsApi = ReturnType<typeof createSettingsApi>;
