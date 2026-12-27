// Agent template panels and Bot removal confirmation (shipped).
// Partner list frames moved to `abilities/intelligence.design.tsx`; these frames keep the
// template-side states (`agent`, `default-agent`, `remove-bot`, `after-remove`, `phone-agent-at-limit`).
import type { ReactNode } from 'react';

import { AgentDetailPanel } from '@/components/workbench/AgentsPage';
import { AgentsPageView, type AgentsPageViewProps } from '@/components/workbench/AgentsPageView';
import { RemoveBotDialog } from '@/components/workbench/bots/RemoveBotDialog';
import { WorkbenchSidebar } from '@/components/workbench/WorkbenchSidebar';
import type { VibeAgentBrief, VibeAgentFull } from '@/context/ApiContext';
import type { Bot } from '@/lib/bots';

import { frames } from '../../frame';
import { demoBots, demoProjects, type WorkbenchFixtures } from '../../shell/fixtures';
import { fullTeam } from '../../shell/teamFixtures';
import { SidebarColumn } from '../../shell/SidebarColumn';
import { consoleContentClass, consolePageClass } from '../skills/fixtures';
import { agentBrief, demoAgents } from './fixtures';

// ── Data ─────────────────────────────────────────────────────────────────────

const asBot = (handle: string, displayName: string) => ({ handle, display_name: displayName, builtin: false });

/** The demo install, plus the Agents behind the user's two Bots and one Vibey Agent that could become one. */
const agents: VibeAgentBrief[] = [
  ...demoAgents.map((agent) => {
    if (agent.name === 'vibey' || agent.name === 'main') return { ...agent, model: 'gpt-6-astra', reasoning_effort: 'high' };
    if (agent.name === 'slack-triage') return { ...agent, enabled: false };
    return agent;
  }),
  agentBrief('cso', 'vibey', { model: 'gpt-6-astra', reasoning_effort: 'high', description: '依赖与权限的安全审计，每周汇报', bot: asBot('cso', '首席安全官') }),
  agentBrief('pm', 'vibey', { model: 'gpt-6-astra', reasoning_effort: 'medium', description: '需求池整理与优先级', bot: asBot('pm', '产品经理') }),
  agentBrief('researcher', 'vibey', { model: 'gpt-6-astra', reasoning_effort: 'medium', description: '查资料、比较方案，写成一页结论' }),
];

/** After the security lead is removed from Bots: its Agent is an ordinary Agent again (D1 keeps its
 *  conversation and memory, hidden until it is a Bot again). */
const afterRemoval = agents.map((agent) => (agent.name === 'cso' ? { ...agent, bot: null } : agent));

const PROMPT = '你负责依赖与权限的安全审计。每周一汇报一次：先列高危，再列建议。';

const full = (name: string, rows: VibeAgentBrief[] = agents): VibeAgentFull => {
  const agent = rows.find((each) => each.name === name);
  if (!agent) throw new Error(`no demo Agent ${name}`);
  return {
    ...agent,
    system_prompt: agent.source === 'builtin' ? null : PROMPT,
    metadata: agent.source === 'builtin' ? { builtin_default: true, lock_delete: true } : {},
    created_at: agent.updated_at,
  };
};

const efforts = (...values: string[]) => values.map((value) => ({ value, label: value }));

/** Each backend's model menu as a Direct-mode install reads it. */
const modelMenus: Record<string, unknown> = {
  ...Object.fromEntries(
    ['vibey', 'claude', 'codex', 'opencode'].map((backend) => [`/api/models/agents/${backend}/models`, { ok: true, agent: { backend, mode: 'direct' } }]),
  ),
  '/api/claude/models': {
    ok: true,
    models: ['claude-opus-5-5', 'claude-sonnet-5-5'],
    reasoning_options: { 'claude-opus-5-5': efforts('low', 'medium', 'high', 'max'), 'claude-sonnet-5-5': efforts('low', 'medium', 'high') },
  },
  '/api/config': { platform: 'slack', platforms: { enabled: ['slack'] }, slack: { has_bot_token: true } },
  ...Object.fromEntries(
    demoBots.map((bot) => [
      `/api/bots/${bot.handle}/card`,
      {
        ok: true,
        card: {
          handle: bot.handle,
          session_id: bot.session_id,
          directory: `/Users/lin/.avibe/bots/${bot.handle}`,
          rooms: { groups: bot.handle === 'cso' ? 2 : 0, direct: bot.handle === 'cso' ? 1 : 0 },
          running_count: 0,
          wait_count: 0,
          waits: [],
        },
      },
    ]),
  ),
};

const team: WorkbenchFixtures = { projects: demoProjects, bots: demoBots, api: modelMenus };
const atLimit: WorkbenchFixtures = { projects: demoProjects, bots: fullTeam, api: modelMenus };
const removed: WorkbenchFixtures = { projects: demoProjects, bots: demoBots.filter((bot) => bot.handle !== 'cso'), api: modelMenus };

const cso = demoBots.find((bot) => bot.handle === 'cso') as Bot;

// ── Layout ───────────────────────────────────────────────────────────────────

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

const noop = () => undefined;
const settled = () => Promise.resolve();

/** The page as `AgentsPage` hands it to its view: only the Agents that are not Bots. */
const page = ({
  rows = agents,
  bots = demoBots,
  ...props
}: Partial<AgentsPageViewProps> & { rows?: VibeAgentBrief[]; bots?: Bot[] | null }) => {
  const botAgents = new Set((bots ?? []).map((bot) => bot.agent_name));
  const listed = rows.filter((agent) => !botAgents.has(agent.name) && !(bots === null && agent.bot));
  return (
    <AgentsPageView
      tabs={['definitions', 'running']}
      activeTab="definitions"
      runningCount={2}
      onSelectTab={noop}
      loading={false}
      onRefresh={noop}
      canEdit
      onGlobalPrompts={noop}
      search=""
      onSearchChange={noop}
      backendFilter="all"
      onBackendFilterChange={noop}
      agentCount={listed.length}
      agents={listed}
      defaultAgentName="vibey"
      withoutModel={new Set()}
      selectedName={null}
      onSelect={noop}
      importing={null}
      onImport={noop}
      onNewAgent={noop}
      detailOpen={false}
      {...props}
    />
  );
};

const panel = (agent: VibeAgentFull, isDefault = false) => (
  <AgentDetailPanel
    agent={agent}
    isDefault={isDefault}
    canEdit
    canRun
    onChange={settled}
    onSetDefault={settled}
    onRename={settled}
    onDelete={noop}
    onClose={noop}
  />
);

// ── Frames ───────────────────────────────────────────────────────────────────

const designFrames = frames([
  {
    name: 'agent',
    title: 'Agent 模板 · 选中一个可设为伙伴的 Agent',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents?tab=definitions',
    fixtures: team,
    render: desktop(page({ selectedName: 'researcher', detail: panel(full('researcher')) })),
  },
  {
    name: 'default-agent',
    title: 'Agent 模板 · 默认 Agent（内置，只剩能改的）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents?tab=definitions',
    fixtures: team,
    render: desktop(page({ selectedName: 'vibey', detail: panel(full('vibey'), true) })),
  },
  {
    name: 'remove-bot',
    title: '伙伴 · 移出伙伴前确认',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents?agent=cso',
    fixtures: { ...team, api: { ...modelMenus, '/api/bots/cso/remove-preview': { ok: true, counts: { tasks: 12, watches: 3, stopped_commands: 1, groups: 2, direct: 1, topics: 3 } } } },
    render: desktop(
      <>
        {page({ selectedName: 'cso', detail: panel(full('cso')) })}
        <RemoveBotDialog bot={cso} open onOpenChange={noop} />
      </>,
    ),
  },
  {
    name: 'after-remove',
    title: 'Agent 模板 · 移出之后：它的 Agent 回到 Agents',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/agents?tab=definitions',
    fixtures: removed,
    render: desktop(
      page({
        rows: afterRemoval,
        bots: demoBots.filter((bot) => bot.handle !== 'cso'),
        selectedName: 'cso',
        detail: panel(full('cso', afterRemoval)),
      }),
    ),
  },
  {
    name: 'phone-agent-at-limit',
    title: 'Agent 模板 · 手机 · 已满 8 位：「设为伙伴」变灰，写明原因',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/agents?tab=definitions',
    fixtures: atLimit,
    render: phone(page({ bots: fullTeam, selectedName: 'researcher', detail: panel(full('researcher')), detailOpen: true })),
  },
]);

export default designFrames;
