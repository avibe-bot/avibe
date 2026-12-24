/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { initReactI18next } from 'react-i18next';
import { describe, expect, it } from 'vitest';

import zh from '../../../i18n/zh.json';
import en from '../../../i18n/en.json';
import type { HarnessRun, HarnessTask, HarnessWaitRow, HarnessWatch } from '../../../context/ApiContext';
import type { Bot } from '@/lib/bots';
import { formatOpenedWait, formatWaitRow, openedWaitGroup } from './waitsModel';

const i18nZh = createInstance();
void i18nZh.use(initReactI18next).init({
  lng: 'zh',
  fallbackLng: 'zh',
  resources: { zh: { translation: zh } },
  interpolation: { escapeValue: false },
});

const i18nEn = createInstance();
void i18nEn.use(initReactI18next).init({
  lng: 'en',
  fallbackLng: 'en',
  resources: { en: { translation: en } },
  interpolation: { escapeValue: false },
});

const NOW = Date.parse('2026-12-24T14:20:00+08:00');
const tZh = i18nZh.t.bind(i18nZh);
const tEn = i18nEn.t.bind(i18nEn);

const pmBot: Bot = {
  handle: 'pm',
  display_name: '产品经理',
  avatar: { kind: 'emoji', emoji: '🧭', hue: 42 },
  role: '需求与排期',
  agent_name: 'pm',
  session_id: 'ses_pm',
  builtin: false,
  hide_details: true,
};

const csoBot: Bot = {
  handle: 'cso',
  display_name: '首席安全官',
  avatar: { kind: 'emoji', emoji: '🛡️', hue: 200 },
  role: '安全审计',
  agent_name: 'cso',
  session_id: 'ses_cso',
  builtin: false,
  hide_details: true,
};

const BOTS_BY_HANDLE = new Map<string, Bot>([
  [pmBot.handle, pmBot],
  [csoBot.handle, csoBot],
]);
const BOTS_BY_SESSION = new Map<string, Bot>([
  [pmBot.session_id, pmBot],
  [csoBot.session_id, csoBot],
]);

function makeRow(overrides: Partial<HarnessWaitRow> = {}): HarnessWaitRow {
  return {
    kind: 'task',
    id: 'task_1',
    name: '周五发布前核对清单',
    owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
    lifecycle_state: 'waiting',
    health: 'healthy',
    consecutive_failures: 0,
    problem: false,
    next_run_at: '2026-12-24T15:00:00+08:00',
    waiting_since: null,
    finished_at: null,
    runtime: null,
    ...overrides,
  };
}

function makeTask(overrides: Partial<HarnessTask> = {}): HarnessTask {
  return {
    id: 'f174b7eac4e6',
    name: '依赖与构建状态巡检',
    owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: 'cso',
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
    timezone: 'Asia/Shanghai',
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: '2026-12-20T10:00:00+08:00',
    updated_at: '2026-12-24T14:00:00+08:00',
    last_run_at: '2026-12-24T14:00:00+08:00',
    last_run_id: 'run_1',
    last_error: null,
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: '2026-12-24T14:30:00+08:00',
    waiting_since: null,
    running_since: null,
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    shell_command: 'python3 ~/.avibe/bots/cso/check.py',
    command: null,
    timeout_seconds: 90,
    last_exit_code: 0,
    metadata: { on_failure: 'auto' },
    cwd: '~/.avibe/bots/cso',
    ...overrides,
  };
}

function makeWatch(overrides: Partial<HarnessWatch> = {}): HarnessWatch {
  return {
    id: 'watch_1',
    name: '等待 CI 全部通过',
    owner: { session_id: pmBot.session_id, title: pmBot.display_name, handle: pmBot.handle, deleted: false },
    wait_group: 'waiting',
    agent_name: 'pm',
    session_policy: 'existing',
    session_id: pmBot.session_id,
    session_key: pmBot.session_id,
    session_title: pmBot.display_name,
    session_platform: 'avibe',
    session_scope_kind: 'workbench',
    session_label: pmBot.display_name,
    session_is_workbench: true,
    session_openable: true,
    command: ['python3', 'wait_ci.py'],
    shell_command: null,
    prefix: null,
    message: 'CI 已完成，继续合并流程。',
    message_payload: null,
    cwd: '/workspace/avibe',
    mode: 'once',
    timeout_seconds: 60,
    lifetime_timeout_seconds: 3600,
    retry_exit_codes: [75],
    retry_delay_seconds: 10,
    post_to: null,
    deliver_key: null,
    enabled: true,
    created_at: '2026-12-24T13:00:00+08:00',
    updated_at: '2026-12-24T13:20:00+08:00',
    last_started_at: '2026-12-24T13:20:00+08:00',
    last_finished_at: null,
    retired_at: null,
    last_event_at: null,
    last_error: null,
    last_exit_code: null,
    metadata: null,
    runtime: { running: true, pid: 4321, started_at: '2026-12-24T13:20:00+08:00' },
    process_alive: true,
    lifecycle_state: 'waiting',
    lifecycle_detail: null,
    next_run_at: null,
    waiting_since: '2026-12-24T13:20:00+08:00',
    running_since: null,
    health: 'healthy',
    consecutive_failures: 0,
    recent_failures: 0,
    ...overrides,
  };
}

describe('waitsModel list row formatting', () => {
  it('formats a waiting task with next run time and partner owner', () => {
    const vm = formatWaitRow(makeRow(), {
      group: 'waiting',
      botsByHandle: BOTS_BY_HANDLE,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
    });
    expect(vm.title).toBe('周五发布前核对清单');
    expect(vm.problem).toBe(false);
    expect(vm.owner.bot?.handle).toBe('pm');
    expect(vm.owner.linkTo).toBe('/contacts/pm');
    expect(vm.subtitle).toContain('产品经理');
  });

  it('shows 连续失败 for >=2 consecutive failures and 上次运行失败 for exactly 1', () => {
    const twoFails = formatWaitRow(
      makeRow({ problem: true, health: 'failing', consecutive_failures: 2 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(twoFails.problem).toBe(true);
    expect(twoFails.subtitle).toContain('连续失败');

    const oneFail = formatWaitRow(
      makeRow({ problem: true, health: 'failing', consecutive_failures: 1 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(oneFail.problem).toBe(true);
    expect(oneFail.subtitle).toContain('上次运行失败');
    expect(oneFail.subtitle).not.toContain('连续失败');
  });

  it('never marks degraded rows red or prints 近期失败 when problem is false', () => {
    const degraded = formatWaitRow(
      makeRow({ problem: false, health: 'degraded', consecutive_failures: 0 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(degraded.problem).toBe(false);
    expect(degraded.subtitle).not.toContain('近期失败');
    expect(degraded.subtitle).not.toContain('连续失败');
  });

  it('marks exited watch process with 进程已退出', () => {
    const watch = formatWaitRow(
      makeRow({
        kind: 'watch',
        name: '等待发布完成',
        next_run_at: null,
        waiting_since: '2026-12-24T13:20:00+08:00',
        runtime: { running: false },
      }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(watch.whenText).toBe('进程已退出');
  });

  it('labels deleted session owners as 会话已删除 with no link', () => {
    const deleted = formatWaitRow(
      makeRow({
        problem: true,
        lifecycle_state: 'paused',
        owner: { session_id: 'ses_gone', title: null, handle: null, deleted: true },
      }),
      { group: 'problem', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(deleted.owner.deleted).toBe(true);
    expect(deleted.owner.label).toBe('会话已删除');
    expect(deleted.owner.linkTo).toBeNull();
    expect(deleted.problem).toBe(true);
    expect(deleted.subtitle).toBe('已暂停 · 会话已删除');
  });
});

describe('waitsModel opened item formatting', () => {
  it('uses wait_group instead of lifecycle_state so legacy finished one-time waits have no resume button', () => {
    const legacyFinishedWatch = makeWatch({
      enabled: false,
      lifecycle_state: 'paused',
      wait_group: 'finished',
      last_finished_at: '2026-12-20T12:00:00+08:00',
    });
    expect(openedWaitGroup(legacyFinishedWatch, 'watch')).toBe('finished');

    const vm = formatOpenedWait(legacyFinishedWatch, 'watch', [], {
      botsByHandle: BOTS_BY_HANDLE,
      botsBySessionId: BOTS_BY_SESSION,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
    });
    expect(vm.waitGroup).toBe('finished');
    expect(vm.pauseAction).toBeNull();
    expect(vm.canRunNow).toBe(false);
    expect(vm.whenLines.join(' ')).toContain('已结束');
    expect(vm.whenLines.join(' ')).not.toContain('已暂停');
  });

  it('hides run-now on paused tasks and watches, but allows run-now on waiting and finished one-time tasks', () => {
    const pausedTask = formatOpenedWait(
      makeTask({ enabled: false, wait_group: 'paused', lifecycle_state: 'paused' }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(pausedTask.pauseAction).toBe('resume');
    expect(pausedTask.canRunNow).toBe(false);
    expect(pausedTask.whenLines.join(' ')).toContain('已暂停');
    expect(pausedTask.whenLines.join(' ')).not.toContain('下次');

    const finishedOneShotTask = formatOpenedWait(
      makeTask({
        enabled: false,
        schedule_type: 'at',
        cron: null,
        run_at: '2026-12-24T12:00:00+08:00',
        next_run_at: null,
        wait_group: 'finished',
        lifecycle_state: 'finished',
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(finishedOneShotTask.pauseAction).toBeNull();
    expect(finishedOneShotTask.canRunNow).toBe(true);

    const waitingWatch = formatOpenedWait(makeWatch(), 'watch', [], {
      botsByHandle: BOTS_BY_HANDLE,
      botsBySessionId: BOTS_BY_SESSION,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
    });
    expect(waitingWatch.pauseAction).toBe('pause');
    expect(waitingWatch.canRunNow).toBe(false);
  });

  it('formats failure reason, recent runs, and every remaining detail field under 更多', () => {
    const failingTask = makeTask({
      wait_group: 'problem',
      health: 'failing',
      consecutive_failures: 2,
      last_exit_code: 1,
      last_error: 'HTTP 503 upstream',
    });
    const runs: HarnessRun[] = [
      {
        id: 'run_fail',
        status: 'failed',
        started_at: '2026-12-24T14:00:00+08:00',
        created_at: '2026-12-24T14:00:00+08:00',
      } as HarnessRun,
      {
        id: 'run_ok',
        status: 'succeeded',
        started_at: '2026-12-24T13:30:00+08:00',
        created_at: '2026-12-24T13:30:00+08:00',
      } as HarnessRun,
    ];
    const vm = formatOpenedWait(failingTask, 'task', runs, {
      botsByHandle: BOTS_BY_HANDLE,
      botsBySessionId: BOTS_BY_SESSION,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
    });

    expect(vm.kindLabel).toBe('定时');
    expect(vm.whenLines[0]).toBe('每 30 分钟');
    expect(vm.rawSchedule).toBe('*/30 * * * * (Asia/Shanghai)');
    expect(vm.does).toEqual([
      { label: '命令', text: 'python3 ~/.avibe/bots/cso/check.py', mono: true },
    ]);
    expect(vm.recentRuns.map((r) => [r.statusLabel, r.to])).toEqual([
      ['没成', '/harness?tab=runs&run=run_fail'],
      ['成了', '/harness?tab=runs&run=run_ok'],
    ]);
    expect(vm.why?.summary).toContain('最近一次运行失败。');
    expect(vm.why?.summary).toContain('连续失败 2 次。');
    expect(vm.why?.summary).toContain('最近退出码 1。');
    expect(vm.why?.technicalDetails).toBe('HTTP 503 upstream');

    const moreLabels = vm.more.map((f) => f.label);
    expect(moreLabels).toEqual([
      '失败处理',
      '投递目标',
      '会话模式',
      '工作目录',
      'Agent',
      '超时',
      '最近退出码',
      '编号',
    ]);
  });

  it('keeps waiter-ended, circuit-paused, and owner-session-unavailable reasons intact', () => {
    const endedWatch = formatOpenedWait(
      makeWatch({
        enabled: false,
        mode: 'forever',
        wait_group: 'finished',
        lifecycle_state: 'finished',
        lifecycle_detail: 'normal',
        health: 'healthy',
        retired_at: '2026-12-24T14:00:00+08:00',
        last_exit_code: 65,
      }),
      'watch',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(endedWatch.why?.summary).toBe('此 Watch 已自行结束。');
    expect(endedWatch.why?.tone).toBe('neutral');

    const circuitWatch = formatOpenedWait(
      makeWatch({
        enabled: false,
        wait_group: 'problem',
        lifecycle_state: 'paused',
        metadata: { watch_circuit_breaker: { status: 'tripped' } },
      }),
      'watch',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(circuitWatch.why?.summary).toBe('此 Watch 因短时间内重复事件而暂停。');
    expect(circuitWatch.pauseAction).toBe('resume');

    const orphanTask = formatOpenedWait(
      makeTask({
        enabled: false,
        wait_group: 'problem',
        lifecycle_state: 'paused',
        owner: { session_id: 'ses_gone', title: null, handle: null, deleted: true },
        resume_blocked: { code: 'task_owner_session_unavailable', owner_session_id: 'ses_gone' },
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tEn, now: NOW },
    );
    expect(orphanTask.why?.summary).toContain('no longer available');
    expect(orphanTask.owner.label).toBe('Session deleted');
    expect(orphanTask.owner.linkTo).toBeNull();
    expect(orphanTask.resumeBlocked).toBe(true);
    expect(orphanTask.canRunNow).toBe(false);
  });
});
