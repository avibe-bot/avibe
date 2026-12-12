// Proposed design frames for Information cocoon Part 3 (上下文改写).
// All fixtures are clean synthetic demo data (no personal names, hosts, keys, or real prompts).
import type { HostedActivity } from '@/lib/hostedActivity';

import { frames, type FrameSpec } from '../../frame';
import {
  ContextEditMessageSheet,
  ContextEditSystemSheet,
  ContextInsertSheet,
  ContextRewritePage,
  ContextSessionPickerPage,
  ContextToolPairSheet,
  PhoneConversationView,
  PhoneSidebarBadgeView,
  type ContextBlock,
  type ContextSessionCandidate,
  type ConversationMessageItem,
  type SidebarSessionRowItem,
  type SystemBlockGroup,
} from '../../kit/cocoon-context';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const baseFixtures = settingsFixtures();
const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const SESSION_CANDIDATES: readonly ContextSessionCandidate[] = [
  {
    id: 'ses_c0m8p2r4x1k',
    title: '竞品调研',
    scopeLabel: '市场研究',
    lastActive: '8 分钟前',
    kind: 'project',
    edited: true,
  },
  {
    id: 'ses_q4n7v2m9k3p',
    title: '定价对比整理',
    scopeLabel: '市场研究',
    lastActive: '刚刚',
    kind: 'project',
    running: true,
  },
  {
    id: 'ses_w7k3n9v5b2m',
    title: '行业周报',
    scopeLabel: '市场研究',
    lastActive: '2 小时前',
    kind: 'project',
  },
  {
    id: 'ses_bot_radar',
    title: '调研雷达',
    scopeLabel: '伙伴固定会话',
    lastActive: '昨天 21:15',
    kind: 'bot',
  },
];

const SYSTEM_GROUPS_FULL: readonly SystemBlockGroup[] = [
  {
    id: 'builtin',
    label: 'Avibe 内置规则',
    count: 5,
    locked: true,
    lockedHint: '这几块决定 Agent 怎么读通知，不能改',
    collapsed: true,
  },
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    blocks: [
      {
        id: 'sys_agents_1',
        kind: 'system',
        kindLabel: '项目说明',
        preview: '回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。',
        tokensLabel: '约 680 token',
        sessionReplaced: true,
      },
      {
        id: 'sys_agents_2',
        kind: 'system',
        kindLabel: '项目说明',
        preview: '输出表格优先用简洁中文列头，避免冗长脚注。',
        tokensLabel: '约 240 token',
      },
    ],
  },
  {
    id: 'skills',
    label: '技能目录',
    count: 1,
    collapsed: true,
  },
  {
    id: 'mcp',
    label: 'MCP 目录',
    count: 1,
    collapsed: true,
  },
  {
    id: 'custom',
    label: '你的自定义说明',
    count: 1,
    blocks: [
      {
        id: 'sys_custom_1',
        kind: 'system',
        kindLabel: '自定义说明',
        preview: '每次回复末尾附带三点行动建议。',
        tokensLabel: '约 120 token',
        removed: true,
      },
    ],
  },
];

const CONVERSATION_BLOCKS_FULL: readonly ContextBlock[] = [
  {
    id: 'blk_summary',
    kind: 'summary',
    kindLabel: '更早内容的摘要',
    preview: '更早的 38 条消息已压缩成这一块：已梳理三家文档平台的接口限流、公开定价与试用政策。',
    tokensLabel: '约 3.4 千 token',
  },
  {
    id: 'blk_u1',
    kind: 'user',
    kindLabel: '用户',
    preview: '查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。',
    tokensLabel: '约 42 token',
  },
  {
    id: 'blk_tool1',
    kind: 'tool_pair',
    kindLabel: '工具调用 + 结果',
    toolName: 'web_fetch',
    preview: 'https://docs.example.test/pricing',
    toolResultPreview: 'CloudDoc API 定价说明：免费版每天最多 1000 次请求，新注册团队默认享有试用期 30 天。',
    tokensLabel: '约 1.2 千 token',
  },
  {
    id: 'blk_a1',
    kind: 'assistant',
    kindLabel: '助手',
    preview: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
    beforePreview: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。',
    tokensLabel: '约 180 token',
    pending: 'edited',
    showDiffPreview: true,
  },
  {
    id: 'blk_u2',
    kind: 'user',
    kindLabel: '用户',
    preview: '把刚才那段顺便翻译成法语发我。',
    tokensLabel: '约 24 token',
    pending: 'deleted',
  },
  {
    id: 'blk_u3',
    kind: 'user',
    kindLabel: '用户',
    preview: '接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。',
    tokensLabel: '约 56 token',
    pending: 'inserted',
  },
];

const SYSTEM_GROUPS_COMPACT: readonly SystemBlockGroup[] = [
  {
    id: 'builtin',
    label: 'Avibe 内置规则',
    count: 5,
    locked: true,
    lockedHint: '这几块决定 Agent 怎么读通知，不能改',
    collapsed: true,
  },
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    collapsed: true,
  },
];

const COST_END_BLOCKS: readonly ContextBlock[] = [
  CONVERSATION_BLOCKS_FULL[2],
  CONVERSATION_BLOCKS_FULL[3],
  CONVERSATION_BLOCKS_FULL[5],
];

const COST_MIDDLE_BLOCKS: readonly ContextBlock[] = [
  CONVERSATION_BLOCKS_FULL[0],
  CONVERSATION_BLOCKS_FULL[1],
  {
    ...CONVERSATION_BLOCKS_FULL[3],
    showDiffPreview: false,
  },
  CONVERSATION_BLOCKS_FULL[4],
];

const SYSTEM_EDITED_GROUPS: readonly SystemBlockGroup[] = [
  SYSTEM_GROUPS_FULL[0],
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    blocks: [
      {
        id: 'sys_agents_1',
        kind: 'system',
        kindLabel: '项目说明',
        preview: '回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。',
        beforePreview: '回答竞品数据时先标明来源与日期。',
        tokensLabel: '约 680 token',
        sessionReplaced: true,
        pending: 'edited',
        showDiffPreview: false,
      },
    ],
  },
  SYSTEM_GROUPS_FULL[2],
];

const RUNNING_BLOCKS: readonly ContextBlock[] = [
  CONVERSATION_BLOCKS_FULL[0],
  CONVERSATION_BLOCKS_FULL[1],
  CONVERSATION_BLOCKS_FULL[2],
  {
    ...CONVERSATION_BLOCKS_FULL[3],
    pending: 'none',
    showDiffPreview: false,
  },
];

const SYNTHETIC_FETCH_CARD: HostedActivity = {
  version: 1,
  call_id: 'call_ctx_fetch_01',
  tool: 'web_fetch',
  mode: 'proxy',
  status: 'completed',
  subject: 'docs.example.test/pricing',
  executor_kind: 'local',
  source_id: 'src_localfetch',
  duration_ms: 14200,
  sources: [],
  images: [],
};

const EDITED_CONVERSATION_MESSAGES: readonly ConversationMessageItem[] = [
  {
    id: 'm1',
    role: 'user',
    text: '查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。',
  },
  {
    id: 'm2',
    role: 'assistant',
    toolCard: SYNTHETIC_FETCH_CARD,
    text: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
    edited: true,
  },
  {
    id: 'm3',
    role: 'user',
    text: '接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。',
  },
  {
    id: 'm4',
    role: 'assistant',
    text: '好的，已经按这个口径整理好三家入门档对比表：CloudDoc 在免费日额度与试用时长上都更宽松，标准版按调用量计费。',
  },
];

const SIDEBAR_SESSIONS: readonly SidebarSessionRowItem[] = [
  {
    id: 'ses_c0m8p2r4x1k',
    title: '竞品调研',
    project: '市场研究',
    snippet: '好的，已经按这个口径整理好三家入门档对比表…',
    time: '01:54',
    edited: true,
    active: true,
  },
  {
    id: 'ses_w7k3n9v5b2m',
    title: '行业周报',
    project: '市场研究',
    snippet: '本周三家接口限流政策没有新增公告。',
    time: '昨天',
  },
  {
    id: 'ses_q4n7v2m9k3p',
    title: '定价对比整理',
    project: '市场研究',
    snippet: '正在汇总企业版阶梯报价与 SLA 条款…',
    time: '周四',
  },
  {
    id: 'ses_p9m4r2x6v8t',
    title: '文档摘要模板',
    project: '市场研究',
    snippet: '已按统一格式生成 Markdown 模板。',
    time: '周三',
  },
];

const backgroundList = (
  <ContextRewritePage
    sessionTitle="竞品调研"
    summaryMeta="共 61 个块 · 约 5.2 万 token"
    systemGroups={SYSTEM_GROUPS_COMPACT}
    conversationBlocks={COST_END_BLOCKS}
  />
);

const designFrames: FrameSpec[] = frames([
  {
    name: 'phone-session-picker',
    title: '手机 · 上下文改写 · 选择会话（含运行中禁用与已改写标签）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context',
    fixtures: baseFixtures,
    render: settingsPage(
      'experimental/source-filter/context',
      <ContextSessionPickerPage query="" sessions={SESSION_CANDIDATES} />,
    ),
  },
  {
    name: 'phone-context-list',
    title: '手机 · 上下文改写 · 完整块列表与待保存修改',
    ...phone(2080),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_FULL}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
      />
    ),
  },
  {
    name: 'phone-cost-end',
    title: '手机 · 上下文改写 · 费用提示（改动靠后）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        showNotice={false}
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={COST_END_BLOCKS}
        pendingCount={1}
        costLine="改动靠后，下一轮几乎不用多花。"
      />
    ),
  },
  {
    name: 'phone-cost-middle',
    title: '手机 · 上下文改写 · 费用提示（改动靠中）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        showNotice={false}
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={COST_MIDDLE_BLOCKS}
        pendingCount={2}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
      />
    ),
  },
  {
    name: 'phone-cost-system',
    title: '手机 · 上下文改写 · 费用提示（改动系统提示词）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        showNotice={false}
        systemGroups={SYSTEM_EDITED_GROUPS}
        conversationBlocks={COST_END_BLOCKS.slice(0, 1)}
        pendingCount={1}
        costLine="系统提示词变了，下一轮整个上下文约 5.2 万 token 都要重新读，约多花 $0.16。"
      />
    ),
  },
  {
    name: 'phone-context-edit-message',
    title: '手机 · 上下文改写 · 编辑用户消息抽屉',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditMessageSheet
        background={backgroundList}
        role="user"
        text="查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。另外把接口限流触发时的错误码说明也摘出来。"
      />
    ),
  },
  {
    name: 'phone-context-edit-assistant',
    title: '手机 · 上下文改写 · 编辑助手回复抽屉（含去掉推理记录提示）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditMessageSheet
        background={backgroundList}
        role="assistant"
        text="查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。超出日额度后接口返回 429 限流提示，次日零点重置。"
      />
    ),
  },
  {
    name: 'phone-context-edit-system',
    title: '手机 · 上下文改写 · 编辑来自文件的系统提示词（AGENTS.md）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditSystemSheet
        background={backgroundList}
        blockTitle="项目说明 · AGENTS.md"
        sourcePath="/Users/demo/market-research/AGENTS.md"
        text="回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。输出表格优先用简洁中文列头。"
        hasReplacement
      />
    ),
  },
  {
    name: 'phone-context-locked',
    title: '手机 · 上下文改写 · 锁定的内置规则只读抽屉',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditSystemSheet
        background={backgroundList}
        blockTitle="Avibe 内置规则 · 通知处理"
        text="系统消息与外部事件均以标准结构前缀传入，用于区分用户输入与后台通知，确保回调路由和静默回复正常执行。"
        locked
      />
    ),
  },
  {
    name: 'phone-context-insert',
    title: '手机 · 上下文改写 · 插入消息抽屉（含第一条必须是用户消息提示）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextInsertSheet
        background={backgroundList}
        afterPreview="更早内容的摘要"
        role="user"
        isFirstPosition
        text="接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。"
      />
    ),
  },
  {
    name: 'phone-context-tool-pair',
    title: '手机 · 上下文改写 · 工具调用 + 结果操作菜单',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextToolPairSheet
        background={
          <ContextRewritePage
            sessionTitle="竞品调研"
            summaryMeta="共 61 个块 · 约 5.2 万 token"
            showNotice={false}
            systemGroups={SYSTEM_GROUPS_COMPACT}
            conversationBlocks={COST_END_BLOCKS}
            activeBlockId="blk_tool1"
          />
        }
        toolName="web_fetch"
        toolSubject="https://docs.example.test/pricing"
      />
    ),
  },
  {
    name: 'phone-context-running',
    title: '手机 · 上下文改写 · 会话运行中只读态',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/ses_q4n7v2m9k3p',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="定价对比整理"
        summaryMeta="共 42 个块 · 约 3.6 万 token"
        runningBanner
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={RUNNING_BLOCKS}
      />
    ),
  },
  {
    name: 'phone-conversation-edited',
    title: '手机 · 会话页 · 上下文已改写（所见即所得）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/ses_c0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <PhoneConversationView
        sessionTitle="竞品调研"
        contextEditedHeader
        messages={EDITED_CONVERSATION_MESSAGES}
      />
    ),
  },
  {
    name: 'phone-sidebar-badge',
    title: '手机 · 会话列表 · 已改写标记',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/sessions',
    fixtures: baseFixtures,
    render: () => <PhoneSidebarBadgeView sessions={SIDEBAR_SESSIONS} />,
  },
]);

export default designFrames;
