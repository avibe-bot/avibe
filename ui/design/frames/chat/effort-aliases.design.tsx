// Effort alias projection in the shipped Chat composer picker and Agents detail panel:
// Carbon aliases saved `xhigh` to canonical `high` (single active choice, no duplicate or refusal),
// Neon keeps `xhigh` distinct while hiding `max -> high`, and true refusal on both alias and target
// keeps the gold refusal treatment.
import { AgentsPage } from '@/components/workbench/AgentsPage';

import { frames } from '../../frame';
import { agentBrief, agentsApi, demoAgents } from '../agents/fixtures';
import { agent, backendModel, ok, relayGpt } from '../models/fixtures';
import { consolePage, workbenchFixtures } from '../workbench/fixtures';
import { agentSays, chatDesktop, chatFixtures, chatRoute, userSays } from './fixtures';

const messages = [
  userSays('把 Gemini 4 Carbon 的思考强度选项去重，已保存的 xhigh 保持可用。', 12),
  agentSays('已按 `effort_menu.aliases` 收敛重复档位：Carbon 的 `xhigh` 对应到 `high`，菜单只保留一个激活项，不误报拒绝。', 10),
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
  description: '已保存 xhigh 的 Carbon Agent，菜单仅高亮高档位且不误报拒绝',
});

const designFrames = frames([
  {
    name: 'carbon-saved-xhigh',
    title: '思考强度别名 · Carbon 已保存 xhigh（合并高亮到高，无重复项与误报）',
    width: 1192,
    height: 720,
    status: 'shipped',
    route: chatRoute(),
    fixtures: chatFixtures({
      session: {
        title: 'Gemini 4 Carbon',
        agent_name: 'vibey',
        agent_backend: 'vibey',
        agent_variant: 'vibey',
        model: 'gemini-4-carbon',
        reasoning_effort: 'xhigh',
      },
      messages,
      api: {
        '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
      },
    }),
    click: ['button:has([data-route-trigger-parts])'],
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
      session: {
        title: 'Gemini 4 Neon',
        agent_name: 'vibey',
        agent_backend: 'vibey',
        agent_variant: 'vibey',
        model: 'gemini-4-neon',
        reasoning_effort: 'xhigh',
      },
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
      session: {
        title: 'Gemini 4 Carbon（真实拒绝）',
        agent_name: 'vibey',
        agent_backend: 'vibey',
        agent_variant: 'vibey',
        model: 'gemini-4-carbon',
        reasoning_effort: 'xhigh',
      },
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
    title: 'Agents 详情 · Carbon 已保存 xhigh（仅高亮 high，无重复或误报）',
    width: 1192,
    height: 920,
    status: 'shipped',
    route: '/agents?tab=definitions&agent=gemini-carbon',
    fixtures: workbenchFixtures({
      ...agentsApi('gemini-carbon', [...demoAgents, carbonAgent]),
      '/api/models/agents/vibey/models': ok({ agent: geminiCatalog() }),
    }),
    render: consolePage(<AgentsPage />),
  },
]);

export default designFrames;
