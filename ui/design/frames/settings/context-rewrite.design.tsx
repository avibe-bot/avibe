// Proposed design frames for Information cocoon Part 3 (上下文改写).
// All fixtures are clean synthetic demo data (no personal names, hosts, keys, or real prompts).
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import type { HostedActivity } from '@/lib/hostedActivity';

import { frames, type FrameSpec } from '../../frame';
import {
  ContextEditMessageSheet,
  ContextEditSystemSheet,
  ContextInsertSheet,
  ContextRewritePage,
  ContextSessionPickerPage,
  ContextToolPairSheet,
  DesktopContextEditor,
  DesktopContextSessionPicker,
  DesktopEditedConversationPage,
  EditedConversationOverlay,
  PhoneSessionBadgeOverlay,
  type ContextBlock,
  type ContextSessionCandidate,
  type LockedBuiltinRow,
  type SystemBlockGroup,
} from '../../kit/cocoon-context';
import { fluidSettingsPage } from '../../kit/fluid-settings-layout';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { PhoneConversation, PhoneScreen } from '../../shell/PhoneScreen';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, session } from '../../shell/fixtures';
import { activityGroup, agentSays, chatFixtures, hostedCall, userSays, withChatProviders } from '../chat/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const baseFixtures = settingsFixtures();
const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const SESSION_CANDIDATES: readonly ContextSessionCandidate[] = [
  {
    id: 'sesc0m8p2r4x1k',
    title: '竞品调研',
    scopeLabel: '市场研究',
    lastActive: '8 分钟前',
    kind: 'project',
    edited: true,
  },
  {
    id: 'sesq4n7v2m9k3p',
    title: '定价对比整理',
    scopeLabel: '市场研究',
    lastActive: '刚刚',
    kind: 'project',
    running: true,
  },
  {
    id: 'sesw7k3n9v5b2m',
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

const BUILTIN_HINT = 'Avibe 自己写的规则，随版本更新，只能看，不能改。';

const BUILTIN_17_ROWS: readonly LockedBuiltinRow[] = [
  { id: 'bi_01', title: '身份行', tokensLabel: '约 0.1 千 token' },
  { id: 'bi_02', title: '可用工具清单', tokensLabel: '约 1.8 千 token' },
  { id: 'bi_03', title: '使用规则（工具用法、并行调用、怎么读更新提示、最终回复）', tokensLabel: '约 1.4 千 token' },
  { id: 'bi_04', title: '项目说明的读取规则', tokensLabel: '约 0.2 千 token' },
  { id: 'bi_05', title: '基础能力介绍', tokensLabel: '约 0.3 千 token' },
  { id: 'bi_06', title: '工作原则', tokensLabel: '约 0.5 千 token' },
  { id: 'bi_07', title: '基础能力说明', tokensLabel: '约 0.4 千 token' },
  { id: 'bi_08', title: 'Skills 用法', tokensLabel: '约 0.2 千 token' },
  { id: 'bi_09', title: 'Show Page 用法', tokensLabel: '约 0.1 千 token' },
  { id: 'bi_10', title: '快捷回复', tokensLabel: '约 0.2 千 token' },
  { id: 'bi_11', title: 'Vault 路由', tokensLabel: '约 0.1 千 token' },
  { id: 'bi_12', title: 'Harness 路由', tokensLabel: '约 0.2 千 token' },
  { id: 'bi_13', title: 'Bots 和 Agents 名册说明（名册内容来自你的设置）', tokensLabel: '约 0.9 千 token' },
  { id: 'bi_14', title: '项目上下文与历史说明', tokensLabel: '约 0.3 千 token' },
  { id: 'bi_15', title: 'MCP 用法', tokensLabel: '约 0.2 千 token' },
  { id: 'bi_16', title: 'Skills 目录标题', tokensLabel: '约 0.1 千 token' },
  { id: 'bi_17', title: '会话标题说明', tokensLabel: '约 0.1 千 token' },
];

const SYSTEM_GROUPS_FULL: readonly SystemBlockGroup[] = [
  {
    id: 'builtin',
    label: 'Avibe 内置规则',
    count: 17,
    locked: true,
    lockedHint: BUILTIN_HINT,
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

const SYSTEM_GROUPS_DESKTOP_MAIN: readonly SystemBlockGroup[] = [
  SYSTEM_GROUPS_FULL[0],
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    blocks: [SYSTEM_GROUPS_FULL[1].blocks![0]],
  },
  SYSTEM_GROUPS_FULL[4],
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
    count: 17,
    locked: true,
    lockedHint: BUILTIN_HINT,
    collapsed: true,
  },
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    collapsed: true,
  },
];

const SYSTEM_GROUPS_BUILTIN_OPEN: readonly SystemBlockGroup[] = [
  {
    id: 'builtin',
    label: 'Avibe 内置规则',
    count: 17,
    locked: true,
    lockedHint: BUILTIN_HINT,
    collapsed: false,
    lockedRows: BUILTIN_17_ROWS,
  },
  {
    id: 'agents_md',
    label: '项目说明 · AGENTS.md',
    count: 2,
    collapsed: true,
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

const editedAsk1 = userSays('查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。', 20);
const editedReply1 = agentSays(
  '查到了：CloudDoc API 免费版每天最多 **1000 次请求**，新注册团队默认享有 **30 天试用期**。',
  18,
);
const editedAsk2 = userSays('接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。', 10);
const editedReply2 = agentSays(
  '好的，已经按这个口径整理好三家入门档对比表：CloudDoc 在免费日额度与试用时长上都更宽松，标准版按调用量计费。',
  8,
);

const editedConversationFixtures = chatFixtures({
  session: { id: 'sesc0m8p2r4x1k', title: '竞品调研' },
  ui: { show_agent_activity: true },
  messages: [editedAsk1, editedReply1, editedAsk2, editedReply2],
  activity: [
    activityGroup('grp_ctx_edited', editedReply1, [hostedCall(SYNTHETIC_FETCH_CARD, 19)], {
      duration_ms: 14_200,
    }),
  ],
  extra: {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [
        session('sesc0m8p2r4x1k', 'proj_avibe', '竞品调研'),
        ...(demoSessions.proj_avibe ?? []),
      ],
    },
  },
});

const mobileProjectsBadgeFixtures = workbenchFixtures(
  {},
  {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    unreadBySession: { sesc0m8p2r4x1k: 2 },
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [
        session('sesc0m8p2r4x1k', 'proj_avibe', '竞品调研', { pinned: true }),
        session('sesq4n7v2m9k3p', 'proj_avibe', '定价对比整理', { agent_status: 'running' }),
        session('sesw7k3n9v5b2m', 'proj_avibe', '行业周报'),
      ],
    },
  },
);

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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    name: 'phone-context-builtin-list',
    title: '手机 · 上下文改写 · 展开 Avibe 内置规则（17 块只读）',
    ...phone(1580),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextRewritePage
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        showNotice={false}
        systemGroups={SYSTEM_GROUPS_BUILTIN_OPEN}
        conversationBlocks={CONVERSATION_BLOCKS_FULL.slice(0, 2)}
      />
    ),
  },
  {
    name: 'phone-cost-end',
    title: '手机 · 上下文改写 · 费用提示（改动靠后）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditSystemSheet
        background={backgroundList}
        blockTitle="项目说明 · AGENTS.md"
        sourcePath="~/code/competitor-notes/AGENTS.md"
        text="回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。输出表格优先用简洁中文列头。"
        hasReplacement
      />
    ),
  },
  {
    name: 'phone-context-locked',
    title: '手机 · 上下文改写 · 锁定的内置规则只读抽屉（快捷回复）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: () => (
      <ContextEditSystemSheet
        background={backgroundList}
        blockTitle="Avibe 内置规则 · 快捷回复"
        sourcePath="内置 · core/prompts/quick-replies.md"
        text={'## Quick-reply buttons\nAt the very end of the message, add a `---` separator followed by `[button text]` to provide clickable quick replies.'}
        tailNote="… 共 12 行"
        locked
      />
    ),
  },
  {
    name: 'phone-context-insert',
    title: '手机 · 上下文改写 · 插入消息抽屉（含第一条必须是用户消息提示）',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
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
    route: '/settings/experimental/source-filter/context/sesq4n7v2m9k3p',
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
    route: '/chat/sesc0m8p2r4x1k',
    fixtures: editedConversationFixtures,
    render: () => withChatProviders(
      <PhoneConversation overlay={<EditedConversationOverlay />} />,
    ),
  },
  {
    name: 'phone-sidebar-badge',
    title: '手机 · 会话列表 · 已改写标记',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/projects',
    fixtures: mobileProjectsBadgeFixtures,
    render: () => (
      <PhoneScreen overlay={<PhoneSessionBadgeOverlay />}>
        <ProjectsPage />
      </PhoneScreen>
    ),
  },

  // ----- Desktop frames (1440×900 / 1440×1000) -----
  {
    name: 'desktop-context-editor',
    title: '桌面 · 上下文编辑器（主视图：左列表含多选与混排状态 + 右改前/改后对照）',
    width: 1440,
    height: 1000,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_DESKTOP_MAIN}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        activeBlockId="blk_a1"
        checkedBlockIds={['blk_u2']}
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
        rightPane={{
          kind: 'edit_message',
          role: 'assistant',
          tokensLabel: '约 180 token',
          beforeText: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。超出日额度后接口返回 429 限流提示。',
          text: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。超出日额度后接口返回 429 限流提示。',
          compareOn: true,
          costHint: '这块之后的内容下一轮要重新读；改完需点顶部「保存并生效」才会写入会话。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-locked',
    title: '桌面 · 上下文编辑器 · 锁定的内置规则只读视图（快捷回复）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_BUILTIN_OPEN}
        conversationBlocks={CONVERSATION_BLOCKS_FULL.slice(0, 2)}
        activeLockedRowId="bi_10"
        rightPane={{
          kind: 'locked',
          title: 'Avibe 内置规则 · 快捷回复',
          sourcePath: '内置 · core/prompts/quick-replies.md',
          tokensLabel: '约 0.2 千 token',
          text: '## Quick-reply buttons\nAt the very end of the message, add a `---` separator followed by `[button text]` to provide clickable quick replies.',
          tailNote: '… 共 12 行',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-builtin-list',
    title: '桌面 · 上下文编辑器 · 左侧展开 Avibe 内置规则全部 17 块',
    width: 1440,
    height: 1000,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_BUILTIN_OPEN}
        conversationBlocks={CONVERSATION_BLOCKS_FULL.slice(0, 2)}
        activeLockedRowId="bi_03"
        rightPane={{
          kind: 'locked',
          title: 'Avibe 内置规则 · 使用规则（工具用法、并行调用、怎么读更新提示、最终回复）',
          sourcePath: '内置 · core/prompts/runtime-rules.md',
          tokensLabel: '约 1.4 千 token',
          text: '## Tool use & updates\nCall independent read-only tools in parallel when possible. Treat harness notifications as system updates rather than direct user replies.',
          tailNote: '… 共 48 行',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-system-edit',
    title: '桌面 · 上下文编辑器 · 替换项目说明 AGENTS.md（含系统提示词重读费用）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_EDITED_GROUPS}
        conversationBlocks={CONVERSATION_BLOCKS_FULL.slice(0, 3)}
        activeBlockId="sys_agents_1"
        pendingCount={1}
        costLine="系统提示词变了，下一轮整个上下文约 5.2 万 token 都要重新读，约多花 $0.16。"
        rightPane={{
          kind: 'system_edit',
          title: '项目说明 · AGENTS.md',
          sourcePath: '~/code/competitor-notes/AGENTS.md',
          tokensLabel: '约 680 token',
          text: '回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。\n输出表格优先用简洁中文列头，避免冗长脚注。',
          hasReplacement: true,
          costHint: '系统提示词位于上下文最前面，修改后下一轮需要重新读取全部上下文。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-tool-pair',
    title: '桌面 · 上下文编辑器 · 工具调用（只读）+ 结果（可编辑）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        activeBlockId="blk_tool1"
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
        rightPane={{
          kind: 'tool_pair',
          toolName: 'web_fetch',
          tokensLabel: '约 1.2 千 token',
          callCode: '{\n  "tool": "web_fetch",\n  "url": "https://docs.example.test/pricing",\n  "format": "markdown"\n}',
          resultText: '# CloudDoc API 定价说明\n文档地址：https://docs.example.test/pricing\n\n免费版每天最多 1000 次请求，超出后返回限流提示。\n新注册团队默认享有试用期 30 天，到期前可随时升级。',
          costHint: '这块之后的内容下一轮要重新读。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-insert',
    title: '桌面 · 上下文编辑器 · 添加消息模式（含第一条必须是用户消息规则）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        activeBlockId="blk_summary"
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
        rightPane={{
          kind: 'insert',
          afterLabel: '更早内容的摘要',
          role: 'user',
          isFirstPosition: true,
          text: '接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-save-confirm',
    title: '桌面 · 上下文编辑器 · 保存并生效确认弹窗',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_FULL}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        activeBlockId="blk_a1"
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
        rightPane={{
          kind: 'edit_message',
          role: 'assistant',
          tokensLabel: '约 180 token',
          beforeText: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。',
          text: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
          compareOn: true,
          costHint: '这块之后的内容下一轮要重新读。',
        }}
        saveConfirmModal={{
          deleted: 1,
          edited: 1,
          inserted: 1,
          autoPointName: '改写前 · 今天 02:31',
          costLine: '改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-stale',
    title: '桌面 · 上下文编辑器 · 保存被拒（会话有新消息，保留未保存修改）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesc0m8p2r4x1k',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="竞品调研"
        summaryMeta="共 61 个块 · 约 5.2 万 token"
        systemGroups={SYSTEM_GROUPS_FULL}
        conversationBlocks={CONVERSATION_BLOCKS_FULL}
        activeBlockId="blk_a1"
        pendingCount={3}
        costLine="改动位置之后的约 3.1 万 token 下一轮要重新读，约多花 $0.09。"
        staleBanner
        rightPane={{
          kind: 'edit_message',
          role: 'assistant',
          tokensLabel: '约 180 token',
          beforeText: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。',
          text: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
          compareOn: true,
          costHint: '刷新后将合并最新消息并保留你未保存的 3 处修改。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-context-running',
    title: '桌面 · 上下文编辑器 · 会话运行中只读态',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context/sesq4n7v2m9k3p',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context/:sessionId',
      <DesktopContextEditor
        sessionTitle="定价对比整理"
        summaryMeta="共 42 个块 · 约 3.6 万 token"
        runningBanner
        systemGroups={SYSTEM_GROUPS_COMPACT}
        conversationBlocks={RUNNING_BLOCKS}
        activeBlockId="blk_a1"
        rightPane={{
          kind: 'running_preview',
          title: '助手回复',
          tokensLabel: '约 180 token',
          text: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
        }}
      />,
    ),
  },
  {
    name: 'desktop-session-picker',
    title: '桌面 · 上下文改写 · 选择会话（含运行中禁用与已改写标签）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/context',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/context',
      <DesktopContextSessionPicker query="" sessions={SESSION_CANDIDATES} />,
    ),
  },
  {
    name: 'desktop-conversation-edited',
    title: '桌面 · 已改写会话（侧边栏「已改写」标记 + 对话页所见即所得）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/sesc0m8p2r4x1k',
    fixtures: editedConversationFixtures,
    render: () => withChatProviders(
      <DesktopScreen page={<DesktopEditedConversationPage />} />,
    ),
  },
]);

export default designFrames;
