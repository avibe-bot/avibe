import { HealthRequestCardView, HealthRequestRetiredCardView } from '@/components/health/HealthRequest';
import en from '@/i18n/en.json';
import type { HealthViewState } from '@/lib/healthRequests';
import { frames } from '../../frame';
import { copyFor } from '../desktop/instances-fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const states: HealthViewState[] = ['authorize', 'waiting', 'claimed', 'connected', 'succeeded', 'declined', 'failed', 'canceled', 'expired', 'needsUpdate'];
const designFrames = frames([
  { name: 'phone', title: 'Health request · iPhone authorization', width: 402, height: 360, status: 'shipped', fixtures: workbenchFixtures(), render: () => <div className="p-6"><HealthRequestCardView state="authorize" /></div> },
  { name: 'recovery', title: 'Health request · connection and recovery', width: 402, height: 1250, status: 'shipped', fixtures: workbenchFixtures(), render: () => <div className="flex flex-col gap-4 p-6"><HealthRequestCardView state="authorize" busy busyPhase="pairing" /><HealthRequestCardView state="authorize" busy busyPhase="native" /><HealthRequestCardView state="authorize" busy busyPhase="unresponsive" /><HealthRequestCardView state="failed" retryable /><HealthRequestCardView state="connected" /></div> },
  { name: 'desktop', title: 'Health request · waiting for iPhone', width: 808, height: 240, status: 'shipped', fixtures: workbenchFixtures(), render: () => <div className="p-6"><HealthRequestCardView state="waiting" /></div> },
  { name: 'states', title: 'Health request · server states and connection receipt', width: 808, height: 1250, status: 'shipped', fixtures: workbenchFixtures(), render: () => <div className="flex flex-col gap-2 p-6">{states.map(state => <HealthRequestCardView key={state} state={state} />)}<HealthRequestCardView state="waiting" operation="health.refresh" /></div> },
  ...(['zh', 'en'] as const).map((lang) => ({
    name: `retired-${lang}`,
    title: `Health request · retired historical card (${lang})`,
    width: 402,
    height: 200,
    status: 'shipped' as const,
    themes: ['light', 'dark'] as ('light' | 'dark')[],
    fixtures: workbenchFixtures({}, lang === 'en' ? { copy: copyFor(en) } : {}),
    render: () => <div className="p-6"><HealthRequestRetiredCardView /></div>,
  })),
]);

export default designFrames;
