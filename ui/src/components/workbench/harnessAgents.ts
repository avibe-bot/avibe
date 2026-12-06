import type { ApiContextType, VibeAgentBrief } from '../../context/ApiContext';
import { agentDisplayLabel, backendDisplayLabel, isConfiguredAssistantId } from '../../lib/agentBackends';

export type HarnessAgentRecord = {
  agent_name?: string | null;
  agent_backend?: string | null;
  agent_display_name?: string | null;
  backend_display_name?: string | null;
  agent_display_state?: string | null;
  agent_removed?: boolean | null;
};

export function isHarnessAgentRemoved(record?: HarnessAgentRecord | null): boolean {
  return record?.agent_display_state === 'removed' || record?.agent_removed === true;
}

export async function loadHarnessAgentCatalog(
  api: Pick<ApiContextType, 'listVibeAgents'>,
): Promise<Record<string, VibeAgentBrief>> {
  const result = await api.listVibeAgents({
    includeDisabled: true,
    includeArchived: true,
    cache: false,
  });
  return Object.fromEntries(result.agents.map((agent) => [agent.name, agent]));
}

/** How a task, watch, or run names its Agent: prefer THAT record's own server-provided
 *  ``agent_display_name`` (preserving historical snapshots), respect an explicit removed
 *  state without borrowing from the active catalog, then fall back to the catalog entry
 *  or non-opaque routing name. */
export function agentDisplayName(
  agentName: string | null | undefined,
  agent?: Pick<VibeAgentBrief, 'display_name'> & Partial<Pick<VibeAgentBrief, 'name' | 'backend' | 'backend_display_name'>>,
  removedFallback?: string,
  record?: HarnessAgentRecord | null,
): string {
  const recordDisplay = record?.agent_display_name?.trim() || '';
  if (recordDisplay && !isConfiguredAssistantId(recordDisplay)) return recordDisplay;
  if (isHarnessAgentRemoved(record)) {
    return removedFallback || '—';
  }
  if (agent) {
    return agentDisplayLabel(
      {
        name: agent.name ?? agentName ?? '',
        backend: agent.backend,
        display_name: agent.display_name,
        backend_display_name: agent.backend_display_name,
      },
      removedFallback,
    );
  }
  if (agentName && !isConfiguredAssistantId(agentName)) return agentName;
  if (isConfiguredAssistantId(agentName)) return removedFallback || '—';
  return '—';
}

/** Backend label for a Harness record, preferring that record's own
 *  ``backend_display_name`` (including historical snapshots) over the catalog. */
export function harnessBackendLabel(
  backend: string | null | undefined,
  agent?: Partial<Pick<VibeAgentBrief, 'name' | 'backend' | 'display_name' | 'backend_display_name'>>,
  removedFallback?: string,
  record?: HarnessAgentRecord | null,
): string | null {
  const recordBackendDisplay = record?.backend_display_name?.trim() || '';
  if (recordBackendDisplay && !isConfiguredAssistantId(recordBackendDisplay)) {
    return recordBackendDisplay;
  }
  const rawBackend = backend?.trim() || '';
  if (!rawBackend) return null;
  if (isHarnessAgentRemoved(record)) {
    if (
      isConfiguredAssistantId(rawBackend) &&
      record?.agent_name === rawBackend &&
      record?.agent_display_name?.trim() &&
      !isConfiguredAssistantId(record.agent_display_name)
    ) {
      return record.agent_display_name.trim();
    }
    return backendDisplayLabel(rawBackend, null, removedFallback);
  }
  const catalogDisplay =
    agent?.backend_display_name
    ?? (isConfiguredAssistantId(rawBackend) && agent && agent.name === rawBackend ? agent.display_name : null);
  return backendDisplayLabel(rawBackend, catalogDisplay, removedFallback);
}
