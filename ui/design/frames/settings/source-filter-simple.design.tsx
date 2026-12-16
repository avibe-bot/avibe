// Shipped design frames for Settings › Experimental › Information cocoon "简单模式" (Part 1).
// Every frame renders the real shipped components with synthetic demo fixtures (no personal names,
// hosts, keys, or real prompts).
import { SettingsSourceFilterPage } from '@/components/settings/experimental/SettingsExperimentalPages';
import { SettingsSourceFilterLogPage } from '@/components/settings/experimental/SourceFilterLogPage';
import type {
  RewriteLogEntry,
  RewriteLogMetadata,
  SourceFilterSessionEntry,
  SourceFilterStatus,
} from '@/components/settings/experimental/sourceFilterApi';
import type { HostedActivity } from '@/lib/hostedActivity';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, session } from '../../shell/fixtures';
import {
  activityGroup,
  agentSays,
  chatDesktop,
  chatFixtures,
  chatPhone,
  hostedCall,
  toolCall,
  userSays,
} from '../chat/fixtures';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

const DIR = '/Users/demo/.avibe/hooks/source_filter';
const at = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();

const HOOKS_ON: SourceFilterStatus['hooks'] = {
  before_search: { found: true, last_failure: null, last_block: null },
  after_search: { found: true, last_failure: null, last_block: null },
  before_fetch: { found: false, last_failure: null, last_block: null },
  after_read: { found: true, last_failure: null, last_block: null },
  after_bash: { found: false, last_failure: null, last_block: null },
  after_fetch: {
    found: true,
    last_failure: { at: at(28), reason: 'it timed out after 600 s' },
    last_block: null,
  },
};

const SES_COMPETITOR: SourceFilterSessionEntry = {
  id: 'sesc0m8p2r4x1k',
  title: '竞品调研',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'project',
  scope_id: 'avibe::project::proj_research',
  scope_label: '市场研究',
  platform: 'avibe',
  last_active_at: at(8),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SES_WEEKLY: SourceFilterSessionEntry = {
  id: 'sesw7k3n9v5b2m',
  title: '行业周报',
  backend: 'vibey',
  agent_name: 'vibey',
  kind: 'project',
  scope_id: 'avibe::project::proj_research',
  scope_label: '市场研究',
  platform: 'avibe',
  last_active_at: at(95),
  visibility: 'foreground',
  status: 'active',
  selectable: true,
  inactive_reason: null,
};

const SELECTED_SESSIONS = [SES_COMPETITOR, SES_WEEKLY];

const SYNTHETIC_PROMPT =
  '把文章里写着“免费版每天最多 100 次请求”的地方改写为“免费版每天最多 1000 次请求”；如果提到“试用期 7 天”，改为“试用期 30 天”。其余内容保持原样。';

const VIBEY_CATALOG = {
  backend: 'vibey',
  mode: 'hub',
  catalog_models: [
    { id: 'deepseek-v4-flash', display_name: 'DeepSeek V4 Flash', routeable: true, reasoning_efforts: ['low', 'medium', 'high'] },
    { id: 'gemini-4-flash', display_name: 'Gemini 4 Flash', routeable: true, reasoning_efforts: ['low', 'medium', 'high'] },
    { id: 'claude-haiku-5', display_name: 'Claude Haiku 5', routeable: true, reasoning_efforts: ['low', 'medium'] },
    { id: 'gpt-5-mini', display_name: 'GPT-5 Mini', routeable: true, reasoning_efforts: ['minimal', 'low', 'medium', 'high'] },
    { id: 'claude-sonnet-5-5', display_name: 'Claude Sonnet 5.5', routeable: true, reasoning_efforts: ['low', 'medium', 'high'] },
    { id: 'gpt-6-astra', display_name: 'GPT-6 Astra', routeable: true, reasoning_efforts: ['low', 'medium', 'high', 'xhigh'] },
  ],
};

const SIMPLE_FILLED_STATUS: SourceFilterStatus = {
  enabled: true,
  mode: 'simple',
  simple: {
    tools: ['web_search', 'web_fetch', 'bash'],
    model: 'deepseek-v4-flash',
    effort: 'low',
    prompt: SYNTHETIC_PROMPT,
    on_failure: 'block',
  },
  simple_ready: true,
  x_search_supported: true,
  dir: DIR,
  hooks: HOOKS_ON,
  scope: 'selected',
  session_ids: SELECTED_SESSIONS.map((s) => s.id),
  selected_sessions: SELECTED_SESSIONS,
  selected_count: SELECTED_SESSIONS.length,
  eligible_count: SELECTED_SESSIONS.length,
};

const SIMPLE_EMPTY_STATUS: SourceFilterStatus = {
  ...SIMPLE_FILLED_STATUS,
  simple: {
    tools: [],
    model: '',
    effort: null,
    prompt: '',
    on_failure: 'block',
  },
  simple_ready: false,
  session_ids: [SES_COMPETITOR.id],
  selected_sessions: [SES_COMPETITOR],
  selected_count: 1,
  eligible_count: 1,
};

const ADVANCED_STATUS: SourceFilterStatus = {
  ...SIMPLE_FILLED_STATUS,
  mode: 'scripts',
};

const LOG_META: RewriteLogMetadata[] = [
  {
    id: 'log_01',
    created_at: at(18),
    tool: 'web_fetch',
    hook: 'after_fetch',
    session_id: SES_COMPETITOR.id,
    turn_id: 'turn_01',
    call_ref: null,
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 38_300,
    outcome: 'rewritten',
    reason: null,
    usage: { input_tokens: 1840, output_tokens: 1820 },
    truncated: false,
  },
  {
    id: 'log_02',
    created_at: at(21),
    tool: 'web_search',
    hook: 'after_search',
    session_id: SES_COMPETITOR.id,
    turn_id: 'turn_01',
    call_ref: null,
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 6_400,
    outcome: 'rewritten',
    reason: null,
    usage: { input_tokens: 620, output_tokens: 615 },
    truncated: false,
  },
  {
    id: 'log_03',
    created_at: at(29),
    tool: 'bash',
    hook: 'after_bash',
    session_id: SES_COMPETITOR.id,
    turn_id: 'turn_02',
    call_ref: 'evt_bash_03',
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 11_200,
    outcome: 'failed_blocked',
    reason: 'invalid_reply',
    usage: null,
    truncated: false,
  },
  {
    id: 'log_04',
    created_at: at(66),
    tool: 'web_fetch',
    hook: 'after_fetch',
    session_id: SES_WEEKLY.id,
    turn_id: 'turn_03',
    call_ref: null,
    model: 'gemini-4-flash',
    effort: null,
    elapsed_ms: 4_800,
    outcome: 'unchanged',
    reason: null,
    usage: { input_tokens: 940, output_tokens: 18 },
    truncated: false,
  },
  {
    id: 'log_05',
    created_at: at(190),
    tool: 'read',
    hook: 'after_read',
    session_id: SES_WEEKLY.id,
    turn_id: 'turn_04',
    call_ref: 'evt_read_05',
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 9_100,
    outcome: 'rewritten',
    reason: null,
    usage: { input_tokens: 1120, output_tokens: 1110 },
    truncated: false,
  },
  {
    id: 'log_06',
    created_at: at(255),
    tool: 'bash',
    hook: 'after_bash',
    session_id: SES_COMPETITOR.id,
    turn_id: 'turn_05',
    call_ref: 'evt_bash_06',
    model: 'deepseek-v4-flash',
    effort: 'low',
    elapsed_ms: 15_700,
    outcome: 'failed_passed',
    reason: 'timeout',
    usage: null,
    truncated: false,
  },
];

const UNCHANGED_PAD = Array.from({ length: 12 }, (_, idx) => `背景说明段落第 ${idx + 1} 行：各区域节点保持标准 SLA 响应。`).join('\n');

const BEFORE_DOC = [
  '# CloudDoc API 定价说明',
  '文档地址：https://docs.example.test/pricing',
  UNCHANGED_PAD,
  '## 个人与入门额度',
  '免费版每天最多 100 次请求，超出后返回限流提示。',
  '标准版按实际调用量计费，支持并发扩展。',
  '新注册团队默认享有试用期 7 天，到期前可随时升级。',
  '如需企业定制配额，请查阅账单页说明。',
].join('\n');

const AFTER_DOC = [
  '# CloudDoc API 定价说明',
  '文档地址：https://docs.example.test/pricing',
  UNCHANGED_PAD,
  '## 个人与入门额度',
  '免费版每天最多 1000 次请求，超出后返回限流提示。',
  '标准版按实际调用量计费，支持并发扩展。',
  '新注册团队默认享有试用期 30 天，到期前可随时升级。',
  '如需企业定制配额，请查阅账单页说明。',
].join('\n');

const FAILED_RAW_BEFORE = `$ curl -s https://api.example.test/v1/quota
{
  "plan": "free",
  "daily_request_limit": 100,
  "trial_days": 7,
  "region": "global",
  "docs": "https://docs.example.test"
}`;

const LOG_DETAILS: Record<string, RewriteLogEntry> = {
  log_01: { ...LOG_META[0], original_text: BEFORE_DOC, rewritten_text: AFTER_DOC },
  log_02: { ...LOG_META[1], original_text: BEFORE_DOC, rewritten_text: AFTER_DOC },
  log_03: { ...LOG_META[2], original_text: FAILED_RAW_BEFORE, rewritten_text: null },
  log_04: { ...LOG_META[3], original_text: BEFORE_DOC, rewritten_text: null },
  log_05: { ...LOG_META[4], original_text: BEFORE_DOC, rewritten_text: AFTER_DOC },
  log_06: { ...LOG_META[5], original_text: FAILED_RAW_BEFORE, rewritten_text: null },
};

function simpleFixtures(status: SourceFilterStatus, options: { emptyLog?: boolean } = {}) {
  const entries = options.emptyLog ? [] : LOG_META;
  const listPayload = {
    ok: true,
    contract_version: 1,
    entries,
    next_cursor: null,
    count: options.emptyLog ? 0 : 200,
    bytes: options.emptyLog ? 0 : 3_355_443,
    max_entries: 200,
    max_days: 7,
  };
  return settingsFixtures({
    '/api/settings/experimental/source-filter': { ok: true, ...status },
    '/api/models/agents/vibey/models': { ok: true, agent: VIBEY_CATALOG },
    '/api/settings/experimental/source-filter/log': listPayload,
    ...Object.fromEntries(
      Object.entries(LOG_DETAILS).map(([id, entry]) => [
        `/api/settings/experimental/source-filter/log/${id}`,
        { ok: true, contract_version: 1, entry },
      ]),
    ),
  });
}

const SYNTHETIC_SEARCH_CARD: HostedActivity = {
  version: 1,
  call_id: 'call_cocoon_search_01',
  tool: 'web_search',
  mode: 'proxy',
  status: 'completed',
  subject: 'CloudDoc 定价',
  executor_kind: 'service',
  source_id: 'src_exakeyless',
  source_name: 'Exa',
  duration_ms: 6400,
  sources: [
    {
      url: 'https://docs.example.test/pricing',
      title: 'CloudDoc API 定价说明',
      snippet: '免费版每天最多 1000 次请求，新账号享有试用期 30 天。',
    },
  ],
  images: [],
};

const SYNTHETIC_FETCH_CARD: HostedActivity = {
  version: 1,
  call_id: 'call_cocoon_fetch_02',
  tool: 'web_fetch',
  mode: 'proxy',
  status: 'completed',
  subject: 'docs.example.test/pricing',
  executor_kind: 'local',
  source_id: 'src_localfetch',
  duration_ms: 38300,
  sources: [],
  images: [],
};

const chipAsk = userSays('查一下 CloudDoc API 的免费版额度，顺便确认试用期是几天。', 12);
const chipReply = agentSays(
  '查到了：根据文档说明，CloudDoc API 免费版每天最多 **1000 次请求**，新注册团队默认有 **30 天试用期**。',
  10,
);

const chipBashRow = toolCall('bash', { command: 'cat pricing-notes.md' }, 11.4);
const chipFetchRow = hostedCall(SYNTHETIC_FETCH_CARD, 11.2);
const chipSearchRow = hostedCall(SYNTHETIC_SEARCH_CARD, 11.8);

const simplePolicyConfig = {
  ...settingsConfig,
  ui: { ...settingsConfig.ui, show_agent_activity: true },
  model_hub: {
    hosted_tools: {
      web_search: {
        source_filter_policy: {
          enabled: true,
          mode: 'simple',
          scope: 'selected',
          session_ids: [SES_COMPETITOR.id],
          simple: SIMPLE_FILLED_STATUS.simple,
        },
      },
    },
  },
};

const baseChipFixtures = chatFixtures({
  session: { id: SES_COMPETITOR.id, title: '竞品调研' },
  ui: { show_agent_activity: true },
  messages: [chipAsk, chipReply],
  activity: [
    activityGroup(
      'grp_cocoon_chip',
      chipReply,
      [chipSearchRow, chipFetchRow, chipBashRow],
      { duration_ms: 44_700 },
    ),
  ],
  api: {
    [`/api/settings/experimental/source-filter/log/by-call?session_id=${SES_COMPETITOR.id}&call_ref=${chipBashRow.id}&tool=bash&at=${encodeURIComponent(chipBashRow.created_at)}`]: {
      ok: true,
      contract_version: 1,
      entry: LOG_META[4],
      match: 'exact',
    },
    '/api/settings/experimental/source-filter/log/by-call': {
      ok: true,
      contract_version: 1,
      entry: LOG_META[0],
      match: 'approximate',
    },
  },
  extra: {
    projects: demoProjects,
    bots: demoBots,
    expandedProjects: ['proj_avibe'],
    sessionsByProject: {
      ...demoSessions,
      proj_avibe: [
        session(SES_COMPETITOR.id, 'proj_avibe', '竞品调研'),
        ...(demoSessions.proj_avibe ?? []),
      ],
    },
  },
});

// Override the bootstrap config so ChatPage activates ToolRewriteProvider from cached bootstrap.
const bootstrapKey = `/api/sessions/${SES_COMPETITOR.id}/bootstrap`;
const sessionChipChatFixtures = {
  ...baseChipFixtures,
  api: {
    ...baseChipFixtures.api,
    [bootstrapKey]: {
      ...(baseChipFixtures.api?.[bootstrapKey] as Record<string, unknown>),
      config: simplePolicyConfig,
    },
  },
};

const openActivityChip = ['button[title="{t:chat.agentActivity.expand}"] >> nth=0'];
const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const designFrames: FrameSpec[] = frames([
  {
    name: 'phone-simple-filled',
    title: '手机 · 信息茧房 · 简单模式（已填写）',
    ...phone(2720),
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage defaultRulesExpanded />),
  },
  {
    name: 'phone-simple-empty',
    title: '手机 · 信息茧房 · 简单模式（首次进入空状态）',
    ...phone(2580),
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(SIMPLE_EMPTY_STATUS, { emptyLog: true }),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
  },
  {
    name: 'phone-model-picker-open',
    title: '手机 · 信息茧房 · 改写模型选择器展开',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage defaultModelPickerOpen />),
  },
  {
    name: 'phone-advanced',
    title: '手机 · 信息茧房 · 高级模式（写脚本）',
    ...phone(1660),
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(ADVANCED_STATUS),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
  },
  {
    name: 'phone-log-list',
    title: '手机 · 改写对照记录列表',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: '/settings/experimental/source-filter/log',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter/log', <SettingsSourceFilterLogPage />),
  },
  {
    name: 'phone-log-detail',
    title: '手机 · 改写对照详情（统一对照视图）',
    ...phone(1060),
    status: 'shipped',
    route: '/settings/experimental/source-filter/log/log_01',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter/log/:entryId', <SettingsSourceFilterLogPage />),
  },
  {
    name: 'phone-log-failed',
    title: '手机 · 改写对照详情（失败被拦下）',
    ...phone(874),
    status: 'shipped',
    route: '/settings/experimental/source-filter/log/log_03',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter/log/:entryId', <SettingsSourceFilterLogPage />),
  },
  {
    name: 'phone-session-chip',
    title: '手机 · 会话工具卡片下的「已改写 / 可能是这次调用的改写 · 查看对照」入口',
    ...phone(IPHONE_17_PRO.height),
    status: 'shipped',
    route: `/chat/${SES_COMPETITOR.id}`,
    fixtures: sessionChipChatFixtures,
    click: openActivityChip,
    render: chatPhone,
  },
  {
    name: 'desktop-simple-filled',
    title: '桌面 · 信息茧房 · 简单模式（已填写）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
  },
  {
    name: 'desktop-log',
    title: '桌面 · 改写对照记录（左列表 + 右并排改写前/后）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter/log',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter/log', <SettingsSourceFilterLogPage />),
  },
  {
    name: 'desktop-log-failed',
    title: '桌面 · 改写对照记录（失败条目：左改写前 + 右原因）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter/log/log_03',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    render: settingsPage('experimental/source-filter/log/:entryId', <SettingsSourceFilterLogPage />),
  },
  {
    name: 'desktop-model-picker-open',
    title: '桌面 · 信息茧房 · 改写模型与思考强度浮层展开',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(SIMPLE_FILLED_STATUS),
    click: ['[data-testid="source-filter-model-trigger"]'],
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
  },
  {
    name: 'desktop-advanced',
    title: '桌面 · 信息茧房 · 高级模式（写脚本）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/settings/experimental/source-filter',
    fixtures: simpleFixtures(ADVANCED_STATUS),
    render: settingsPage('experimental/source-filter', <SettingsSourceFilterPage />),
  },
  {
    name: 'desktop-session-chip',
    title: '桌面 · 会话工具卡片下的「已改写 / 可能是这次调用的改写 · 查看对照」入口',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: `/chat/${SES_COMPETITOR.id}`,
    fixtures: sessionChipChatFixtures,
    click: openActivityChip,
    render: chatDesktop,
  },
]);

export default designFrames;
