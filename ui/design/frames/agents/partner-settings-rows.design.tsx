// Partner settings rows: 记忆文件夹 and 聊天应用 (P1, shipped on AgentsPage / AgentDetailPanel).
// Draws the real shipped `AgentsPageView` + `AgentDetailPanel` across the four required states
// (both groups & direct chats, connected with nothing bound, no chat app connected, main partner)
// on desktop (1440x900) and phone (390x844).
import type { ReactNode } from 'react';

import { AgentDetailPanel } from '@/components/workbench/AgentsPage';
import { AgentsPageView, type AgentsPageViewProps } from '@/components/workbench/AgentsPageView';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import type { VibeAgentBrief, VibeAgentFull } from '@/context/ApiContext';
import type { Bot, BotRooms } from '@/lib/bots';

import { frames } from '../../frame';
import { botLimitOf, demoBots, demoProjects, type WorkbenchFixtures } from '../../shell/fixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { consoleContentClass, consolePageClass } from '../skills/fixtures';
import { agentBrief, demoAgents } from './fixtures';

const asBot = (handle: string, displayName: string, builtin = false) => ({
  handle,
  display_name: displayName,
  builtin,
});

const agents: VibeAgentBrief[] = [
  ...demoAgents.map((agent) => {
    if (agent.name === 'vibey' || agent.name === 'main') {
      return {
        ...agent,
        model: 'claude-opus-5-6',
        reasoning_effort: 'high',
        speed: null,
        ...(agent.name === 'main' ? { bot: asBot('main', '', true) } : {}),
      };
    }
    return agent;
  }),
  agentBrief('cso', 'vibey', {
    model: 'claude-opus-5-6',
    reasoning_effort: 'high',
    speed: null,
    description: '依赖与权限的安全审计，每周汇报',
    bot: asBot('cso', '首席安全官'),
  }),
  agentBrief('pm', 'vibey', {
    model: 'claude-opus-5-6',
    reasoning_effort: 'medium',
    speed: null,
    description: '需求池整理与优先级',
    bot: asBot('pm', '产品经理'),
  }),
];

const PROMPT = '你负责依赖与权限的安全审计。每周一汇报一次：先列高危，再列建议。';

const full = (name: string): VibeAgentFull => {
  const agent = agents.find((each) => each.name === name);
  if (!agent) throw new Error(`no demo Agent ${name}`);
  return {
    ...agent,
    system_prompt: agent.source === 'builtin' ? null : PROMPT,
    metadata: agent.source === 'builtin' ? { builtin_default: true, lock_delete: true } : {},
    created_at: agent.updated_at,
  };
};

const baseModelMenus: Record<string, unknown> = {
  ...Object.fromEntries(
    ['vibey', 'claude', 'codex', 'opencode'].map((backend) => [
      `/api/models/agents/${backend}/models`,
      {
        ok: true,
        agent: {
          backend,
          mode: 'hub',
          catalog_models: [
            {
              id: 'claude-opus-5-6',
              display_name: 'Claude Opus 5.6',
              routeable: true,
              supports_reasoning: true,
              reasoning_efforts: ['low', 'medium', 'high'],
              fast_tier: 'offered',
            },
          ],
        },
      },
    ]),
  ),
  '/api/session': { remote: false },
};

const botsWithRooms = (roomsByHandle: Record<string, BotRooms>): Bot[] =>
  demoBots.map((bot) => ({
    ...bot,
    rooms: roomsByHandle[bot.handle] ?? { groups: 0, direct: 0 },
  }));

const makeFixtures = ({
  roomsByHandle,
  enabledPlatforms,
}: {
  roomsByHandle: Record<string, BotRooms>;
  enabledPlatforms: string[];
}): WorkbenchFixtures => ({
  projects: demoProjects,
  bots: botsWithRooms(roomsByHandle),
  api: {
    ...baseModelMenus,
    '/api/config': {
      platform: enabledPlatforms[0] ?? 'avibe',
      platforms: { enabled: enabledPlatforms },
      ...(enabledPlatforms.includes('slack') ? { slack: { has_bot_token: true } } : {}),
      ...(enabledPlatforms.includes('lark') ? { lark: { app_id: 'cli_demo', has_app_secret: true } } : {}),
    },
    ...Object.fromEntries(
      demoBots.map((bot) => [
        `/api/bots/${bot.handle}/card`,
        {
          ok: true,
          card: {
            handle: bot.handle,
            session_id: bot.session_id,
            directory: `/Users/lin/.avibe/bots/${bot.handle}`,
            rooms: roomsByHandle[bot.handle] ?? { groups: 0, direct: 0 },
            running_count: 0,
            wait_count: 0,
            waits: [],
          },
        },
      ]),
    ),
  },
});

const bothFixtures = makeFixtures({
  roomsByHandle: {
    main: { groups: 1, direct: 0 },
    cso: { groups: 2, direct: 1 },
    pm: { groups: 0, direct: 0 },
  },
  enabledPlatforms: ['slack', 'lark'],
});

const noneBoundFixtures = makeFixtures({
  roomsByHandle: {
    main: { groups: 1, direct: 0 },
    cso: { groups: 2, direct: 1 },
    pm: { groups: 0, direct: 0 },
  },
  enabledPlatforms: ['slack'],
});

const noPlatformFixtures = makeFixtures({
  roomsByHandle: {
    main: { groups: 0, direct: 0 },
    cso: { groups: 0, direct: 0 },
    pm: { groups: 0, direct: 0 },
  },
  enabledPlatforms: [],
});

const noop = () => undefined;
const settled = () => Promise.resolve();

const desktop = (content: ReactNode) => () => (
  <div className="flex h-full">
    <div className="h-full w-62 shrink-0">
      <SidebarColumn>
        <WorkbenchSidebar />
      </SidebarColumn>
    </div>
    <div className={consolePageClass}>
      <div className={consoleContentClass}>{content}</div>
    </div>
  </div>
);

const phone = (content: ReactNode) => () => (
  <div className={consolePageClass}>
    <div className={consoleContentClass}>{content}</div>
  </div>
);

const panel = (agent: VibeAgentFull) => (
  <AgentDetailPanel
    agent={agent}
    isDefault={false}
    canEdit
    canRun
    onChange={settled}
    onSetDefault={settled}
    onRename={settled}
    onDelete={noop}
    onClose={noop}
  />
);

const page = (selectedName: string, bots: Bot[], props: Partial<AgentsPageViewProps> = {}) => {
  const botAgents = new Set(bots.map((bot) => bot.agent_name));
  const listed = agents.filter((agent) => !botAgents.has(agent.name));
  return (
    <AgentsPageView
      tabs={['definitions', 'running']}
      activeTab="definitions"
      runningCount={1}
      onSelectTab={noop}
      loading={false}
      onRefresh={noop}
      canEdit
      onGlobalPrompts={noop}
      search=""
      onSearchChange={noop}
      backendFilter="all"
      onBackendFilterChange={noop}
      bots={bots}
      botCount={bots.length}
      agentCount={listed.length}
      botLimit={botLimitOf(bots)}
      mainBot={bots.find((bot) => bot.builtin) ?? null}
      onAddBot={noop}
      agents={listed}
      defaultAgentName="vibey"
      withoutModel={new Set()}
      selectedName={selectedName}
      onSelect={noop}
      importing={null}
      onImport={noop}
      onNewAgent={noop}
      detailOpen={false}
      detail={panel(full(selectedName))}
      {...props}
    />
  );
};

const designFrames = frames([
  {
    name: 'both-desktop',
    title: '伙伴设置 · 记忆文件夹与聊天应用（2 个群和 1 个私聊，桌面）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents',
    fixtures: bothFixtures,
    render: desktop(page('cso', bothFixtures.bots!)),
  },
  {
    name: 'both-phone',
    title: '伙伴设置 · 记忆文件夹与聊天应用（2 个群和 1 个私聊，手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/agents',
    fixtures: bothFixtures,
    render: phone(page('cso', bothFixtures.bots!, { detailOpen: true })),
  },
  {
    name: 'none-bound-desktop',
    title: '伙伴设置 · 记忆文件夹与聊天应用（已接入平台但未绑定，桌面）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents',
    fixtures: noneBoundFixtures,
    render: desktop(page('pm', noneBoundFixtures.bots!)),
  },
  {
    name: 'none-bound-phone',
    title: '伙伴设置 · 记忆文件夹与聊天应用（已接入平台但未绑定，手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/agents',
    fixtures: noneBoundFixtures,
    render: phone(page('pm', noneBoundFixtures.bots!, { detailOpen: true })),
  },
  {
    name: 'no-platform-desktop',
    title: '伙伴设置 · 记忆文件夹与聊天应用（还没有接入聊天应用，桌面）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents',
    fixtures: noPlatformFixtures,
    render: desktop(page('cso', noPlatformFixtures.bots!)),
  },
  {
    name: 'no-platform-phone',
    title: '伙伴设置 · 记忆文件夹与聊天应用（还没有接入聊天应用，手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/agents',
    fixtures: noPlatformFixtures,
    render: phone(page('cso', noPlatformFixtures.bots!, { detailOpen: true })),
  },
  {
    name: 'main-desktop',
    title: '主伙伴设置 · 记忆文件夹与聊天应用（桌面）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents',
    fixtures: bothFixtures,
    render: desktop(page('main', bothFixtures.bots!)),
  },
  {
    name: 'main-phone',
    title: '主伙伴设置 · 记忆文件夹与聊天应用（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/agents',
    fixtures: bothFixtures,
    render: phone(page('main', bothFixtures.bots!, { detailOpen: true })),
  },
]);

export default designFrames;
