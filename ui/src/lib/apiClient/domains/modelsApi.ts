import type { PickerAgentCatalog } from '../../../components/settings/models/types';
import type { WebOAuthBackend } from '../../agentBackends';
import { withApiDeadline } from '../../apiFetch';
import { ApiError, type ApiTransport } from '../transport';
import { createInitialModelsApi } from './initialCoreApi';
import type {
  AntigravityAuthPayload,
  AntigravityAuthSaveResult,
  AntigravityAuthState,
  BackendAuthTestResult,
  BackendRestartResult,
  BackendRuntimeInfo,
  BalanceSummary,
  ClaudeAuthPayload,
  ClaudeAuthSaveResult,
  ClaudeAuthState,
  CliDetectionResult,
  CodexAuthPayload,
  CodexAuthSaveResult,
  CodexAuthState,
  DependenciesResult,
  DependencyReadOptions,
  EngineOperationReceipt,
  InstallResult,
  ModelBalanceReadResult,
  ModelBotsReadResult,
  ModelBotStatus,
  OAuthWebMutationResult,
  OAuthWebStartResult,
  OAuthWebStatus,
  OpencodeCustomProviderPayload,
  OpencodeMutationResult,
  OpencodeOptionsResult,
  OpencodeProviderListResult,
} from '../types';

const sleep = (ms: number) => new Promise((resolve) => window.setTimeout(resolve, ms));

export function createModelsApi(transport: ApiTransport) {
  const {
    getJson,
    postJson,
    deleteJson,
    tRef,
  } = transport;

  const startAndPollDependencyInstall = async (dep: string): Promise<InstallResult> => {
    const started = await postJson<InstallResult>(
      `/api/dependencies/${encodeURIComponent(dep)}/install`,
      {},
    );
    const jobId = typeof started?.job_id === 'string' ? started.job_id : null;
    if (!jobId) return started;

    // Covers the 120s controller readiness bound plus the 300s CPA RPC bound.
    const deadline = Date.now() + 430_000;
    let last = started;
    while (Date.now() < deadline) {
      await sleep(1000);
      last = await getJson<InstallResult>(
        `/api/dependencies/${encodeURIComponent(dep)}/install/${encodeURIComponent(jobId)}`,
      );
      if (last?.status === 'succeeded' || last?.status === 'failed') {
        return last;
      }
    }
    return {
      ...last,
      ok: false,
      status: 'failed',
      message: tRef.current('settings.dependencies.installFailed'),
    };
  };

  const startAndPollAgentInstall = async (name: string, upgrade?: { from: string; to: string }): Promise<InstallResult> => {
    const started = await postJson<InstallResult>(
      `/api/agent/${encodeURIComponent(name)}/install`,
      upgrade ? { upgrade } : {},
    );
    const jobId = typeof started?.job_id === 'string' ? started.job_id : null;
    if (!jobId) return started;

    const serverBudgetSeconds = started?.poll_timeout_seconds;
    const pollBudgetMs =
      typeof serverBudgetSeconds === 'number' && Number.isFinite(serverBudgetSeconds)
        ? Math.max(310_000, serverBudgetSeconds * 1000)
        : 390_000;
    const deadline = Date.now() + pollBudgetMs;
    let last = started;
    while (Date.now() < deadline) {
      await sleep(1000);
      last = await getJson<InstallResult>(
        `/api/agent/${encodeURIComponent(name)}/install/${encodeURIComponent(jobId)}`,
      );
      if (last?.status === 'succeeded' || last?.status === 'failed') {
        return last;
      }
    }
    // ``last`` is still the running job, whose message announces the start.
    return {
      ...last,
      ok: false,
      status: 'failed',
      message: tRef.current('backendLifecycle.upgradeFailed'),
    };
  };

  return {
    ...createInitialModelsApi(transport),
    detectCli: async (binary: string, backend?: string): Promise<CliDetectionResult> => {
      if (!backend) {
        return getJson<CliDetectionResult>(
          `/api/cli/detect?binary=${encodeURIComponent(binary)}`,
        );
      }
      // One owner observation supplies both the host status and its lifecycle
      // chip; do not immediately launch a second independent version probe.
      const runtime = await getJson<BackendRuntimeInfo>(
        `/api/backend/${encodeURIComponent(backend)}/runtime?cli_path=${encodeURIComponent(binary)}`,
      );
      return {
        found: runtime.installed === true,
        path: runtime.resolved_path ?? null,
        status: runtime.status ?? 'unknown',
        version: runtime.current_version,
        reason: runtime.reason,
        runtime,
      };
    },
    installAgent: startAndPollAgentInstall,
    listDependencies: ({ ids, signal }: DependencyReadOptions = {}): Promise<DependenciesResult> => {
      const params = new URLSearchParams();
      for (const id of ids ?? []) params.append('id', id);
      const query = params.toString();
      const path = `/api/dependencies${query ? `?${query}` : ''}`;
      return withApiDeadline(15_000, signal, (requestSignal) =>
        getJson<DependenciesResult>(path, { signal: requestSignal }),
      );
    },
    installDependency: (dep: string): Promise<InstallResult> => startAndPollDependencyInstall(dep),
    engineOperationRequest: (
      action: 'check' | 'update' | { job: string },
    ): Promise<EngineOperationReceipt> => (typeof action === 'string'
      ? postJson<EngineOperationReceipt>(
        `/api/dependencies/model-hub-engine/${action}`,
        {},
        { handleError: false },
      )
      : getJson<EngineOperationReceipt>(
        `/api/dependencies/model-hub-engine/install/${encodeURIComponent(action.job)}`,
        { handleError: false },
      )),
    setEngineAutoUpdate: (enabled: boolean): Promise<{ ok: boolean; auto_update?: boolean }> =>
      postJson<{ ok: boolean; auto_update?: boolean }>(
        '/api/dependencies/model-hub-engine/auto-update',
        { enabled },
        { handleError: false },
      ),
    getBackendRuntime: (name: string, cliPath?: string): Promise<BackendRuntimeInfo> =>
      getJson<BackendRuntimeInfo>(
        `/api/backend/${encodeURIComponent(name)}/runtime${cliPath === undefined ? '' : `?cli_path=${encodeURIComponent(cliPath)}`}`,
      ),
    restartBackend: (name: string): Promise<BackendRestartResult> =>
      postJson<BackendRestartResult>(`/api/backend/${encodeURIComponent(name)}/restart`, {}),
    getCodexAuth: (): Promise<CodexAuthState> =>
      getJson<CodexAuthState>('/api/backend/codex/auth'),
    saveCodexAuth: (payload: CodexAuthPayload): Promise<CodexAuthSaveResult> =>
      postJson<CodexAuthSaveResult>('/api/backend/codex/auth', payload),
    getClaudeAuth: (): Promise<ClaudeAuthState> =>
      getJson<ClaudeAuthState>('/api/backend/claude/auth'),
    saveClaudeAuth: (payload: ClaudeAuthPayload): Promise<ClaudeAuthSaveResult> =>
      postJson<ClaudeAuthSaveResult>('/api/backend/claude/auth', payload),
    getAntigravityAuth: (): Promise<AntigravityAuthState> =>
      getJson<AntigravityAuthState>('/api/backend/antigravity/auth'),
    saveAntigravityAuth: (payload: AntigravityAuthPayload): Promise<AntigravityAuthSaveResult> =>
      postJson<AntigravityAuthSaveResult>('/api/backend/antigravity/auth', payload),
    startOAuthWeb: (
      backend: 'claude' | 'codex' | 'antigravity',
      forceReset = true,
      authMode?: string,
    ): Promise<OAuthWebStartResult> =>
      postJson<OAuthWebStartResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/oauth/start`,
        {
          force_reset: forceReset,
          ...(authMode ? { auth_mode: authMode } : {}),
        },
      ),
    startOAuthWebForOpencodeProvider: (
      providerId: string,
      forceReset = true,
    ): Promise<OAuthWebStartResult> =>
      postJson<OAuthWebStartResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/auth/oauth/start`,
        { force_reset: forceReset },
      ),
    getOAuthWebStatus: (
      backend: WebOAuthBackend,
      flowId: string,
    ): Promise<OAuthWebStatus> =>
      getJson<OAuthWebStatus>(
        `/api/backend/${encodeURIComponent(backend)}/auth/oauth/status/${encodeURIComponent(flowId)}`,
      ),
    submitOAuthWebCode: (
      backend: WebOAuthBackend,
      flowId: string,
      code: string,
    ): Promise<OAuthWebMutationResult> =>
      postJson<OAuthWebMutationResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/oauth/submit-code`,
        { flow_id: flowId, code },
      ),
    cancelOAuthWeb: (
      backend: WebOAuthBackend,
      flowId: string,
    ): Promise<OAuthWebMutationResult> =>
      postJson<OAuthWebMutationResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/oauth/cancel`,
        { flow_id: flowId },
      ),
    removeBackendAuth: (
      backend: 'claude' | 'codex' | 'antigravity',
    ): Promise<OAuthWebMutationResult> =>
      postJson<OAuthWebMutationResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/oauth/remove`,
        {},
      ),
    removeClaudeOAuthCredentials: (): Promise<OAuthWebMutationResult> =>
      postJson<OAuthWebMutationResult>('/api/backend/claude/auth/oauth/credentials/remove', {}),
    removeBackendApiKey: (
      backend: 'claude' | 'codex' | 'antigravity',
    ): Promise<OAuthWebMutationResult> =>
      postJson<OAuthWebMutationResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/api-key/remove`,
        {},
      ),
    testBackendAuth: (
      backend: 'claude' | 'codex' | 'antigravity',
      options?: { model?: string },
    ): Promise<BackendAuthTestResult> =>
      postJson<BackendAuthTestResult>(
        `/api/backend/${encodeURIComponent(backend)}/auth/test`,
        { ...(options?.model ? { model: options.model } : {}) },
      ),
    testOpencodeProvider: (
      providerId: string,
      options?: { model?: string },
    ): Promise<BackendAuthTestResult> =>
      postJson<BackendAuthTestResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/test`,
        { ...(options?.model ? { model: options.model } : {}) },
      ),
    getOpencodeProviders: (): Promise<OpencodeProviderListResult> =>
      getJson<OpencodeProviderListResult>('/api/backend/opencode/providers'),
    // Model pickers absorb the expected Owner-only refusal and retain typed-value
    // fallback. Keep that policy on this dedicated reader so direct options calls
    // still report access failures and no picker can forget the suppression.
    readOpencodeOptionsForModelPicker: (): Promise<OpencodeOptionsResult> =>
      postJson<OpencodeOptionsResult>('/api/opencode/options', { cwd: '~' }, {
        expectedCodes: ['instance_access_forbidden'],
      }),
    saveOpencodeCustomProvider: (
      payload: OpencodeCustomProviderPayload,
    ): Promise<OpencodeMutationResult> =>
      postJson<OpencodeMutationResult>('/api/backend/opencode/custom-provider', payload),
    deleteOpencodeCustomProvider: (providerId: string): Promise<OpencodeMutationResult> =>
      deleteJson<OpencodeMutationResult>(
        `/api/backend/opencode/custom-provider/${encodeURIComponent(providerId)}`,
      ),
    setOpencodeProviderAuth: (
      providerId: string,
      apiKey?: string,
      baseUrl?: string | null,
    ): Promise<OpencodeMutationResult> =>
      postJson<OpencodeMutationResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/auth`,
        {
          api_key: apiKey,
          ...(baseUrl !== undefined ? { base_url: baseUrl } : {}),
        },
      ),
    deleteOpencodeProviderAuth: (providerId: string): Promise<OpencodeMutationResult> =>
      deleteJson<OpencodeMutationResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/auth`,
      ),
    setOpencodeDefaultProvider: (providerId: string): Promise<OpencodeMutationResult> =>
      postJson<OpencodeMutationResult>('/api/backend/opencode/default-provider', {
        provider_id: providerId,
      }),
    saveOpencodeProviderModel: (
      providerId: string,
      payload: { model_id: string; reasoning_efforts?: string[] },
    ): Promise<OpencodeMutationResult> =>
      postJson<OpencodeMutationResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/models`,
        payload,
      ),
    deleteOpencodeProviderModel: (
      providerId: string,
      modelId: string,
    ): Promise<OpencodeMutationResult> =>
      deleteJson<OpencodeMutationResult>(
        `/api/backend/opencode/provider/${encodeURIComponent(providerId)}/models/${encodeURIComponent(modelId)}`,
      ),
    opencodeOptions: (cwd: string) => postJson('/api/opencode/options', { cwd }),
    opencodeSetupPermission: (): Promise<{ ok: boolean; message: string; config_path: string }> =>
      postJson('/api/opencode/setup-permission', {}),
    opencodePermissionStatus: (): Promise<{ ok: boolean; permission_allowed: boolean; config_path: string }> =>
      getJson('/api/opencode/permission-status'),
    claudeAgents: (
      cwd?: string,
    ): Promise<{ ok: boolean; agents?: { id: string; name: string; path: string; source?: string }[]; error?: string }> =>
      cwd
        ? getJson(`/api/claude/agents?cwd=${encodeURIComponent(cwd)}`)
        : getJson('/api/claude/agents'),
    claudeModels: (): Promise<{
      ok: boolean;
      models?: string[];
      reasoning_options?: Record<string, { value: string; label: string }[]>;
      model_labels?: Record<string, string>;
      catalog_refresh_pending?: boolean;
      error?: string;
    }> => getJson('/api/claude/models'),
    codexAgents: (
      cwd?: string,
    ): Promise<{
      ok: boolean;
      agents?: { id: string; name: string; path: string; source?: string; description?: string }[];
      error?: string;
    }> => (cwd
      ? getJson(`/api/codex/agents?cwd=${encodeURIComponent(cwd)}`)
      : getJson('/api/codex/agents')),
    codexModels: (): Promise<{
      ok: boolean;
      models?: string[];
      reasoning_options?: Record<string, { value: string; label: string }[]>;
      model_labels?: Record<string, string>;
      catalog_refresh_pending?: boolean;
      error?: string;
    }> => getJson('/api/codex/models'),
    antigravityModels: (): Promise<{
      ok: boolean;
      models?: string[];
      reasoning_options?: Record<string, { value: string; label: string }[]>;
      model_labels?: Record<string, string>;
      catalog_refresh_pending?: boolean;
      error?: string;
    }> => getJson('/api/antigravity/models'),
    // Direct mode, rolling upgrades, and a temporarily unreadable Hub catalog
    // all keep the existing native picker behavior without surfacing a toast.
    readModelHubAgentCatalogForModelPicker: (backend: string): Promise<PickerAgentCatalog | null> =>
      getJson(`/api/models/agents/${encodeURIComponent(backend)}/models`, { handleError: false })
        .then((payload) => {
          const agent = payload?.ok === false ? null : payload?.agent;
          return agent && typeof agent === 'object'
            ? (agent as PickerAgentCatalog)
            : null;
        })
        .catch(() => null),
    // Per-partner effective model & routing status (`GET /api/models/bots`).
    // A 404 means the endpoint is not on the server yet: return `available: false`
    // without raising a toast so callers fall back without claiming "all well".
    getModelBots: async (signal?: AbortSignal): Promise<ModelBotsReadResult> => {
      try {
        const payload = await getJson<{ ok?: boolean; bots?: ModelBotStatus[] }>(
          '/api/models/bots',
          { handleError: false, signal },
        );
        if (payload?.ok === false || !Array.isArray(payload?.bots)) {
          throw new Error('Malformed /api/models/bots payload');
        }
        return { available: true, bots: payload.bots };
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) {
          return { available: false };
        }
        throw error;
      }
    },
    // Metered relay & direct provider balance (`GET /api/models/balance`).
    // A 404 means the endpoint is not on the server yet: omit the balance section.
    getModelBalance: async (signal?: AbortSignal): Promise<ModelBalanceReadResult> => {
      try {
        const payload = await getJson<{ ok?: boolean; balance?: BalanceSummary }>(
          '/api/models/balance',
          { handleError: false, signal },
        );
        if (payload?.ok === false || !payload?.balance || !Array.isArray(payload.balance.accounts)) {
          throw new Error('Malformed /api/models/balance payload');
        }
        return { available: true, balance: payload.balance };
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) {
          return { available: false };
        }
        throw error;
      }
    },
  };
}

export type ModelsApi = ReturnType<typeof createModelsApi>;
