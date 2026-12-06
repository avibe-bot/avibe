// How a chat session names its Agent. The Agent row is matched by id first and by
// name only as a fallback, so a session whose Agent was renamed still reads back
// under the current display name while a stale catalog entry cannot claim it.
// Pure so the precedence is asserted without mounting the page
// (see ChatArchivedReadOnly.test.tsx).
import type { VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { agentDisplayLabel, defaultRemovedAssistantLabel, isConfiguredAssistantId } from '../../lib/agentBackends';

// True ONLY for a direct configured-assistant routing row (`assistant-<16hex>` as id/name).
// A named custom Agent whose backend happens to be a configured assistant is a distinct
// Agent identity and keeps its own archived `display_name` (never `_worker-...` or removed).
const isDirectConfiguredAgentRow = (
  agent: Pick<VibeAgentBrief, 'id' | 'name'>,
): boolean => (
  isConfiguredAssistantId(agent.name)
  || isConfiguredAssistantId(agent.id)
);

export function sessionAgentDisplayName(
  session: Pick<WorkbenchSession, 'agent_id' | 'agent_name' | 'agent_display_name'>,
  agents: VibeAgentBrief[],
  removedFallback?: string,
): string | null {
  const agentName = session.agent_name?.trim() || null;
  const snapshot = session.agent_display_name?.trim() || null;
  if (!agentName) {
    return snapshot && !isConfiguredAssistantId(snapshot) ? snapshot : null;
  }
  const agent =
    (session.agent_id ? agents.find((candidate) => candidate.id === session.agent_id) : undefined) ??
    agents.find((candidate) => candidate.name === agentName);
  if (agent) {
    // An archived direct configured-assistant row carries the deletion-time name;
    // prefer the Session's preserved binding snapshot, else localized removed — never
    // fall back to the deletion-time name.
    if (agent.archived && isDirectConfiguredAgentRow(agent)) {
      if (snapshot && !isConfiguredAssistantId(snapshot)) return snapshot;
      return removedFallback ?? defaultRemovedAssistantLabel();
    }
    return agentDisplayLabel(agent, removedFallback);
  }
  if (snapshot && !isConfiguredAssistantId(snapshot)) return snapshot;
  if (isConfiguredAssistantId(agentName)) return removedFallback ?? null;
  return agentName;
}

// Which backend a chat session's replies come from, for their avatar: the session's
// own backend, else its Agent's, else (while it inherits the global default) the
// default Agent's. A caller passes no default for a row that never inherits one.
export function sessionAgentBackend(
  session: Pick<WorkbenchSession, 'agent_id' | 'agent_name' | 'agent_backend'>,
  agents: VibeAgentBrief[],
  defaultAgentName: string | null,
): string | null {
  const backend = session.agent_backend?.trim();
  if (backend) return backend;
  const agentName = session.agent_name?.trim() || null;
  const agent = agentName
    ? (session.agent_id ? agents.find((candidate) => candidate.id === session.agent_id) : undefined)
      ?? agents.find((candidate) => candidate.name === agentName)
    : defaultAgentName ? agents.find((candidate) => candidate.name === defaultAgentName) : undefined;
  return agent?.backend ?? null;
}

// Which Agent wrote one reply. Prefer authoritative backend fields (`author_id`,
// `author_name`, `author_display_state`) over client metadata. When the server
// marks `author_display_state === 'removed'` and `author_name` is empty, this
// message has no preserved snapshot and MUST fall back to `removedFallback`
// instead of borrowing the session's current or historical name.
export function messageAuthorAgent(
  message: Pick<WorkbenchMessage, 'author_name' | 'metadata'>
    & Partial<Pick<WorkbenchMessage, 'author_id' | 'author_display_state'>>,
  agents: VibeAgentBrief[],
  removedFallback?: string,
): { displayName: string; backend: string | null } | null {
  const metadata = (message.metadata ?? {}) as Record<string, unknown>;
  const text = (value: unknown) => (typeof value === 'string' ? value.trim() : '');
  const backendAuthorId = text(message.author_id);
  const metaAgentId = text(metadata.author_agent_id);
  const agentId = backendAuthorId || metaAgentId;
  const backend = text(metadata.author_backend);
  const displayState = text(message.author_display_state);
  const authorName = text(message.author_name);

  if (displayState === 'removed') {
    if (authorName && !isConfiguredAssistantId(authorName)) {
      return { displayName: authorName, backend: backend || null };
    }
    return removedFallback
      ? { displayName: removedFallback, backend: backend || null }
      : null;
  }

  if (!agentId && !backend) return null;
  const agent =
    (backendAuthorId ? agents.find((candidate) => candidate.id === backendAuthorId) : undefined)
    ?? (metaAgentId ? agents.find((candidate) => candidate.id === metaAgentId) : undefined);
  if (agent) {
    if (agent.archived && isDirectConfiguredAgentRow(agent)) {
      if (authorName && !isConfiguredAssistantId(authorName)) {
        return { displayName: authorName, backend: backend || agent.backend || null };
      }
      return {
        displayName: removedFallback ?? defaultRemovedAssistantLabel(),
        backend: backend || agent.backend || null,
      };
    }
    return { displayName: agentDisplayLabel(agent, removedFallback), backend: backend || agent.backend || null };
  }
  if (authorName && !isConfiguredAssistantId(authorName)) {
    return { displayName: authorName, backend: backend || null };
  }
  if (isConfiguredAssistantId(agentId) || isConfiguredAssistantId(backend)) {
    return removedFallback ? { displayName: removedFallback, backend: backend || null } : null;
  }
  if (!backend) return null;
  return { displayName: backend, backend };
}
