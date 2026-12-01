// Proposed design frames for "Add another assistant" (any ACP Agent, target 3.2.11).
//
// Covers the full lifecycle in both zh and en, desktop (1440) and phone (390), light and dark:
// 01. Entry row at the bottom of Settings › Backends
// 02. Entry row at the bottom of Setup wizard's opened More assistants (slot left by #4507)
// 03. Add dialog · preset list choice (common ACP registry agents)
// 04. Add dialog · own command (name + start command)
// 05. Add dialog · trying connection (fixed-frame, zero layout jump)
// 06. Add dialog · result card all ticks
// 07. Add dialog · result card with gaps (cannot resume, no model choice, not signed in)
// 08. Add dialog · failed connection (command not found, calm & actionable)
// 09. Add dialog · trial message received and save
// 10. Added assistant in Settings › Backends (same row layout: state, switch, test, configure)
// 11. Added assistant in the new-Session picker (desktop and phone)
import { Workbench } from '@/components/Workbench';
import { InboxPage } from '@/components/workbench/InboxPage';
import { NewSessionSheet } from '@/components/workbench/NewSessionSheet';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';

import { frames, type FrameSpec } from '../../frame';
import {
  ProposedCustomBackendHeadingStyle,
  ProposedSettingsBackendsPage,
  ProposedSetupAssistantsWithAddRow,
  type AddAssistantDialogState,
  type AddedAcpBackend,
} from '../../kit/add-acp-assistant';
import { agentBrief, agentsApi, demoAgents } from '../agents/fixtures';
import { settingsPage } from '../settings/fixtures';
import { setupFixtures } from '../setup/fixtures';
import { homeFactsApi, phoneShell, workbenchFixtures } from '../workbench/fixtures';
import { backendsFixtures } from './backends.fixtures';

const GEMINI_ADDED: AddedAcpBackend = {
  id: 'gemini-cli',
  name: 'Gemini CLI',
  command: 'gemini --acp',
  enabled: true,
};

const ALL_OK = {
  canChat: true,
  canResume: true,
  canChooseModel: true,
  signedIn: true,
} as const;

const WITH_GAPS = {
  canChat: false,
  canResume: false,
  canChooseModel: false,
  signedIn: false,
} as const;

const settingsRoute = '/settings/backends';
const baseSettingsFixtures = backendsFixtures();

const settingsFrame = (
  name: string,
  title: string,
  width: number,
  height: number,
  props: { added?: readonly AddedAcpBackend[]; dialog?: AddAssistantDialogState } = {},
): FrameSpec => ({
  name,
  title,
  width,
  height,
  status: 'proposed',
  route: settingsRoute,
  fixtures: baseSettingsFixtures,
  render: settingsPage('backends', <ProposedSettingsBackendsPage {...props} />),
});

const dialogPair = (
  baseName: string,
  titleZh: string,
  dialog: AddAssistantDialogState,
): FrameSpec[] => [
  settingsFrame(`${baseName}-desktop`, `${titleZh} · 桌面`, 1440, 900, { dialog }),
  settingsFrame(`${baseName}-phone`, `${titleZh} · 手机`, 390, 844, { dialog }),
];

// New-Session picker fixtures: built-in agents + Antigravity + newly added Gemini CLI.
// Keep the list focused on built-in backends + the new assistant so Gemini CLI sits
// visibly inside the desktop popover without scrolling.
const builtinDemoAgents = demoAgents.filter((agent) => agent.source === 'builtin');
const agentsWithGemini = [
  ...builtinDemoAgents,
  agentBrief('antigravity', 'antigravity', {
    source: 'builtin',
    model: 'gemini-4-neon',
    description: 'Default Agent for the Antigravity backend.',
  }),
  agentBrief('Gemini CLI', 'Gemini CLI', {
    source: 'builtin',
    model: 'gemini-2.5-pro',
    description: 'Local ACP assistant (gemini --acp).',
  }),
];

const pickerBaseApi = agentsApi();
const pickerApi: Record<string, unknown> = {
  ...pickerBaseApi,
  '/api/agents': { ok: true, agents: agentsWithGemini, default_agent_name: 'vibey' },
  '/api/models/agents/antigravity/models': { ok: true, agent: { backend: 'antigravity', mode: 'direct' } },
  '/api/models/agents/Gemini CLI/models': { ok: true, agent: { backend: 'Gemini CLI', mode: 'direct' } },
  '/api/models/agents/Gemini%20CLI/models': { ok: true, agent: { backend: 'Gemini CLI', mode: 'direct' } },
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
    status: 'proposed',
    route: '/setup',
    fixtures: setupFixtures({ api: { '/api/session': { remote: false } } }),
    render: () => <ProposedSetupAssistantsWithAddRow />,
  },
  {
    name: '02-setup-entry-phone',
    title: '02 · 设置向导 · 展开「更多助手」后的「添加其他助手」入口（手机）',
    width: 390,
    height: 1060,
    status: 'proposed',
    route: '/setup',
    fixtures: setupFixtures({ api: { '/api/session': { remote: false } } }),
    render: () => <ProposedSetupAssistantsWithAddRow />,
  },

  // 03. Add dialog — preset list choice
  ...dialogPair('03-dialog-list', '03 · 添加弹窗 · 从常见名单选择', {
    stage: 'preset',
    selectedId: 'gemini-cli',
  }),

  // 04. Add dialog — own command
  ...dialogPair('04-dialog-custom', '04 · 添加弹窗 · 自己填写名称与启动命令', {
    stage: 'custom',
    name: 'Kimi',
    command: 'kimi acp',
  }),

  // 05. Add dialog — trying connection
  ...dialogPair('05-dialog-trying', '05 · 添加弹窗 · 试连中（固定高度不跳动）', {
    stage: 'trying',
    name: 'Gemini CLI',
    command: 'gemini --acp',
  }),

  // 06. Add dialog — result card all ticks
  ...dialogPair('06-dialog-result-ok', '06 · 添加弹窗 · 结果卡全部通过', {
    stage: 'result-ok',
    name: 'Gemini CLI',
    command: 'gemini --acp',
    capabilities: ALL_OK,
    trialDraft: {
      zh: '你好，简单介绍一下你自己',
      en: 'Hi, say hello',
    },
  }),

  // 07. Add dialog — result card with gaps
  ...dialogPair('07-dialog-result-gaps', '07 · 添加弹窗 · 结果卡存在缺口（不能续接、不能选模型、未登录）', {
    stage: 'result-gaps',
    name: 'Kimi',
    command: 'kimi acp',
    capabilities: WITH_GAPS,
  }),

  // 08. Add dialog — failed connection (command not found)
  ...dialogPair('08-dialog-not-found', '08 · 添加弹窗 · 试连失败（未找到命令，平实引导）', {
    stage: 'not-found',
    name: 'Gemini CLI',
    command: 'gemini --acp',
    missingBinary: 'gemini',
  }),

  // 09. Add dialog — trial message and save
  ...dialogPair('09-dialog-trial-save', '09 · 添加弹窗 · 试用消息回复与保存', {
    stage: 'trial-save',
    name: 'Gemini CLI',
    command: 'gemini --acp',
    capabilities: ALL_OK,
    trialPrompt: {
      zh: '你好，简单介绍一下你自己',
      en: 'Hi, say hello',
    },
    trialReply: {
      zh: '你好！我是 Gemini CLI，可以在当前工作区里协助阅读代码、运行命令和排查问题。',
      en: "Hi! I'm Gemini CLI. I can help you read code, run commands, and troubleshoot issues in your workspace.",
    },
    latencyLabel: '1.2s',
  }),

  // 10. Added assistant in Settings › Backends
  settingsFrame(
    '10-settings-added-desktop',
    '10 · 设置 › 后端 · 已添加的助手（同版式：状态、开关、测试、配置 · 桌面）',
    1440,
    940,
    { added: [GEMINI_ADDED] },
  ),
  settingsFrame(
    '10-settings-added-phone',
    '10 · 设置 › 后端 · 已添加的助手（同版式：状态、开关、测试、配置 · 手机）',
    390,
    1340,
    { added: [GEMINI_ADDED] },
  ),

  // 11. Added assistant in the new-Session picker (desktop and phone)
  {
    name: '11-new-session-picker-desktop',
    title: '11 · 新建会话助手选择 · 新添加的助手与其他后端并排出现（桌面）',
    width: 1440,
    height: 900,
    status: 'proposed',
    route: '/',
    fixtures: desktopPickerFixtures,
    click: openAgentPickerList,
    render: phoneShell(
      '/',
      <>
        <ProposedCustomBackendHeadingStyle />
        <Workbench />
      </>,
    ),
  },
  {
    name: '11-new-session-picker-phone',
    title: '11 · 新建会话助手选择 · 新添加的助手与其他后端并排出现（手机）',
    width: 390,
    height: 844,
    status: 'proposed',
    route: '/inbox',
    fixtures: phonePickerFixtures,
    click: openAgentPickerList,
    render: phoneShell(
      '/inbox',
      <>
        <ProposedCustomBackendHeadingStyle />
        <InboxPage onOpenSearch={() => {}} />
        <NewSessionSheet open onClose={() => {}} onOpen={() => {}} />
      </>,
    ),
  },
]);

export default designFrames;
