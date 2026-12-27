// Shared bilingual fixtures and scene wrappers for `docs/screens.design.tsx`.
// Cast matches the public docs: Lumen Studio, Vibey/歪比, Security Lead/安全负责人,
// Launch PM/发布经理, Researcher/调研员 — no real names, hosts, addresses, or keys.
import { DESIGN_NOW } from '../../shell/clock';
import {
  bot,
  botConversationApi,
  inboxRow,
  mainBot,
  message,
  project,
  session,
  type WorkbenchFixtures,
} from '../../shell/fixtures';
import type { BalanceSummary, QuotaSummary, Source } from '@/components/settings/models/types';
import type {
  HarnessRun,
  HarnessTask,
  HarnessWaitCounts,
  HarnessWaitRow,
  HarnessWatch,
  VaultSecret,
  VibeAgentBrief,
  VibeAgentFull,
  WorkbenchMessage,
  WorkbenchProject,
  WorkbenchSession,
} from '@/context/ApiContext';
import type { AgentGraphEdge, AgentGraphNode, AgentGraphResult, AgentGraphTriggerNode } from '@/lib/agentGraph';
import type { ModelBotStatus } from '@/lib/apiClient/types';
import type { Bot } from '@/lib/bots';
import { agentBrief, agentsApi, modelMenusApi } from '../agents/fixtures';
import { settingsConfig } from '../settings/fixtures';
import { secret, vaultApi, vaultFixtures } from '../vault/fixtures';
import { workbenchFixtures } from '../workbench/fixtures';

const isEn = () =>
  typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
export const pick = (zh: string, en: string) => (isEn() ? en : zh);

const isoAgo = (minutesAgo: number) => new Date(DESIGN_NOW - minutesAgo * 60_000).toISOString();
const isoOffset = (minutesFromNow: number) => new Date(DESIGN_NOW + minutesFromNow * 60_000).toISOString();

// Keep DesignShell's --lang (zh or en) authoritative rather than saved config language.
export const anyLanguageConfig = { ...settingsConfig, language: undefined };

// ── Cast & workspace ─────────────────────────────────────────────────────────

export const docsProjects: WorkbenchProject[] = [
  project('proj_lumen', 'Lumen Studio', { folder_path: '/workspace/lumen-studio' }),
  project('proj_web', pick('官网改版', 'Marketing Site'), { folder_path: '/workspace/marketing-site' }),
];

export const docsSessionsByProject: Record<string, WorkbenchSession[]> = {
  proj_lumen: [
    session('ses_lumen_signin', 'proj_lumen', pick('登录流程检查', 'Sign-in flow review'), { agent_backend: 'codex', agent_name: 'codex', last_active_at: isoAgo(12) }),
    session('ses_lumen_preview', 'proj_lumen', pick('预览环境冒烟', 'Preview smoke checks'), { agent_backend: 'claude', agent_name: 'claude', last_active_at: isoAgo(45) }),
    session('ses_lumen_notes', 'proj_lumen', pick('发布说明整理', 'Release notes draft'), { agent_backend: 'vibey', agent_name: 'vibey', last_active_at: isoAgo(180) }),
  ],
  proj_web: [
    session('ses_web_hero', 'proj_web', pick('首页文案更新', 'Landing copy refresh'), { agent_backend: 'vibey', agent_name: 'vibey', last_active_at: isoAgo(90) }),
    session('ses_web_nav', 'proj_web', pick('移动端导航适配', 'Mobile nav polish'), { agent_backend: 'opencode', agent_name: 'opencode', last_active_at: isoAgo(260) }),
  ],
};

export const securityBot: Bot = bot(
  'security',
  pick('安全负责人', 'Security Lead'),
  pick('审查登录、权限和密钥边界', 'Reviews sign-in, permissions, and secret boundaries'),
  { kind: 'emoji', emoji: '🛡️', hue: 220 },
);

export const launchBot: Bot = bot(
  'launch',
  pick('发布经理', 'Launch PM'),
  pick('跟进发布清单、进度与验收', 'Tracks release checklists, milestones, and sign-off'),
  { kind: 'emoji', emoji: '🚀', hue: 25 },
);

export const researcherBot: Bot = bot(
  'researcher',
  pick('调研员', 'Researcher'),
  pick('整理竞品、场地与资料对比', 'Compares options, sources, and background research'),
  { kind: 'emoji', emoji: '🔬', hue: 165 },
);

export const docsBots: Bot[] = [mainBot, securityBot, launchBot];
export const docsBotsWithResearcher: Bot[] = [mainBot, securityBot, launchBot, researcherBot];

// ── Intelligence fixtures ────────────────────────────────────────────────────

const OPUS = 'claude-opus-5-6';
const ASTRA = 'gpt-6-astra';
const NEON = 'gemini-4-neon';

export const DOCS_MODEL_LABELS: Record<string, string> = {
  [OPUS]: 'Claude Opus 5.6',
  [ASTRA]: 'GPT-6 Astra',
  [NEON]: 'Gemini 4 Neon',
};

const makeModel = (id: string, display_name: string) => ({
  id,
  display_name,
  origin: 'discovered' as const,
  reasoning_efforts: ['low', 'medium', 'high', 'xhigh'],
  reasoning_efforts_source: null,
});

const makeSource = (id: string, vendor: Source['vendor'], display_name: string): Source =>
  ({
    id,
    last_discovered_at: null,
    kind: 'api_key',
    vendor,
    display_name,
    protocol: vendor === 'anthropic' ? 'anthropic_messages' : vendor === 'gemini' ? 'google_gemini' : 'openai_responses',
    base_url: null,
    supply_channel: 'hub',
    billing: 'metered',
    state: { status: 'active' },
    models: [
      makeModel(OPUS, 'Claude Opus 5.6'),
      makeModel(ASTRA, 'GPT-6 Astra'),
      makeModel(NEON, 'Gemini 4 Neon'),
    ],
  }) as Source;

export const DOCS_SOURCES: Source[] = [
  makeSource('src_anthropic', 'anthropic', 'Anthropic'),
  makeSource('src_openai', 'openai', 'OpenAI'),
  makeSource('src_gemini', 'gemini', 'Gemini'),
];

export const DOCS_STATUSES: ModelBotStatus[] = [
  { handle: 'main', model: OPUS, reasoning_effort: 'high', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_anthropic', display_name: 'Anthropic' }, usual: true },
  { handle: 'security', model: ASTRA, reasoning_effort: 'xhigh', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_openai', display_name: 'OpenAI' }, usual: true },
  { handle: 'launch', model: NEON, reasoning_effort: 'high', state: 'ok', retry_at: null, reason: null, action_source: null, current_source: { id: 'src_gemini', display_name: 'Gemini' }, usual: true },
];

export const DOCS_QUOTA: QuotaSummary = {
  refresh_interval_seconds: 300,
  sources: [
    {
      source_id: 'q_anthropic',
      vendor: 'anthropic',
      display_name: 'Anthropic',
      account_label: null,
      plan: 'team',
      fetched_at: isoAgo(4),
      state: 'ok',
      windows: [{ id: 'w1', kind: 'weekly', label: 'weekly', used_pct: 38, window_seconds: 604800, resets_at: isoOffset(60 * 52) }],
    },
    {
      source_id: 'q_openai',
      vendor: 'openai',
      display_name: 'OpenAI',
      account_label: null,
      plan: 'pro_5x',
      fetched_at: isoAgo(4),
      state: 'ok',
      windows: [{ id: 'w2', kind: 'weekly', label: 'weekly', used_pct: 14, window_seconds: 604800, resets_at: isoOffset(60 * 74) }],
    },
    {
      source_id: 'q_gemini',
      vendor: 'gemini',
      display_name: 'Gemini',
      account_label: null,
      plan: null,
      fetched_at: isoAgo(4),
      state: 'ok',
      windows: [{ id: 'w3', kind: 'weekly', label: 'weekly', used_pct: 29, window_seconds: 604800, resets_at: isoOffset(60 * 96) }],
    },
  ],
};

export const DOCS_BALANCE: BalanceSummary = {
  refresh_interval_seconds: 300,
  unsupported: [],
  pending: [],
  accounts: [
    {
      id: 'bal_relay',
      kind: 'relay',
      host: 'relay.example.com',
      display_name: null,
      state: 'ok',
      error_key: null,
      fetched_at: isoAgo(5),
      balances: [
        { currency: 'USD', amount: 84.5, topped_up: null, granted: null, daily_fall: 6.2, days_left: 13.6, state: 'ok', fetched_at: isoAgo(5), source_ids: ['src_anthropic'] },
      ],
      sources: [],
    },
  ],
};

export const docsAgents: VibeAgentBrief[] = [
  agentBrief('vibey', 'vibey', { source: 'builtin', description: pick('Avibe 内置 AI 伙伴。', 'Built-in AI partner of Avibe.') }),
  agentBrief('main', 'vibey', { source: 'builtin', model: OPUS, reasoning_effort: 'high', description: pick('主伙伴，你的第一联系人。', 'Main Bot and first point of contact.'), bot: { handle: 'main', display_name: '', builtin: true } }),
  agentBrief('security', 'vibey', { model: ASTRA, reasoning_effort: 'xhigh', description: securityBot.role, bot: { handle: 'security', display_name: securityBot.display_name, builtin: false } }),
  agentBrief('launch', 'vibey', { model: NEON, reasoning_effort: 'high', description: launchBot.role, bot: { handle: 'launch', display_name: launchBot.display_name, builtin: false } }),
  agentBrief('claude', 'claude', { source: 'builtin', model: OPUS, description: pick('Claude Code 后端默认 Agent。', 'Default Agent for Claude Code.') }),
  agentBrief('codex', 'codex', { source: 'builtin', model: ASTRA, reasoning_effort: 'high', description: pick('Codex 后端默认 Agent。', 'Default Agent for Codex.') }),
  agentBrief('opencode', 'opencode', { source: 'builtin', model: 'openai/gpt-6-astra', description: pick('OpenCode 后端默认 Agent。', 'Default Agent for OpenCode.') }),
];

export const securityAgentFull: VibeAgentFull = {
  ...docsAgents[2],
  system_prompt: pick(
    '负责 Lumen Studio 的登录、会话和密钥边界审查。每次改动先列风险项，再给最小修复建议。',
    'Review sign-in, session, and secret boundaries for Lumen Studio. List concrete risks first, then the smallest fix.',
  ),
  metadata: {},
  created_at: isoAgo(60 * 24 * 14),
};

export const docsIntelligenceFixtures: WorkbenchFixtures = workbenchFixtures(
  {
    '/api/config': anyLanguageConfig,
    ...agentsApi('security', docsAgents),
    ...modelMenusApi,
    '/api/models/agents/vibey/models': {
      ok: true,
      agent: {
        backend: 'vibey',
        mode: 'hub',
        models: [OPUS, ASTRA, NEON],
        model_labels: DOCS_MODEL_LABELS,
        reasoning_options: {
          [OPUS]: ['low', 'medium', 'high', 'xhigh'].map((value) => ({ value, label: value })),
          [ASTRA]: ['low', 'medium', 'high', 'xhigh'].map((value) => ({ value, label: value })),
          [NEON]: ['low', 'medium', 'high'].map((value) => ({ value, label: value })),
        },
      },
    },
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2 },
  },
);

// ── Running graph fixtures ───────────────────────────────────────────────────

const gNode = (
  sessionId: string,
  title: string,
  agent: string,
  backend: string,
  status: AgentGraphNode['status'],
  minutesAgo: number,
  extra: Partial<AgentGraphNode> = {},
): AgentGraphNode => ({
  session_id: sessionId,
  title,
  agent_name: agent,
  agent_backend: backend,
  model: backend === 'codex' ? ASTRA : backend === 'claude' ? OPUS : NEON,
  reasoning_effort: backend === 'codex' ? 'xhigh' : 'high',
  status,
  live: status === 'active' || status === 'idle',
  visibility: 'background',
  scope_id: 'avibe::project::proj_lumen',
  project_id: 'proj_lumen',
  scope_label: 'Lumen Studio',
  platform: 'avibe',
  workdir: '/workspace/lumen-studio',
  openable_in_chat: true,
  created_at: isoAgo(minutesAgo + 25),
  last_active_at: isoAgo(minutesAgo),
  elapsed_seconds: status === 'active' ? minutesAgo * 60 : null,
  run_counts: { total: 2, running: status === 'active' ? 1 : 0 },
  runs: [
    { id: `run_${sessionId}_2`, status: status === 'active' ? 'running' : 'succeeded', run_type: 'agent', created_at: isoAgo(minutesAgo), started_at: isoAgo(minutesAgo), completed_at: status === 'active' ? null : isoAgo(minutesAgo - 1) },
    { id: `run_${sessionId}_1`, status: 'succeeded', run_type: 'agent', created_at: isoAgo(minutesAgo + 15), started_at: isoAgo(minutesAgo + 15), completed_at: isoAgo(minutesAgo + 10) },
  ],
  ...extra,
});

const docsGraphNodes: AgentGraphNode[] = [
  gNode('ses_main', pick('歪比 · 发布统筹', 'Vibey · Launch coordination'), 'vibey', 'vibey', 'active', 42, { visibility: 'foreground' }),
  gNode('ses_cc_ui', pick('登录页实现', 'Build sign-in flow'), 'claude', 'claude', 'active', 18),
  gNode('ses_codex_rev', pick('登录边界审查', 'Review sign-in boundaries'), 'codex', 'codex', 'active', 11),
  gNode('ses_oc_test', pick('回归测试套', 'Run regression suite'), 'opencode', 'opencode', 'succeeded', 4),
  gNode('ses_brief', pick('周一发布简报', 'Monday launch brief'), 'vibey', 'vibey', 'succeeded', 140),
];

const docsGraphTriggers: AgentGraphTriggerNode[] = [
  { definition_id: 'tsk_brief', definition_type: 'scheduled', name: pick('周一发布简报', 'Monday launch brief'), schedule_label: 'cron 09:00', enabled: true },
  { definition_id: 'wch_preview', definition_type: 'watch', name: pick('预览环境检查', 'Preview checks'), schedule_label: pick('等待 CI', 'CI watch'), enabled: true },
];

const docsGraphEdges: AgentGraphEdge[] = [
  { kind: 'spawn', from: 'ses_main', to: 'ses_cc_ui', run_count: 1, last_at: isoAgo(18) },
  { kind: 'spawn', from: 'ses_main', to: 'ses_codex_rev', run_count: 1, last_at: isoAgo(11) },
  { kind: 'spawn', from: 'ses_main', to: 'ses_oc_test', run_count: 1, last_at: isoAgo(9) },
  { kind: 'callback', from: 'ses_oc_test', to: 'ses_main', status: 'sent', last_at: isoAgo(4) },
  { kind: 'callback', from: 'ses_codex_rev', to: 'ses_main', status: 'pending', last_at: isoAgo(11) },
  { kind: 'trigger', from: 'def:tsk_brief', to: 'ses_brief', run_count: 1, last_at: isoAgo(140) },
  { kind: 'trigger', from: 'def:wch_preview', to: 'ses_codex_rev', run_count: 1, last_at: isoAgo(11) },
];

const docsAgentGraph: AgentGraphResult = {
  ok: true,
  generated_at: isoAgo(0),
  window: '24h',
  counts: { active: 3, idle: 0, queued: 0, ended: 2, background: 4, foreground: 1 },
  nodes: docsGraphNodes,
  trigger_nodes: docsGraphTriggers,
  edges: docsGraphEdges,
  truncated: false,
};

export const docsGraphFixtures: WorkbenchFixtures = workbenchFixtures(
  {
    '/api/config': anyLanguageConfig,
    ...agentsApi(undefined, docsAgents),
    '/api/agents-graph': docsAgentGraph,
    '/api/running-agents': {
      ok: true,
      agents: [],
      counts: { total: 3, active: 3, idle: 0, orphan: 0, by_backend: { vibey: 1, claude: 1, codex: 1 } },
    },
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2 },
  },
);

// ── Timers & waits fixtures (harness-tasks & harness-watches) ────────────────

export const WAITS_COUNTS: HarnessWaitCounts = { waiting: 5, problem: 0, paused: 1, finished: 12 };

export function docsWaitRows(): HarnessWaitRow[] {
  return [
    {
      kind: 'task',
      id: 'task_monday_brief',
      name: pick('周一发布简报', 'Monday launch brief'),
      owner: { session_id: mainBot.session_id, title: '', handle: mainBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(60 * 18),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'task',
      id: 'task_daily_preview',
      name: pick('每日预览检查', 'Daily preview check'),
      owner: { session_id: launchBot.session_id, title: launchBot.display_name, handle: launchBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(90),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'watch',
      id: 'watch_preview_ci',
      name: pick('等待 PR #142 预览检查通过', 'Wait for PR #142 preview checks'),
      owner: { session_id: launchBot.session_id, title: launchBot.display_name, handle: launchBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: null,
      waiting_since: isoOffset(-35),
      finished_at: null,
      runtime: { running: true },
    },
    {
      kind: 'watch',
      id: 'watch_codex_review',
      name: pick('等待 Codex 审查结论', 'Wait for Codex review verdict'),
      owner: { session_id: securityBot.session_id, title: securityBot.display_name, handle: securityBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: null,
      waiting_since: isoOffset(-18),
      finished_at: null,
      runtime: { running: true },
    },
    {
      kind: 'task',
      id: 'task_friday_reminder',
      name: pick('周五团队同步提醒', 'Friday team sync reminder'),
      owner: { session_id: mainBot.session_id, title: '', handle: mainBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(60 * 72),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
  ];
}

export function docsOpenedTask(): HarnessTask {
  return {
    id: 'task_monday_brief',
    name: pick('周一发布简报', 'Monday launch brief'),
    owner: { session_id: mainBot.session_id, title: '', handle: mainBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: 'main',
    agent_display_name: pick('歪比', 'Vibey'),
    session_policy: 'existing',
    session_id: mainBot.session_id,
    session_key: mainBot.session_id,
    session_title: pick('歪比', 'Vibey'),
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: pick('歪比', 'Vibey'),
    session_is_workbench: true,
    session_openable: true,
    prompt: pick(
      '汇总本周 Lumen Studio 的上线进展、待决事项和未闭环风险，整理成简报发给我。',
      'Summarize this week’s Lumen Studio launch progress, open decisions, and unresolved risks.',
    ),
    message: pick(
      '汇总本周 Lumen Studio 的上线进展、待决事项和未闭环风险，整理成简报发给我。',
      'Summarize this week’s Lumen Studio launch progress, open decisions, and unresolved risks.',
    ),
    message_payload: null,
    schedule_type: 'cron',
    cron: '0 9 * * 1',
    run_at: null,
    timezone: 'Asia/Shanghai',
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: isoAgo(60 * 24 * 14),
    updated_at: isoAgo(60 * 24),
    last_run_at: isoAgo(60 * 24 * 6),
    last_run_id: 'run_brief_1',
    last_error: null,
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: isoOffset(60 * 18),
    waiting_since: null,
    running_since: null,
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    shell_command: null,
    command: null,
    timeout_seconds: null,
    last_exit_code: 0,
    metadata: {},
    cwd: '/workspace/lumen-studio',
  };
}

export function docsOpenedWatch(): HarnessWatch {
  return {
    id: 'watch_preview_ci',
    name: pick('等待 PR #142 预览检查通过', 'Wait for PR #142 preview checks'),
    owner: { session_id: launchBot.session_id, title: launchBot.display_name, handle: launchBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: launchBot.agent_name,
    agent_display_name: launchBot.display_name,
    session_policy: 'existing',
    session_id: launchBot.session_id,
    session_key: launchBot.session_id,
    session_title: launchBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: launchBot.display_name,
    session_is_workbench: true,
    session_openable: true,
    message: pick(
      '预览检查全部通过后，汇报结果并确认是否可以发布。',
      'Once all preview checks pass, report the result and confirm whether the build is ready to ship.',
    ),
    message_payload: null,
    command: ['gh', 'pr', 'checks', '142', '--watch'],
    shell_command: 'gh pr checks 142 --watch',
    prefix: null,
    cwd: '/workspace/lumen-studio',
    mode: 'once',
    timeout_seconds: 3600,
    lifetime_timeout_seconds: 0,
    retry_exit_codes: [75],
    retry_delay_seconds: 60,
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: isoAgo(35),
    updated_at: isoAgo(1),
    last_started_at: isoAgo(35),
    last_finished_at: null,
    retired_at: null,
    last_event_at: null,
    last_error: null,
    last_exit_code: null,
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: null,
    waiting_since: isoAgo(35),
    running_since: isoAgo(35),
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    runtime: { running: true },
    process_alive: true,
    metadata: {},
  };
}

export function docsRuns(kind: 'task' | 'watch'): HarnessRun[] {
  if (kind === 'watch') return [];
  const mk = (id: string, daysAgo: number): HarnessRun => ({
    id,
    request_type: 'scheduled',
    run_type: 'scheduled',
    status: 'succeeded',
    definition_id: 'task_monday_brief',
    definition_name: null,
    definition_kind: 'task',
    definition_deleted: false,
    callback_session: null,
    task_id: 'task_monday_brief',
    source_kind: 'scheduler',
    source_actor: null,
    source_session_id: null,
    source_session: null,
    parent_run_id: null,
    callback_session_id: null,
    callback_run_id: null,
    callback_status: null,
    callback_error: null,
    agent_name: 'main',
    agent_id: null,
    agent_backend: 'vibey',
    model: OPUS,
    reasoning_effort: 'high',
    session_policy: 'existing',
    session_key: mainBot.session_id,
    session_id: mainBot.session_id,
    session_title: pick('歪比', 'Vibey'),
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: pick('歪比', 'Vibey'),
    session_is_workbench: true,
    session_openable: true,
    post_to: null,
    deliver_key: null,
    prompt: null,
    message: null,
    message_payload: null,
    result_text: null,
    result_payload: null,
    message_ids: [],
    cancel_requested: false,
    cancel_requested_at: null,
    pid: null,
    exit_code: 0,
    error: null,
    stdout: null,
    stderr: null,
    created_at: isoAgo(daysAgo * 24 * 60),
    started_at: isoAgo(daysAgo * 24 * 60),
    completed_at: isoAgo(daysAgo * 24 * 60 - 2),
    updated_at: isoAgo(daysAgo * 24 * 60 - 2),
    metadata: {},
    ok: true,
  });
  return [mk('run_brief_1', 6), mk('run_brief_2', 13), mk('run_brief_3', 20)];
}

export const docsWaitsFixtures: WorkbenchFixtures = workbenchFixtures(
  { '/api/config': anyLanguageConfig },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2 },
  },
);

// ── Vaults fixtures (made-up secret names only, no values or phrases) ────────

const docsVaultSecrets: VaultSecret[] = [
  secret('OPENAI_API_KEY', {
    description: pick('模型调用与评测用密钥', 'API key for model calls and evaluations'),
    tags: ['ai'],
    policy: { allowed_hosts: ['api.openai.com'] },
    use_count: 84,
    last_used_at: isoAgo(95),
  }),
  secret('GITHUB_TOKEN', {
    description: pick('提 PR 和读取 CI 状态用', 'Fine-grained token for PRs and CI status'),
    tags: ['skill:pr-review', 'dev'],
    policy: { allowed_hosts: ['api.github.com'] },
    use_count: 19,
    last_used_at: isoAgo(60 * 14),
  }),
  secret('DEPLOY_API_KEY', {
    description: pick('预览环境部署凭证', 'Preview environment deployment credential'),
    tags: ['skill:deploy-preview', 'staging'],
    default_field: 'access_key_id',
    fields: ['access_key_id', 'secret_access_key'],
    use_count: 27,
    last_used_at: isoAgo(60 * 4),
  }),
  secret('STRIPE_LIVE_KEY', {
    protection: 'protected',
    description: pick('线上收款账号，每次使用需 passkey 批准', 'Production billing key, passkey approval required'),
    tags: ['payments', 'prod'],
    policy: { allowed_hosts: ['api.stripe.com'], always_ask: true },
    use_count: 4,
    last_used_at: isoAgo(60 * 48),
  }),
];

export const docsVaultsFixtures: WorkbenchFixtures = vaultFixtures(
  {
    '/api/config': anyLanguageConfig,
    ...vaultApi({ secrets: docsVaultSecrets, grants: [], requests: [] }),
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2 },
  },
);

// ── Main Bot & Start-workbench conversations ─────────────────────────────────

const mainBotMessages: WorkbenchMessage[] = [
  message(
    'ses_main',
    'm1',
    'user',
    pick(
      '周一上线前，帮我把新的登录流程再检查一遍，有问题随时叫我。',
      'Have the new sign-in flow checked before Monday’s launch, and bring back anything that needs a decision.',
    ),
    18,
  ),
  message(
    'ses_main',
    'm2',
    'agent',
    pick(
      '已经交给 @<bot:security> 检查新的登录流程，重点看会话刷新和权限边界。我在等它的结论，一旦有需要你拍板的项，马上回来告诉你。',
      'Handed the new sign-in flow check to @<bot:security>, focusing on session refresh and permission boundaries. I will bring back anything that needs your decision as soon as it reports back.',
    ),
    16,
  ),
];

const startMessages: WorkbenchMessage[] = [
  message(
    'ses_main',
    's1',
    'user',
    pick('今天有什么需要我处理的？', 'What needs attention today?'),
    12,
  ),
  message(
    'ses_main',
    's2',
    'agent',
    pick(
      '两件事已经准备好了：\n\n1. **Lumen Studio 通讯稿草稿**已整理完成，等你过目后就可以发。\n2. @<bot:researcher> 已经把三个团建场地的对比表做完了。\n\n另外我已定好周五 15:00 的提醒，并请 @<bot:researcher> 补上各场地的通勤时间。',
      'Two things are ready for you:\n\n1. **The Lumen Studio newsletter draft** is ready for a quick review before it goes out.\n2. @<bot:researcher> finished comparing the three offsite venues.\n\nI also set a Friday reminder and asked @<bot:researcher> to add travel times for each venue.',
    ),
    10,
  ),
];

export const docsMainBotFixtures: WorkbenchFixtures = workbenchFixtures(
  {
    '/api/config': anyLanguageConfig,
    ...agentsApi(undefined, docsAgents),
    ...botConversationApi(mainBot, docsBots, mainBotMessages, false),
    '/api/inbox?limit=1&session=ses_launch': {
      sessions: [
        inboxRow(
          'ses_launch',
          null,
          launchBot.display_name,
          pick('预览环境冒烟已跑完，正在汇总周一发布清单。', 'Preview smoke checks passed; compiling Monday’s launch checklist.'),
          2,
        ),
      ],
    },
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBots,
    botStatus: { ses_launch: 'running' },
    unreadBySession: { ses_security: 2 },
    inboxSessions: [
      inboxRow(
        'ses_security',
        null,
        securityBot.display_name,
        pick('登录流程发现 2 处边界细节需要确认', 'Found 2 edge cases in the sign-in flow to confirm'),
        8,
        2,
      ),
    ],
  },
);

export const docsStartWorkbenchFixtures: WorkbenchFixtures = workbenchFixtures(
  {
    '/api/config': anyLanguageConfig,
    ...agentsApi(undefined, docsAgents),
    ...botConversationApi(mainBot, docsBotsWithResearcher, startMessages, false),
  },
  {
    projects: docsProjects,
    sessionsByProject: docsSessionsByProject,
    expandedProjects: ['proj_lumen'],
    bots: docsBotsWithResearcher,
    botStatus: { ses_researcher: 'running' },
    unreadBySession: { ses_security: 1 },
  },
);
