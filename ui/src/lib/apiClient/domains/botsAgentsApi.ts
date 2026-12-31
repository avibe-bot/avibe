import { selectApiErrorFields } from '../../../context/apiErrorParse';
import type { NativeCliBackend } from '../../agentBackends';
import type { AgentGraphParams, AgentGraphResult } from '../../agentGraph';
import { apiFetch } from '../../apiFetch';
import { blobToBase64 } from '../../blobToBase64';
import {
  BOT_SESSION_ID_PREFIX,
  parseBot,
  parseBotRooms,
  parseBotMatters,
  parseBotTurnError,
  type Bot,
  type BotEmojiAvatarInput,
  type BotRemovalCounts,
} from '../../bots';
import type { ContactLabelsChange } from '../../contactLabels';
import type { CustomAssistant, TrialProgressEvent, TrialResult } from '../../customAssistants';
import { mcpPath } from '../../mcpPath';
import { ApiError, type ApiTransport } from '../transport';
import { createInitialBotsAgentsApi } from './initialCoreApi';
import type {
  BotCard,
  BotCardAddress,
  BotCardNext,
  BotCardWait,
  BotCardWaitOwner,
  BotCardWaitRuntime,
  McpError,
  McpOAuthMutationResult,
  McpResult,
  McpServerSummary,
  McpTool,
  RunningAgentsResult,
  SkillScope,
  SkillsCheckResult,
  SkillsFindResult,
  SkillsListResult,
  SkillsMutationResult,
  SkillsPreviewResult,
  SkillsUploadResult,
  VibeAgentBrief,
  VibeAgentCreatePayload,
  VibeAgentFull,
  VibeAgentOnboardingResult,
  VibeAgentUpdatePayload,
} from '../types';

export function createBotsAgentsApi(transport: ApiTransport) {
  const {
    getJson,
    getCachedJson,
    requestJson,
    postJson,
    deleteJson,
    handleApiError,
    clearReadCache,
  } = transport;

  // The Bot routes answer a refusal with a coded, already-localized body
  // (``_bot_error_response``). Read it here and reject with it, without the global
  // toast: the dialog that asked shows the refusal in place.
  const botRequest = async (path: string, init: RequestInit, writes = true): Promise<Record<string, unknown>> => {
    const { res, payloadJson } = await requestJson<Record<string, unknown>>(
      path,
      init,
      path,
      { handleError: false, clearCache: writes },
    );
    if (!res.ok || payloadJson?.ok === false) {
      const parsed = payloadJson && typeof payloadJson === 'object'
        ? selectApiErrorFields(payloadJson, `Request failed: ${path} (${res.status})`)
        : null;
      throw new ApiError(parsed?.fallback ?? `Request failed: ${path} (${res.status})`, res.status, parsed?.code ?? null);
    }
    return payloadJson;
  };

  const botFromResponse = (payload: Record<string, unknown>): Bot => {
    const bot = parseBot(payload.bot);
    if (!bot) throw new ApiError('The server returned no Bot', 0, null);
    return bot;
  };

  const parseWaitOwner = (value: unknown): BotCardWaitOwner | null => {
    if (!value || typeof value !== 'object') return null;
    const raw = value as Record<string, unknown>;
    return {
      session_id: typeof raw.session_id === 'string' ? raw.session_id : null,
      title: typeof raw.title === 'string' ? raw.title : null,
      handle: typeof raw.handle === 'string' ? raw.handle : null,
      deleted: raw.deleted === true,
    };
  };

  const parseWaitRuntime = (value: unknown): BotCardWaitRuntime | null => {
    if (!value || typeof value !== 'object') return null;
    const raw = value as Record<string, unknown>;
    const running = typeof raw.running === 'boolean' ? raw.running : null;
    return { running };
  };

  const parseBotCardWait = (value: unknown): BotCardWait | null => {
    if (!value || typeof value !== 'object') return null;
    const raw = value as Record<string, unknown>;
    if ((raw.kind !== 'task' && raw.kind !== 'watch') || typeof raw.id !== 'string' || !raw.id) {
      return null;
    }
    const lifecycleState =
      raw.lifecycle_state === 'running' ||
      raw.lifecycle_state === 'waiting' ||
      raw.lifecycle_state === 'paused' ||
      raw.lifecycle_state === 'finished'
        ? raw.lifecycle_state
        : null;
    const health =
      raw.health === 'healthy' ||
      raw.health === 'degraded' ||
      raw.health === 'failing' ||
      raw.health === 'unknown'
        ? raw.health
        : null;
    const consecutiveFailures =
      typeof raw.consecutive_failures === 'number' && Number.isFinite(raw.consecutive_failures)
        ? raw.consecutive_failures
        : null;
    return {
      kind: raw.kind,
      id: raw.id,
      name: typeof raw.name === 'string' ? raw.name : '',
      owner: parseWaitOwner(raw.owner),
      lifecycle_state: lifecycleState,
      health,
      consecutive_failures: consecutiveFailures,
      problem: raw.problem === true,
      next_run_at: typeof raw.next_run_at === 'string' ? raw.next_run_at : null,
      waiting_since: typeof raw.waiting_since === 'string' ? raw.waiting_since : null,
      finished_at: typeof raw.finished_at === 'string' ? raw.finished_at : null,
      runtime: parseWaitRuntime(raw.runtime),
    };
  };

  const parseBotCardNext = (value: unknown): BotCardNext | null => {
    const raw = (value ?? {}) as Record<string, unknown>;
    if (typeof raw.name !== 'string' || !raw.name.trim()) return null;
    const text = (from: unknown, key: string) => {
      const found = from && typeof from === 'object' ? (from as Record<string, unknown>)[key] : undefined;
      return typeof found === 'string' ? found : undefined;
    };
    const own = { name: raw.name.trim(), message: text(raw, 'message')?.trim() ?? '' };
    const [sessionId, messageId] = [text(raw.answer, 'session_id'), text(raw.answer, 'message_id')];
    if (sessionId && messageId) return { ...own, answer: { session_id: sessionId, message_id: messageId } };
    if (typeof raw.of !== 'string' || !raw.of) return null;
    return {
      ...own,
      of: raw.of,
      who: { handle: text(raw.who, 'handle'), display_name: text(raw.who, 'display_name'), title: text(raw.who, 'title') },
    };
  };

  const parseBotCardAddress = (value: unknown): BotCardAddress | null => {
    if (!value || typeof value !== 'object') return null;
    const raw = value as Record<string, unknown>;
    if (typeof raw.address !== 'string' || !raw.address.trim()) return null;
    if (typeof raw.writes_from !== 'boolean') return null;
    return { address: raw.address.trim(), writes_from: raw.writes_from };
  };

  const parseBotCard = (value: unknown): BotCard => {
    if (!value || typeof value !== 'object') {
      throw new ApiError('The server returned no Bot card', 0, null);
    }
    const raw = value as Record<string, unknown>;
    if (typeof raw.handle !== 'string' || !raw.handle) {
      throw new ApiError('The server returned no Bot card', 0, null);
    }
    const sessionId =
      typeof raw.session_id === 'string' && raw.session_id
        ? raw.session_id
        : `${BOT_SESSION_ID_PREFIX}${raw.handle}`;
    const when = raw.when === null ? null : undefined;
    const line = 'line' in raw
      ? (typeof raw.line === 'string' ? raw.line : raw.line === null ? null : undefined)
      : undefined;
    const lineSetAt = 'line_set_at' in raw
      ? (typeof raw.line_set_at === 'string' ? raw.line_set_at : raw.line_set_at === null ? null : undefined)
      : undefined;
    const matters = parseBotMatters(raw.matters);
    const lastTurnFailed = typeof raw.last_turn_failed === 'boolean' ? raw.last_turn_failed : undefined;
    const lastTurnError = 'last_turn_error' in raw ? parseBotTurnError(raw.last_turn_error) : undefined;
    const rooms = 'rooms' in raw ? parseBotRooms(raw.rooms) : undefined;
    const waits = Array.isArray(raw.waits)
      ? raw.waits.map(parseBotCardWait).filter((item): item is BotCardWait => item !== null)
      : undefined;
    const next = Array.isArray(raw.next)
      ? raw.next.map(parseBotCardNext).filter((item): item is BotCardNext => item !== null)
      : undefined;
    const waitCount =
      typeof raw.wait_count === 'number' && Number.isFinite(raw.wait_count) ? raw.wait_count : undefined;
    const runningCount = 'running_count' in raw
      ? (typeof raw.running_count === 'number' && Number.isFinite(raw.running_count)
          ? raw.running_count
          : raw.running_count === null
            ? null
            : undefined)
      : undefined;
    const directory = 'directory' in raw
      ? (typeof raw.directory === 'string' ? raw.directory : raw.directory === null ? null : undefined)
      : undefined;
    const parsedAddresses = Array.isArray(raw.addresses)
      ? raw.addresses.map(parseBotCardAddress).filter((item): item is BotCardAddress => item !== null)
      : undefined;
    const addresses = parsedAddresses && parsedAddresses.length > 0 ? parsedAddresses : undefined;
    return {
      handle: raw.handle,
      session_id: sessionId,
      ...(when === null ? { when } : {}),
      ...(line !== undefined ? { line } : {}),
      ...(lineSetAt !== undefined ? { line_set_at: lineSetAt } : {}),
      ...(matters ? { matters } : {}),
      ...(lastTurnFailed !== undefined ? { last_turn_failed: lastTurnFailed } : {}),
      ...(lastTurnError !== undefined ? { last_turn_error: lastTurnError } : {}),
      ...(rooms !== undefined ? { rooms } : {}),
      ...(waits !== undefined ? { waits } : {}),
      ...(next ? { next } : {}),
      ...(waitCount !== undefined ? { wait_count: waitCount } : {}),
      ...(runningCount !== undefined ? { running_count: runningCount } : {}),
      ...(directory !== undefined ? { directory } : {}),
      ...(addresses !== undefined ? { addresses } : {}),
    };
  };

  return {
    ...createInitialBotsAgentsApi(transport),
    getBotCard: async (
      handle: string,
      opts?: { cache?: boolean; handleError?: boolean },
    ): Promise<BotCard> => {
      const path = `/api/bots/${encodeURIComponent(handle)}/card`;
      const payload = opts?.cache === false
        ? await botRequest(path, { method: 'GET' })
        : await getCachedJson<Record<string, unknown>>(path, 1500, { handleError: opts?.handleError ?? false });
      if (!payload || payload.ok === false || !payload.card) {
        const parsed = payload && typeof payload === 'object'
          ? selectApiErrorFields(payload, `Request failed: ${path}`)
          : null;
        throw new ApiError(parsed?.fallback ?? `Request failed: ${path}`, 0, parsed?.code ?? null);
      }
      return parseBotCard(payload.card);
    },
    createBot: async (payload: {
      display_name: string;
      handle?: string | null;
      role?: string | null;
      avatar?: BotEmojiAvatarInput | null;
      model?: string | null;
      reasoning_effort?: string | null;
    }): Promise<Bot> => botFromResponse(await botRequest('/api/bots', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })),
    setBot: async (payload: {
      agent_name: string;
      display_name: string;
      avatar?: BotEmojiAvatarInput | null;
    }): Promise<Bot> => botFromResponse(await botRequest('/api/bots/set', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })),
    promoteChatToBot: async (payload: {
      session_id: string;
      display_name: string;
    }): Promise<Bot> => botFromResponse(await botRequest('/api/bots/from-chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })),
    updateBot: async (
      handle: string,
      payload: { display_name?: string; avatar?: BotEmojiAvatarInput | null; hide_details?: boolean; voice?: string; labels?: ContactLabelsChange },
    ): Promise<Bot> => botFromResponse(await botRequest(`/api/bots/${encodeURIComponent(handle)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    })),
    /** What stops with the Bot. An older server or a failed read throws: nothing is known then. */
    getBotRemovalCounts: async (handle: string): Promise<BotRemovalCounts> => {
      const { counts } = await botRequest(`/api/bots/${encodeURIComponent(handle)}/remove-preview`, { cache: 'no-store' }, false) as { counts?: Record<string, unknown> };
      if (!counts || typeof counts !== 'object') throw new ApiError('The server returned no counts', 0, null);
      const read = (key: string) => (typeof counts[key] === 'number' ? counts[key] : 0);
      // The server counts a Watch on a running command among the Watches; it ends for good, the others pause.
      const stoppedCommands = read('stopped_commands');
      return {
        waits: Math.max(0, read('tasks') + read('watches') - stoppedCommands),
        stoppedCommands,
        groups: read('groups'),
        direct: read('direct'),
        topics: read('topics'),
      };
    },
    removeBot: async (handle: string): Promise<void> => {
      await botRequest(`/api/bots/${encodeURIComponent(handle)}`, { method: 'DELETE' });
    },
    uploadBotAvatar: async (handle: string, image: Blob): Promise<Bot> => botFromResponse(await botRequest(
      `/api/bots/${encodeURIComponent(handle)}/avatar`,
      { method: 'PUT', headers: { 'Content-Type': image.type || 'application/octet-stream' }, body: image },
    )),
    suggestBotHandle: async (
      payload: { display_name: string; role?: string },
      options?: { signal?: AbortSignal },
    ): Promise<{ handle: string; source: string }> => {
      const body = await botRequest('/api/bots/handle-suggestion', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
        signal: options?.signal,
      });
      return { handle: String(body.handle ?? ''), source: String(body.source ?? '') };
    },
    getVibeAgentOnboarding: (): Promise<VibeAgentOnboardingResult> =>
      getJson<VibeAgentOnboardingResult>('/api/agent-onboarding'),
    onboardVibeAgents: (): Promise<VibeAgentOnboardingResult> =>
      postJson<VibeAgentOnboardingResult>('/api/agent-onboarding', {}),
    getVibeAgent: (
      name: string,
      params?: { cache?: boolean; handleError?: boolean; expectedCodes?: readonly string[] },
    ): Promise<{ ok: boolean; agent: VibeAgentFull; default_agent_name: string | null }> => {
      const path = `/api/agents/${encodeURIComponent(name)}`;
      return params?.cache === false
        ? getJson(path, { handleError: params.handleError, expectedCodes: params.expectedCodes })
        : getCachedJson(path, 5_000, { handleError: params?.handleError });
    },
    createVibeAgent: (
      payload: VibeAgentCreatePayload,
    ): Promise<{ ok: boolean; agent: VibeAgentFull }> =>
      postJson('/api/agents', payload),
    updateVibeAgent: async (
      name: string,
      payload: VibeAgentUpdatePayload,
    ): Promise<{ ok: boolean; agent: VibeAgentFull }> => {
      const { payloadJson } = await requestJson<{ ok: boolean; agent: VibeAgentFull }>(
        `/api/agents/${encodeURIComponent(name)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PATCH /api/agents/${name}`,
      );
      return payloadJson;
    },
    setDefaultVibeAgent: (
      name: string,
    ): Promise<{ ok: boolean; default_agent_name: string; agent: VibeAgentBrief }> =>
      postJson('/api/agents/default', { name }),
    removeVibeAgent: (
      name: string,
    ): Promise<{
      ok: boolean;
      code?: string;
      message?: string;
      references?: Record<string, number>;
      removed_agent?: string;
      archived_agent?: VibeAgentBrief;
      default_agent_name?: string | null;
    }> => deleteJson(`/api/agents/${encodeURIComponent(name)}`),
    importVibeAgents: (payload: {
      from?: NativeCliBackend;
      name?: string;
      all?: boolean;
      file?: string;
      backend?: string;
    }): Promise<{
      ok: boolean;
      imported?: unknown[];
      skipped?: unknown[];
      error?: string;
      code?: string;
      message?: string;
    }> => postJson('/api/agents/import', payload),
    listCustomAssistants: async (): Promise<{ ok: boolean; assistants: CustomAssistant[] }> => {
      const res = await apiFetch('/api/settings/assistants');
      if (
        res.status === 404 ||
        res.status === 405 ||
        res.status === 501 ||
        res.status === 401 ||
        res.status === 403
      ) {
        return { ok: false, assistants: [] };
      }
      if (!res.ok) {
        throw new ApiError(
          `Request failed: /api/settings/assistants (${res.status})`,
          res.status,
          null,
        );
      }
      const data = (await res.json()) as {
        ok?: boolean;
        assistants?: CustomAssistant[];
      } | null;
      const valid = data?.ok === true && Array.isArray(data.assistants);
      return {
        ok: valid,
        assistants: valid ? data.assistants! : [],
      };
    },
    trialCustomAssistant: async (
      payload: { command: string; message: string },
      options?: { onProgress?: (event: TrialProgressEvent) => void; signal?: AbortSignal },
    ): Promise<TrialResult> => {
      const { streamAssistantTrial } = await import('../../customAssistants');
      return streamAssistantTrial(payload, options);
    },
    createCustomAssistant: async (payload: {
      name: string;
      command: string;
      trial_id: string;
      enabled?: boolean;
    }): Promise<{ ok: boolean; assistant: CustomAssistant }> => {
      const { isPersistedAssistantError, mutateCustomAssistantJson } = await import(
        '../../customAssistants'
      );
      try {
        const res = await mutateCustomAssistantJson<{ ok: boolean; assistant: CustomAssistant }>(
          '/api/settings/assistants',
          {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          },
        );
        clearReadCache();
        return res;
      } catch (err) {
        if (isPersistedAssistantError(err)) clearReadCache();
        throw err;
      }
    },
    updateCustomAssistant: async (
      id: string,
      payload: { name?: string; command?: string; trial_id?: string; enabled?: boolean },
    ): Promise<{ ok: boolean; assistant: CustomAssistant }> => {
      const { isPersistedAssistantError, mutateCustomAssistantJson } = await import(
        '../../customAssistants'
      );
      try {
        const res = await mutateCustomAssistantJson<{ ok: boolean; assistant: CustomAssistant }>(
          `/api/settings/assistants/${encodeURIComponent(id)}`,
          {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
          },
        );
        clearReadCache();
        return res;
      } catch (err) {
        if (isPersistedAssistantError(err)) clearReadCache();
        throw err;
      }
    },
    removeCustomAssistant: async (id: string): Promise<{ ok: boolean }> => {
      const { isPersistedAssistantError, mutateCustomAssistantJson } = await import(
        '../../customAssistants'
      );
      try {
        const res = await mutateCustomAssistantJson<{ ok: boolean }>(
          `/api/settings/assistants/${encodeURIComponent(id)}`,
          { method: 'DELETE' },
        );
        clearReadCache();
        return res;
      } catch (err) {
        if (isPersistedAssistantError(err)) clearReadCache();
        throw err;
      }
    },
    listSkills: (params?: {
      scope?: SkillScope | 'all';
      projectId?: string;
      backends?: string[];
      quiet?: boolean;
    }): Promise<SkillsListResult> => {
      const search = new URLSearchParams();
      if (params?.scope) search.set('scope', params.scope);
      if (params?.projectId) search.set('project_id', params.projectId);
      if (params?.backends?.length) search.set('backends', params.backends.join(','));
      const qs = search.toString();
      return getCachedJson<SkillsListResult>(
        qs ? `/api/skills?${qs}` : '/api/skills',
        5_000,
        params?.quiet ? { quiet: true } : undefined,
      );
    },
    listMcpServers: (
      project?: string | null,
    ): Promise<McpResult & { servers?: McpServerSummary[]; oauthMode?: 'direct' | 'paste' }> =>
      getJson(mcpPath('', project), { quiet: true }),
    addMcp: (
      text: string,
      project?: string | null,
    ): Promise<McpResult & {
      saved?: string[];
      name?: string;
      toolCount?: number;
      added?: { name: string; toolCount?: number; auth?: McpServerSummary['auth']; state?: string; warning?: McpError }[];
      unchanged?: { name: string; auth?: McpServerSummary['auth'] }[];
      failed?: { name: string; error?: string; type?: string }[];
    }> => postJson(mcpPath('', project), { text }, { handleError: false }),
    discoverMcp: (
      project?: string | null,
    ): Promise<McpResult & { results?: { name: string; status: string; error?: string; toolCount?: number }[] }> =>
      postJson(mcpPath('/discover', project), {}, { handleError: false }),
    refreshMcp: (
      name: string,
      project?: string | null,
    ): Promise<McpResult & { name?: string; toolCount?: number }> =>
      postJson(mcpPath(`/${encodeURIComponent(name)}/refresh`, project), {}, { handleError: false }),
    removeMcp: (name: string, project?: string | null): Promise<McpResult> =>
      deleteJson(mcpPath(`/${encodeURIComponent(name)}`, project), undefined, { handleError: false }),
    approveMcp: (name: string, project: string): Promise<McpResult & { state?: string }> =>
      postJson(mcpPath(`/${encodeURIComponent(name)}/approve`, project), {}, { handleError: false }),
    configureMcp: (
      name: string,
      secrets: { env?: Record<string, string>; headers?: Record<string, string> },
      project?: string | null,
    ): Promise<McpResult & { state?: string }> =>
      postJson(mcpPath(`/${encodeURIComponent(name)}/configure`, project), secrets, { handleError: false }),
    completeMcpLogin: (
      name: string,
      callbackUrl: string,
      project?: string | null,
    ): Promise<McpOAuthMutationResult> =>
      postJson(
        mcpPath(`/${encodeURIComponent(name)}/oauth/complete`, project),
        { callbackUrl },
        { handleError: false },
      ),
    getMcpServer: (
      name: string,
      project?: string | null,
    ): Promise<McpResult & { server?: McpServerSummary; tools?: McpTool[] }> =>
      getJson(mcpPath(`/${encodeURIComponent(name)}`, project), { handleError: false }),
    previewSkillSource: (
      source: string,
      params?: { projectId?: string },
    ): Promise<SkillsPreviewResult> =>
      postJson<SkillsPreviewResult>('/api/skills/preview', { source, project_id: params?.projectId }),
    addSkill: (payload: {
      source: string;
      scope: SkillScope;
      projectId?: string;
      backends?: string[];
      all?: boolean;
      skill?: string;
      copy?: boolean;
    }): Promise<SkillsMutationResult> =>
      postJson<SkillsMutationResult>('/api/skills', {
        source: payload.source,
        scope: payload.scope,
        project_id: payload.projectId,
        backends: payload.backends,
        all: payload.all,
        skill: payload.skill,
        copy: payload.copy,
      }),
    removeSkill: (
      name: string,
      params?: { scope?: SkillScope; projectId?: string; backends?: string[] },
    ): Promise<SkillsMutationResult> => {
      const search = new URLSearchParams();
      if (params?.scope) search.set('scope', params.scope);
      if (params?.projectId) search.set('project_id', params.projectId);
      if (params?.backends?.length) search.set('backends', params.backends.join(','));
      const qs = search.toString();
      return deleteJson<SkillsMutationResult>(
        qs ? `/api/skills/${encodeURIComponent(name)}?${qs}` : `/api/skills/${encodeURIComponent(name)}`,
      );
    },
    findSkills: (query: string): Promise<SkillsFindResult> =>
      getJson<SkillsFindResult>(`/api/skills/find?q=${encodeURIComponent(query)}`, { quiet: true }),
    uploadSkillZip: async (
      file: File,
      params?: { projectId?: string },
    ): Promise<SkillsUploadResult> => {
      // Read the file client-side via arrayBuffer (works even without FileReader
      // in Lockdown Mode) and send it as base64 JSON so the upload rides the same
      // /api route + auth as everything else (no multipart).
      const base64 = await blobToBase64(file);
      return postJson<SkillsUploadResult>('/api/skills/upload', {
        filename: file.name,
        content_base64: base64,
        project_id: params?.projectId,
      });
    },
    checkSkills: (params?: { scope?: SkillScope; projectId?: string }): Promise<SkillsCheckResult> => {
      const search = new URLSearchParams();
      if (params?.scope) search.set('scope', params.scope);
      if (params?.projectId) search.set('project_id', params.projectId);
      const qs = search.toString();
      return getCachedJson<SkillsCheckResult>(
        qs ? `/api/skills/check?${qs}` : '/api/skills/check',
        5_000,
      );
    },
    updateSkill: (
      name: string,
      params?: { scope?: SkillScope; projectId?: string },
    ): Promise<SkillsMutationResult> =>
      postJson<SkillsMutationResult>('/api/skills/update', {
        name,
        scope: params?.scope,
        project_id: params?.projectId,
      }),
    getAgentsGraph: (
      params?: AgentGraphParams,
    ): Promise<AgentGraphResult & { live_unreachable?: boolean }> => {
      const search = new URLSearchParams();
      if (params?.window) search.set('window', params.window);
      if (params?.project) search.set('project', params.project);
      if (params?.includeEnded === false) search.set('include_ended', '0');
      if (params?.includeBackground === false) search.set('include_background', '0');
      const qs = search.toString();
      return getJson(qs ? `/api/agents-graph?${qs}` : '/api/agents-graph');
    },
    getRunningAgents: async (
      options?: { handleError?: boolean },
    ): Promise<RunningAgentsResult> => {
      const res = await apiFetch('/api/running-agents');
      // 503/504 means controller is down; surface as unreachable instead of throwing.
      if (res.status === 503 || res.status === 504) {
        return { ok: false as const, unreachable: true as const, agents: [], counts: {} };
      }
      if (!res.ok) {
        if (options?.handleError === false) {
          const fallback = `Request failed: /api/running-agents (${res.status})`;
          const body = await res.json().catch(() => null);
          const parsed = selectApiErrorFields(body, fallback);
          throw new ApiError(parsed?.fallback ?? fallback, res.status, parsed?.code ?? null);
        }
        await handleApiError(res, '/api/running-agents');
      }
      return res.json();
    },
    endRunningAgent: async (payload: {
      backend?: string | null;
      state?: string | null;
      session_id?: string | null;
      composite_key?: string | null;
      base_session_id?: string | null;
      pid?: number | null;
    }): Promise<{
      ok: boolean;
      unreachable?: boolean;
      error?: string;
      action?: string;
      quota_wait_remains?: boolean;
    }> => {
      const res = await apiFetch('/api/running-agents/end', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (res.status === 503) {
        return { ok: false, unreachable: true };
      }
      // 409 (couldn't end) returns a body with ok:false + error; surface it.
      return res.json().catch(() => ({ ok: res.ok }));
    },
  };
}

export type BotsAgentsApi = ReturnType<typeof createBotsAgentsApi>;
