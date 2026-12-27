// Shared scene wrapper component for `intelligence.design.tsx`.
// Kept in its own component-only file so `.design.tsx` satisfies react-refresh lint.
import { useTranslation } from 'react-i18next';

import { AgentDetailPanel } from '@/components/workbench/AgentsPage';
import {
  IntelligencePageView,
  deriveBalanceRows,
  deriveGatewaySummary,
  deriveIntelligenceSubtitle,
  derivePartnerRows,
  deriveQuotaRows,
} from '@/components/workbench/intelligence';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import type { VibeAgentFull } from '@/context/ApiContext';
import type { ModelBotStatus } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';

const noop = () => undefined;
const settled = () => Promise.resolve();

export function IntelligenceScene({
  wide = false,
  bots,
  statuses,
  sources,
  quota,
  balance,
  running = 9,
  templates = 5,
  role = 'owner',
  selectedHandle = null,
  selectedAgent = null,
  modelLabels,
  now,
}: {
  wide?: boolean;
  bots: readonly Bot[];
  statuses: readonly ModelBotStatus[] | null;
  sources: readonly Source[] | null;
  quota: QuotaSummary | null;
  balance: BalanceSummary | null;
  running?: number | null;
  templates?: number | null;
  role?: 'owner' | 'member' | 'viewer';
  selectedHandle?: string | null;
  selectedAgent?: VibeAgentFull | null;
  modelLabels: Readonly<Record<string, string>>;
  now: number;
}) {
  const { t } = useTranslation();
  const displayName = (bot: Bot) =>
    bot.display_name.trim() || (bot.builtin ? t('bots.mainDefaultName') : bot.handle);
  const canManageBots = role === 'owner';
  const canReadModels = role !== 'viewer';
  const canReadRunning = role !== 'viewer';
  const canReadTemplates = role !== 'viewer';

  const partners = derivePartnerRows({
    bots,
    botStatuses: canReadModels ? statuses : null,
    agents: [],
    sources: canReadModels ? sources : null,
    balanceSummary: canReadModels ? balance : null,
    sourcesReady: canReadModels && sources !== null,
    displayName,
    modelLabels,
    now,
  });
  const quotaRows = canReadModels ? deriveQuotaRows(quota, now) : [];
  const balanceRows = canReadModels ? deriveBalanceRows(balance, now) : [];
  const gateway = deriveGatewaySummary(canReadModels ? sources : null);
  const subtitle = deriveIntelligenceSubtitle({
    canReadModels,
    partners,
    botStatuses: canReadModels ? statuses : null,
    botStatusesReady: canReadModels && statuses !== null,
    sourcesReady: canReadModels && sources !== null,
    sourcesCount: sources?.length ?? 0,
    quotaRows,
    balanceSummary: canReadModels ? balance : null,
  });

  // Render the shipped AgentDetailPanel in the desktop right column rather than a custom stub.
  const detail = selectedAgent ? (
    <AgentDetailPanel
      agent={selectedAgent}
      isDefault={false}
      canEdit
      canRun
      onChange={settled}
      onSetDefault={settled}
      onRename={settled}
      onDelete={noop}
      onClose={noop}
    />
  ) : undefined;

  const content = (
    <IntelligencePageView
      wide={wide}
      subtitle={subtitle}
      partners={partners}
      quota={quotaRows}
      balance={balanceRows}
      gateway={gateway}
      running={running}
      templates={templates}
      now={now}
      canManageBots={canManageBots}
      canReadModels={canReadModels}
      canReadRunning={canReadRunning}
      canReadTemplates={canReadTemplates}
      selectedHandle={selectedHandle}
      detail={detail}
      onGlobalPrompts={canReadTemplates ? () => {} : undefined}
    />
  );

  if (wide) return content;
  return <div className="min-h-full bg-background px-4 py-3">{content}</div>;
}
