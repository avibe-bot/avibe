// Shipped design frames for "Add another assistant" (any ACP Agent, 3.2.11).
//
// Renders 100% real shipped components (`SettingsBackendsPage`, `Wizard`, `AddAssistantDialog`,
// `CustomAssistantRow`, `AgentRoutePicker`, `NewSessionSheet`) driven by fixtures and real clicks:
// 01. Entry row at the bottom of Settings › Backends
// 02. Entry row at the bottom of Setup wizard's opened More assistants (slot left by #4507)
// 03. Add dialog · preset list choice (no chevrons, no duplicate command field)
// 04. Add dialog · own command (name + start command)
// 05. Add dialog · trying connection (fixed-frame, in-flight request via UNANSWERED)
// 06. Add dialog · result card all ticks + optional trial message (Cancel + Save)
// 07. Add dialog · result card with gaps (sign-in first, no chat row, Cancel + Try again)
// 08. Add dialog · failed connection (command not found, calm & actionable)
// 09. Add dialog · trial message reply received and ready to save
// 10. Added assistant in Settings › Backends (same row layout: state, switch, test, configure)
// 11. Added assistant in the new-Session picker (saved name heading, desktop & phone)
// 12. Configure dialog for an added assistant with inline remove confirmation
import { SettingsBackendsPage } from '@/components/settings/SettingsBackendsPage';
import { Wizard } from '@/components/Wizard';
import { Workbench } from '@/components/Workbench';
import { InboxPage } from '@/components/workbench/InboxPage';
import { NewSessionSheet } from '@/components/workbench/NewSessionSheet';
import type { CustomAssistant, TrialResult } from '@/lib/customAssistants';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { frames, type FrameSpec } from '../../frame';
import { UNANSWERED } from '../../shell/network';
import { agentBrief, agentsApi, demoAgents } from '../agents/fixtures';
import { settingsPage } from '../settings/fixtures';
import { toMoreAssistants } from '../setup/assistants.design';
import { setupFixtures } from '../setup/fixtures';
import { homeFactsApi, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { backendsFixtures } from './backends.fixtures';

const GEMINI_ADDED: CustomAssistant = {
  id: 'acp_gemini_cli',
  name: 'Gemini CLI',
  command: 'gemini --acp',
  enabled: true,
  capabilities: {
    can_resume: true,
    offers_models: true,
  },
};

const TRIAL_ALL_OK: TrialResult = {
  can_converse: true,
  can_resume: true,
  offers_models: true,
  sign_in: 'usable',
  error: null,
  command_name: null,
  reply: "Hi! I'm Gemini CLI. I can help you read code, run commands, and troubleshoot issues in your workspace.",
  duration_ms: 1200,
  trial_id: 'trl_gemini_demo',
};

const TRIAL_WITH_GAPS: TrialResult = {
  can_converse: false,
  can_resume: false,
  offers_models: false,
  sign_in: 'needs_sign_in',
  error: 'needs_sign_in',
  command_name: null,
  reply: null,
  duration_ms: 680,
  trial_id: null,
};

const TRIAL_NOT_FOUND: TrialResult = {
  can_converse: false,
  can_resume: null,
  offers_models: null,
  sign_in: 'unknown',
  error: 'command_not_found',
  command_name: 'gemini',
  reply: null,
  duration_ms: 42,
  trial_id: null,
};

const settingsRoute = '/settings/backends';
const backendsPage = settingsPage('backends', <SettingsBackendsPage />);

const openAddDialog = ['[data-add-acp-entry="settings"] >> role=button'];
const clickTestInDialog = ['[role="dialog"] >> role=button[name="{t:settings.backends.addAssistant.testAction}"]'];

const settingsFrame = (
  name: string,
  title: string,
  width: number,
  height: number,
  apiOverrides: Record<string, unknown> = {},
  extra: Partial<FrameSpec> = {},
): FrameSpec => ({
  name,
  title,
  width,
  height,
  status: 'shipped',
  route: settingsRoute,
  fixtures: backendsFixtures({ api: apiOverrides }),
  render: backendsPage,
  ...extra,
});

const dialogPair = (
  baseName: string,
  titleZh: string,
  apiOverrides: Record<string, unknown>,
  click: FrameSpec['click'],
): FrameSpec[] => [
  settingsFrame(`${baseName}-desktop`, `${titleZh} · 桌面`, 1440, 900, apiOverrides, {
    click,
    hover: '[role="dialog"] h2',
  }),
  settingsFrame(`${baseName}-phone`, `${titleZh} · 手机`, 390, 844, apiOverrides, {
    click,
    hover: '[role="dialog"] h2',
  }),
];

// New-Session picker fixtures: built-in agents + Antigravity + newly added Gemini CLI.
const builtinDemoAgents = demoAgents.filter((agent) => agent.source === 'builtin');
const agentsWithGemini = [
  ...builtinDemoAgents,
  agentBrief('antigravity', 'antigravity', {
    source: 'builtin',
    model: 'gemini-4-neon',
    description: 'Default Agent for the Antigravity backend.',
  }),
  agentBrief('acp_gemini_cli', 'acp_gemini_cli', {
    source: 'builtin',
    display_name: 'Gemini CLI',
    backend_display_name: 'Gemini CLI',
    backend_capabilities: { can_resume: true, offers_models: true },
    model: 'gemini-2.5-pro',
    description: 'Local ACP assistant (gemini --acp).',
  }),
];

const pickerBaseApi = agentsApi();
const pickerApi: Record<string, unknown> = {
  ...pickerBaseApi,
  '/api/agents': { ok: true, agents: agentsWithGemini, default_agent_name: 'vibey' },
  '/api/models/agents/antigravity/models': { ok: true, agent: { backend: 'antigravity', mode: 'direct' } },
  '/api/models/agents/acp_gemini_cli/models': { ok: true, agent: { backend: 'acp_gemini_cli', mode: 'direct' } },
  '/api/models/agents/vibey/models/candidates': { ok: true, candidates: { builtin: [], providers: [], in_list: [] } },
  '/api/models/candidates?backend=vibey': { ok: true, candidates: { builtin: [], providers: [], in_list: [] } },
  ...homeFactsApi({ model: true, push: true, computerUse: true, chatApps: true, paired: true }),
};

const memberCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES,
  is_instance_owner: false,
  can_manage_instance: false,
};

const desktopPickerFixtures = workbenchFixtures(pickerApi, {
  capabilities: memberCapabilities,
  bots: [],
  unreadBySession: {},
  inboxSessions: [],
});

const phonePickerFixtures = workbenchFixtures(pickerApi, {
  unreadBySession: {},
  inboxSessions: [],
});

const openAgentPickerList = [
  'button:has([data-route-trigger-parts])',
  '[data-model-picker-surface] >> button >> nth=0',
];

const setupRest = '[data-setup-screen-root="assistants"] .onboarding-heading h1';

const designFrames = frames([
  // 01. Entry row in Settings › Backends
  settingsFrame('01-settings-entry-desktop', '01 · 设置 › 后端 · 底部「添加其他助手」入口（桌面）', 1440, 860),
  settingsFrame('01-settings-entry-phone', '01 · 设置 › 后端 · 底部「添加其他助手」入口（手机）', 390, 1180),

  // 02. Entry row in Setup › More assistants (expanded)
  {
    name: '02-setup-entry-desktop',
    title: '02 · 设置向导 · 展开「更多助手」后的「添加其他助手」入口（桌面）',
    width: 1440,
    height: 960,
    status: 'shipped',
    route: '/setup',
    fixtures: setupFixtures(),
    click: toMoreAssistants,
    wait: 1000,
    hover: setupRest,
    render: () => <Wizard />,
  },
  {
    name: '02-setup-entry-phone',
    title: '02 · 设置向导 · 展开「更多助手」后的「添加其他助手」入口（手机）',
    width: 390,
    height: 1060,
    status: 'shipped',
    route: '/setup',
    fixtures: setupFixtures(),
    click: toMoreAssistants,
    wait: 1000,
    hover: setupRest,
    render: () => <Wizard />,
  },

  // 03. Add dialog — preset list choice (no chevrons, no duplicate command field)
  ...dialogPair('03-dialog-list', '03 · 添加弹窗 · 从常见名单选择', {}, [
    ...openAddDialog,
    '[role="dialog"] >> [data-preset-id="gemini"]',
  ]),

  // 04. Add dialog — own command
  ...dialogPair('04-dialog-custom', '04 · 添加弹窗 · 自己填写名称与启动命令', {}, [
    ...openAddDialog,
    '[role="dialog"] >> role=radio[name="{t:settings.backends.addAssistant.tabCustom}"]',
    { fill: '#add-acp-name', text: 'Kimi' },
    { fill: '#add-acp-command', text: 'kimi acp' },
  ]),

  // 05. Add dialog — trying connection (fixed-frame, in-flight request)
  ...dialogPair(
    '05-dialog-trying',
    '05 · 添加弹窗 · 试连中（固定高度不跳动）',
    { 'POST /api/settings/assistants/trial': UNANSWERED },
    [...openAddDialog, '[role="dialog"] >> [data-preset-id="gemini"]', ...clickTestInDialog],
  ),

  // 06. Add dialog — result card all ticks (Cancel + Save, optional trial input)
  ...dialogPair(
    '06-dialog-result-ok',
    '06 · 添加弹窗 · 结果卡全部通过',
    { 'POST /api/settings/assistants/trial': TRIAL_ALL_OK },
    [...openAddDialog, '[role="dialog"] >> [data-preset-id="gemini"]', ...clickTestInDialog],
  ),

  // 07. Add dialog — result card with gaps (sign-in first, no chat row, Cancel + Try again)
  ...dialogPair(
    '07-dialog-result-gaps',
    '07 · 添加弹窗 · 结果卡存在缺口（未登录置顶、无能对话行）',
    { 'POST /api/settings/assistants/trial': TRIAL_WITH_GAPS },
    [
      ...openAddDialog,
      '[role="dialog"] >> role=radio[name="{t:settings.backends.addAssistant.tabCustom}"]',
      { fill: '#add-acp-name', text: 'Kimi' },
      { fill: '#add-acp-command', text: 'kimi acp' },
      ...clickTestInDialog,
    ],
  ),

  // 08. Add dialog — failed connection (command not found)
  ...dialogPair(
    '08-dialog-not-found',
    '08 · 添加弹窗 · 试连失败（未找到命令，平实引导）',
    { 'POST /api/settings/assistants/trial': TRIAL_NOT_FOUND },
    [...openAddDialog, '[role="dialog"] >> [data-preset-id="gemini"]', ...clickTestInDialog],
  ),

  // 09. Add dialog — trial message reply received & ready to save
  ...dialogPair(
    '09-dialog-trial-save',
    '09 · 添加弹窗 · 试用消息回复与保存',
    { 'POST /api/settings/assistants/trial': TRIAL_ALL_OK },
    [
      ...openAddDialog,
      '[role="dialog"] >> [data-preset-id="gemini"]',
      ...clickTestInDialog,
      '[role="dialog"] >> role=button[name="{t:settings.backends.addAssistant.trialSend}"]',
    ],
  ),

  // 10. Added assistant in Settings › Backends
  settingsFrame(
    '10-settings-added-desktop',
    '10 · 设置 › 后端 · 已添加的助手（同版式：状态、开关、测试、配置 · 桌面）',
    1440,
    940,
    { '/api/settings/assistants': { ok: true, assistants: [GEMINI_ADDED] } },
  ),
  settingsFrame(
    '10-settings-added-phone',
    '10 · 设置 › 后端 · 已添加的助手（同版式：状态、开关、测试、配置 · 手机）',
    390,
    1340,
    { '/api/settings/assistants': { ok: true, assistants: [GEMINI_ADDED] } },
  ),

  // 11. Added assistant in the new-Session picker (saved name heading, desktop & phone)
  {
    name: '11-new-session-picker-desktop',
    title: '11 · 新建会话助手选择 · 新添加的助手按保存名分组显示（桌面）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route: '/',
    fixtures: desktopPickerFixtures,
    click: openAgentPickerList,
    render: phoneShell('/', <Workbench />),
  },
  {
    name: '11-new-session-picker-phone',
    title: '11 · 新建会话助手选择 · 新添加的助手按保存名分组显示（手机）',
    width: 390,
    height: 844,
    status: 'shipped',
    route: '/inbox',
    fixtures: phonePickerFixtures,
    click: openAgentPickerList,
    render: phoneShell(
      '/inbox',
      <>
        <InboxPage onOpenSearch={() => {}} />
        <NewSessionSheet open onClose={() => {}} onOpen={() => {}} />
      </>,
    ),
  },

  // 12. Configure dialog for an added assistant with inline remove confirmation
  ...dialogPair(
    '12-configure-remove',
    '12 · 配置已添加的助手 · 行内移除确认',
    { '/api/settings/assistants': { ok: true, assistants: [GEMINI_ADDED] } },
    [
      '.rounded-xl:has-text("Gemini CLI") >> role=button[name="{t:settings.backends.configure}"]',
      '[role="dialog"] >> role=button[name="{t:settings.backends.addAssistant.removeButton}"]',
    ],
  ),

  // 13. Non-2xx error: invalid_command (400, unmatched quote)
  ...dialogPair(
    '13-dialog-invalid-command',
    '13 · 添加弹窗 · 错误状态 · 命令引号未配对（invalid_command）',
    {
      'POST /api/settings/assistants/trial': new Response(
        JSON.stringify({ ok: false, error: 'invalid_command' }),
        { status: 400, headers: { 'content-type': 'application/json' } },
      ),
    },
    [
      ...openAddDialog,
      '[role="dialog"] >> role=radio[name="{t:settings.backends.addAssistant.tabCustom}"]',
      { fill: '#add-acp-name', text: 'Kimi' },
      { fill: '#add-acp-command', text: 'kimi acp --note "hello' },
      ...clickTestInDialog,
    ],
  ),

  // 14. Non-2xx error: trial_busy (429, concurrent trial limit reached)
  ...dialogPair(
    '14-dialog-trial-busy',
    '14 · 添加弹窗 · 错误状态 · 同时测试数量已满（trial_busy）',
    {
      'POST /api/settings/assistants/trial': new Response(
        JSON.stringify({ ok: false, error: 'trial_busy' }),
        { status: 429, headers: { 'content-type': 'application/json' } },
      ),
    },
    [...openAddDialog, '[role="dialog"] >> [data-preset-id="gemini"]', ...clickTestInDialog],
  ),

  // 15. Non-2xx error: trial_expired (409 on Save after receipt expired)
  ...dialogPair(
    '15-dialog-trial-expired',
    '15 · 添加弹窗 · 错误状态 · 测试凭证已过期需重新试连（trial_expired）',
    {
      'POST /api/settings/assistants/trial': TRIAL_ALL_OK,
      'POST /api/settings/assistants': new Response(
        JSON.stringify({ ok: false, error: 'trial_expired' }),
        { status: 409, headers: { 'content-type': 'application/json' } },
      ),
    },
    [
      ...openAddDialog,
      '[role="dialog"] >> [data-preset-id="gemini"]',
      ...clickTestInDialog,
      '[role="dialog"] >> role=button[name="{t:settings.backends.addAssistant.saveAction}"]',
    ],
  ),
]);

export default designFrames;
