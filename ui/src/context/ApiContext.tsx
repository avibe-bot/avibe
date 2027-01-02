import React, { useContext, useEffect, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import type { BotsAgentsApi } from '../lib/apiClient/domains/botsAgentsApi';
import type { HarnessApi } from '../lib/apiClient/domains/harnessApi';
import {
  createAgentActivityConfigMutationQueue,
  createInitialBotsAgentsApi,
  createInitialModelsApi,
  createInitialSettingsApi,
  createInitialSystemApi,
  createInitialVaultApi,
  touchesAgentActivityConfig,
  type InitialBotsAgentsApi,
  type InitialModelsApi,
  type InitialSettingsApi,
  type InitialSystemApi,
  type InitialVaultApi,
} from '../lib/apiClient/domains/initialCoreApi';
import type { ModelsApi } from '../lib/apiClient/domains/modelsApi';
import { createProjectsApi, type ProjectsApi } from '../lib/apiClient/domains/projectsApi';
import { createSessionsApi, type SessionsApi } from '../lib/apiClient/domains/sessionsApi';
import type { SettingsApi } from '../lib/apiClient/domains/settingsApi';
import type { ShowPagesApi } from '../lib/apiClient/domains/showPagesApi';
import type { SystemApi } from '../lib/apiClient/domains/systemApi';
import { createTopicListApi, type TopicListApi } from '../lib/apiClient/domains/topicListApi';
import type { VaultApi } from '../lib/apiClient/domains/vaultApi';
import { createLazyApiDomain, type LazyApiDomainOptions } from '../lib/apiClient/lazyDomain';
import { createApiTransport, type ApiTransport } from '../lib/apiClient/transport';
import type { WorkbenchEventHandlers } from '../lib/apiClient/types';
import { createWorkbenchEventsController } from '../lib/apiClient/workbenchEvents';
import { isChunkLoadError } from '../lib/chunkLoadError';
import { reportNativePageReloadReason } from '../lib/native';
import { useLatestRef } from '../lib/useLatestRef';
import { ApiContext } from './apiContextInstance';
import { useToast } from './ToastContext';

const API_CHUNK_LOAD_TOAST_KEY = 'api-chunk-load';
const API_CHUNK_LOAD_TOAST_DEDUPE_MS = 4000;

function createLazyDomainErrorOptions(
  showToast: ReturnType<typeof useToast>['showToast'],
  tRef: ApiTransport['tRef'],
): LazyApiDomainOptions {
  let lastChunkLoadToastAt = Number.NEGATIVE_INFINITY;
  return {
    onLoadError: (error: unknown): unknown => {
      if (!isChunkLoadError(error)) return undefined;
      console.error('[API] Failed to load API module chunk', error);
      const message = tRef.current('errorBoundary.chunkLoadBody');
      const now = Date.now();
      if (now - lastChunkLoadToastAt >= API_CHUNK_LOAD_TOAST_DEDUPE_MS) {
        lastChunkLoadToastAt = now;
        showToast(
          message,
          'error',
          {
            label: tRef.current('errorBoundary.reload'),
            onClick: () => {
              reportNativePageReloadReason('error_reload');
              window.location.reload();
            },
          },
          { replaceKey: API_CHUNK_LOAD_TOAST_KEY },
        );
      }
      return new Error(message, { cause: error });
    },
  };
}

export { ApiError, INBOX_READ_CACHE_TTL_MS } from '../lib/apiClient/transport';
export type * from '../lib/apiClient/types';

export type ApiContextType =
  & SettingsApi
  & SystemApi
  & ShowPagesApi
  & ModelsApi
  & ProjectsApi
  & SessionsApi
  & TopicListApi
  & BotsAgentsApi
  & VaultApi
  & HarnessApi
  & {
    connectWorkbenchEvents: (handlers: WorkbenchEventHandlers) => () => void;
  };

const SETTINGS_DEFERRED_METHODS: Record<keyof Omit<SettingsApi, keyof InitialSettingsApi>, true> = {
  getPlatformCatalog: true,
  getPlatformConnectedAccounts: true,
  mutateConfig: true,
  getSettings: true,
  saveSettings: true,
  saveThreadSettings: true,
  patchScopeSettings: true,
  deleteThreadSettings: true,
  getUsers: true,
  saveUsers: true,
  toggleAdmin: true,
  removeUser: true,
  updateNotificationPreferences: true,
  updateHomePreferences: true,
  getWebPushStatus: true,
  getWebPushVapidPublicKey: true,
  subscribeWebPush: true,
  unsubscribeWebPush: true,
  sendWebPushTest: true,
  pinDockShowPage: true,
  unpinDockShowPage: true,
  setDockOrder: true,
  setBackgroundWorkBannerEnabled: true,
  getBindCodes: true,
  createBindCode: true,
  deleteBindCode: true,
  getFirstBindCode: true,
  slackAuthTest: true,
  slackChannels: true,
  slackManifest: true,
  discordAuthTest: true,
  discordGuilds: true,
  discordChannels: true,
  telegramAuthTest: true,
  telegramChats: true,
  larkAuthTest: true,
  larkChats: true,
  deleteChannel: true,
  larkTempWsStart: true,
  larkTempWsStop: true,
  wechatStartLogin: true,
  wechatPollLogin: true,
};

const SYSTEM_DEFERRED_METHODS: Record<keyof Omit<SystemApi, keyof InitialSystemApi>, true> = {
  doctor: true,
  getStorageSlimStatus: true,
  startStorageSlimOnline: true,
  cancelStorageSlimOnline: true,
  startStorageSlimCompact: true,
  getLogs: true,
  requestDesktopUpdate: true,
  doUpgrade: true,
  requestUpdateControl: true,
  requestProgramUpdate: true,
  browseDirectory: true,
  browseFavorites: true,
  browseMkdir: true,
};

const SHOW_PAGES_DEFERRED_METHODS: Record<keyof ShowPagesApi, true> = {
  getShowPages: true,
  getShowPageAccess: true,
  probeShowPageAccess: true,
  getShowAccessSettings: true,
  applyShowAccess: true,
  setShowPageAvailability: true,
  getShowPage: true,
  ensureShowPage: true,
  uploadShowPageIcon: true,
};

const MODELS_DEFERRED_METHODS: Record<keyof Omit<ModelsApi, keyof InitialModelsApi>, true> = {
  detectCli: true,
  installAgent: true,
  listDependencies: true,
  installDependency: true,
  engineOperationRequest: true,
  setEngineAutoUpdate: true,
  getBackendRuntime: true,
  restartBackend: true,
  getCodexAuth: true,
  saveCodexAuth: true,
  getClaudeAuth: true,
  saveClaudeAuth: true,
  getAntigravityAuth: true,
  saveAntigravityAuth: true,
  startOAuthWeb: true,
  startOAuthWebForOpencodeProvider: true,
  getOAuthWebStatus: true,
  submitOAuthWebCode: true,
  cancelOAuthWeb: true,
  removeBackendAuth: true,
  removeClaudeOAuthCredentials: true,
  removeBackendApiKey: true,
  testBackendAuth: true,
  testOpencodeProvider: true,
  getOpencodeProviders: true,
  readOpencodeOptionsForModelPicker: true,
  saveOpencodeCustomProvider: true,
  deleteOpencodeCustomProvider: true,
  setOpencodeProviderAuth: true,
  deleteOpencodeProviderAuth: true,
  setOpencodeDefaultProvider: true,
  saveOpencodeProviderModel: true,
  deleteOpencodeProviderModel: true,
  opencodeOptions: true,
  opencodeSetupPermission: true,
  opencodePermissionStatus: true,
  claudeAgents: true,
  claudeModels: true,
  codexAgents: true,
  codexModels: true,
  antigravityModels: true,
  readModelHubAgentCatalogForModelPicker: true,
  getModelBots: true,
};

const BOTS_AGENTS_DEFERRED_METHODS: Record<keyof Omit<BotsAgentsApi, keyof InitialBotsAgentsApi>, true> = {
  getBotCard: true,
  createBot: true,
  setBot: true,
  promoteChatToBot: true,
  updateBot: true,
  getBotRemovalCounts: true,
  removeBot: true,
  uploadBotAvatar: true,
  suggestBotHandle: true,
  getVibeAgentOnboarding: true,
  onboardVibeAgents: true,
  getVibeAgent: true,
  createVibeAgent: true,
  updateVibeAgent: true,
  setDefaultVibeAgent: true,
  removeVibeAgent: true,
  importVibeAgents: true,
  listCustomAssistants: true,
  trialCustomAssistant: true,
  createCustomAssistant: true,
  updateCustomAssistant: true,
  removeCustomAssistant: true,
  listSkills: true,
  listMcpServers: true,
  addMcp: true,
  discoverMcp: true,
  refreshMcp: true,
  removeMcp: true,
  approveMcp: true,
  configureMcp: true,
  completeMcpLogin: true,
  getMcpServer: true,
  previewSkillSource: true,
  addSkill: true,
  removeSkill: true,
  findSkills: true,
  uploadSkillZip: true,
  checkSkills: true,
  updateSkill: true,
  getAgentsGraph: true,
  getRunningAgents: true,
  endRunningAgent: true,
};

const VAULT_DEFERRED_METHODS: Record<keyof Omit<VaultApi, keyof InitialVaultApi>, true> = {
  getVaultVmk: true,
  listVaultSecrets: true,
  createVaultSourceChallenge: true,
  connectVaultSource: true,
  disconnectVaultSource: true,
  syncVaultSources: true,
  openVaultSourceItem: true,
  getVaultPubkey: true,
  getVaultAgentPubkey: true,
  getAvaultAuthorization: true,
  authorizeAvault: true,
  getSystemCredentialsHealth: true,
  getVaultSandboxRootMetadata: true,
  createVaultAgentBindingsBatch: true,
  getVaultSettings: true,
  saveVaultSettings: true,
  resetVaultPasskey: true,
  beginVaultPasskeyChange: true,
  authorizeVaultPasskeyChange: true,
  stageVaultPasskeyChange: true,
  commitVaultPasskeyChange: true,
  revokeVaultPasskeyChange: true,
  cancelVaultPasskeyChange: true,
  recordVaultPasskeyVerified: true,
  recordVaultPasskeyDrifted: true,
  createVaultRevealContext: true,
  generateVaultTotpCode: true,
  deriveSigningAddresses: true,
  createVaultAuthzWebAuthnOptions: true,
  registerVaultAuthzWebAuthnFactor: true,
  createVaultSecret: true,
  getVaultHdReconciliation: true,
  updateVaultSecret: true,
  enableVaultHdAccount: true,
  updateVaultHdAccount: true,
  createVaultSigningPolicyChallenge: true,
  completeVaultSigningPolicyDowngrade: true,
  createVaultStandardRevealChallenge: true,
  completeVaultStandardReveal: true,
  createVaultStandardUpgradeChallenge: true,
  reboxVaultStandardUpgrade: true,
  stageVaultStandardUpgrade: true,
  cancelVaultStandardUpgrade: true,
  commitVaultStandardUpgrade: true,
  cleanupVaultStandardUpgradeWal: true,
  prepareVaultBitcoinAddressTypes: true,
  completeVaultSetup: true,
  updateVaultSecretField: true,
  updateVaultSecretFields: true,
  deleteVaultSecretField: true,
  deleteVaultSecret: true,
  getVaultProvisionRequest: true,
  getVaultProvisionRequestById: true,
  getVaultRequest: true,
  denyVaultRequest: true,
  approveVaultDeleteRequest: true,
  fulfillVaultAccessRequest: true,
  getVaultGrants: true,
  createVaultGrant: true,
  revokeVaultGrant: true,
  signVaultDigest: true,
  pinVaultPubkey: true,
  getVaultAudit: true,
};

const HARNESS_DEFERRED_METHODS: Record<keyof HarnessApi, true> = {
  getHarnessCounts: true,
  getHarnessWaitsCounts: true,
  getHarnessBootstrap: true,
  listHarnessTasks: true,
  getHarnessTask: true,
  setHarnessTaskEnabled: true,
  deleteHarnessTask: true,
  listHarnessWatches: true,
  getHarnessWatch: true,
  setHarnessWatchEnabled: true,
  deleteHarnessWatch: true,
  listHarnessRuns: true,
  getHarnessRun: true,
  listHarnessWaits: true,
  runHarnessTaskNow: true,
};

export const useApi = () => {
  const context = useContext(ApiContext);
  if (!context) {
    throw new Error('useApi must be used within ApiProvider');
  }
  return context;
};

export const ApiProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const { showToast } = useToast();
  // Read through a ref, never a memo dependency: `t` is replaced on every language
  // change, and a value memoized on it handed every `useApi()` consumer a new
  // identity and re-ran their effects (AuthGuard's setup check unmounted the
  // wizard back to its first screen). Messages are localized when produced.
  const { t } = useTranslation();
  const tRef = useLatestRef(t);

  // ``useMemo`` is load-bearing here, not a perf tweak. Without it,
  // ``ApiProvider`` produces a fresh ``value`` object on every render
  // — including the renders triggered by ToastProvider's state
  // updates above us in the tree. Each new ``value`` flips the
  // identity of ``api`` for every ``useApi()`` consumer, so any
  // ``useEffect(..., [api])`` re-runs on every toast.
  //
  // ``showToast`` is stable (``useCallback`` in ToastContext) and
  // ``t`` is read through ``tRef``, so neither invalidates the value: a
  // language switch keeps ``api`` as it is.
  const runtime = useMemo(() => {
    const transport = createApiTransport({ showToast, tRef });
    let emitLocalSessionActivity: Parameters<typeof createSessionsApi>[0]['emitLocalSessionActivity'] = () => {};
    const sessions = createSessionsApi({
      transport,
      emitLocalSessionActivity: (data) => emitLocalSessionActivity(data),
    });
    transport.setClearSessionDraftCaches(sessions.clearSessionDraftCaches);

    const workbenchEvents = createWorkbenchEventsController({
      transport,
      clearSessionDraftCaches: sessions.clearSessionDraftCaches,
      syncSessionDrafts: sessions.syncSessionDrafts,
    });
    emitLocalSessionActivity = workbenchEvents.emitLocalSessionActivity;

    const lazyDomainOptions = createLazyDomainErrorOptions(showToast, transport.tRef);

    const agentActivityQueue = createAgentActivityConfigMutationQueue();
    const lazySettings = createLazyApiDomain<Omit<SettingsApi, keyof InitialSettingsApi>>(
      () => import('../lib/apiClient/domains/settingsApi').then((m) =>
        m.createSettingsApi(transport, { queueAgentActivity: false })),
      SETTINGS_DEFERRED_METHODS,
      lazyDomainOptions,
    );

    const value: ApiContextType = {
      ...lazySettings,
      ...createInitialSettingsApi(transport, { agentActivityQueue }),
      mutateConfig: (mutations) => (
        touchesAgentActivityConfig(mutations)
          ? agentActivityQueue.enqueue(() => lazySettings.mutateConfig(mutations))
          : lazySettings.mutateConfig(mutations)
      ),
      ...createLazyApiDomain<Omit<SystemApi, keyof InitialSystemApi>>(
        () => import('../lib/apiClient/domains/systemApi').then((m) =>
          m.createSystemApi({ transport, readAuthSession: workbenchEvents.readAuthSession })),
        SYSTEM_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      ...createInitialSystemApi({ transport, readAuthSession: workbenchEvents.readAuthSession }),
      ...createLazyApiDomain<ShowPagesApi>(
        () => import('../lib/apiClient/domains/showPagesApi').then((m) => m.createShowPagesApi(transport)),
        SHOW_PAGES_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      ...createLazyApiDomain<Omit<ModelsApi, keyof InitialModelsApi>>(
        () => import('../lib/apiClient/domains/modelsApi').then((m) => m.createModelsApi(transport)),
        MODELS_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      ...createInitialModelsApi(transport),
      ...createProjectsApi(transport),
      ...sessions.api,
      ...createTopicListApi(transport),
      ...createLazyApiDomain<Omit<BotsAgentsApi, keyof InitialBotsAgentsApi>>(
        () => import('../lib/apiClient/domains/botsAgentsApi').then((m) => m.createBotsAgentsApi(transport)),
        BOTS_AGENTS_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      ...createInitialBotsAgentsApi(transport),
      ...createLazyApiDomain<Omit<VaultApi, keyof InitialVaultApi>>(
        () => import('../lib/apiClient/domains/vaultApi').then((m) => m.createVaultApi(transport)),
        VAULT_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      ...createInitialVaultApi(transport),
      ...createLazyApiDomain<HarnessApi>(
        () => import('../lib/apiClient/domains/harnessApi').then((m) => m.createHarnessApi(transport)),
        HARNESS_DEFERRED_METHODS,
        lazyDomainOptions,
      ),
      connectWorkbenchEvents: workbenchEvents.connectWorkbenchEvents,
    };

    const mount = () => {
      const unmountDrafts = sessions.mountDraftSignOutLifecycle();
      const unmountEvents = workbenchEvents.mount();
      return () => {
        unmountDrafts();
        unmountEvents();
      };
    };

    return { value, mount };
  }, [showToast, tRef]);

  useEffect(() => runtime.mount(), [runtime]);

  return <ApiContext.Provider value={runtime.value}>{children}</ApiContext.Provider>;
};
