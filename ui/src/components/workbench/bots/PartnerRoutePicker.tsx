import { Skeleton } from '../../ui/skeleton';
import { AgentRoutePicker } from '../AgentRoutePicker';
import type { PartnerRoute } from './usePartnerRoute';

/** The partner's own model, effort and speed, picked for the partner: what its chat's composer shows,
 *  where there is no chat yet. A block holds the place until it is read. */
export function PartnerRoutePicker({ route, shortcutEnabled, onReturnFocus }: {
  route: PartnerRoute;
  shortcutEnabled: boolean;
  onReturnFocus: () => void;
}) {
  const { session, agent, saving, change } = route;
  if (!session) return <Skeleton data-route-picker-skeleton className="h-6 w-36 rounded-full" />;
  return (
    <AgentRoutePicker
      presentation="compact"
      agentLocked
      value={session}
      agents={agent ? [agent] : []}
      onChange={change}
      saving={saving}
      allowedBackends={session.agent_backend ? [session.agent_backend] : undefined}
      align="end"
      triggerClassName="max-w-[min(60vw,360px)]"
      speed={session.speed ?? null}
      onSpeedChange={(speed) => change({ speed })}
      shortcutEnabled={shortcutEnabled}
      onReturnFocus={onReturnFocus}
    />
  );
}
