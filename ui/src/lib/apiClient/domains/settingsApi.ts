import { configMutationsToPayload, type ConfigMutation } from '../../configMutations';
import { parseHomePreferences, type HomePreferences, type HomePreferencesPatch } from '../../homePreferences';
import { parseNotificationPreferences, type NotificationPreferences } from '../../notificationPreferences';
import { ApiError, CONFIG_CACHE_TTL_MS, type ApiTransport } from '../transport';
import type {
  DockResponse,
  ScopeSettingsPatchRequest,
  ScopeSettingsPatchResult,
  WebPushStatus,
  WebPushStatusPayload,
  WebPushSubscribeIntent,
  WebPushSubscriptionResult,
  WebPushTestResult,
  WorkbenchPrefs,
} from '../types';

export function createSettingsApi(transport: ApiTransport) {
  const {
    getJson,
    getCachedJson,
    requestJson,
    postJson,
    deleteJson,
    patchJson,
    deleteReadCacheKey,
    onConfigChanged,
    convergeConfig,
  } = transport;

  // Agent Activity is global across chat routes. Keep its writes ordered for the
  // provider lifetime without making unrelated runtime-backed config saves block chat.
  let agentActivityConfigMutationTail: Promise<unknown> = Promise.resolve();

  return {
    getConfig: (options?: { cache?: boolean }) => (options?.cache === false
      ? getJson('/api/config')
      : getCachedJson('/api/config', CONFIG_CACHE_TTL_MS)),
    getPlatformCatalog: () => getJson('/api/platforms'),
    mutateConfig: (mutations: readonly ConfigMutation[]) => {
      const save = async () => {
        const config = await postJson('/api/config', configMutationsToPayload(mutations));
        convergeConfig(config);
        return config;
      };
      const touchesAgentActivity = mutations.some((mutation) => (
        mutation.kind === 'set'
        && mutation.path.length <= 2
        && mutation.path.every((part, index) => part === ['ui', 'show_agent_activity'][index])
      ));
      if (!touchesAgentActivity) return save();
      const mutation = agentActivityConfigMutationTail
        .catch(() => undefined)
        .then(save);
      agentActivityConfigMutationTail = mutation;
      return mutation;
    },
    waitForAgentActivityConfigMutations: async (): Promise<void> => {
      // Include writes appended while the current tail is settling; return only
      // when the provider's Agent Activity queue is actually idle.
      while (true) {
        const pending = agentActivityConfigMutationTail;
        await pending.catch(() => undefined);
        if (pending === agentActivityConfigMutationTail) return;
      }
    },
    onConfigChanged,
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
      patchJson<ScopeSettingsPatchResult>('/api/settings/scope', request),
    deleteThreadSettings: (platform: string, channelId: string, threadId: string) =>
      deleteJson(
        `/api/settings/thread?platform=${encodeURIComponent(platform)}&channel_id=${encodeURIComponent(channelId)}&thread_id=${encodeURIComponent(threadId)}`,
      ),
    getUsers: (platform?: string) =>
      getJson(platform ? `/api/users?platform=${encodeURIComponent(platform)}` : '/api/users'),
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
    getNotificationPreferences: async (): Promise<NotificationPreferences> => {
      const path = '/api/notifications/preferences';
      const preferences = parseNotificationPreferences(await getJson(path, { handleError: false }));
      if (!preferences) throw new ApiError(`Request failed: ${path}`, 0, null);
      return preferences;
    },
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
    getHomePreferences: async (): Promise<HomePreferences> => {
      const path = '/api/home/preferences';
      const preferences = parseHomePreferences(await getJson(path, { handleError: false }));
      if (!preferences) throw new ApiError(`Request failed: ${path}`, 0, null);
      return preferences;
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
    getDock: (): Promise<DockResponse> => getJson<DockResponse>('/api/dock'),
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
    getWorkbenchPrefs: (): Promise<WorkbenchPrefs> =>
      getCachedJson<WorkbenchPrefs>('/api/workbench/prefs', 5_000),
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
    getBindCodes: () => getJson('/api/bind-codes'),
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
      }),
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
      }),
    telegramAuthTest: (botToken?: string, proxyUrl?: string) =>
      postJson('/api/telegram/auth_test', { bot_token: botToken, proxy_url: proxyUrl || undefined }),
    telegramChats: (includePrivate?: boolean, includeNotReturned?: boolean) =>
      postJson('/api/telegram/chats', {
        include_private: includePrivate || false,
        include_not_returned: includeNotReturned || false,
      }),
    larkAuthTest: (appId: string, appSecret?: string, domain?: string, proxyUrl?: string) =>
      postJson('/api/lark/auth_test', {
        app_id: appId,
        app_secret: appSecret,
        domain: domain || 'feishu',
        proxy_url: proxyUrl || undefined,
      }),
    larkChats: (appId: string, appSecret?: string, domain?: string, force?: boolean, includeNotReturned?: boolean) =>
      postJson('/api/lark/chats', {
        app_id: appId,
        app_secret: appSecret,
        domain: domain || 'feishu',
        force: force || false,
        include_not_returned: includeNotReturned || false,
      }),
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
