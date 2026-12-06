import type { ApiContextType, VibeAgentBrief } from '../../context/ApiContext';
import { agentDisplayLabel, isConfiguredAssistantId } from '../../lib/agentBackends';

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

/** How a run names its Agent: the Agent's own display name, else the raw name it
 *  was dispatched under, else an em dash. An Agent renamed or archived after the
 *  run still reads back under the name the run actually used, while an opaque
 *  configured-assistant id without a snapshot falls back to ``removedFallback``. */
export function agentDisplayName(
  agentName: string | null | undefined,
  agent?: Pick<VibeAgentBrief, 'display_name'> & Partial<Pick<VibeAgentBrief, 'name' | 'backend' | 'backend_display_name'>>,
  removedFallback?: string,
): string {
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
