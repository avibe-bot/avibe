// Configured-assistant display names on phone width (390px, zh):
// 1. Agents list: active and disabled configured assistants render their display names
//    (sorted by display name), never opaque `assistant-<16hex>` routing ids.
// 2. Chat header & assistant message: active configured assistant renders its display name
//    in the message author head and composer route trigger.
// 3. Removed assistant history: archived historical session shows the preserved session/message
//    snapshot (`旧版代码助手`) where recorded, and falls back to localized `已移除的助手` where no
//    snapshot was stored.
// All frames render shipped product components with fixture data only (not a live runtime proof).
import { AgentsPage } from '@/components/workbench/AgentsPage';

import { frames } from '../../frame';
import { demoBots } from '../../shell/fixtures';
import { agentBrief, agentsApi, demoAgents } from './fixtures';
import { agentSays, at, chatFixtures, chatPhone, chatRoute, userSays } from '../chat/fixtures';
import { phoneShell, workbenchFixtures } from '../workbench/fixtures';

const ACTIVE_ID = 'assistant-a1b2c3d4e5f60708';
const DISABLED_ID = 'assistant-1122334455667788';
const REMOVED_ID = 'assistant-deadbeef12345678';

const baseMobileAgents = demoAgents.filter((agent) =>
  agent.name === 'main' || agent.name === 'vibey' || agent.name === 'claude',
);

const configuredAgents = [
  ...baseMobileAgents,
  agentBrief(ACTIVE_ID, ACTIVE_ID, {
    id: ACTIVE_ID,
    display_name: 'Kimi 编程助手',
    backend_display_name: 'Kimi 编程助手',
    backend_capabilities: { can_resume: true, offers_models: false },
    description: '通过 ACP 接入的本地配置助手',
    source: 'configured',
    enabled: true,
  }),
  agentBrief(DISABLED_ID, DISABLED_ID, {
    id: DISABLED_ID,
    display_name: '本地 Qwen 助手',
    backend_display_name: '本地 Qwen 助手',
    backend_capabilities: { can_resume: true, offers_models: false },
    description: '当前已停用，保留设置名称展示',
    source: 'configured',
    enabled: false,
  }),
];

const activeChatMessages = [
  userSays('帮我看下工作台移动端的会话路由显示逻辑，确保配置型助手只显示设置名。', 14),
  agentSays(
    '已核对完公共显示标签链路：活跃与停用助手统一读后端显示名称，稳定 ID 与路由键保持不变，界面上不会露出内部标识。',
    12,
    {
      author_id: ACTIVE_ID,
      author_name: 'Kimi 编程助手',
      metadata: {},
    },
  ),
];

// Two timestamps in the SAME session on the SAME removed assistant (`REMOVED_ID`):
// - Turn 1 preserved a per-message snapshot (`author_name: '旧版代码助手'`), so it displays that snapshot.
// - Turn 2 has `author_display_state: 'removed'` with `author_name: null` (no snapshot for this turn),
//   so it MUST render localized `已移除的助手` instead of borrowing the session's `旧版代码助手`.
const removedHistoryMessages = [
  userSays('先核对一下旧版发布脚本的兼容性。', 60 * 28),
  agentSays(
    '这条较早回复保留了当时的发言快照名「旧版代码助手」，因此助手移除后仍展示该快照。',
    60 * 27,
    {
      author_id: REMOVED_ID,
      author_name: '旧版代码助手',
      author_display_state: 'removed',
      metadata: {},
    },
  ),
  userSays('再看同一会话、同一助手在另一时间点缺少消息快照时的显示。', 60 * 26),
  agentSays(
    '这条回复同样属于本会话与同一已移除助手，但服务端标记为已移除且缺少该次发言快照，因此只显示「已移除的助手」，不沿用会话名。',
    60 * 25,
    {
      author_id: REMOVED_ID,
      author_name: null,
      author_display_state: 'removed',
      metadata: {},
    },
  ),
];

const page = <AgentsPage />;

const designFrames = frames([
  {
    name: 'agents-list',
    title: '配置型助手显示名 · Agents 列表（手机）',
    width: 390,
    height: 980,
    themes: ['light'],
    status: 'shipped',
    route: '/agents?tab=definitions',
    fixtures: workbenchFixtures(agentsApi(undefined, configuredAgents), { bots: [demoBots[0]] }),
    render: phoneShell('/agents', page),
  },
  {
    name: 'chat-active',
    title: '配置型助手显示名 · 对话头部与助手消息（手机）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: chatRoute('sescfgact1v3a'),
    fixtures: chatFixtures({
      agents: configuredAgents,
      session: {
        id: 'sescfgact1v3a',
        title: '工作台重构排查',
        agent_id: ACTIVE_ID,
        agent_name: ACTIVE_ID,
        agent_display_name: 'Kimi 编程助手',
        agent_backend: ACTIVE_ID,
        agent_variant: ACTIVE_ID,
        native_session_id: null,
        model: null,
        reasoning_effort: null,
      },
      messages: activeChatMessages,
      api: {
        [`/api/models/agents/${ACTIVE_ID}/models`]: { ok: true, agent: { backend: ACTIVE_ID, mode: 'direct' } },
      },
    }),
    render: chatPhone,
  },
  {
    name: 'chat-removed-history',
    title: '配置型助手显示名 · 已移除助手的历史会话（快照与回退）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: chatRoute('sescfgrem0v3d'),
    fixtures: chatFixtures({
      agents: demoAgents,
      session: {
        id: 'sescfgrem0v3d',
        title: '旧版发布脚本排查',
        status: 'archived',
        updated_at: at(60 * 25),
        agent_id: REMOVED_ID,
        agent_name: REMOVED_ID,
        agent_display_name: '旧版代码助手',
        agent_backend: REMOVED_ID,
        agent_variant: REMOVED_ID,
        model: null,
        reasoning_effort: null,
      },
      messages: removedHistoryMessages,
      api: {
        [`/api/models/agents/${REMOVED_ID}/models`]: {
          ok: true,
          agent: { backend: REMOVED_ID, mode: 'direct' },
        },
      },
    }),
    render: chatPhone,
  },
]);

export default designFrames;
