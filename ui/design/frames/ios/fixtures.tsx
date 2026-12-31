// The Live Activity states the I5 frames draw (ui/design: ios/live-activity/*), in the frame's language.
import { BotAvatar } from '@/components/ui/bot-avatar';

import { useDraft } from '../../kit/draft';
import { IslandCompact, IslandExpanded, IslandMinimal, LiveActivityCard, type TurnActivity } from '../../kit/live-activity';

/** The states in the frame's language (kit copy is draft copy, written inline in both). */
function useActivities() {
  const t = useDraft();
  // A temporary Agent's conversation: its title, and the Agent's own name under it.
  const agent = 'vibey';
  const title = t('本周新增依赖的高危漏洞审计', 'Audit new dependencies for high-severity CVEs');
  const base = { agent, title };
  // A partner's conversation, its main chat or one of its topics: the partner alone.
  const partner = { agent: t('产品经理', 'Product Manager'), elapsed: '', partner: true };
  return {
    working: { ...base, phase: 'working', elapsed: '42:10' },
    needsYou: { ...base, phase: 'needsYou', elapsed: '43:02' },
    done: { ...base, phase: 'done', elapsed: '', took: t('47 分钟', '47 min') },
    failed: { ...base, phase: 'failed', elapsed: '', took: t('10 分钟', '10 min') },
    stopped: { ...base, phase: 'stopped', elapsed: '', took: t('12 分钟', '12 min') },
    stale: { ...base, phase: 'working', elapsed: '42:10', staleSince: '9:31' },
    partnerWorking: { ...partner, phase: 'working' },
    partnerNeedsYou: { ...partner, phase: 'needsYou' },
    partnerInterrupted: { ...partner, phase: 'failed' },
    partnerStopped: { ...partner, phase: 'stopped' },
    partnerStale: { ...partner, phase: 'working', staleSince: '17:20' },
    // The partner's own picture in the mark's place, its name, and the state alone (shown 2026-12-31).
    partnerFaceWorking: {
      agent: t('歪比', 'Vibey'), elapsed: '', partner: true, phase: 'working', bare: true,
      face: (size: number) => <BotAvatar avatar={{ kind: 'mascot' }} name="Vibey" size={size} />,
    },
    // The same partner's card as it is today, for the comparison: a clock, and a last card when it ends.
    partnerTodayWorking: { phase: 'working', agent: partner.agent, elapsed: '42:10' },
    partnerTodayDone: { phase: 'done', agent: partner.agent, elapsed: '', took: t('47 分钟', '47 min') },
  } satisfies Record<string, TurnActivity>;
}
export type StateName = keyof ReturnType<typeof useActivities>;

export function Card({ state }: { state: StateName }) {
  return <LiveActivityCard activity={useActivities()[state]} />;
}
export function Compact({ state }: { state: StateName }) {
  return <IslandCompact activity={useActivities()[state]} />;
}
export function Minimal({ state }: { state: StateName }) {
  return <IslandMinimal activity={useActivities()[state]} />;
}
export function Expanded({ state }: { state: StateName }) {
  return <IslandExpanded activity={useActivities()[state]} />;
}

