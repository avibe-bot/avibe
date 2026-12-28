import type { ApiTransport } from '../transport';
import type {
  HarnessBootstrapParams,
  HarnessBootstrapResult,
  HarnessCountsResult,
  HarnessDefinitionsParams,
  HarnessRun,
  HarnessRunsParams,
  HarnessRunsResult,
  HarnessTask,
  HarnessTaskRunNowResult,
  HarnessTasksResult,
  HarnessWaitsParams,
  HarnessWaitsResult,
  HarnessWaitsCountsResult,
  HarnessWatch,
  HarnessWatchesResult,
} from '../types';

export function createHarnessApi(transport: ApiTransport) {
  const {
    readHarnessDefinitionJson,
    getJson,
    getCachedJson,
    deleteJson,
    patchJson,
    postJson,
  } = transport;

  const parseFiniteCount = (value: unknown): number | null =>
    typeof value === 'number' && Number.isFinite(value) ? value : null;

  return {
    getHarnessCounts: (): Promise<HarnessCountsResult> =>
      getCachedJson<HarnessCountsResult>('/api/harness/counts'),
    getHarnessWaitsCounts: async (
      opts?: { cache?: boolean; handleError?: boolean },
    ): Promise<HarnessWaitsCountsResult> => {
      const path = '/api/harness/waits/counts';
      const raw = opts?.cache === false
        ? await getJson<Record<string, unknown>>(path, { handleError: opts?.handleError ?? false })
        : await getCachedJson<Record<string, unknown>>(path, 1500, { handleError: opts?.handleError ?? false });
      const countsRaw = raw && typeof raw.counts === 'object' && raw.counts !== null
        ? (raw.counts as Record<string, unknown>)
        : null;
      return {
        ok: raw?.ok !== false,
        counts: {
          waiting: countsRaw ? parseFiniteCount(countsRaw.waiting) : null,
          problem: countsRaw ? parseFiniteCount(countsRaw.problem) : null,
        },
      };
    },
    getHarnessBootstrap: (params?: HarnessBootstrapParams): Promise<HarnessBootstrapResult> => {
      const search = new URLSearchParams();
      if (params?.tab) search.set('tab', params.tab);
      if (params?.status) search.set('status', params.status);
      if (params?.run_type) search.set('run_type', params.run_type);
      if (params?.exclude_run_type?.length) search.set('exclude_run_type', params.exclude_run_type.join(','));
      if (params?.query) search.set('query', params.query);
      if (params?.session_id) search.set('session_id', params.session_id);
      if (params?.page) search.set('page', String(params.page));
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      return getCachedJson<HarnessBootstrapResult>(
        qs ? `/api/harness/bootstrap?${qs}` : '/api/harness/bootstrap',
        undefined,
        params?.quiet ? { quiet: true } : undefined,
      );
    },
    listHarnessTasks: (
      params?: HarnessDefinitionsParams,
      opts?: { handleError?: boolean },
    ): Promise<HarnessTasksResult> => {
      const search = new URLSearchParams();
      if (params?.status) search.set('status', params.status);
      if (params?.query) search.set('query', params.query);
      if (params?.page) search.set('page', String(params.page));
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      return getCachedJson<HarnessTasksResult>(
        qs ? `/api/harness/tasks?${qs}` : '/api/harness/tasks',
        undefined,
        opts,
      );
    },
    getHarnessTask: (
      taskId: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; task: HarnessTask }> =>
      readHarnessDefinitionJson<{ ok: boolean; task: HarnessTask }>(
        `/api/harness/tasks/${encodeURIComponent(taskId)}`,
        opts,
      ),
    setHarnessTaskEnabled: (
      taskId: string,
      enabled: boolean,
    ): Promise<{ ok: boolean; task?: HarnessTask }> =>
      patchJson<{ ok: boolean; task?: HarnessTask }>(
        `/api/harness/tasks/${encodeURIComponent(taskId)}`,
        { enabled },
      ),
    deleteHarnessTask: (taskId: string): Promise<{ ok: boolean; id?: string }> =>
      deleteJson<{ ok: boolean; id?: string }>(
        `/api/harness/tasks/${encodeURIComponent(taskId)}`,
      ),
    listHarnessWatches: (
      params?: HarnessDefinitionsParams,
      opts?: { handleError?: boolean },
    ): Promise<HarnessWatchesResult> => {
      const search = new URLSearchParams();
      if (params?.status) search.set('status', params.status);
      if (params?.query) search.set('query', params.query);
      if (params?.page) search.set('page', String(params.page));
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      return getCachedJson<HarnessWatchesResult>(
        qs ? `/api/harness/watches?${qs}` : '/api/harness/watches',
        undefined,
        opts,
      );
    },
    getHarnessWatch: (
      watchId: string,
      opts?: { handleError?: boolean },
    ): Promise<{ ok: boolean; watch: HarnessWatch }> =>
      readHarnessDefinitionJson<{ ok: boolean; watch: HarnessWatch }>(
        `/api/harness/watches/${encodeURIComponent(watchId)}`,
        opts,
      ),
    setHarnessWatchEnabled: (
      watchId: string,
      enabled: boolean,
    ): Promise<{ ok: boolean; watch?: HarnessWatch }> =>
      patchJson<{ ok: boolean; watch?: HarnessWatch }>(
        `/api/harness/watches/${encodeURIComponent(watchId)}`,
        { enabled },
      ),
    deleteHarnessWatch: (watchId: string): Promise<{ ok: boolean; id?: string }> =>
      deleteJson<{ ok: boolean; id?: string }>(
        `/api/harness/watches/${encodeURIComponent(watchId)}`,
      ),
    listHarnessRuns: (
      params?: HarnessRunsParams,
      opts?: { handleError?: boolean },
    ): Promise<HarnessRunsResult> => {
      const search = new URLSearchParams();
      if (params?.status) search.set('status', params.status);
      if (params?.runType) search.set('run_type', params.runType);
      if (params?.excludeRunType?.length) search.set('exclude_run_type', params.excludeRunType.join(','));
      if (params?.agentName) search.set('agent_name', params.agentName);
      if (params?.definitionId) search.set('definition_id', params.definitionId);
      if (params?.query) search.set('query', params.query);
      if (params?.page) search.set('page', String(params.page));
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      const path = qs ? `/api/harness/runs?${qs}` : '/api/harness/runs';
      if (opts?.handleError === false) {
        return readHarnessDefinitionJson<HarnessRunsResult>(path, { handleError: false });
      }
      return getCachedJson<HarnessRunsResult>(path, undefined, opts);
    },
    getHarnessRun: (runId: string, opts?: { quiet?: boolean }): Promise<{ ok: boolean; run: HarnessRun }> =>
      getCachedJson<{ ok: boolean; run: HarnessRun }>(
        `/api/harness/runs/${encodeURIComponent(runId)}`,
        undefined,
        opts?.quiet ? { quiet: true } : undefined,
      ),
    listHarnessWaits: (
      params?: HarnessWaitsParams,
      opts?: { handleError?: boolean; cache?: boolean },
    ): Promise<HarnessWaitsResult> => {
      const search = new URLSearchParams();
      if (params?.group) search.set('group', params.group);
      if (params?.owner) search.set('owner', params.owner);
      if (params?.q) search.set('q', params.q);
      if (params?.page) search.set('page', String(params.page));
      if (params?.limit) search.set('limit', String(params.limit));
      const qs = search.toString();
      const path = qs ? `/api/harness/waits?${qs}` : '/api/harness/waits';
      // When handleError is false, still reject non-2xx silently (instead of
      // resolving an error payload as an empty list) so callers retain prior rows.
      if (opts?.handleError === false) {
        return readHarnessDefinitionJson<HarnessWaitsResult>(path, { handleError: false });
      }
      return getCachedJson<HarnessWaitsResult>(path, undefined, opts);
    },
    runHarnessTaskNow: (taskId: string): Promise<HarnessTaskRunNowResult> =>
      postJson<HarnessTaskRunNowResult>(
        `/api/harness/tasks/${encodeURIComponent(taskId)}/run`,
        {},
      ),
  };
}

export type HarnessApi = ReturnType<typeof createHarnessApi>;
