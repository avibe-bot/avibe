/* @vitest-environment jsdom */

import { createInstance } from 'i18next';
import { initReactI18next } from 'react-i18next';
import { describe, expect, it } from 'vitest';

import zh from '../../../i18n/zh.json';
import en from '../../../i18n/en.json';
import type { HarnessRun, HarnessTask, HarnessWaitRow, HarnessWatch } from '../../../context/ApiContext';
import type { Bot } from '@/lib/bots';
import {
  formatOpenedWait,
  formatWaitRow,
  mergeWaitsPages,
  openedWaitGroup,
} from './waitsModel';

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

const localIso = (year: number, month: number, day: number, hour: number, minute: number) =>
  new Date(year, month - 1, day, hour, minute, 0, 0).toISOString();

const NOW = new Date(2026, 11, 24, 14, 20, 0, 0).getTime();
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
    lifecycle_detail: null,
    health: 'healthy',
    consecutive_failures: 0,
    problem: false,
    next_run_at: '2026-12-24T15:00:00+08:00',
    waiting_since: null,
    finished_at: null,
    runtime: null,
    is_command: false,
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
  it('formats a waiting task with next run time, natural zh date, command mark, and partner owner', () => {
    const vm = formatWaitRow(
      makeRow({ is_command: true, next_run_at: localIso(2026, 12, 27, 18, 30) }),
      {
        group: 'waiting',
        botsByHandle: BOTS_BY_HANDLE,
        mainDefaultName: 'Vibey',
        t: tZh,
        now: NOW,
      },
    );
    expect(vm.title).toBe('周五发布前核对清单');
    expect(vm.problem).toBe(false);
    expect(vm.isCommand).toBe(true);
    expect(vm.owner.bot?.handle).toBe('pm');
    expect(vm.owner.linkTo).toBe('/contacts/pm');
    expect(vm.whenText).toBe('12 月 27 日 18:30');
    expect(vm.subtitle).toBe('12 月 27 日 18:30 · 产品经理');

    // Watches never draw the 命令 mark even if is_command is true; absent is_command draws no mark.
    const watchVm = formatWaitRow(makeRow({ kind: 'watch', is_command: true }), {
      group: 'waiting',
      botsByHandle: BOTS_BY_HANDLE,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
    });
    expect(watchVm.isCommand).toBe(false);
  });

  it('formats zh watch waiting durations with full units (已等 1 小时 / 已等 20 分钟)', () => {
    const oneHour = formatWaitRow(
      makeRow({
        kind: 'watch',
        next_run_at: null,
        waiting_since: localIso(2026, 12, 24, 13, 20),
        runtime: { running: true },
      }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(oneHour.whenText).toBe('已等 1 小时');

    const twentyMin = formatWaitRow(
      makeRow({
        kind: 'watch',
        next_run_at: null,
        waiting_since: localIso(2026, 12, 24, 14, 0),
        runtime: { running: true },
      }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(twentyMin.whenText).toBe('已等 20 分钟');
  });

  it('shows 连续失败 / failed several times in a row for >=2 failures, 上次运行失败 for 1, and 已暂停 · 上次运行失败 when self-paused after failure', () => {
    const twoFailsZh = formatWaitRow(
      makeRow({ problem: true, health: 'failing', consecutive_failures: 2 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(twoFailsZh.problem).toBe(true);
    expect(twoFailsZh.subtitle).toContain('连续失败');

    const twoFailsEn = formatWaitRow(
      makeRow({ problem: true, health: 'failing', consecutive_failures: 2 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tEn, now: NOW },
    );
    expect(twoFailsEn.subtitle).toContain('failed several times in a row');

    const oneFail = formatWaitRow(
      makeRow({ problem: true, health: 'failing', consecutive_failures: 1 }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(oneFail.problem).toBe(true);
    expect(oneFail.subtitle).toContain('上次运行失败');
    expect(oneFail.subtitle).not.toContain('连续失败');

    const pausedAfterFail = formatWaitRow(
      makeRow({ problem: true, lifecycle_state: 'paused', consecutive_failures: 1 }),
      { group: 'problem', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(pausedAfterFail.whenText).toBe('已暂停 · 上次运行失败');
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

  it('shows 运行中 (never 进程已退出) for a one-time watch that fired and is running, and 进程已退出 only while waiting', () => {
    const firedRunning = formatWaitRow(
      makeRow({
        kind: 'watch',
        name: '已触发正在处理的等待',
        lifecycle_state: 'running',
        next_run_at: null,
        waiting_since: null,
        runtime: { running: false },
      }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(firedRunning.whenText).toBe('运行中');

    const deadWaiting = formatWaitRow(
      makeRow({
        kind: 'watch',
        name: '等待发布完成',
        lifecycle_state: 'waiting',
        next_run_at: null,
        waiting_since: '2026-12-24T13:20:00+08:00',
        runtime: { running: false },
      }),
      { group: 'waiting', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(deadWaiting.whenText).toBe('进程已退出');
  });

  it('renders lifecycle_detail reasons in 已结束 when present, and omits reason when null or normal', () => {
    const errored = formatWaitRow(
      makeRow({
        lifecycle_state: 'finished',
        lifecycle_detail: 'error',
        finished_at: localIso(2026, 12, 24, 12, 0),
      }),
      { group: 'finished', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(errored.whenText).toBe('出错结束 · 今天 12:00');

    const missed = formatWaitRow(
      makeRow({
        lifecycle_state: 'finished',
        lifecycle_detail: 'missed',
        finished_at: localIso(2026, 12, 24, 12, 0),
      }),
      { group: 'finished', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(missed.whenText).toBe('已错过 · 今天 12:00');

    const clean = formatWaitRow(
      makeRow({
        lifecycle_state: 'finished',
        lifecycle_detail: null,
        finished_at: localIso(2026, 12, 24, 12, 0),
      }),
      { group: 'finished', botsByHandle: BOTS_BY_HANDLE, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(clean.whenText).toBe('今天 12:00');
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
    expect(deleted.owner.label).toBe('对话已删除');
    expect(deleted.owner.linkTo).toBeNull();
    expect(deleted.problem).toBe(true);
    expect(deleted.subtitle).toBe('已暂停 · 对话已删除');
  });

  it('mergeWaitsPages appends new rows and deduplicates moved rows in place with newer words', () => {
    const a1 = makeRow({ id: 'a', name: '旧名字 A' });
    const b1 = makeRow({ id: 'b', name: '旧名字 B' });
    const b2 = makeRow({ id: 'b', name: '新名字 B' });
    const c2 = makeRow({ id: 'c', name: '第二页 C' });
    const merged = mergeWaitsPages([a1, b1], [b2, c2]);
    expect(merged.map((r) => [r.id, r.name])).toEqual([
      ['a', '旧名字 A'],
      ['b', '新名字 B'],
      ['c', '第二页 C'],
    ]);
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

  it('shows 运行中 and no 暂停 button on a fired running watch, and shows 运行中 on a running task', () => {
    const runningWatch = formatOpenedWait(
      makeWatch({
        enabled: false,
        wait_group: 'waiting',
        lifecycle_state: 'running',
        waiting_since: null,
        process_alive: false,
      }),
      'watch',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(runningWatch.whenLines).toContain('运行中');
    expect(runningWatch.whenLines.join(' ')).not.toContain('等待中');
    expect(runningWatch.pauseAction).toBeNull();

    const runningTask = formatOpenedWait(
      makeTask({ wait_group: 'waiting', lifecycle_state: 'running', enabled: true }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(runningTask.whenLines.join(' ')).toContain('运行中');
    expect(runningTask.pauseAction).toBe('pause');
    expect(runningTask.canRunNow).toBe(true);

    // Paused while current run is still executing: stays 「运行中」, offers 「继续」, hides 「现在跑一次」.
    const pausedWhileRunningTask = formatOpenedWait(
      makeTask({ wait_group: 'waiting', lifecycle_state: 'running', enabled: false }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(pausedWhileRunningTask.whenLines.join(' ')).toContain('运行中');
    expect(pausedWhileRunningTask.pauseAction).toBe('resume');
    expect(pausedWhileRunningTask.canRunNow).toBe(false);

    // Consumed one-shot Task whose scheduled fire is currently executing (`enabled: false` + `retired_at` set):
    // never offers 「继续」 (schedule is already used up), still shows 「运行中」, and allows manual 「现在跑一次」.
    const consumedRunningOneShot = formatOpenedWait(
      makeTask({
        schedule_type: 'at',
        cron: null,
        run_at: localIso(2026, 12, 24, 14, 0),
        next_run_at: null,
        retired_at: localIso(2026, 12, 24, 14, 0),
        enabled: false,
        wait_group: 'waiting',
        lifecycle_state: 'running',
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(consumedRunningOneShot.whenLines.join(' ')).toContain('运行中');
    expect(consumedRunningOneShot.pauseAction).toBeNull();
    expect(consumedRunningOneShot.canRunNow).toBe(true);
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

  it('formats zh failure sentence without spaces after 。, adds zone beside non-local cron time, and adds 关联会话 in 更多 when bound session differs from owner', () => {
    const failingTask = makeTask({
      wait_group: 'waiting',
      health: 'failing',
      consecutive_failures: 2,
      last_exit_code: 1,
      last_error: 'HTTP 503 upstream',
      cron: '0 1 * * *',
      timezone: 'UTC',
      owner: { session_id: csoBot.session_id, title: csoBot.display_name, handle: csoBot.handle, deleted: false },
      session_id: 'ses_deploy_target',
      session_title: '发布通道会话',
      session_label: '发布通道会话',
      session_openable: true,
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
      {
        id: 'run_command',
        status: 'succeeded',
        exit_code: 0,
        started_at: '2026-12-24T13:00:00+08:00',
        created_at: '2026-12-24T13:00:00+08:00',
      } as HarnessRun,
    ];
    const vm = formatOpenedWait(failingTask, 'task', runs, {
      botsByHandle: BOTS_BY_HANDLE,
      botsBySessionId: BOTS_BY_SESSION,
      mainDefaultName: 'Vibey',
      t: tZh,
      now: NOW,
      readerTimeZone: 'Asia/Shanghai',
    });

    expect(vm.kindLabel).toBe('定时');
    expect(vm.whenLines[0]).toBe('每天 01:00（UTC）');
    expect(vm.recentRuns.map((run) => run.statusLabel)).toEqual(['没成', '跑完了', '成了']);
    expect(vm.why?.summary).toBe('最近一次运行失败。连续失败 2 次。最近退出码 1。');
    expect(vm.why?.technicalDetails).toBe('HTTP 503 upstream');

    const boundSession = vm.more.find((f) => f.label === '关联对话');
    expect(boundSession).toEqual({
      label: '关联对话',
      value: '发布通道会话',
      linkTo: '/chat/ses_deploy_target',
    });

    // When a command Task has a live ordinary-session creator but no execution binding
    // (`session_openable: false` belongs to the blank binding), the owner still links to its chat.
    const unboundCommandTask = formatOpenedWait(
      makeTask({
        owner: { session_id: 'ses_creator', title: '创建者会话', handle: null, deleted: false },
        session_id: null,
        session_title: null,
        session_label: null,
        session_is_workbench: false,
        session_openable: false,
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(unboundCommandTask.owner.label).toBe('创建者会话');
    expect(unboundCommandTask.owner.linkTo).toBe('/chat/ses_creator');
  });

  it('handles missed and canceled before generic failure, and keeps waiter-ended / circuit-paused / orphan reasons intact', () => {
    const missedTask = formatOpenedWait(
      makeTask({
        enabled: false,
        wait_group: 'finished',
        lifecycle_state: 'finished',
        lifecycle_detail: 'missed',
        last_exit_code: null,
        last_error: null,
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(missedTask.why?.summary).toBe('已错过');
    expect(missedTask.why?.summary).not.toContain('最近一次运行失败');

    const canceledTask = formatOpenedWait(
      makeTask({
        wait_group: 'waiting',
        lifecycle_state: 'waiting',
        lifecycle_detail: null,
        last_error: 'canceled by user',
        metadata: { last_result_status: 'canceled' },
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tZh, now: NOW },
    );
    expect(canceledTask.why).toBeNull();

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
        wait_group: 'paused',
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
        wait_group: 'paused',
        lifecycle_state: 'paused',
        owner: { session_id: 'ses_gone', title: null, handle: null, deleted: true },
        resume_blocked: { code: 'task_owner_session_unavailable', owner_session_id: 'ses_gone' },
      }),
      'task',
      [],
      { botsByHandle: BOTS_BY_HANDLE, botsBySessionId: BOTS_BY_SESSION, mainDefaultName: 'Vibey', t: tEn, now: NOW },
    );
    expect(orphanTask.why?.summary).toContain('no longer available');
    expect(orphanTask.owner.label).toBe('Conversation deleted');
    expect(orphanTask.owner.linkTo).toBeNull();
    expect(orphanTask.resumeBlocked).toBe(true);
    expect(orphanTask.canRunNow).toBe(false);
  });
});
