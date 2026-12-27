import { useTranslation } from 'react-i18next';

import type {
  HarnessRun,
  HarnessTask,
  HarnessWaitCounts,
  HarnessWaitGroup,
  HarnessWaitRow,
} from '@/context/ApiContext';
import {
  formatOpenedWait,
  formatWaitRow,
  waitSelectionKey,
} from '@/components/workbench/waits/waitsModel';
import { WaitOpenView } from '@/components/workbench/waits/WaitOpenView';
import { WaitsPageView } from '@/components/workbench/waits/WaitsPageView';
import type { Bot } from '@/lib/bots';

import { DESIGN_NOW } from '../../shell/clock';
import { demoBots, researchBot } from '../../shell/fixtures';

const isEn = () =>
  typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const pick = (zh: string, en: string) => (isEn() ? en : zh);

function castBots(): Bot[] {
  const [mainBot, csoBot, pmBot] = demoBots;
  return [
    mainBot,
    { ...csoBot, display_name: pick(csoBot.display_name, 'Security lead') },
    { ...pmBot, display_name: pick(pmBot.display_name, 'Product manager') },
    { ...researchBot, display_name: pick(researchBot.display_name, 'Market analyst') },
  ];
}

const isoOffset = (minutesFromNow: number) =>
  new Date(DESIGN_NOW + minutesFromNow * 60_000).toISOString();

function demoWaitingRows(bots: Bot[]): HarnessWaitRow[] {
  const [, csoBot, pmBot, analystBot] = bots;
  return [
    {
      kind: 'task',
      id: 'task_release_check',
      name: pick('周五发布前核对清单', 'Friday release checklist'),
      owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(40),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'task',
      id: 'f174b7eac4e6',
      name: pick('依赖与构建状态巡检', 'Dependency & build health check'),
      owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'failing',
      consecutive_failures: 2,
      problem: true,
      next_run_at: isoOffset(20),
      waiting_since: null,
      finished_at: null,
      runtime: null,
      is_command: true,
    },
    {
      kind: 'task',
      id: 'task_design_sync',
      name: pick('设计走查对比汇总', 'Design walkthrough comparison summary'),
      owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(190),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'watch',
      id: 'watch_ci_green',
      name: pick('等待 PR #4208 的 CI 全部通过', 'Wait for PR #4208 CI checks to pass'),
      owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: null,
      waiting_since: isoOffset(-60),
      finished_at: null,
      runtime: { running: true },
    },
    {
      kind: 'watch',
      id: 'watch_canary_24h',
      name: pick('观察测试环境稳定运行满 24 小时', 'Watch staging soak for 24 hours'),
      owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: null,
      waiting_since: isoOffset(-20),
      finished_at: null,
      runtime: { running: true },
    },
    {
      kind: 'task',
      id: 'task_daily_digest',
      name: pick('每日安全与依赖简报', 'Daily security & dependency brief'),
      owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(1180),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'task',
      id: 'task_weekly_market',
      name: pick('每周五市场动态汇总', 'Weekly Friday market digest'),
      owner: { session_id: analystBot.session_id, title: analystBot.display_name, handle: analystBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'healthy',
      consecutive_failures: 0,
      problem: false,
      next_run_at: isoOffset(4570),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
  ];
}

function demoProblemRows(bots: Bot[]): HarnessWaitRow[] {
  const [mainBot] = bots;
  return [
    demoWaitingRows(bots)[1],
    {
      kind: 'task',
      id: 'task_single_fail',
      name: pick('夜间索引备份校验', 'Nightly index backup verification'),
      owner: { session_id: mainBot.session_id, title: '', handle: mainBot.handle, deleted: false },
      lifecycle_state: 'waiting',
      health: 'failing',
      consecutive_failures: 1,
      problem: true,
      next_run_at: isoOffset(300),
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
    {
      kind: 'task',
      id: 'task_orphan_paused',
      name: pick('旧分支回归跟进', 'Legacy branch regression follow-up'),
      owner: { session_id: 'ses_removed_1', title: null, handle: null, deleted: true },
      lifecycle_state: 'paused',
      health: 'healthy',
      consecutive_failures: 0,
      problem: true,
      next_run_at: null,
      waiting_since: null,
      finished_at: null,
      runtime: null,
    },
  ];
}

function demoOpenedTask(bots: Bot[]): HarnessTask {
  const [, csoBot] = bots;
  return {
    id: 'f174b7eac4e6',
    name: pick('依赖与构建状态巡检', 'Dependency & build health check'),
    owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: csoBot.agent_name,
    agent_display_name: csoBot.display_name,
    session_policy: 'existing',
    session_id: csoBot.session_id,
    session_key: csoBot.session_id,
    session_title: csoBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: csoBot.display_name,
    session_is_workbench: true,
    session_openable: true,
    prompt: '',
    message: '',
    message_payload: null,
    schedule_type: 'cron',
    cron: '*/30 * * * *',
    run_at: null,
    timezone: 'UTC',
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: isoOffset(-7200),
    updated_at: isoOffset(-10),
    last_run_at: isoOffset(-10),
    last_run_id: 'run_check_1',
    last_error: 'Exit code 1: upstream mirror returned HTTP 503 during manifest fetch.',
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: isoOffset(20),
    waiting_since: null,
    running_since: null,
    health: 'failing',
    consecutive_failures: 2,
    recent_failures: 2,
    shell_command: 'python3 ~/.avibe/bots/cso/scripts/check_dependencies.py',
    command: null,
    timeout_seconds: 90,
    last_exit_code: 1,
    metadata: { on_failure: 'auto' },
    cwd: '~/.avibe/bots/cso',
  };
}

function demoRecentRuns(bots: Bot[]): HarnessRun[] {
  const [, csoBot] = bots;
  const mk = (id: string, minutesAgo: number, status: 'succeeded' | 'failed'): HarnessRun => ({
    id,
    request_type: 'scheduled',
    run_type: 'scheduled',
    status,
    definition_id: 'f174b7eac4e6',
    definition_name: null,
    definition_kind: 'task',
    definition_deleted: false,
    callback_session: null,
    task_id: 'f174b7eac4e6',
    source_kind: 'scheduler',
    source_actor: null,
    source_session_id: null,
    source_session: null,
    parent_run_id: null,
    callback_session_id: null,
    callback_run_id: null,
    callback_status: null,
    callback_error: null,
    agent_name: csoBot.agent_name,
    agent_id: null,
    agent_backend: 'vibey',
    model: null,
    reasoning_effort: null,
    session_policy: 'existing',
    session_key: csoBot.session_id,
    session_id: csoBot.session_id,
    session_title: csoBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: csoBot.display_name,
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
    exit_code: status === 'succeeded' ? 0 : 1,
    error: status === 'failed' ? 'HTTP 503' : null,
    stdout: null,
    stderr: null,
    created_at: isoOffset(-minutesAgo),
    started_at: isoOffset(-minutesAgo),
    completed_at: isoOffset(-minutesAgo + 1),
    updated_at: isoOffset(-minutesAgo + 1),
    metadata: {},
    ok: status === 'succeeded',
  });
  return [
    mk('run_check_1', 10, 'failed'),
    mk('run_check_2', 40, 'failed'),
    mk('run_check_3', 70, 'succeeded'),
    mk('run_check_4', 100, 'succeeded'),
    mk('run_check_5', 130, 'succeeded'),
  ];
}

const noop = () => {};

export function WaitsListFrame({
  group,
  mode,
  counts,
  selectedId = null,
  withDetail = false,
  from = null,
}: {
  group: HarnessWaitGroup;
  mode: 'waiting' | 'problem' | 'empty';
  counts: HarnessWaitCounts;
  selectedId?: string | null;
  withDetail?: boolean;
  /** Opened from a partner's card: only that partner's waits, and the way back names the partner. */
  from?: string | null;
}) {
  const { t } = useTranslation();
  const bots = castBots();
  const botsByHandle = new Map(bots.map((b) => [b.handle, b]));
  const botsBySession = new Map(bots.map((b) => [b.session_id, b]));
  const mainDefaultName = t('bots.mainDefaultName', { defaultValue: 'Vibey' });
  const allRows =
    mode === 'waiting' ? demoWaitingRows(bots) : mode === 'problem' ? demoProblemRows(bots) : [];
  // Opened from a partner's card, the list holds that partner's waits only: six of them, none failing.
  const [mainBot] = bots;
  const rawRows = from
    ? allRows
        .filter((row) => !row.problem)
        .slice(0, 6)
        .map((row) => ({ ...row, owner: { session_id: mainBot.session_id, title: from, handle: mainBot.handle, deleted: false } }))
    : allRows;
  const rows = rawRows.map((row) =>
    formatWaitRow(row, {
      group,
      botsByHandle,
      mainDefaultName,
      t,
      now: DESIGN_NOW,
    }),
  );
  const detailModel = withDetail
    ? formatOpenedWait(demoOpenedTask(bots), 'task', demoRecentRuns(bots), {
        botsByHandle,
        botsBySessionId: botsBySession,
        mainDefaultName,
        t,
        now: DESIGN_NOW,
      })
    : null;

  return (
    <WaitsPageView
      rows={rows}
      counts={counts}
      group={group}
      onGroupChange={noop}
      search=""
      onSearchChange={noop}
      backTo="/contacts"
      backLabel={from}
      ownerFilterLabel={from}
      onClearOwnerFilter={noop}
      hasMore={false}
      onLoadMore={noop}
      selectedKey={selectedId ? waitSelectionKey('task', selectedId) : null}
      onSelect={noop}
      detail={
        detailModel ? (
          <WaitOpenView
            model={detailModel}
            onBack={noop}
            backMobileOnly
            onTogglePause={noop}
            onRunNow={noop}
            onDelete={noop}
            defaultMoreOpen
          />
        ) : null
      }
      onOpenCreate={noop}
      bannerEnabled
      canManageBanner
      onToggleBanner={noop}
    />
  );
}

export function WaitOpenPhoneFrame() {
  const { t } = useTranslation();
  const bots = castBots();
  const botsByHandle = new Map(bots.map((b) => [b.handle, b]));
  const botsBySession = new Map(bots.map((b) => [b.session_id, b]));
  const mainDefaultName = t('bots.mainDefaultName', { defaultValue: 'Vibey' });
  const model = formatOpenedWait(demoOpenedTask(bots), 'task', demoRecentRuns(bots), {
    botsByHandle,
    botsBySessionId: botsBySession,
    mainDefaultName,
    t,
    now: DESIGN_NOW,
  });
  return (
    <WaitOpenView
      model={model}
      onBack={noop}
      backMobileOnly={false}
      onTogglePause={noop}
      onRunNow={noop}
      onDelete={noop}
      defaultMoreOpen
    />
  );
}
