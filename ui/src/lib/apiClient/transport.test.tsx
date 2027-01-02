/* @vitest-environment jsdom */

import type { TFunction } from 'i18next';
import { cleanup, render, waitFor } from '@testing-library/react';
import { useEffect } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const apiFetch = vi.hoisted(() => vi.fn());
const showToast = vi.hoisted(() => vi.fn());
const currentT = vi.hoisted(() => ({
  fn: ((key: string, options?: { defaultValue?: string }) => options?.defaultValue ?? key) as TFunction,
}));

vi.mock('../apiFetch', () => ({ apiFetch }));
vi.mock('../../context/ToastContext', () => ({ useToast: () => ({ showToast }) }));
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: currentT.fn }),
}));

import {
  ApiError as ReExportedApiError,
  ApiProvider,
  INBOX_READ_CACHE_TTL_MS as REEXPORTED_INBOX_TTL,
  useApi,
} from '../../context/ApiContext';
import { createBotsAgentsApi } from './domains/botsAgentsApi';
import { createHarnessApi } from './domains/harnessApi';
import { createInitialBotsAgentsApi, createInitialVaultApi } from './domains/initialCoreApi';
import { createModelsApi } from './domains/modelsApi';
import { createProjectsApi } from './domains/projectsApi';
import { createSessionsApi } from './domains/sessionsApi';
import { createSettingsApi } from './domains/settingsApi';
import { createShowPagesApi } from './domains/showPagesApi';
import { createSystemApi } from './domains/systemApi';
import { createTopicListApi } from './domains/topicListApi';
import { createVaultApi } from './domains/vaultApi';
import { ApiError, createApiTransport, INBOX_READ_CACHE_TTL_MS } from './transport';

const jsonResponse = (body: unknown, status = 200, statusText = '') =>
  new Response(JSON.stringify(body), {
    status,
    statusText,
    headers: { 'Content-Type': 'application/json' },
  });

let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  apiFetch.mockReset();
  showToast.mockReset();
  consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
  currentT.fn = ((key: string, options?: { defaultValue?: string }) =>
    options?.defaultValue ?? key) as TFunction;
});

afterEach(() => {
  cleanup();
  consoleError.mockRestore();
});

describe('createApiTransport', () => {
  it('constructs ApiError with status, code, and error name and handles expected vs unexpected codes', async () => {
    const tRef = {
      current: ((key: string, options?: { defaultValue?: string }) =>
        key === 'errors.rate_limited' ? 'Localized rate limit' : (options?.defaultValue ?? key)) as TFunction,
    };
    const transport = createApiTransport({ showToast, tRef });

    // Expected code: rejects with ApiError, neither toasts nor logs.
    apiFetch.mockResolvedValueOnce(
      jsonResponse({ ok: false, error: { code: 'show_page_not_found', message: 'missing' } }, 404),
    );
    let caughtExpected: unknown = null;
    try {
      await transport.getJson('/api/show-pages/ses-1', { expectedCodes: ['show_page_not_found'] });
    } catch (err) {
      caughtExpected = err;
    }
    expect(caughtExpected).toBeInstanceOf(ApiError);
    expect(caughtExpected).toMatchObject({
      name: 'ApiError',
      status: 404,
      code: 'show_page_not_found',
      message: 'missing',
    });
    expect(showToast).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();

    // Unexpected code: localizes through tRef, logs once, and toasts once.
    apiFetch.mockResolvedValueOnce(
      jsonResponse({ ok: false, error: 'rate_limited', message: 'slow down' }, 429),
    );
    await expect(transport.getJson('/api/test')).rejects.toMatchObject({
      status: 429,
      code: 'rate_limited',
      message: 'Localized rate limit',
    });
    expect(showToast).toHaveBeenCalledExactlyOnceWith('Localized rate limit', 'error');
    expect(consoleError).toHaveBeenCalledTimes(1);

    // Non-JSON response falls back to statusText and code: null.
    showToast.mockClear();
    apiFetch.mockResolvedValueOnce(new Response('bad gateway', { status: 502, statusText: 'Bad Gateway' }));
    await expect(transport.getJson('/api/health')).rejects.toMatchObject({
      status: 502,
      code: null,
      message: '/api/health: Bad Gateway (502)',
    });
    expect(showToast).toHaveBeenCalledExactlyOnceWith('/api/health: Bad Gateway (502)', 'error');
  });

  it('converges archived session conflicts across subscribers without masking ApiError', async () => {
    const clearDrafts = vi.fn();
    const transport = createApiTransport({
      showToast,
      tRef: { current: currentT.fn },
    });
    transport.setClearSessionDraftCaches(clearDrafts);
    const badSubscriber = vi.fn(() => {
      throw new Error('subscriber crash');
    });
    const goodSubscriber = vi.fn();
    transport.onSessionArchived(badSubscriber);
    const unsub = transport.onSessionArchived(goodSubscriber);

    apiFetch.mockResolvedValueOnce(
      jsonResponse({ ok: false, code: 'session_archived', message: 'Archived' }, 409),
    );
    await expect(transport.postJson('/api/sessions/ses_42/messages', { text: 'hi' })).rejects.toMatchObject({
      status: 409,
      code: 'session_archived',
    });
    expect(clearDrafts).toHaveBeenCalledExactlyOnceWith('ses_42');
    expect(badSubscriber).toHaveBeenCalledExactlyOnceWith('ses_42');
    expect(goodSubscriber).toHaveBeenCalledExactlyOnceWith('ses_42');

    unsub();
    goodSubscriber.mockClear();
    transport.convergeSessionArchived('ses_99');
    expect(goodSubscriber).not.toHaveBeenCalled();
  });

  it('isolates handleError: false reads from the shared cache and invalidates cache on mutations', async () => {
    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });

    // Silent failing read must NOT poison a subsequent interactive cached read.
    apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, error: 'boom' }, 500));
    const silentBody = await transport.getCachedJson('/api/items', 5_000, { handleError: false });
    expect(silentBody).toEqual({ ok: false, error: 'boom' });
    expect(showToast).not.toHaveBeenCalled();

    // Interactive cached read hits network fresh and coalesces duplicate reads.
    apiFetch.mockResolvedValueOnce(jsonResponse({ items: [1] }));
    const [first, second] = await Promise.all([
      transport.getCachedJson('/api/items', 5_000),
      transport.getCachedJson('/api/items', 5_000),
    ]);
    expect(first).toEqual({ items: [1] });
    expect(second).toEqual({ items: [1] });
    expect(apiFetch).toHaveBeenCalledTimes(2);

    // Successful mutation clears read cache so next read fetches fresh data.
    apiFetch.mockResolvedValueOnce(jsonResponse({ ok: true }));
    await transport.postJson('/api/items', { name: 'new' });
    apiFetch.mockResolvedValueOnce(jsonResponse({ items: [1, 2] }));
    await expect(transport.getCachedJson('/api/items', 5_000)).resolves.toEqual({ items: [1, 2] });
    expect(apiFetch).toHaveBeenCalledTimes(4);
  });

  it('rejects a quiet read of the server\'s error, without a toast, so no list takes an error body for "none"', async () => {
    const tRef = { current: ((key: string) => key) as TFunction };
    const transport = createApiTransport({ showToast, tRef });
    const vault = createVaultApi(transport);
    const refused = { ok: false, error: "'utf-8' codec can't encode characters" };
    apiFetch.mockResolvedValue(jsonResponse(refused, 400));
    await expect(vault.listVaultSecrets({ quiet: true })).rejects.toBeInstanceOf(ApiError);
    apiFetch.mockResolvedValue(jsonResponse(refused, 400));
    await expect(vault.getVaultAudit({ limit: 50 }, { quiet: true })).rejects.toBeInstanceOf(ApiError);
    expect(showToast).not.toHaveBeenCalled();
    // A caller that wants the toast asks for itself and is told.
    apiFetch.mockResolvedValue(jsonResponse(refused, 400));
    await expect(vault.listVaultSecrets()).rejects.toBeInstanceOf(ApiError);
    expect(showToast).toHaveBeenCalledTimes(1);
  });

  it('rejects quiet reads of pending requests, inbox, message versions, and chat find on 400 without a toast', async () => {
    const tRef = { current: ((key: string) => key) as TFunction };
    const transport = createApiTransport({ showToast, tRef });
    const initialVault = createInitialVaultApi(transport);
    const sessions = createSessionsApi({ transport, emitLocalSessionActivity: () => {} }).api;
    const refused = { ok: false, error: 'bad request' };

    apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
    await expect(initialVault.getVaultRequests({ status: 'pending' }, { quiet: true })).rejects.toMatchObject({
      name: 'ApiError',
      status: 400,
    });
    apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
    await expect(initialVault.getPendingDeviceRequests({ quiet: true })).rejects.toMatchObject({
      name: 'ApiError',
      status: 400,
    });
    apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
    await expect(sessions.listInbox({ platform: 'avibe', limit: 1, cache: false, quiet: true })).rejects.toMatchObject({
      name: 'ApiError',
      status: 400,
    });
    apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
    await expect(sessions.getMessageVersions('ses_1', 'm1')).rejects.toMatchObject({
      name: 'ApiError',
      status: 400,
    });
    apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
    await expect(sessions.findSessionMessages('ses_1', 'hello')).rejects.toMatchObject({
      name: 'ApiError',
      status: 400,
    });
    expect(showToast).not.toHaveBeenCalled();
  });

  it('rejects quiet reads of pages, MCP servers, Show Pages, and skills registry search on 400 without a toast', async () => {
    const tRef = { current: ((key: string) => key) as TFunction };
    const transport = createApiTransport({ showToast, tRef });
    const botsAgents = createBotsAgentsApi(transport);
    const initialBotsAgents = createInitialBotsAgentsApi(transport);
    const harness = createHarnessApi(transport);
    const models = createModelsApi(transport);
    const projects = createProjectsApi(transport);
    const settings = createSettingsApi(transport);
    const showPages = createShowPagesApi(transport);
    const system = createSystemApi({ transport, readAuthSession: async () => null });
    const refused = { ok: false, error: 'bad request' };

    const calls = [
      () => botsAgents.listMcpServers(null),
      () => botsAgents.listMcpServers('proj_a'),
      () => botsAgents.findSkills('git'),
      () => botsAgents.listSkills({ scope: 'global', quiet: true }),
      () => initialBotsAgents.listVibeAgents({ includeDisabled: true, cache: false, quiet: true }),
      () => harness.getHarnessBootstrap({ tab: 'runs', quiet: true }),
      () => harness.getHarnessRun('run_1', { quiet: true }),
      () => models.getOpencodeProviders({ quiet: true }),
      () => projects.listProjects(false, { quiet: true }),
      () => settings.getUsers('slack'),
      () => settings.getBindCodes(),
      () => settings.slackChannels('tok'),
      () => settings.discordChannels('tok', 'g1'),
      () => settings.telegramChats(),
      () => settings.larkChats('app', 'sec', undefined, false, false, { quiet: true }),
      () => showPages.getShowPages(),
      () => system.getLogs(100, 'all'),
      () => system.doctor({ deep: false, quiet: true }),
    ];
    for (const call of calls) {
      apiFetch.mockResolvedValueOnce(jsonResponse(refused, 400));
      await expect(call()).rejects.toMatchObject({ name: 'ApiError', status: 400 });
    }
    expect(showToast).not.toHaveBeenCalled();
  });

  it('rejects non-2xx silently in readHarnessDefinitionJson when handleError is false', async () => {
    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });
    apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, code: 'db_busy', message: 'busy' }, 503));

    await expect(
      transport.readHarnessDefinitionJson('/api/harness/tasks/t1', { handleError: false }),
    ).rejects.toMatchObject({
      status: 503,
      code: 'db_busy',
      message: 'busy',
    });
    expect(showToast).not.toHaveBeenCalled();
    expect(consoleError).not.toHaveBeenCalled();
  });

  it('clears session read cache strictly according to the requested scope', async () => {
    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });
    apiFetch.mockImplementation(async (path: string) => jsonResponse({ path }));

    await transport.getCachedJson('/api/sessions/ses_1', 60_000);
    await transport.getCachedJson('/api/sessions/ses_1/queue', 60_000);
    await transport.getCachedJson('/api/sessions', 60_000);
    await transport.getCachedJson('/api/inbox', 60_000);
    expect(apiFetch).toHaveBeenCalledTimes(4);

    // 'session' clears only /api/sessions/ses_1*
    transport.clearSessionReadCache('ses_1', 'session');
    await transport.getCachedJson('/api/sessions/ses_1', 60_000);
    await transport.getCachedJson('/api/sessions', 60_000);
    await transport.getCachedJson('/api/inbox', 60_000);
    expect(apiFetch).toHaveBeenCalledTimes(5);

    // 'session-and-projects' clears /api/sessions* but leaves /api/inbox
    transport.clearSessionReadCache('ses_1', 'session-and-projects');
    await transport.getCachedJson('/api/sessions', 60_000);
    await transport.getCachedJson('/api/inbox', 60_000);
    expect(apiFetch).toHaveBeenCalledTimes(6);

    // 'all' clears /api/inbox too
    transport.clearSessionReadCache('ses_1', 'all');
    await transport.getCachedJson('/api/inbox', 60_000);
    expect(apiFetch).toHaveBeenCalledTimes(7);
  });
});

const EXPECTED_API_CONTEXT_METHODS: readonly string[] = [
  'addMcp',
  'addSkill',
  'answerEndTopic',
  'antigravityModels',
  'applyShowAccess',
  'approveMcp',
  'approveVaultDeleteRequest',
  'archiveProject',
  'archiveSession',
  'authorizeAvault',
  'authorizeVaultPasskeyChange',
  'beginVaultPasskeyChange',
  'browseDirectory',
  'browseFavorites',
  'browseMkdir',
  'cacheSessionDraft',
  'cancelOAuthWeb',
  'cancelSession',
  'cancelStorageSlimOnline',
  'cancelVaultPasskeyChange',
  'cancelVaultStandardUpgrade',
  'checkSkills',
  'claudeAgents',
  'claudeModels',
  'cleanupVaultStandardUpgradeWal',
  'codexAgents',
  'codexModels',
  'commitVaultPasskeyChange',
  'commitVaultStandardUpgrade',
  'completeMcpLogin',
  'completeVaultSetup',
  'completeVaultSigningPolicyDowngrade',
  'completeVaultStandardReveal',
  'configureMcp',
  'connectVaultSource',
  'connectWorkbenchEvents',
  'convergeSessionArchived',
  'createBindCode',
  'createBot',
  'createCustomAssistant',
  'createProject',
  'createSession',
  'createVaultAgentBindingsBatch',
  'createVaultAuthzWebAuthnOptions',
  'createVaultGrant',
  'createVaultRevealContext',
  'createVaultSecret',
  'createVaultSigningPolicyChallenge',
  'createVaultSourceChallenge',
  'createVaultStandardRevealChallenge',
  'createVaultStandardUpgradeChallenge',
  'createVibeAgent',
  'deleteBindCode',
  'deleteChannel',
  'deleteHarnessTask',
  'deleteHarnessWatch',
  'deleteOpencodeCustomProvider',
  'deleteOpencodeProviderAuth',
  'deleteOpencodeProviderModel',
  'deleteThreadSettings',
  'deleteVaultSecret',
  'deleteVaultSecretField',
  'denyVaultRequest',
  'deriveSigningAddresses',
  'detectCli',
  'discardEmptySession',
  'disconnectVaultSource',
  'discordAuthTest',
  'discordChannels',
  'discordGuilds',
  'discoverMcp',
  'doUpgrade',
  'doctor',
  'enableVaultHdAccount',
  'endRunningAgent',
  'engineOperationRequest',
  'ensureDesktopMiniSession',
  'ensureShowPage',
  'findSessionMessages',
  'findSkills',
  'forkSession',
  'fulfillVaultAccessRequest',
  'generateVaultTotpCode',
  'getAgentsGraph',
  'getAntigravityAuth',
  'getArchivePreview',
  'getAuthSession',
  'getAvaultAuthorization',
  'getBackendConnection',
  'getBackendRuntime',
  'getBindCodes',
  'getBotCard',
  'getBotRemovalCounts',
  'getCachedSessionDraft',
  'getClaudeAuth',
  'getCodexAuth',
  'getConfig',
  'getDock',
  'getFirstBindCode',
  'getGlobalPrompts',
  'getHarnessBootstrap',
  'getHarnessCounts',
  'getHarnessRun',
  'getHarnessTask',
  'getHarnessWaitsCounts',
  'getHarnessWatch',
  'getHomePreferences',
  'getKeeps',
  'getLogs',
  'getMacOSLoginSessionStatus',
  'getMainSession',
  'getMcpServer',
  'getMessageVersions',
  'getModelBots',
  'getNotificationPreferences',
  'getOAuthWebStatus',
  'getOpencodeProviders',
  'getPendingDeviceRequests',
  'getPlatformCatalog',
  'getPlatformConnectedAccounts',
  'getProjectAgentsMd',
  'getRunningAgents',
  'getSession',
  'getSessionActivity',
  'getSessionActivityGroup',
  'getSessionBootstrap',
  'getSessionDraft',
  'getSessionResult',
  'getSettings',
  'getShowAccessSettings',
  'getShowPage',
  'getShowPageAccess',
  'getShowPages',
  'getStorageSlimStatus',
  'getSystemCredentialsHealth',
  'getTodos',
  'getTurnState',
  'getUsers',
  'getVaultAgentPubkey',
  'getVaultAudit',
  'getVaultGrants',
  'getVaultHdReconciliation',
  'getVaultProvisionRequest',
  'getVaultProvisionRequestById',
  'getVaultPubkey',
  'getVaultRequest',
  'getVaultRequests',
  'getVaultSandboxRootMetadata',
  'getVaultSettings',
  'getVaultVmk',
  'getVersion',
  'getVibeAgent',
  'getVibeAgentOnboarding',
  'getWebPushStatus',
  'getWebPushVapidPublicKey',
  'getWorkbenchPrefs',
  'getWorkbenchProjectsBootstrap',
  'importVibeAgents',
  'installAgent',
  'installDependency',
  'larkAuthTest',
  'larkChats',
  'larkTempWsStart',
  'larkTempWsStop',
  'listArchivedChats',
  'listBots',
  'listCustomAssistants',
  'listDependencies',
  'listHarnessRuns',
  'listHarnessTasks',
  'listHarnessWaits',
  'listHarnessWatches',
  'listInbox',
  'listMcpServers',
  'listProjects',
  'listSessionMessages',
  'listSessionQueue',
  'listSessions',
  'listSkills',
  'listVaultSecrets',
  'listVibeAgents',
  'markSessionRead',
  'markSessionUnread',
  'moveSession',
  'mutateConfig',
  'onConfigChanged',
  'onSessionArchived',
  'onboardVibeAgents',
  'openVaultSourceItem',
  'opencodeOptions',
  'opencodePermissionStatus',
  'opencodeSetupPermission',
  'patchScopeSettings',
  'pinDockShowPage',
  'pinVaultPubkey',
  'prepareVaultBitcoinAddressTypes',
  'previewSkillSource',
  'probeShowPageAccess',
  'promoteChatToBot',
  'putMessageKeep',
  'putMessageTodo',
  'reactToMessage',
  'readModelHubAgentCatalogForModelPicker',
  'readOpencodeOptionsForModelPicker',
  'readPartnerTopicsPage',
  'readTopicList',
  'readTopicPage',
  'readTopicRow',
  'reboxVaultStandardUpgrade',
  'reconcileSessionDraftAfterSend',
  'recordVaultPasskeyDrifted',
  'recordVaultPasskeyVerified',
  'recoverSessionDraftAfterRejectedSend',
  'refreshMcp',
  'registerVaultAuthzWebAuthnFactor',
  'remoteAccessStatus',
  'removeBackendApiKey',
  'removeBackendAuth',
  'removeBot',
  'removeClaudeOAuthCredentials',
  'removeCustomAssistant',
  'removeMcp',
  'removeQueuedMessage',
  'removeSkill',
  'removeUser',
  'removeVibeAgent',
  'reorderProjects',
  'requestDesktopUpdate',
  'requestProgramUpdate',
  'requestUpdateControl',
  'resetVaultPasskey',
  'restartBackend',
  'restoreSession',
  'revokeVaultGrant',
  'revokeVaultPasskeyChange',
  'runHarnessTaskNow',
  'saveAntigravityAuth',
  'saveClaudeAuth',
  'saveCodexAuth',
  'saveGlobalPrompts',
  'saveOpencodeCustomProvider',
  'saveOpencodeProviderModel',
  'saveProjectAgentsMd',
  'saveSettings',
  'saveThreadSettings',
  'saveUsers',
  'saveVaultSettings',
  'searchMessages',
  'searchTopicList',
  'sendQueuedNow',
  'sendSessionMessage',
  'sendWebPushTest',
  'setBackgroundWorkBannerEnabled',
  'setBot',
  'setDefaultVibeAgent',
  'setDockOrder',
  'setEngineAutoUpdate',
  'setFastModeDefault',
  'setHarnessTaskEnabled',
  'setHarnessWatchEnabled',
  'setOpencodeDefaultProvider',
  'setOpencodeProviderAuth',
  'setSessionDraft',
  'setSessionVisibility',
  'setShowPageAvailability',
  'signOut',
  'signVaultDigest',
  'slackAuthTest',
  'slackChannels',
  'slackManifest',
  'stageVaultPasskeyChange',
  'stageVaultStandardUpgrade',
  'startOAuthWeb',
  'startOAuthWebForOpencodeProvider',
  'startStorageSlimCompact',
  'startStorageSlimOnline',
  'submitOAuthWebCode',
  'subscribeWebPush',
  'suggestBotHandle',
  'syncVaultSources',
  'telegramAuthTest',
  'telegramChats',
  'testBackendAuth',
  'testOpencodeProvider',
  'toggleAdmin',
  'trialCustomAssistant',
  'unpinDockShowPage',
  'unsubscribeWebPush',
  'updateBot',
  'updateCustomAssistant',
  'updateHomePreferences',
  'updateNotificationPreferences',
  'updateProject',
  'updateSession',
  'updateSkill',
  'updateVaultHdAccount',
  'updateVaultSecret',
  'updateVaultSecretField',
  'updateVaultSecretFields',
  'updateVibeAgent',
  'uploadBotAvatar',
  'uploadShowPageIcon',
  'uploadSkillZip',
  'waitForAgentActivityConfigMutations',
  'wechatPollLogin',
  'wechatStartLogin',
];

describe('ApiContext facade parity and identity stability', () => {
  it('re-exports transport primitives and assembles all domain factories with zero key collisions', async () => {
    expect(ReExportedApiError).toBe(ApiError);
    expect(REEXPORTED_INBOX_TTL).toBe(1500);
    expect(INBOX_READ_CACHE_TTL_MS).toBe(1500);

    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });
    const domains = [
      createSettingsApi(transport),
      createSystemApi({ transport, readAuthSession: vi.fn() }),
      createShowPagesApi(transport),
      createModelsApi(transport),
      createProjectsApi(transport),
      createSessionsApi({ transport, emitLocalSessionActivity: vi.fn() }).api,
      createBotsAgentsApi(transport),
      createVaultApi(transport),
      createHarnessApi(transport),
      createTopicListApi(transport),
    ];

    const seen = new Set<string>(['connectWorkbenchEvents']);
    const duplicates: string[] = [];
    for (const domain of domains) {
      for (const key of Object.keys(domain)) {
        if (seen.has(key)) duplicates.push(key);
        seen.add(key);
      }
    }
    expect(duplicates).toEqual([]);

    const observed: Array<ReturnType<typeof useApi>> = [];
    const Probe = () => {
      const api = useApi();
      useEffect(() => {
        observed.push(api);
      }, [api]);
      return null;
    };

    const { rerender } = render(<ApiProvider><Probe /></ApiProvider>);
    await waitFor(() => expect(observed.length).toBe(1));
    expect(Object.keys(observed[0]).sort()).toEqual([...EXPECTED_API_CONTEXT_METHODS]);

    // Simulate a language switch replacing `t`: ApiProvider context value identity MUST stay stable.
    currentT.fn = ((key: string) => `zh:${key}`) as TFunction;
    rerender(<ApiProvider><Probe /></ApiProvider>);
    expect(observed.length).toBe(1);
  });

  it('parses /api/platforms/connected-accounts defensively and degrades silently on non-OK responses', async () => {
    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });
    const settingsApi = createSettingsApi(transport);

    apiFetch.mockResolvedValueOnce(
      jsonResponse({
        platforms: {
          slack: {
            connected_account: {
              platform: 'slack',
              workspace_name: 'Acme Labs',
              workspace_id: 'T1',
              bot_name: 'Avibe',
              bot_id: 'B1',
              verified_at: '2026-12-18T07:43:00+00:00',
            },
          },
          broken: { connected_account: { platform: 'broken' } },
          empty: {},
        },
      }),
    );

    await expect(settingsApi.getPlatformConnectedAccounts()).resolves.toEqual({
      slack: {
        platform: 'slack',
        workspace_name: 'Acme Labs',
        workspace_id: 'T1',
        bot_name: 'Avibe',
        bot_id: 'B1',
        verified_at: '2026-12-18T07:43:00+00:00',
      },
    });
    expect(apiFetch).toHaveBeenCalledWith('/api/platforms/connected-accounts');

    apiFetch.mockResolvedValueOnce(jsonResponse({ ok: false, error: 'forbidden' }, 403));
    await expect(settingsApi.getPlatformConnectedAccounts()).resolves.toEqual({});
    expect(showToast).not.toHaveBeenCalled();
  });

  it('localizes HTTP 423 silent-folder browse errors through fileBrowserErrorMessage with on_macos hint', async () => {
    const tFn = ((key: string, opts?: { defaultValue?: string }) => {
      const table: Record<string, string> = {
        'apps.fileBrowser.errors.folder_silent': '现在读不到这个文件夹。',
        'apps.fileBrowser.errors.outcome_unknown': '不确定有没有成功：这个文件夹没有回应了。先刷新看看，再决定要不要重做。',
        'apps.fileBrowser.errors.on_macos_hint': '请到 Mac 屏幕上看看，是不是有系统提问没回答。',
      };
      return table[key] ?? opts?.defaultValue ?? key;
    }) as TFunction;
    const transport = createApiTransport({ showToast, tRef: { current: tFn } });
    const systemApi = createSystemApi({ transport, readAuthSession: vi.fn() });

    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        { ok: false, error: { code: 'folder_silent', message: "Avibe can't read this folder right now.", on_macos: true } },
        423,
      ),
    );
    await expect(systemApi.browseDirectory('/Users/demo/Documents')).rejects.toMatchObject({
      status: 423,
      code: 'folder_silent',
      message: '现在读不到这个文件夹。请到 Mac 屏幕上看看，是不是有系统提问没回答。',
    });

    apiFetch.mockResolvedValueOnce(
      jsonResponse(
        { ok: false, error: { code: 'outcome_unknown', message: "It isn't certain whether this went through." } },
        423,
      ),
    );
    await expect(systemApi.browseMkdir('/Users/demo/Documents/sub')).rejects.toMatchObject({
      status: 423,
      code: 'outcome_unknown',
      message: '不确定有没有成功：这个文件夹没有回应了。先刷新看看，再决定要不要重做。',
    });
  });

  it('keeps getTurnState silent on 504, non-ok errors, and lost connections regardless of options', async () => {
    const transport = createApiTransport({ showToast, tRef: { current: currentT.fn } });
    const { api: sessionsApi } = createSessionsApi({
      transport,
      emitLocalSessionActivity: vi.fn(),
    });

    apiFetch.mockResolvedValueOnce(jsonResponse({ error: 'gateway timeout' }, 504));
    await expect(sessionsApi.getTurnState('ses_1')).resolves.toMatchObject({
      in_flight: null,
      foreground: 'unknown',
      connection: 'unknown',
    });

    apiFetch.mockResolvedValueOnce(jsonResponse({ error: 'controller busy' }, 503));
    await expect(sessionsApi.getTurnState('ses_1', { handleError: true })).rejects.toBeInstanceOf(ApiError);

    apiFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    await expect(sessionsApi.getTurnState('ses_1')).rejects.toThrow('Failed to fetch');

    expect(showToast).not.toHaveBeenCalled();

    apiFetch.mockResolvedValueOnce(jsonResponse({
      in_flight: false,
      foreground: 'idle',
      native_turn_started: false,
      pending_input_count: 0,
      background_activities: [],
      pending_activity_output_count: 0,
      connection: 'connected',
    }));
    await expect(sessionsApi.getTurnState('ses_1')).resolves.toMatchObject({
      in_flight: false,
      foreground: 'idle',
    });
    expect(showToast).not.toHaveBeenCalled();
  });
});
