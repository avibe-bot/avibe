// Public documentation screenshots (avibe-bot/avibe-docs): one shipped frame per screenshot,
// rendered from the product's own components and tokens so docs captures stay reproducible in CI.
import { AgentsPage } from '@/components/workbench/AgentsPage';
import { VaultsPage } from '@/components/workbench/VaultsPage';
import { Workbench } from '@/components/Workbench';

import { frames } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { agentsApi } from '../agents/fixtures';
import { homeFactsApi, workbenchFixtures } from '../workbench/fixtures';
import { DocsIntelligenceScene, DocsWaitsScene } from './DocsScenes';
import {
  anyLanguageConfig,
  docsAgents,
  docsBots,
  docsGraphFixtures,
  docsIntelligenceFixtures,
  docsMainBotFixtures,
  docsProjects,
  docsSessionsByProject,
  docsStartWorkbenchFixtures,
  docsVaultsFixtures,
  docsWaitsFixtures,
} from './fixtures';

const homeFixtures = workbenchFixtures(
  {
    ...agentsApi(undefined, docsAgents),
    ...homeFactsApi({ model: true, push: false, computerUse: false, chatApps: true, paired: true }),
    '/api/config': {
      ...anyLanguageConfig,
      platforms: { ...anyLanguageConfig.platforms, enabled: ['slack'] },
    },
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2, ses_lumen_signin: 1 },
    desktopShell: true,
  },
);

const designFrames = frames([
  {
    name: 'agents',
    title: 'Docs · Intelligence overview (concepts/agent-os)',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents',
    fixtures: docsIntelligenceFixtures,
    render: () => <DocsIntelligenceScene />,
  },
  {
    name: 'bots-agents',
    title: 'Docs · Intelligence with Bot settings open (concepts/bots)',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents?agent=security',
    fixtures: docsIntelligenceFixtures,
    render: () => <DocsIntelligenceScene withSelectedBot />,
  },
  {
    name: 'agents-graph',
    title: 'Docs · Intelligence Running graph (concepts/agent-os)',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/agents?tab=running',
    fixtures: docsGraphFixtures,
    click: ['role=radio[name="{t:agents.graph.filters.withHistory}"]'],
    render: () => <DesktopScreen page={<AgentsPage />} />,
  },
  {
    name: 'harness-tasks',
    title: 'Docs · Timers & waits with Task open (concepts/harness)',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/harness?task=task_monday_brief',
    fixtures: docsWaitsFixtures,
    render: () => <DocsWaitsScene openKind="task" />,
  },
  {
    name: 'harness-watches',
    title: 'Docs · Timers & waits with Watch open (concepts/harness)',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/harness?watch=watch_preview_ci',
    fixtures: docsWaitsFixtures,
    render: () => <DocsWaitsScene openKind="watch" />,
  },
  {
    name: 'vaults',
    title: 'Docs · Vaults inventory (concepts/vaults)',
    width: 1440,
    height: 900,
    status: 'shipped',
    themes: ['light'],
    route: '/vaults',
    fixtures: docsVaultsFixtures,
    render: () => <DesktopScreen page={<VaultsPage />} />,
  },
  {
    name: 'workbench-home',
    title: 'Docs · Workbench home (concepts/workbench)',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/',
    fixtures: homeFixtures,
    wait: 150,
    render: () => <DesktopScreen page={<Workbench />} />,
  },
  {
    name: 'workbench-main-bot',
    title: 'Docs · Main Bot conversation (agents/vibey)',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: docsMainBotFixtures,
    render: () => <DesktopScreen />,
  },
  {
    name: 'bots-strip',
    title: 'Docs · Bots strip hover card (concepts/bots)',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/chat/ses_main',
    fixtures: docsMainBotFixtures,
    hover: '[data-bot-handle="launch"]',
    hoverWait: 5_500,
    render: () => <DesktopScreen />,
  },
  {
    name: 'start-workbench',
    title: 'Docs · Landing Workbench conversation (index)',
    width: 1280,
    height: 720,
    status: 'shipped',
    themes: ['light'],
    route: '/chat/ses_main',
    fixtures: docsStartWorkbenchFixtures,
    render: () => <DesktopScreen />,
  },
]);

export default designFrames;
