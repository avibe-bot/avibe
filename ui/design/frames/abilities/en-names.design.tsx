// SCRATCH, never merged: the English name of 智能, for a choice. The shipped sidebar and the phone's strip of
// the four entries, with three names in the first place: Intelligence (what ships), AI, Minds. Render with
// `--lang en`.
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';

import { frames, type FrameSpec } from '../../frame';
import { demoProjects, mainBot } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { workbenchFixtures } from '../workbench/fixtures';

const base = workbenchFixtures({}, { projects: demoProjects, bots: [mainBot] });
const named = (name: string) => ({ ...base, copy: { 'nav.abilities.intelligence': { zh: '智能', en: name } } });

const pair = (id: string, name: string): FrameSpec[] => [
  {
    name: `sidebar-${id}`, title: `Sidebar · ${name}`, width: 248, height: 640, status: 'proposed', route: '/agents', fixtures: named(name),
    render: () => (
      <SidebarColumn>
        <WorkbenchSidebar />
      </SidebarColumn>
    ),
  },
  {
    name: `strip-${id}`, title: `Phone strip · ${name}`, width: 390, height: 96, status: 'proposed', route: '/agents', fixtures: named(name),
    render: () => (
      <div className="min-h-full bg-background px-4 py-4">
        <CapabilityTabs />
      </div>
    ),
  },
];

export default frames([...pair('intelligence', 'Intelligence'), ...pair('ai', 'AI'), ...pair('minds', 'Minds')]);
