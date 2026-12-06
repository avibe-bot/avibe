// Configured-assistant display names on phone width (390px, zh):
// 1. Agents list: ordinary built-in Agents alongside active and disabled configured
//    assistants (display names only, no raw `assistant-<16hex>` routing ids, no synthetic
//    meta descriptions).
// 2. Disabled assistant session: a disabled configured assistant keeps its saved display
//    name in the session header, assistant author byline, and composer route trigger.
// 3. Removed assistant history: real archived catalog row present in bootstrap does not
//    override the session's binding snapshot; three timestamps on the same removed
//    assistant cover missing snapshot (`已移除的助手`), pre-rename snapshot (`旧版代码助手`),
//    and post-rename snapshot (`代码评审 v2`).
// All frames render shipped product components with static fixture data only (not a live runtime proof).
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
    description: null,
    model: 'kimi-k2',
    source: 'configured',
    enabled: true,
  }),
  agentBrief(DISABLED_ID, DISABLED_ID, {
    id: DISABLED_ID,
    display_name: '本地 Qwen 助手',
    backend_display_name: '本地 Qwen 助手',
    backend_capabilities: { can_resume: true, offers_models: false },
    description: null,
    model: 'qwen-3-coder',
    source: 'configured',
    enabled: false,
  }),
];

// Real archived catalog row as returned by `/api/sessions/<id>/bootstrap` after removal:
// carries deletion-time `display_name` (`代码评审 Pro`) and no `backend_display_name`,
// which must NOT override the session's binding snapshot.
const archivedRemovedAssistant = agentBrief(REMOVED_ID, REMOVED_ID, {
  id: REMOVED_ID,
  display_name: '代码评审 Pro',
  backend_capabilities: { can_resume: true, offers_models: false },
  description: null,
  model: null,
  source: 'configured',
  enabled: false,
  archived: true,
  archived_at: at(60 * 12),
});

const disabledSessionMessages = [
  userSays('帮我看一下结账表单在手机端提交慢的原因，特别是校验这一段。', 18),
  agentSays(
    '看了一遍提交流程：点击提交时重复触发了整张表单的同步校验，把防抖后的字段结果缓存下来、只重算改动项就能明显提速。',
    16,
    {
      author_id: DISABLED_ID,
      author_name: '本地 Qwen 助手',
      metadata: {},
    },
  ),
  userSays('好，顺便确认一下错误提示滚回可视区时键盘会不会挡住。', 12),
  agentSays(
    '把第一个失败字段滚到居中位置再聚焦即可，iOS 软键盘弹起后也能看到完整提示。',
    10,
    {
      author_id: DISABLED_ID,
      author_name: '本地 Qwen 助手',
      metadata: {},
    },
  ),
];

// Three natural turns in the SAME session on the SAME removed assistant (`REMOVED_ID`):
// 1. Early turn without per-message snapshot (`author_name: null`, `author_display_state: 'removed'`) -> `已移除的助手`
// 2. Turn recorded before rename (`author_name: '旧版代码助手'`) -> `旧版代码助手`
// 3. Turn recorded after rename (`author_name: '代码评审 v2'`) -> `代码评审 v2`
const removedHistoryMessages = [
  userSays('先帮我拉一下上周发布脚本的超时日志。', 60 * 30),
  agentSays(
    '看过了，主要是构建缓存目录偶发锁冲突，重试后都恢复正常。',
    60 * 29,
    {
      author_id: REMOVED_ID,
      author_name: null,
      author_display_state: 'removed',
      metadata: {},
    },
  ),
  userSays('把缓存键改成按分支隔离，再跑一遍核对。', 60 * 26),
  agentSays(
    '已按分支拆分缓存键，连续跑了三次构建都没有再出现锁冲突。',
    60 * 25,
    {
      author_id: REMOVED_ID,
      author_name: '旧版代码助手',
      author_display_state: 'removed',
      metadata: {},
    },
  ),
  userSays('顺手确认一下回滚脚本有没有受影响。', 60 * 20),
  agentSays(
    '回滚脚本走的是独立归档路径，这次缓存键调整没有影响到它。',
    60 * 19,
    {
      author_id: REMOVED_ID,
      author_name: '代码评审 v2',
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
    title: '配置型助手显示名 · 停用助手会话头部与消息（手机）',
    width: 390,
    height: 844,
    themes: ['light'],
    status: 'shipped',
    route: chatRoute('sescfgact1v3a'),
    fixtures: chatFixtures({
      agents: configuredAgents,
      session: {
        id: 'sescfgact1v3a',
        title: '结账表单优化',
        agent_id: DISABLED_ID,
        agent_name: DISABLED_ID,
        agent_display_name: '本地 Qwen 助手',
        agent_backend: DISABLED_ID,
        agent_variant: DISABLED_ID,
        native_session_id: null,
        model: null,
        reasoning_effort: null,
      },
      messages: disabledSessionMessages,
      api: {
        [`/api/models/agents/${DISABLED_ID}/models`]: { ok: true, agent: { backend: DISABLED_ID, mode: 'direct' } },
      },
    }),
    render: chatPhone,
  },
  {
    name: 'chat-removed-history',
    title: '配置型助手显示名 · 已移除助手的历史会话（手机）',
    width: 390,
    height: 980,
    themes: ['light'],
    status: 'shipped',
    route: chatRoute('sescfgrem0v3d'),
    fixtures: chatFixtures({
      agents: [...demoAgents, archivedRemovedAssistant],
      session: {
        id: 'sescfgrem0v3d',
        title: '发布脚本锁冲突排查',
        status: 'archived',
        updated_at: at(60 * 19),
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
