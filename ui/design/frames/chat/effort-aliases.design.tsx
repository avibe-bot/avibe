// Effort alias projection across closed triggers, opened pickers, and Agents list/detail:
// Carbon aliases saved `xhigh` to canonical `high` everywhere the menu is known (closed trigger,
// opened picker, Agent list row, Agent detail), Neon keeps `xhigh` distinct while hiding `max -> high`,
// and true refusal on both alias and target keeps the gold refusal treatment.
import { AgentsPage } from '@/components/workbench/AgentsPage';

import { frames } from '../../frame';
import { agentBrief, agentsApi, demoAgents } from '../agents/fixtures';
import { agent, backendModel, ok, relayGpt } from '../models/fixtures';
import { consolePage, workbenchFixtures } from '../workbench/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatPhone, chatRoute, userSays } from './fixtures';

const messages = [
  userSays('把 Gemini 4 Carbon 的思考强度选项去重，已保存的 xhigh 保持可用。', 12),
  agentSays('已按 `effort_menu.aliases` 收敛重复档位：Carbon 的 `xhigh` 对应到 `high`，关闭态触发器、打开菜单与 Agent 列表均显示高档位，不误报拒绝。', 10),
];

const geminiCatalog = (carbonOmitted: string[] = []) => ({
  ...agent({
    backend: 'vibey',
    cliPresent: false,
    order: [relayGpt],
    routes: {
      'gemini-4-carbon': { hops: [[relayGpt, 'gemini-4-carbon']] },
      'gemini-4-neon': { hops: [[relayGpt, 'gemini-4-neon']] },
    },
    catalog: [
      backendModel('gemini-4-carbon', {
        display_name: 'Gemini 4 Carbon',
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
      }),
      backendModel('gemini-4-neon', {
        display_name: 'Gemini 4 Neon',
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
      }),
    ],
  }),
  catalog_models: [
    {
      ...backendModel('gemini-4-carbon', {
        display_name: 'Gemini 4 Carbon',
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
      }),
      effort_menu: { omitted: carbonOmitted, not_on: {}, aliases: { xhigh: 'high' } },
    },
    {
      ...backendModel('gemini-4-neon', {
        display_name: 'Gemini 4 Neon',
        supports_reasoning: true,
        reasoning_efforts: ['low', 'medium', 'high', 'xhigh', 'max'],
      }),
      effort_menu: { omitted: [], not_on: {}, aliases: { max: 'high' } },
    },
  ],
});

const carbonAgent = agentBrief('gemini-carbon', 'vibey', {
  model: 'gemini-4-carbon',
  reasoning_effort: 'xhigh',
  description: '已保存 xhigh 的 Carbon Agent，列表摘要与详情均显示高档位且不误报拒绝',
});

const carbonSession = {
  title: 'Gemini 4 Carbon',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gemini-4-carbon',
  reasoning_effort: 'xhigh',
};

const neonSession = {
  title: 'Gemini 4 Neon',
  agent_name: 'vibey',
  agent_backend: 'vibey',
  agent_variant: 'vibey',
  model: 'gemini-4-neon',
  reasoning_effort: 'xhigh',
};

const designFrames = frames([
  {
    name: 'carbon-closed-trigger',
    title: '思考强度别名 · Carbon 已保存 xhigh（关闭态触发器显示高）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: carbonSession,
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    render: chatDesktop,
  },
  {
    name: 'carbon-saved-xhigh',
    title: '思考强度别名 · Carbon 已保存 xhigh（打开菜单仅高亮高，触发器一致）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: carbonSession,
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatDesktop,
  },
  {
    name: 'carbon-saved-xhigh-phone',
    title: '思考强度别名 · Carbon 已保存 xhigh（手机打开菜单仅高亮高）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: carbonSession,
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatPhone,
  },
  {
    name: 'neon-closed-trigger',
    title: '思考强度别名 · Neon 独立极高（关闭态触发器显示极高）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: neonSession,
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    render: chatDesktop,
  },
  {
    name: 'neon-distinct-xhigh',
    title: '思考强度别名 · Neon 独立极高档位（隐藏 max → high）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: neonSession,
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatDesktop,
  },
  {
    name: 'carbon-true-refusal',
    title: '思考强度别名 · Carbon 真实拒绝（alias 与 target 均在 omitted，保留金色拒绝态）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: { ...carbonSession, title: 'Gemini 4 Carbon（真实拒绝）' },
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog(['high', 'xhigh']) }),
      },
    }),
    click: ['button:has([data-route-trigger-parts])'],
    render: chatDesktop,
  },
  {
    name: 'agent-detail-saved-xhigh',
    title: 'Agents 列表与详情 · Carbon 已保存 xhigh（列表摘要与详情均显示 high/High）',
    width: 1192,
    height: 920,
    status: 'shipped',
    route: '/agents?tab=definitions&agent=gemini-carbon',
    fixtures: workbenchFixtures({
      ...agentsApi('gemini-carbon', [...demoAgents, carbonAgent]),
      '/api/models/agents': ok({ agents: [geminiCatalog()] }),
      '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
    }),
    render: consolePage(<AgentsPage />),
  },
]);

export default designFrames;
