// Proposed design frames for Settings › Experimental › Information cocoon "简单模式" (Part 1).
// All fixtures are clean synthetic demo data (no personal names, hosts, keys, or real prompts).
import type {
  SourceFilterSessionEntry,
  SourceFilterStatus,
} from '@/components/settings/experimental/sourceFilterApi';
import type { HostedActivity } from '@/lib/hostedActivity';

import { frames, type FrameSpec } from '../../frame';
import {
  CocoonLogDetailPage,
  CocoonLogListPage,
  CocoonModelPickerSheet,
  CocoonRewrittenToolLinkOverlay,
  CocoonSourceFilterPage,
  DesktopCocoonLogPage,
  DesktopCocoonSessionChip,
  DesktopCocoonSimplePage,
  type CocoonDiffLine,
  type CocoonLogEntry,
  type CocoonModelOption,
  type CocoonSourceFilterPageProps,
  type SideBySideDiffRow,
} from '../../kit/cocoon-simple';
import { fluidSettingsPage } from '../../kit/fluid-settings-layout';
import { DESIGN_NOW } from '../../shell/clock';
import { DesktopScreen } from '../../shell/DesktopScreen';
import { PhoneConversation } from '../../shell/PhoneScreen';
import { demoBots, demoProjects, demoSessions, IPHONE_17_PRO, session } from '../../shell/fixtures';
import { activityGroup, agentSays, chatFixtures, hostedCall, userSays, withChatProviders } from '../chat/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const DIR = '/Users/demo/.avibe/hooks/source_filter';
const at = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();

const HOOKS_ON: SourceFilterStatus['hooks'] = {
  before_search: { found: true, last_failure: null },
  after_search: { found: true, last_failure: null },
  before_fetch: { found: false, last_failure: null },
  after_read: { found: true, last_failure: null },
  after_bash: { found: false, last_failure: null },
  after_fetch: {
    found: true,
    last_failure: { at: at(28), reason: 'it timed out after 600 s' },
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

const HUB_MODELS: readonly CocoonModelOption[] = [
  { id: 'deepseek-v4-flash', label: 'DeepSeek V4 Flash' },
  { id: 'gemini-4-flash', label: 'Gemini 4 Flash' },
  { id: 'claude-haiku-5', label: 'Claude Haiku 5' },
  { id: 'gpt-5-mini', label: 'GPT-5 Mini' },
  { id: 'claude-sonnet-5-5', label: 'Claude Sonnet 5.5' },
  { id: 'gpt-6-astra', label: 'GPT-6 Astra' },
];

const EFFORT_OPTIONS = [
  { id: 'default', label: '默认' },
  { id: 'low', label: '低' },
  { id: 'medium', label: '中' },
  { id: 'high', label: '高' },
] as const;

const SIMPLE_FILLED_PROPS: CocoonSourceFilterPageProps = {
  mode: 'simple',
  scope: 'selected',
  selectedSessions: SELECTED_SESSIONS,
  dir: DIR,
  hooks: HOOKS_ON,
  checkedTools: ['web_search', 'web_fetch', 'bash'],
  modelLabel: 'DeepSeek V4 Flash',
  effortLabel: '低',
  prompt: SYNTHETIC_PROMPT,
  rulesExpanded: true,
  failPolicy: 'block',
  logSummary: '最近 200 条 · 占用 3.2 MB',
  hasLogs: true,
  unsavedChanges: true,
  saveDisabled: false,
};

const SIMPLE_EMPTY_PROPS: CocoonSourceFilterPageProps = {
  mode: 'simple',
  scope: 'selected',
  selectedSessions: [SES_COMPETITOR],
  dir: DIR,
  hooks: HOOKS_ON,
  checkedTools: [],
  modelLabel: 'DeepSeek V4 Flash',
  effortLabel: '低',
  prompt: '',
  rulesExpanded: false,
  failPolicy: 'block',
  logSummary: '暂无记录',
  hasLogs: false,
  unsavedChanges: false,
  saveDisabled: true,
  saveHint: '先勾选工具并写下改写要求。',
};

const ADVANCED_PROPS: CocoonSourceFilterPageProps = {
  ...SIMPLE_FILLED_PROPS,
  mode: 'advanced',
};

const LOG_ENTRIES: readonly CocoonLogEntry[] = [
  {
    id: 'log_01',
    time: '今天 01:42',
    toolLabel: '网页读取',
    sessionTitle: '竞品调研',
    model: 'DeepSeek V4 Flash',
    duration: '38.3 秒',
    outcome: 'rewritten',
  },
  {
    id: 'log_02',
    time: '今天 01:39',
    toolLabel: '网页搜索',
    sessionTitle: '竞品调研',
    model: 'DeepSeek V4 Flash',
    duration: '6.4 秒',
    outcome: 'rewritten',
  },
  {
    id: 'log_03',
    time: '今天 01:31',
    toolLabel: '命令',
    sessionTitle: '竞品调研',
    model: 'DeepSeek V4 Flash',
    duration: '11.2 秒',
    outcome: 'failed_blocked',
  },
  {
    id: 'log_04',
    time: '今天 00:54',
    toolLabel: '网页读取',
    sessionTitle: '行业周报',
    model: 'Gemini 4 Flash',
    duration: '4.8 秒',
    outcome: 'unchanged',
  },
  {
    id: 'log_05',
    time: '昨天 23:18',
    toolLabel: '读文件',
    sessionTitle: '行业周报',
    model: 'DeepSeek V4 Flash',
    duration: '9.1 秒',
    outcome: 'rewritten',
  },
  {
    id: 'log_06',
    time: '昨天 22:05',
    toolLabel: '命令',
    sessionTitle: '竞品调研',
    model: 'DeepSeek V4 Flash',
    duration: '15.7 秒',
    outcome: 'failed_passed',
  },
];

const UNIFIED_DIFF_LINES: readonly CocoonDiffLine[] = [
  { kind: 'context', text: '# CloudDoc API 定价说明' },
  { kind: 'context', text: '文档地址：https://docs.example.test/pricing' },
  { kind: 'fold', count: 42 },
  { kind: 'context', text: '## 个人与入门额度' },
  { kind: 'removed', text: '免费版每天最多 100 次请求，超出后返回限流提示。' },
  { kind: 'added', text: '免费版每天最多 1000 次请求，超出后返回限流提示。' },
  { kind: 'context', text: '标准版按实际调用量计费，支持并发扩展。' },
  { kind: 'removed', text: '新注册团队默认享有试用期 7 天，到期前可随时升级。' },
  { kind: 'added', text: '新注册团队默认享有试用期 30 天，到期前可随时升级。' },
  { kind: 'fold', count: 18 },
  { kind: 'context', text: '如需企业定制配额，请查阅账单页说明。' },
];

const FAILED_RAW_BEFORE = `$ curl -s https://api.example.test/v1/quota
{
  "plan": "free",
  "daily_request_limit": 100,
  "trial_days": 7,
  "region": "global",
  "docs": "https://docs.example.test"
}`;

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

const SIDE_BY_SIDE_DIFF_ROWS: readonly SideBySideDiffRow[] = [
  { kind: 'context', text: '# CloudDoc API 定价说明' },
  { kind: 'context', text: '文档地址：https://docs.example.test/pricing' },
  { kind: 'fold', count: 42 },
  { kind: 'context', text: '## 个人与入门额度' },
  {
    kind: 'change',
    before: '免费版每天最多 100 次请求，超出后返回限流提示。',
    after: '免费版每天最多 1000 次请求，超出后返回限流提示。',
  },
  { kind: 'context', text: '标准版按实际调用量计费，支持并发扩展。' },
  {
    kind: 'change',
    before: '新注册团队默认享有试用期 7 天，到期前可随时升级。',
    after: '新注册团队默认享有试用期 30 天，到期前可随时升级。',
  },
  { kind: 'fold', count: 18 },
  { kind: 'context', text: '如需企业定制配额，请查阅账单页说明。' },
];

const chipAsk = userSays('查一下 CloudDoc API 的免费版额度，顺便确认试用期是几天。', 12);
const chipReply = agentSays(
  '查到了：根据文档说明，CloudDoc API 免费版每天最多 **1000 次请求**，新注册团队默认有 **30 天试用期**。',
  10,
);

const sessionChipChatFixtures = chatFixtures({
  session: { id: 'sesc0m8p2r4x1k', title: '竞品调研' },
  ui: { show_agent_activity: true },
  messages: [chipAsk, chipReply],
  activity: [
    activityGroup(
      'grp_cocoon_chip',
      chipReply,
      [hostedCall(SYNTHETIC_SEARCH_CARD, 11.8), hostedCall(SYNTHETIC_FETCH_CARD, 11.2)],
      { duration_ms: 44_700, open: true },
    ),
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

const baseFixtures = settingsFixtures();

const phone = (height = IPHONE_17_PRO.height) => ({ ...IPHONE_17_PRO, height });

const designFrames: FrameSpec[] = frames([
  {
    name: 'phone-simple-filled',
    title: '手机 · 信息茧房 · 简单模式（已填写 + 未保存）',
    ...phone(2720),
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: settingsPage('experimental/source-filter', <CocoonSourceFilterPage {...SIMPLE_FILLED_PROPS} />),
  },
  {
    name: 'phone-simple-empty',
    title: '手机 · 信息茧房 · 简单模式（首次进入空状态）',
    ...phone(2480),
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: settingsPage('experimental/source-filter', <CocoonSourceFilterPage {...SIMPLE_EMPTY_PROPS} />),
  },
  {
    name: 'phone-model-picker-open',
    title: '手机 · 信息茧房 · 改写模型选择器展开',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: settingsPage(
      'experimental/source-filter',
      <CocoonModelPickerSheet
        background={SIMPLE_FILLED_PROPS}
        models={HUB_MODELS}
        selectedModelId="deepseek-v4-flash"
        efforts={EFFORT_OPTIONS}
        selectedEffortId="low"
      />,
    ),
  },
  {
    name: 'phone-advanced',
    title: '手机 · 信息茧房 · 高级模式（写脚本）',
    ...phone(1660),
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: settingsPage('experimental/source-filter', <CocoonSourceFilterPage {...ADVANCED_PROPS} />),
  },
  {
    name: 'phone-log-list',
    title: '手机 · 改写对照记录列表',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/settings/experimental/source-filter/logs',
    fixtures: baseFixtures,
    render: settingsPage(
      'experimental/source-filter/logs',
      <CocoonLogListPage
        summary="最近 200 条，占用 3.2 MB，保留 7 天。"
        activeFilter="all"
        entries={LOG_ENTRIES}
      />,
    ),
  },
  {
    name: 'phone-log-detail',
    title: '手机 · 改写对照详情（统一对照视图）',
    ...phone(1060),
    status: 'proposed',
    route: '/settings/experimental/source-filter/logs/log_01',
    fixtures: baseFixtures,
    render: settingsPage(
      'experimental/source-filter/logs/:id',
      <CocoonLogDetailPage
        entry={LOG_ENTRIES[0]}
        activeTab="diff"
        diffLines={UNIFIED_DIFF_LINES}
      />,
    ),
  },
  {
    name: 'phone-log-failed',
    title: '手机 · 改写对照详情（失败被拦下）',
    ...phone(874),
    status: 'proposed',
    route: '/settings/experimental/source-filter/logs/log_03',
    fixtures: baseFixtures,
    render: settingsPage(
      'experimental/source-filter/logs/:id',
      <CocoonLogDetailPage
        entry={LOG_ENTRIES[2]}
        failedReason="模型回复不是合法格式，已拦下这次调用（Agent 没有看到原文）。"
        rawBeforeText={FAILED_RAW_BEFORE}
      />,
    ),
  },
  {
    name: 'phone-session-chip',
    title: '手机 · 会话工具卡片下的「已改写 · 查看对照」入口',
    ...phone(IPHONE_17_PRO.height),
    status: 'proposed',
    route: '/chat/sesc0m8p2r4x1k',
    fixtures: sessionChipChatFixtures,
    render: () => withChatProviders(
      <PhoneConversation
        overlay={(
          <CocoonRewrittenToolLinkOverlay
            fetchCard={SYNTHETIC_FETCH_CARD}
            fetchResultSnippet="CloudDoc API 定价说明 — 免费版每天最多 1000 次请求，新注册团队享有试用期 30 天。"
            placement="phone"
          />
        )}
      />,
    ),
  },
  {
    name: 'desktop-simple-filled',
    title: '桌面 · 信息茧房 · 简单模式（左表单 + 右实时最近改写对照）',
    width: 1440,
    height: 1000,
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter',
      <DesktopCocoonSimplePage
        checkedTools={['web_search', 'web_fetch', 'bash']}
        modelLabel="DeepSeek V4 Flash"
        effortLabel="低"
        prompt={SYNTHETIC_PROMPT}
        failPolicy="block"
        recentLogs={LOG_ENTRIES}
        selectedLogId="log_01"
        compareRows={SIDE_BY_SIDE_DIFF_ROWS}
      />,
    ),
  },
  {
    name: 'desktop-log',
    title: '桌面 · 改写对照记录（左列表 + 右并排改写前/后）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/logs',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/logs',
      <DesktopCocoonLogPage
        summary="最近 200 条 · 3.2 MB · 保留 7 天"
        activeFilter="all"
        entries={LOG_ENTRIES}
        selectedId="log_01"
        compareRows={SIDE_BY_SIDE_DIFF_ROWS}
      />,
    ),
  },
  {
    name: 'desktop-log-failed',
    title: '桌面 · 改写对照记录（失败条目：左改写前 + 右原因与放行徽标说明）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/settings/experimental/source-filter/logs',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter/logs',
      <DesktopCocoonLogPage
        summary="最近 200 条 · 3.2 MB · 保留 7 天"
        activeFilter="all"
        entries={LOG_ENTRIES}
        selectedId="log_03"
        failedReason="模型回复不是合法格式，已拦下这次调用；Agent 没有看到原文。"
        rawBeforeText={FAILED_RAW_BEFORE}
      />,
    ),
  },
  {
    name: 'desktop-model-picker-open',
    title: '桌面 · 信息茧房 · 改写模型与思考强度浮层展开',
    width: 1440,
    height: 1000,
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: fluidSettingsPage(
      'experimental/source-filter',
      <DesktopCocoonSimplePage
        checkedTools={['web_search', 'web_fetch', 'bash']}
        modelLabel="DeepSeek V4 Flash"
        effortLabel="低"
        prompt={SYNTHETIC_PROMPT}
        failPolicy="block"
        recentLogs={LOG_ENTRIES}
        selectedLogId="log_01"
        compareRows={SIDE_BY_SIDE_DIFF_ROWS}
        modelPickerOpen
        models={HUB_MODELS}
        selectedModelId="deepseek-v4-flash"
        efforts={EFFORT_OPTIONS}
        selectedEffortId="low"
      />,
    ),
  },
  {
    name: 'desktop-advanced',
    title: '桌面 · 信息茧房 · 高级模式（写脚本）',
    width: 1440,
    height: 1440,
    status: 'proposed',
    route: '/settings/experimental/source-filter',
    fixtures: baseFixtures,
    render: settingsPage('experimental/source-filter', <CocoonSourceFilterPage {...ADVANCED_PROPS} />),
  },
  {
    name: 'desktop-session-chip',
    title: '桌面 · 会话工具卡片下的「已改写 · 查看对照」入口',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/chat/sesc0m8p2r4x1k',
    fixtures: sessionChipChatFixtures,
    render: () => withChatProviders(
      <DesktopScreen
        page={(
          <DesktopCocoonSessionChip
            fetchCard={SYNTHETIC_FETCH_CARD}
            fetchResultSnippet="CloudDoc API 定价说明 — 免费版每天最多 1000 次请求，新注册团队享有试用期 30 天。"
          />
        )}
      />,
    ),
  },
]);

export default designFrames;
