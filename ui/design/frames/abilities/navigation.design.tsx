// The four Abilities entries (智能 / 通讯录 / 技能 / 保险库) rendered by the shipped
// `WorkbenchSidebar` and `CapabilityTabs` components on desktop and phone, including
// active states on sub-routes (`/harness` lighting 通讯录, `/balance/:id` lighting 智能)
// and viewer capability filtering.
import { CapabilityTabs } from '@/components/workbench/CapabilityTabs';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from '@/context/InstanceAuthorizationContext';
import { DENIED_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { frames } from '../../frame';
import { demoProjects, mainBot } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { workbenchFixtures } from '../workbench/fixtures';

const baseFixtures = workbenchFixtures({}, { projects: demoProjects, bots: [mainBot] });

const viewerAuth: InstanceAuthorizationValue = {
  remote: true,
  instanceKind: null,
  instanceRole: 'viewer',
  capabilities: {
    ...DENIED_INSTANCE_CAPABILITIES,
    can_read_instance: true,
    can_use_show_pages: true,
  },
};

const renderSidebar = () => (
  <SidebarColumn>
    <WorkbenchSidebar />
  </SidebarColumn>
);

const renderViewerSidebar = () => (
  <InstanceAuthorizationContext.Provider value={viewerAuth}>
    <SidebarColumn>
      <WorkbenchSidebar />
    </SidebarColumn>
  </InstanceAuthorizationContext.Provider>
);

const renderPhoneStrip = () => (
  <div className="min-h-full bg-background px-4 py-4">
    <CapabilityTabs />
  </div>
);

const renderViewerPhoneStrip = () => (
  <InstanceAuthorizationContext.Provider value={viewerAuth}>
    <div className="min-h-full bg-background px-4 py-4">
      <CapabilityTabs />
    </div>
  </InstanceAuthorizationContext.Provider>
);

const designFrames = frames([
  {
    name: 'sidebar-intelligence',
    title: '能力侧边栏 · 智能选中（/agents）',
    width: 248,
    height: 640,
    status: 'shipped',
    route: '/agents',
    fixtures: baseFixtures,
    render: renderSidebar,
  },
  {
    name: 'sidebar-contacts',
    title: '能力侧边栏 · 通讯录选中（/contacts）',
    width: 248,
    height: 640,
    status: 'shipped',
    route: '/contacts',
    fixtures: baseFixtures,
    render: renderSidebar,
  },
  {
    name: 'sidebar-harness-lights-contacts',
    title: '能力侧边栏 · 定时和等待亮通讯录（/harness）',
    width: 248,
    height: 640,
    status: 'shipped',
    route: '/harness',
    fixtures: baseFixtures,
    render: renderSidebar,
  },
  {
    name: 'sidebar-balance-lights-intelligence',
    title: '能力侧边栏 · 余额页亮智能（/balance/bal_1）',
    width: 248,
    height: 640,
    status: 'shipped',
    route: '/balance/bal_1',
    fixtures: baseFixtures,
    render: renderSidebar,
  },
  {
    name: 'sidebar-viewer',
    title: '能力侧边栏 · 查看者只见智能与通讯录',
    width: 248,
    height: 640,
    status: 'shipped',
    route: '/contacts',
    fixtures: baseFixtures,
    render: renderViewerSidebar,
  },
  {
    name: 'phone-strip-intelligence',
    title: '能力手机条 · 智能选中（/agents）',
    width: 390,
    height: 88,
    status: 'shipped',
    route: '/agents',
    fixtures: baseFixtures,
    render: renderPhoneStrip,
  },
  {
    name: 'phone-strip-contacts',
    title: '能力手机条 · 通讯录选中（/contacts）',
    width: 390,
    height: 88,
    status: 'shipped',
    route: '/contacts',
    fixtures: baseFixtures,
    render: renderPhoneStrip,
  },
  {
    name: 'phone-strip-harness-lights-contacts',
    title: '能力手机条 · 定时和等待亮通讯录（/harness）',
    width: 390,
    height: 88,
    status: 'shipped',
    route: '/harness',
    fixtures: baseFixtures,
    render: renderPhoneStrip,
  },
  {
    name: 'phone-strip-viewer',
    title: '能力手机条 · 查看者只见智能与通讯录',
    width: 390,
    height: 88,
    status: 'shipped',
    route: '/contacts',
    fixtures: baseFixtures,
    render: renderViewerPhoneStrip,
  },
]);

export default designFrames;
