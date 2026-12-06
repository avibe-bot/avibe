// How a chat session names its Agent. The Agent row is matched by id first and by
// name only as a fallback, so a session whose Agent was renamed still reads back
// under the current display name while a stale catalog entry cannot claim it.
// Pure so the precedence is asserted without mounting the page
// (see ChatArchivedReadOnly.test.tsx).
import type { VibeAgentBrief, WorkbenchMessage, WorkbenchSession } from '../../context/ApiContext';
import { agentDisplayLabel, isConfiguredAssistantId } from '../../lib/agentBackends';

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
  if (agent) return agentDisplayLabel(agent, removedFallback);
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

// Which Agent wrote one reply. A reply records that Agent's id and backend
// (``author_agent_id``, ``author_backend`` in its metadata), so a session switched to
// another Agent (say from Codex to Vibey) keeps its earlier replies under the Agent
// that wrote them. The recorded identity is authoritative: the name comes from the
// catalog by that id, else the name recorded with the reply, so neither a reused name
// nor a missing catalog or route (a read-only viewer) can misattribute it. ``null``
// for a reply that records neither (written before replies recorded it), which reads
// as the session's Agent, as before.
export function messageAuthorAgent(
  message: Pick<WorkbenchMessage, 'author_name' | 'metadata'>,
  agents: VibeAgentBrief[],
  removedFallback?: string,
): { displayName: string; backend: string | null } | null {
  const metadata = (message.metadata ?? {}) as Record<string, unknown>;
  const text = (value: unknown) => (typeof value === 'string' ? value.trim() : '');
  const agentId = text(metadata.author_agent_id);
  const backend = text(metadata.author_backend);
  if (!agentId && !backend) return null;
  const agent = agentId ? agents.find((candidate) => candidate.id === agentId) : undefined;
  if (agent) {
    return { displayName: agentDisplayLabel(agent, removedFallback), backend: backend || agent.backend || null };
  }
  const authorName = text(message.author_name);
  if (authorName && !isConfiguredAssistantId(authorName)) {
    return { displayName: authorName, backend: backend || null };
  }
  if (isConfiguredAssistantId(agentId) || isConfiguredAssistantId(backend)) {
    return removedFallback ? { displayName: removedFallback, backend: backend || null } : null;
  }
  if (!backend) return null;
  return { displayName: backend, backend };
}
