import type { TFunction } from 'i18next';
import { agentDisplayLabel, isConfiguredAssistantId } from './agentBackends';
import { displayEffortForMenu, type EffortMenuRef } from './effortOptions';
import { knownEffortMenus } from './modelLabelMemory';

type AgentLike = {
  name: string;
  backend?: string | null;
  display_name?: string | null;
  backend_display_name?: string | null;
  model?: string | null;
  reasoning_effort?: string | null;
};
type ScopeRouting = { agent_name?: string | null; model?: string | null; reasoning_effort?: string | null } | null | undefined;

/**
 * The route a channel, topic, or DM user actually runs, as one line for its settings row.
 *
 * A scope's own model and effort win over its Agent's, and a scope that names
 * none of them runs the default Agent as it is, which the line marks as the
 * default — the same reading the route picker shows when the row is expanded.
 */
export function scopeRouteSummary(
  routing: ScopeRouting,
  agentsByName: Record<string, AgentLike>,
  defaultAgentName: string | null | undefined,
  t: TFunction,
  effortMenusByBackend?: Record<string, Record<string, EffortMenuRef>>,
): string {
  const inherited = !routing?.agent_name && !routing?.model && !routing?.reasoning_effort;
  const agentName = routing?.agent_name || defaultAgentName || '';
  const agent = agentsByName[agentName];
  const model = routing?.model || agent?.model || '';
  const rawEffort = routing?.reasoning_effort || agent?.reasoning_effort || '';
  const backend = agent?.backend ?? null;
  const menus = backend && effortMenusByBackend && Object.prototype.hasOwnProperty.call(effortMenusByBackend, backend)
    ? effortMenusByBackend[backend]
    : knownEffortMenus(backend);
  const effort = displayEffortForMenu(rawEffort, model, menus) ?? '';
  const agentLabel = agent
    ? agentDisplayLabel(agent, t('common.removedAssistant'))
    : isConfiguredAssistantId(agentName)
      ? t('common.removedAssistant')
      : agentName;
  const route = [agentLabel, model].filter(Boolean).join('/');
  const parts = [
    inherited ? t('common.default') : '',
    route,
    effort ? t(`chat.picker.effortOptions.${effort}`, { defaultValue: effort }) : '',
  ];
  return parts.filter(Boolean).join(' · ');
}
