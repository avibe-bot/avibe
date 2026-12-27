import { ApiError, type ApiTransport } from '../transport';
import type {
  GlobalPromptFile,
  WorkbenchProject,
  WorkbenchProjectsBootstrap,
} from '../types';

export function createProjectsApi(transport: ApiTransport) {
  const {
    getJson,
    getCachedJson,
    requestJson,
    postJson,
    deleteJson,
    showToast,
    tRef,
  } = transport;

  return {
    listProjects: (
      includeArchived?: boolean,
      options?: { cache?: boolean; quiet?: boolean },
    ): Promise<{ projects: WorkbenchProject[] }> => {
      const path = `/api/projects${includeArchived ? '?include_archived=1' : ''}`;
      const reqOpts = options?.quiet ? { quiet: true } : undefined;
      return options?.cache === false ? getJson(path, reqOpts) : getCachedJson(path, undefined, reqOpts);
    },
    getWorkbenchProjectsBootstrap: (params?: {
      includeArchived?: boolean;
      projectIds?: string[];
      status?: 'active' | 'archived' | 'all';
      limit?: number;
      cache?: boolean;
    }): Promise<WorkbenchProjectsBootstrap> => {
      const search = new URLSearchParams();
      if (params?.includeArchived) search.set('include_archived', '1');
      if (params?.status) search.set('status', params.status);
      if (params?.limit) search.set('limit', String(params.limit));
      for (const projectId of params?.projectIds ?? []) {
        search.append('project_id', projectId);
      }
      const qs = search.toString();
      const path = qs ? `/api/workbench/projects-bootstrap?${qs}` : '/api/workbench/projects-bootstrap';
      return params?.cache === false ? getJson(path) : getCachedJson(path);
    },
    createProject: (payload: {
      folder_path: string;
      display_name?: string;
      description?: string;
    }): Promise<WorkbenchProject> => postJson('/api/projects', payload),
    reorderProjects: async (
      order: string[],
      expectedOrder: string[],
    ): Promise<{ projects: WorkbenchProject[] }> => {
      try {
        const { payloadJson } = await requestJson<{ projects: WorkbenchProject[] }>(
          '/api/projects/order',
          {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ order, expected_order: expectedOrder }),
          },
        );
        return payloadJson;
      } catch (error) {
        if (!(error instanceof ApiError)) {
          showToast(tRef.current('errors.invalid_project_order'), 'error');
        }
        throw error;
      }
    },
    updateProject: async (
      projectId: string,
      payload: {
        display_name?: string;
        description?: string | null;
        folder_path?: string;
        agent_backend?: string | null;
        agent_id?: string | null;
        expected_agent_id?: string | null;
        agent_name?: string | null;
        agent_variant?: string | null;
        model?: string | null;
        reasoning_effort?: string | null;
      },
    ): Promise<WorkbenchProject> => {
      const { payloadJson } = await requestJson<WorkbenchProject>(
        `/api/projects/${encodeURIComponent(projectId)}`,
        {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PATCH /api/projects/${projectId}`,
      );
      return payloadJson;
    },
    archiveProject: (projectId: string): Promise<WorkbenchProject> =>
      deleteJson(`/api/projects/${encodeURIComponent(projectId)}`),
    getProjectAgentsMd: (projectId: string): Promise<{
      content: string;
      source: 'agents' | 'claude' | 'none';
      symlinked: boolean;
      claude_is_regular_file: boolean;
    }> => getJson(`/api/projects/${encodeURIComponent(projectId)}/agents-md`),
    saveProjectAgentsMd: async (
      projectId: string,
      payload: { content: string; symlink: boolean },
    ): Promise<{
      ok: boolean;
      symlinked: boolean;
      claude_is_regular_file: boolean;
      migrated: boolean;
      symlink_error: string | null;
    }> => {
      const { payloadJson } = await requestJson<{
        ok: boolean;
        symlinked: boolean;
        claude_is_regular_file: boolean;
        migrated: boolean;
        symlink_error: string | null;
      }>(
        `/api/projects/${encodeURIComponent(projectId)}/agents-md`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
        `PUT /api/projects/${projectId}/agents-md`,
      );
      return payloadJson;
    },
    getGlobalPrompts: (): Promise<{ backends: GlobalPromptFile[] }> =>
      getJson('/api/global-prompts'),
    saveGlobalPrompts: async (
      payload: { content: string; backends: string[] },
    ): Promise<{ ok: boolean; backends: GlobalPromptFile[] }> => {
      const { payloadJson } = await requestJson<{ ok: boolean; backends: GlobalPromptFile[] }>(
        '/api/global-prompts',
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
        },
      );
      return payloadJson;
    },
  };
}

export type ProjectsApi = ReturnType<typeof createProjectsApi>;
