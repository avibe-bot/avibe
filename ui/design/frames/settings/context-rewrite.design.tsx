// Design frames for Context Rewrite (上下文改写), rendered strictly from shipped
// components and synthetic fixtures (no kit/ wrappers).
// Covers: desktop split editor (light + dark), locked built-in rules, locked owned
// file pointer, tool call + result pair, insert message, save confirmation, stale
// head strip, multi-select batch bar, running read-only state, session picker,
// edited conversation/sidebar badges, and phone counterparts.
import { Route, Routes } from 'react-router-dom';

import { ChatPage } from '@/components/workbench/ChatPage';
import { ProjectsPage } from '@/components/workbench/ProjectsPage';
import { ContextRewritePage } from '@/components/settings/experimental/ContextRewritePage';
import { ContextRewriteSessionPickerPage } from '@/components/settings/experimental/ContextRewriteSessionPickerPage';
import type {
  ContextRewriteBlock,
  ContextRewriteDetailResponse,
  ContextRewriteListResponse,
  ContextRewritePreviewResponse,
} from '@/components/settings/experimental/contextRewriteApi';
import type { ContextEditPlan } from '@/components/settings/experimental/contextRewritePlan';

import { frames, type FrameSpec } from '../../frame';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { PhoneScreen } from '../../shell/PhoneScreen';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, mainBot, session } from '../../shell/fixtures';
import {
  agentSays,
  chatFixtures,
  userSays,
  withChatProviders,
} from '../chat/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const SESSION_ID = 'sesc0m8p2r4x1k';
const RUNNING_SESSION_ID = 'sesq4n7v2m9k3p';
const BOT_SESSION_ID = mainBot.session_id;
const BASE_HEAD = 'head_demo_001';

// 17 built-in read-only rules for an ordinary Web Vibey Session (synthetic data only).
const BUILTIN_BLOCKS: ContextRewriteBlock[] = [
  { id: 'agent-identity', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '身份定位', preview: 'You are Vibey, the local-first Avibe Agent.', chars: 180, estimated_tokens: 800 },
  { id: 'available-tools', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '可用工具说明', preview: 'Use built-in workspace tools safely.', chars: 420, estimated_tokens: 1100 },
  { id: 'coding-rules', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '使用规则（工具用法、并行调用、怎么读更新提示、最终回复）', preview: 'Call independent read-only tools in parallel.', chars: 1200, estimated_tokens: 1400 },
  { id: 'instruction-contract', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '说明文件格式（开头）', preview: 'Project instruction sections follow.', chars: 90, estimated_tokens: 120 },
  { id: 'instruction-close', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '说明文件格式（结尾）', preview: 'End of project instructions.', chars: 70, estimated_tokens: 100 },
  { id: 'base-capabilities-intro', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '基础能力介绍', preview: 'Avibe local capabilities overview.', chars: 160, estimated_tokens: 260 },
  { id: 'agent-working-principles', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '工作原则', preview: 'Exercise independent judgment and verify facts.', chars: 580, estimated_tokens: 900 },
  { id: 'base-capabilities-body', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '默认能力（静默回复、发文件、发图片）', preview: 'Send files with file:// links or image markdown.', chars: 420, estimated_tokens: 700 },
  { id: 'skills-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '技能加载说明', preview: 'Load skills on demand via vibe skill load.', chars: 260, estimated_tokens: 400 },
  { id: 'show-pages-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: 'Show Page 说明', preview: 'Use Show Pages for interactive visuals.', chars: 210, estimated_tokens: 320 },
  { id: 'quick-replies-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '快捷回复', preview: '## Quick-reply buttons\nAt the very end of the message...', chars: 310, estimated_tokens: 200 },
  { id: 'vault-routing-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '保险库使用规则', preview: 'Use Avibe Vault for secrets and signing.', chars: 290, estimated_tokens: 460 },
  { id: 'harness-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '后台任务与协作说明', preview: 'Use vibe task, vibe watch, and vibe agent run.', chars: 640, estimated_tokens: 1100 },
  { id: 'projects-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '项目上下文规则', preview: 'Keep project rules concise in AGENTS.md.', chars: 240, estimated_tokens: 420 },
  { id: 'mcp-capabilities-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: 'MCP 调用说明', preview: 'Discover MCP tools with vibe mcp --list.', chars: 180, estimated_tokens: 280 },
  { id: 'skills-catalog-heading', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '技能目录标题', preview: '## Available skills', chars: 60, estimated_tokens: 90 },
  { id: 'session-title-prompt', kind: 'system', editable: false, locked: true, origin: 'builtin', source_kind: null, label: '自动起会话标题', preview: 'Set a concise title once the topic is clear.', chars: 190, estimated_tokens: 250 },
];

const OWNED_SYSTEM_BLOCKS: ContextRewriteBlock[] = [
  {
    id: 'file:/Users/demo/competitor-notes/AGENTS.md',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'instruction_file',
    label: 'AGENTS.md',
    source_path: '/Users/demo/competitor-notes/AGENTS.md',
    preview: '回答竞品数据时先标明来源与日期；涉及免费版额度与试用期，以本会话确认口径为准。',
    chars: 320,
    estimated_tokens: 680,
  },
  {
    id: 'skills-catalog',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'skills_catalog',
    label: '可用技能列表（12 项）',
    source_path: null,
    preview: '- use-show-pages: Build visual pages\n- ripgrep: Fast text search',
    chars: 820,
    estimated_tokens: 1800,
  },
  {
    id: 'mcp-catalog',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'mcp_catalog',
    label: '已启用 MCP（2 项）',
    source_path: null,
    preview: '- docs_index: Search internal product docs',
    chars: 260,
    estimated_tokens: 600,
  },
  {
    id: 'agent-instructions',
    kind: 'system',
    editable: false,
    locked: true,
    origin: 'person',
    source_kind: 'agent_instructions',
    label: '自定义说明',
    source_path: null,
    preview: '默认用简洁中文回复，表格列头不超过 6 个字。',
    chars: 180,
    estimated_tokens: 420,
  },
];

const CONVERSATION_BLOCKS: ContextRewriteBlock[] = [
  {
    id: 'blk_memo',
    kind: 'memo',
    editable: true,
    locked: false,
    preview: '此前已梳理 3 家云文档产品的免费档位与企业版起始价格，待补充 CloudDoc 的免费版额度与试用期口径。',
    chars: 4200,
    estimated_tokens: 4200,
  },
  {
    id: 'blk_u1',
    kind: 'user',
    editable: true,
    locked: false,
    preview: '查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。',
    chars: 38,
    estimated_tokens: 150,
  },
  {
    id: 'blk_tool1',
    kind: 'tool',
    editable: true,
    locked: false,
    tools: ['web_fetch'],
    preview: '# CloudDoc API 定价说明 — 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。',
    chars: 5400,
    estimated_tokens: 4250,
  },
  {
    id: 'blk_a1',
    kind: 'assistant',
    editable: true,
    locked: false,
    preview: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。超出日额度后接口返回 429 限流提示。',
    chars: 64,
    estimated_tokens: 180,
  },
  {
    id: 'blk_u2',
    kind: 'user',
    editable: true,
    locked: false,
    preview: '顺手也把旧版 v1 接口的弃用日志翻出来看看，好像去年有过公告。',
    chars: 34,
    estimated_tokens: 120,
  },
  {
    id: 'blk_a2',
    kind: 'assistant',
    editable: true,
    locked: false,
    preview: '翻到了去年的 v1 公告摘要：v1 接口已于今年一季度停止新申请，现网建议直接以 v2 口径对比。',
    chars: 1800,
    estimated_tokens: 1400,
  },
  {
    id: 'blk_u3',
    kind: 'user',
    editable: true,
    locked: false,
    preview: '好，那就先按 v2 免费版 1000 次/天、试用期 30 天整理三家入门档对比表。',
    chars: 38,
    estimated_tokens: 110,
  },
  {
    id: 'blk_tool2',
    kind: 'tool',
    editable: true,
    locked: false,
    tools: ['web_fetch'],
    preview: '# NoteGrid & SheetFlow API 定价与限流文档 — 含阶梯配额、并发 QPS 与超额返回码说明。',
    chars: 21_000,
    estimated_tokens: 16_200,
  },
  {
    id: 'blk_a3',
    kind: 'assistant',
    editable: true,
    locked: false,
    preview: '整理好了三家入门档与限流对比表（含 CloudDoc、NoteGrid、SheetFlow 的免费日额度、试用期、并发限制与计费口径）。',
    chars: 16_500,
    estimated_tokens: 12_990,
  },
];

const ALL_BLOCKS: ContextRewriteBlock[] = [
  ...BUILTIN_BLOCKS,
  ...OWNED_SYSTEM_BLOCKS,
  ...CONVERSATION_BLOCKS,
];

const LIST_RESPONSE: ContextRewriteListResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  blocks: ALL_BLOCKS,
  count: ALL_BLOCKS.length,
  next_offset: null,
};

const DETAIL_ASSISTANT: ContextRewriteDetailResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  id: 'blk_a1',
  kind: 'assistant',
  parts: [
    {
      type: 'text',
      role: 'assistant',
      editable: true,
      text: '查到了：CloudDoc API 免费版每天最多 100 次请求，新注册团队默认享有 7 天试用期。超出日额度后接口返回 429 限流提示。',
    },
  ],
};

const DETAIL_LOCKED_BUILTIN: ContextRewriteDetailResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  id: 'quick-replies-prompt',
  kind: 'system',
  text: [
    '## Quick-reply buttons',
    'At the very end of the message, add a `---` separator followed by `[button text]` to provide clickable quick replies.',
    '',
    'Rules:',
    '- Suggest 2-4 likely next replies based on context.',
    '- Keep each button concise (at most 20 characters).',
  ].join('\n'),
};

const DETAIL_LOCKED_OWNED: ContextRewriteDetailResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  id: 'file:/Users/demo/competitor-notes/AGENTS.md',
  kind: 'system',
  text: [
    '# Competitor Notes',
    '',
    '- 回答竞品数据时先标明来源与日期。',
    '- 涉及免费版额度与试用期，以本会话确认口径为准。',
    '- 输出表格优先用简洁中文列头，避免冗长脚注。',
  ].join('\n'),
};

const DETAIL_TOOL_PAIR: ContextRewriteDetailResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  id: 'blk_tool1',
  kind: 'tool',
  parts: [
    {
      type: 'call',
      name: 'web_fetch',
      arguments: {
        url: 'https://docs.example.test/pricing',
        format: 'markdown',
      },
    },
    {
      type: 'text',
      role: 'tool_result',
      editable: true,
      text: [
        '# CloudDoc API 定价说明',
        '文档地址：https://docs.example.test/pricing',
        '',
        '免费版每天最多 1000 次请求，超出后返回限流提示。',
        '新注册团队默认享有试用期 30 天，到期前可随时升级。',
      ].join('\n'),
    },
    {
      type: 'result_end',
      name: 'web_fetch',
    },
  ],
};

const PREVIEW_RESPONSE: ContextRewritePreviewResponse = {
  ok: true,
  base_head: BASE_HEAD,
  version_id: 'ver_001',
  restore_points_enabled: true,
  save_enabled: true,
  tokens: 31_000,
  cost_usd: 0.09,
  warnings: [],
};

const DEMO_PLAN: ContextEditPlan = {
  deletedIds: ['blk_u2'],
  edits: {
    blk_a1: {
      0: '查到了：CloudDoc API 免费版每天最多 1000 次请求，新注册团队默认享有 30 天试用期。超出日额度后接口返回 429 限流提示。',
    },
  },
  inserts: [
    {
      tempId: 'ins_demo_1',
      before: 'blk_u3',
      role: 'user',
      text: '确认一下：后面所有对比都按免费版 1000 次/天、试用期 30 天算。',
    },
  ],
};

function editorFixtures(
  detail: ContextRewriteDetailResponse,
  options: { running?: boolean; saveEnabled?: boolean; restorePointsEnabled?: boolean; botConversation?: boolean } = {},
) {
  const sid = options.botConversation ? BOT_SESSION_ID : options.running ? RUNNING_SESSION_ID : SESSION_ID;
  const title = options.botConversation ? '' : options.running ? '定价对比整理' : '竞品调研';
  const restorePointsEnabled = options.restorePointsEnabled ?? true;
  const saveEnabled = restorePointsEnabled ? (options.saveEnabled ?? false) : false;
  return settingsFixtures({
    '/api/settings/experimental/context-rewrite': { enabled: true },
    [`/api/sessions/${sid}`]: options.botConversation
      ? session(sid, 'proj_avibe', '', { project_id: null, scope_id: null })
      : session(sid, 'proj_avibe', title),
    [`POST /api/sessions/${sid}/context-rewrite/list`]: options.running
      ? new Response(JSON.stringify({ ok: false, code: 'busy' }), {
        status: 409,
        headers: { 'Content-Type': 'application/json' },
      })
      : { ...LIST_RESPONSE, restore_points_enabled: restorePointsEnabled, save_enabled: saveEnabled },
    [`POST /api/sessions/${sid}/context-rewrite/detail`]: {
      ...detail,
      restore_points_enabled: restorePointsEnabled,
      save_enabled: saveEnabled,
    },
    [`POST /api/sessions/${sid}/context-rewrite/preview-edit`]: {
      ...PREVIEW_RESPONSE,
      restore_points_enabled: restorePointsEnabled,
      save_enabled: saveEnabled,
    },
  }, options.botConversation ? { bots: [{ ...mainBot, display_name: '奶酪包' }] } : undefined);
}

const pickerFixtures = settingsFixtures({
  '/api/settings/experimental/context-rewrite': { enabled: true },
  '/api/settings/experimental/source-filter/sessions': {
    sessions: [
      {
        id: SESSION_ID,
        title: '竞品调研',
        backend: 'vibey',
        agent_name: 'vibey',
        kind: 'project',
        scope_id: 'avibe::project::proj_avibe',
        scope_label: 'Avibe 产品调研',
        platform: 'avibe',
        last_active_at: '2026-12-13T10:15:00Z',
        visibility: 'foreground',
        status: 'active',
        agent_status: 'idle',
        context_edited: true,
        selectable: true,
        inactive_reason: null,
      },
      {
        id: RUNNING_SESSION_ID,
        title: '定价对比整理',
        backend: 'vibey',
        agent_name: 'vibey',
        kind: 'project',
        scope_id: 'avibe::project::proj_avibe',
        scope_label: 'Avibe 产品调研',
        platform: 'avibe',
        last_active_at: '2026-12-13T10:20:00Z',
        visibility: 'foreground',
        status: 'active',
        agent_status: 'running',
        selectable: true,
        inactive_reason: null,
      },
      {
        id: 'ses_main',
        title: '',
        backend: 'vibey',
        agent_name: 'main',
        kind: 'bot',
        scope_id: 'avibe::bot::main',
        scope_label: null,
        platform: 'avibe',
        last_active_at: '2026-12-13T09:50:00Z',
        visibility: 'foreground',
        status: 'active',
        agent_status: 'idle',
        selectable: true,
        inactive_reason: null,
      },
    ],
    next_page: null,
  },
}, { bots: [{ ...mainBot, display_name: '奶酪包' }] });

const editedAsk1 = userSays('查一下 CloudDoc API 的免费版额度，顺便确认新注册团队的试用期是几天。', 20);
const editedReply1 = {
  ...agentSays(
    '查到了：CloudDoc API 免费版每天最多 **1000 次请求**，新注册团队默认享有 **30 天试用期**。',
    18,
  ),
  edited: true,
};
const editedAsk2 = {
  ...userSays('接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。', 10),
  edited: true,
};
const editedReply2 = agentSays(
  '好的，已经按这个口径整理好三家入门档对比表：CloudDoc 在免费日额度与试用时长上都更宽松，标准版按调用量计费。',
  8,
);

const editedSessionRow = {
  ...session(SESSION_ID, 'proj_avibe', '竞品调研', { pinned: true }),
  context_edited: true,
};

const editedConversationFixtures = chatFixtures({
  session: { id: SESSION_ID, title: '竞品调研', context_edited: true },
  ui: { show_agent_activity: false },
  messages: [editedAsk1, editedReply1, editedAsk2, editedReply2],
  extra: {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [editedSessionRow, ...(demoSessions.proj_avibe ?? [])],
    },
  },
});

const mobileProjectsBadgeFixtures = workbenchFixtures(
  {},
  {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    unreadBySession: { [SESSION_ID]: 2 },
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [
        editedSessionRow,
        session(RUNNING_SESSION_ID, 'proj_avibe', '定价对比整理', { agent_status: 'running' }),
        session('sesw7k3n9v5b2m', 'proj_avibe', '行业周报'),
      ],
    },
  },
);

const designFrames: FrameSpec[] = frames([
  // ----- Desktop frames (1440×900 / 1440×1000) -----
  {
    name: 'desktop-context-editor',
    title: '桌面 · 上下文编辑器（主视图：左列表含待保存修改 + 右编辑与改前/改后对照）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'desktop-context-locked',
    title: '桌面 · 上下文编辑器 · 锁定的内置规则只读视图（展开 17 块）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_LOCKED_BUILTIN),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="quick-replies-prompt"
        defaultExpandedGroups={{ builtin: true }}
      />,
    ),
  },
  {
    name: 'desktop-context-owned-locked',
    title: '桌面 · 上下文编辑器 · 来自文件的系统提示词只读指引（AGENTS.md）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_LOCKED_OWNED),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="file:/Users/demo/competitor-notes/AGENTS.md"
        defaultExpandedGroups={{ agents_md: true }}
      />,
    ),
  },
  {
    name: 'desktop-context-tool-pair',
    title: '桌面 · 上下文编辑器 · 工具调用（只读）+ 结果（可编辑）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_TOOL_PAIR),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_tool1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'desktop-context-insert',
    title: '桌面 · 上下文编辑器 · 添加消息模式（含第一条必须是用户消息规则）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_memo"
        defaultInsertAfterId="blk_memo"
        defaultInsertRole="user"
        defaultInsertText="接下来按免费版 1000 次/天、试用期 30 天的口径，对比另外两家的入门档。"
      />,
    ),
  },
  {
    name: 'desktop-context-save-confirm',
    title: '桌面 · 上下文编辑器 · 保存并生效确认弹窗（当前上线态：保存尚未开放）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
        defaultSaveConfirmOpen
        defaultAutoPointPreviewName="改写前 · 今天 02:31"
      />,
    ),
  },
  {
    name: 'desktop-context-save-confirm-enabled',
    title: '桌面 · 上下文编辑器 · 保存并生效确认弹窗（开放写入后）',
    width: 1440,
    height: 900,
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { saveEnabled: true }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
        defaultSaveConfirmOpen
        defaultAutoPointPreviewName="改写前 · 今天 02:31"
      />,
    ),
  },
  {
    name: 'desktop-context-needs-restore-points',
    title: '桌面 · 上下文编辑器 · 未开启「存档点」（提示开启存档点，不显示尚未开放）',
    width: 1440,
    height: 900,
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { restorePointsEnabled: false, saveEnabled: false }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'desktop-context-stale',
    title: '桌面 · 上下文编辑器 · 保存被拒（会话有新消息，保留未保存修改）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
        defaultStale
      />,
    ),
  },
  {
    name: 'desktop-context-multi-select',
    title: '桌面 · 上下文编辑器 · 多选批量删除条',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultCheckedIds={['blk_u2', 'blk_a2']}
      />,
    ),
  },
  {
    name: 'desktop-context-running',
    title: '桌面 · 上下文编辑器 · 会话运行中只读态',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${RUNNING_SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { running: true }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage />,
    ),
  },
  {
    name: 'desktop-context-bot',
    title: '桌面 · 上下文改写 · 伙伴对话头部显示伙伴名称（非 #s_main）',
    width: 1440,
    height: 900,
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${BOT_SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { botConversation: true, restorePointsEnabled: true, saveEnabled: true }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage defaultSelectedId="blk_a1" />,
    ),
  },
  {
    name: 'desktop-session-picker',
    title: '桌面 · 上下文改写 · 选择会话（含运行中禁用与已改写标签）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter/context',
    fixtures: pickerFixtures,
    render: settingsPage(
      'experimental/source-filter/context',
      <ContextRewriteSessionPickerPage />,
    ),
  },
  {
    name: 'desktop-conversation-edited',
    title: '桌面 · 已改写会话（侧边栏与头部「已改写」标记 + 气泡「已改写」标签）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/chat/${SESSION_ID}`,
    fixtures: editedConversationFixtures,
    render: () => withChatProviders(
      <DesktopScreen
        page={(
          <Routes>
            <Route path="/chat/:sessionId" element={<ChatPage />} />
          </Routes>
        )}
      />,
    ),
  },

  // ----- Phone frames (390×844) -----
  {
    name: 'phone-session-picker',
    title: '手机 · 上下文改写 · 选择会话（含运行中禁用与已改写标签）',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: '/settings/experimental/source-filter/context',
    fixtures: pickerFixtures,
    render: settingsPage(
      'experimental/source-filter/context',
      <ContextRewriteSessionPickerPage />,
    ),
  },
  {
    name: 'phone-context-bot',
    title: '手机 · 上下文改写 · 伙伴对话头部显示伙伴名称（非 #s_main）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${BOT_SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { botConversation: true, restorePointsEnabled: true, saveEnabled: true }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage />,
    ),
  },
  {
    name: 'phone-context-list',
    title: '手机 · 上下文改写 · 块列表与待保存修改',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage defaultPlan={DEMO_PLAN} />,
    ),
  },
  {
    name: 'phone-context-edit-message',
    title: '手机 · 上下文改写 · 编辑助手回复（底部抽屉）',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_a1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'phone-context-row-menu',
    title: '手机 · 上下文改写 · 对话块 ⋯ 菜单（在后面添加消息 / 删除这块）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultMobileRowMenuId="blk_u1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'phone-context-insert',
    title: '手机 · 上下文改写 · 添加消息（底部抽屉）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultInsertAfterId="blk_memo"
        defaultInsertRole="user"
        defaultInsertText="先确认口径：免费版按每天 1000 次请求、试用期按 30 天计。"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'phone-context-tool-pair',
    title: '手机 · 上下文改写 · 工具调用 + 结果（底部抽屉）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_TOOL_PAIR),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="blk_tool1"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'phone-context-system-owned',
    title: '手机 · 上下文改写 · 自己的系统提示词（项目说明文件 · 只读指向）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_LOCKED_OWNED),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultSelectedId="file:/Users/demo/competitor-notes/AGENTS.md"
        defaultPlan={DEMO_PLAN}
      />,
    ),
  },
  {
    name: 'phone-context-save-confirm',
    title: '手机 · 上下文改写 · 保存并生效确认（底部抽屉）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultPlan={DEMO_PLAN}
        defaultSaveConfirmOpen
        defaultAutoPointPreviewName="改写前 · 今天 02:31"
      />,
    ),
  },
  {
    name: 'phone-context-needs-restore-points',
    title: '手机 · 上下文改写 · 未开启「存档点」（底部条提示开启存档点，不显示尚未开放）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { restorePointsEnabled: false, saveEnabled: false }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage defaultPlan={DEMO_PLAN} />,
    ),
  },
  {
    name: 'phone-context-stale',
    title: '手机 · 上下文改写 · 保存被拒（会话有新消息）',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage
        defaultPlan={DEMO_PLAN}
        defaultStale
      />,
    ),
  },
  {
    name: 'phone-context-running',
    title: '手机 · 上下文改写 · 会话运行中只读态',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${RUNNING_SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_ASSISTANT, { running: true }),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage />,
    ),
  },
  {
    name: 'phone-context-locked',
    title: '手机 · 上下文改写 · 锁定的内置规则只读视图',
    ...phone(IPHONE_17_PRO.height),
    themes: ['light'],
    status: 'shipped',
    route: `/settings/experimental/source-filter/context/${SESSION_ID}`,
    fixtures: editorFixtures(DETAIL_LOCKED_BUILTIN),
    render: settingsPage(
      'experimental/source-filter/context/:sessionId',
      <ContextRewritePage defaultSelectedId="quick-replies-prompt" />,
    ),
  },
  {
    name: 'phone-conversation-edited',
    title: '手机 · 会话页 · 上下文已改写（所见即所得）',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: `/chat/${SESSION_ID}`,
    fixtures: editedConversationFixtures,
    render: () => withChatProviders(
      <PhoneScreen>
        <Routes>
          <Route path="/chat/:sessionId" element={<ChatPage />} />
        </Routes>
      </PhoneScreen>,
    ),
  },
  {
    name: 'phone-sidebar-badge',
    title: '手机 · 会话列表 · 已改写标记',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: '/projects',
    fixtures: mobileProjectsBadgeFixtures,
    render: () => (
      <PhoneScreen>
        <ProjectsPage />
      </PhoneScreen>
    ),
  },
]);

export default designFrames;
