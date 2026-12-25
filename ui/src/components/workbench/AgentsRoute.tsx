import { Suspense, useCallback } from 'react';
import { useNavigate, useSearchParams } from 'react-router-dom';
import { Loader2 } from 'lucide-react';

import { useBots } from '../../context/BotsContext';
import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { agentsTabFromParam } from '../../lib/agentsViewMemory';
import { useIsDesktop } from '../../lib/useIsDesktop';
import { AgentsPage, IntelligencePage, PartnerAgentDetail } from '../../routePages';
import { CapabilityTabs } from './CapabilityTabs';

function DetailLoadingFallback() {
  return (
    <aside className="flex w-full items-center justify-center rounded-2xl border border-edge bg-surface p-5 py-12 shadow-elevation-0">
      <Loader2 className="size-5 animate-spin text-muted" />
    </aside>
  );
}

/**
 * Route controller for `/agents`:
 * - Bare `/agents` always opens 智能 (`IntelligencePage`); remembered tab memory
 *   no longer decides.
 * - `/agents?tab=running` (+ optional `&from=<handle>`) opens 运行中 (`AgentsPage`).
 * - `/agents?tab=definitions` opens Agent 模板 (`AgentsPage` without partners).
 * - `/agents?agent=<name>` opens a partner's settings (`AgentDetailPanel`) in
 *   Intelligence's right column on desktop (with Back and close restoring 额度,
 *   余额 and 模型网关) or one level down on a phone; a non-partner template name
 *   opens Agent 模板 with that template selected.
 * - Viewers (`!can_use_agents`) always see `IntelligencePage` in viewer mode
 *   with zero restricted requests.
 */
export function AgentsRoute() {
  const [searchParams] = useSearchParams();
  const navigate = useNavigate();
  const isDesktop = useIsDesktop();
  const { capabilities } = useInstanceAuthorization();
  const { bots, loaded: botsLoaded } = useBots();

  const tabParam = agentsTabFromParam(searchParams.get('tab'));
  const agentParam = searchParams.get('agent')?.trim() || null;

  const closeDesktopDetail = useCallback(() => {
    void navigate('/agents');
  }, [navigate]);

  const closePhoneDetail = useCallback(() => {
    const idx = (window.history.state as { idx?: unknown } | null)?.idx;
    if (typeof idx === 'number' && idx > 0) {
      void navigate(-1);
    } else {
      void navigate('/agents', { replace: true });
    }
  }, [navigate]);

  const handlePartnerRenamed = useCallback(
    (newName: string) => {
      void navigate(`/agents?agent=${encodeURIComponent(newName)}`, { replace: true });
    },
    [navigate],
  );

  // Viewers only ever see Intelligence in viewer mode (partners only, zero restricted calls).
  if (!capabilities.can_use_agents) {
    return <IntelligencePage topSlot={<CapabilityTabs />} />;
  }

  // Explicit `?tab=running` always opens 运行中 (with optional `&from=<handle>`).
  if (tabParam === 'running') {
    return <AgentsPage hidePartners />;
  }

  const matchedBot = agentParam ? bots.find((bot) => bot.agent_name === agentParam) ?? null : null;

  // Partner settings: reached via `/agents?agent=<partnerAgentName>` or legacy
  // links like `/agents?tab=definitions&agent=<partnerAgentName>`.
  if (agentParam && matchedBot) {
    if (!isDesktop) {
      return (
        <Suspense fallback={<DetailLoadingFallback />}>
          <PartnerAgentDetail
            agentName={matchedBot.agent_name}
            phone
            onClose={closePhoneDetail}
            onRenamed={handlePartnerRenamed}
          />
        </Suspense>
      );
    }
    return (
      <IntelligencePage
        topSlot={<CapabilityTabs />}
        selectedHandle={matchedBot.handle}
        detail={
          <Suspense fallback={<DetailLoadingFallback />}>
            <PartnerAgentDetail
              agentName={matchedBot.agent_name}
              onClose={closeDesktopDetail}
              onRenamed={handlePartnerRenamed}
            />
          </Suspense>
        }
      />
    );
  }

  // Explicit `?tab=definitions` (without a partner target) -> Agent 模板 without partners.
  if (tabParam === 'definitions') {
    return <AgentsPage hidePartners />;
  }

  // `/agents?agent=<name>` where `<name>` is not a live partner: wait briefly if
  // bots are still loading so a partner deep-link doesn't flash into templates;
  // once loaded, open Agent 模板 with that template selected.
  if (agentParam) {
    if (!botsLoaded) {
      return isDesktop ? <IntelligencePage topSlot={<CapabilityTabs />} /> : <DetailLoadingFallback />;
    }
    return <AgentsPage hidePartners />;
  }

  // Bare `/agents` always opens 智能.
  return <IntelligencePage topSlot={<CapabilityTabs />} />;
}
