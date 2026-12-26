import type { TFunction } from 'i18next';
import type { TranslationKey } from '@/i18n/types';

import type {
  HarnessRun,
  HarnessTask,
  HarnessWaitGroup,
  HarnessWaitOwner,
  HarnessWaitRow,
  HarnessWatch,
  VibeAgentBrief,
} from '../../../context/ApiContext';
import { isConfiguredAssistantId } from '@/lib/agentBackends';
import { botDisplayName, type Bot } from '@/lib/bots';
import { formatElapsed } from '../../../lib/agentGraph';
import { formatLocalDateTime } from '../../../lib/datetime';
import { displayEffortForMenu } from '../../../lib/effortOptions';
import { agentDisplayName, harnessBackendLabel, isHarnessAgentRemoved } from '../harnessAgents';
import {
  definitionEndedByWaiter,
  definitionExitCodeTone,
  definitionFailureSummaryKey,
  definitionProcessingHealth,
  definitionRowTitle,
  formatCommandLine,
  formatWallTime,
  humanizeCron,
  humanizeTime,
  isWallClockTimestamp,
  lifecycleLabel,
  taskCommandPreview,
  taskIsCommand,
  taskOnFailure,
  taskOnFailureLabelKey,
  taskTimeout,
  waiterExpectedAlive,
} from '../harnessLifecycle';
import { harnessSessionState, runStatusLabel } from '../harnessRuns';

export const WAIT_GROUPS: readonly HarnessWaitGroup[] = [
  'waiting',
  'problem',
  'paused',
  'finished',
] as const;

export const DEFAULT_WAIT_GROUP: HarnessWaitGroup = 'waiting';

/** Run types hidden from 「最近几次」: watcher process heartbeats and failure-report turns. */
export const EXCLUDED_RECENT_RUN_TYPES: readonly string[] = [
  'watch_runtime',
  'task_escalation',
];

const VALID_WAIT_GROUPS = new Set<string>(WAIT_GROUPS);

export type WaitKey = {
  kind: 'task' | 'watch';
  id: string;
};

export function waitSelectionKey(kind: 'task' | 'watch', id: string): string {
  return `${kind}:${id}`;
}

/**
 * Append a newly fetched page below existing rows.
 * Existing rows stay in place; if a row arrives again (e.g. moved across pages),
 * it is drawn once at its existing position with the newer fields.
 */
export function mergeWaitsPages(
  existing: readonly HarnessWaitRow[],
  incoming: readonly HarnessWaitRow[],
): HarnessWaitRow[] {
  const result = [...existing];
  const indexByKey = new Map<string, number>();
  for (let i = 0; i < result.length; i += 1) {
    indexByKey.set(waitSelectionKey(result[i].kind, result[i].id), i);
  }
  for (const row of incoming) {
    const key = waitSelectionKey(row.kind, row.id);
    const existingIndex = indexByKey.get(key);
    if (existingIndex !== undefined) {
      result[existingIndex] = row;
    } else {
      indexByKey.set(key, result.length);
      result.push(row);
    }
  }
  return result;
}

/** Deduplicate rows across refreshed pages 1..N, keeping first position and newer words. */
export function dedupeWaitsRows(rows: readonly HarnessWaitRow[]): HarnessWaitRow[] {
  return mergeWaitsPages([], rows);
}

const pad2 = (n: number) => String(n).padStart(2, '0');

function calendarDayDelta(target: Date, now: Date): number {
  const a = Date.UTC(target.getFullYear(), target.getMonth(), target.getDate());
  const b = Date.UTC(now.getFullYear(), now.getMonth(), now.getDate());
  return Math.round((a - b) / 86_400_000);
}

/**
 * Localized wall-clock timestamp for waits surfaces:
 * today/tomorrow/yesterday via existing keys, and natural date forms
 * (e.g. 「12 月 27 日 18:30」 in zh, 「12/27 18:30」 in en) for other dates.
 */
export function formatWaitTime(
  iso: string | null | undefined,
  t: TFunction,
  now: number = Date.now(),
): string {
  if (!iso) return '—';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const time = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  const nowDate = new Date(now);
  const delta = calendarDayDelta(d, nowDate);
  if (delta === 0) return t('harness.when.today', { time });
  if (delta === 1) return t('harness.when.tomorrow', { time });
  if (delta === -1) return t('harness.when.yesterday', { time });
  const month = String(d.getMonth() + 1);
  const day = String(d.getDate());
  if (d.getFullYear() === nowDate.getFullYear()) {
    return t('waits.when.dateTime', { month, day, time });
  }
  return t('waits.when.yearDateTime', {
    year: String(d.getFullYear()),
    month,
    day,
    time,
  });
}

/**
 * Human duration for waiting times (「1 小时」, 「20 分钟」 in zh; 「1h」, 「20m」 in en).
 */
export function formatWaitGap(
  iso: string | null | undefined,
  now: number,
  t: TFunction,
): string | null {
  if (!iso) return null;
  const at = Date.parse(iso);
  if (Number.isNaN(at)) return null;
  const seconds = Math.max(0, Math.abs(at - now) / 1000);
  if (seconds < 60) return t('waits.duration.seconds', { value: Math.round(seconds) });
  if (seconds < 3600) return t('waits.duration.minutes', { value: Math.floor(seconds / 60) });
  if (seconds < 86_400) return t('waits.duration.hours', { value: Math.floor(seconds / 3600) });
  return t('waits.duration.days', { value: Math.floor(seconds / 86_400) });
}

function viewerTimeZone(): string | null {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || null;
  } catch {
    return null;
  }
}

function formatSchedule(task: HarnessTask, t: TFunction, readerTimeZone?: string | null): string {
  if (task.cron) {
    const base = humanizeCron(task.cron, t);
    const localZone = readerTimeZone === undefined ? viewerTimeZone() : readerTimeZone;
    if (task.timezone && localZone && task.timezone !== localZone && !base.includes(task.timezone)) {
      return t('waits.open.scheduleWithZone', { schedule: base, timezone: task.timezone });
    }
    return base;
  }
  if (task.run_at) {
    if (task.next_run_at) return formatWaitTime(task.next_run_at, t);
    if (isWallClockTimestamp(task.run_at)) return formatWallTime(task.run_at, task.timezone, t);
    return humanizeTime(task.run_at, t);
  }
  return task.schedule_type || t('harness.unknownSchedule');
}

function formatTimeout(task: HarnessTask, t: TFunction): string {
  const { seconds, isDefault } = taskTimeout(task);
  if (seconds <= 0) return t('harness.detail.timeoutNone');
  if (isDefault) {
    return t('harness.detail.timeoutDefault', { duration: formatElapsed(seconds, t) });
  }
  return t('harness.detail.timeoutSeconds', { seconds });
}

function commandCwdFallbackKey(task: HarnessTask): TranslationKey {
  const state = harnessSessionState(task, task.session_id);
  return state === 'none' || state === 'deleted'
    ? 'harness.detail.cwdRuntimeDefault'
    : 'harness.detail.cwdFromSession';
}

function sessionPolicyLabel(policy: string | null | undefined, t: TFunction): string {
  if (policy === 'create_per_run') return t('harness.sessionPolicy.createPerRun');
  if (policy === 'create_once') return t('harness.sessionPolicy.createOnce');
  return t('harness.sessionPolicy.existing');
}

function deliveryLabel(postTo: string | null | undefined, t: TFunction): string {
  if (postTo === 'channel') return t('harness.delivery.channel');
  if (postTo === 'thread') return t('harness.delivery.thread');
  return t('harness.delivery.session');
}

export type WaitOwnerViewModel = {
  label: string;
  bot: Bot | null;
  linkTo: string | null;
  deleted: boolean;
  unbound: boolean;
};

export type WaitRowViewModel = {
  key: string;
  kind: 'task' | 'watch';
  id: string;
  title: string;
  whenText: string;
  owner: WaitOwnerViewModel;
  subtitle: string;
  problem: boolean;
  /** True only for command Tasks when the server reports `is_command: true`. */
  isCommand: boolean;
  /** What its row can do about the waiting itself, by the rules of the opened one. */
  pauseAction: 'pause' | 'resume' | null;
};

export type WaitDoesItem = {
  label: string;
  text: string;
  mono: boolean;
};

export type WaitRecentRunViewModel = {
  id: string;
  when: string;
  statusLabel: string;
  tone: 'ok' | 'failed' | 'active' | 'neutral';
  to: string;
};

export type WaitWhyViewModel = {
  summary: string;
  tone: 'error' | 'neutral';
  technicalDetails: string | null;
};

export type WaitMoreFact = {
  label: string;
  value: string;
  mono?: boolean;
  tone?: 'failure' | 'neutral';
  linkTo?: string | null;
};

export type WaitOpenViewModel = {
  id: string;
  kind: 'task' | 'watch';
  name: string;
  kindLabel: string;
  waitGroup: HarnessWaitGroup;
  whenLines: string[];
  rawSchedule: string | null;
  owner: WaitOwnerViewModel;
  does: WaitDoesItem[];
  recentRuns: WaitRecentRunViewModel[];
  why: WaitWhyViewModel | null;
  pauseAction: 'pause' | 'resume' | null;
  resumeBlocked: boolean;
  canRunNow: boolean;
  more: WaitMoreFact[];
};

const WHITESPACE_RUN = /\s+/g;

export function waitKindLabel(kind: 'task' | 'watch', t: TFunction): string {
  return t(kind === 'task' ? 'waits.kind.task' : 'waits.kind.watch');
}

export function waitGroupLabel(group: HarnessWaitGroup, t: TFunction): string {
  if (group === 'problem') return t('waits.group.problem');
  return t(`harness.statusFilter.${group}`);
}

export function waitRowTitle(
  row: Pick<HarnessWaitRow, 'kind' | 'name'>,
  t: TFunction,
): string {
  const trimmed = (row.name ?? '').trim().replace(WHITESPACE_RUN, ' ');
  return trimmed || waitKindLabel(row.kind, t);
}

export function resolveWaitOwner(
  owner: HarnessWaitOwner | null | undefined,
  opts: {
    botsByHandle: ReadonlyMap<string, Bot>;
    mainDefaultName: string;
    t: TFunction;
    fallbackTitle?: string | null;
    sessionOpenable?: boolean;
  },
): WaitOwnerViewModel {
  const { botsByHandle, mainDefaultName, t, fallbackTitle, sessionOpenable } = opts;
  if (!owner) {
    return {
      label: t('harness.detail.sessionNone'),
      bot: null,
      linkTo: null,
      deleted: false,
      unbound: true,
    };
  }
  if (owner.deleted) {
    return {
      label: t('harness.detail.sessionDeleted'),
      bot: null,
      linkTo: null,
      deleted: true,
      unbound: false,
    };
  }
  if (owner.handle) {
    const bot = botsByHandle.get(owner.handle) ?? null;
    const label = bot
      ? botDisplayName(bot, mainDefaultName)
      : (owner.title?.trim() || owner.handle);
    return {
      label,
      bot,
      linkTo: `/contacts/${encodeURIComponent(owner.handle)}`,
      deleted: false,
      unbound: false,
    };
  }
  if (owner.session_id) {
    const label = owner.title?.trim() || fallbackTitle?.trim() || owner.session_id;
    return {
      label,
      bot: null,
      linkTo: sessionOpenable === false ? null : `/chat/${encodeURIComponent(owner.session_id)}`,
      deleted: false,
      unbound: false,
    };
  }
  return {
    label: t('harness.detail.sessionNone'),
    bot: null,
    linkTo: null,
    deleted: false,
    unbound: true,
  };
}

function problemPrefix(row: HarnessWaitRow, t: TFunction): string {
  const failures = row.consecutive_failures ?? 0;
  if (failures >= 2) return t('waits.row.repeatedFailures');
  if (failures === 1) return t('waits.row.lastRunFailed');
  if (row.kind === 'watch' && row.lifecycle_state === 'waiting' && row.runtime?.running === false) {
    return t('harness.row.processDead');
  }
  if (row.lifecycle_state === 'paused') return t('harness.lifecycle.paused');
  return t('waits.row.lastRunFailed');
}

function formatWaitRowWhen(
  row: HarnessWaitRow,
  group: HarnessWaitGroup,
  t: TFunction,
  now: number,
): string {
  if (row.problem) {
    const failures = row.consecutive_failures ?? 0;
    if (row.lifecycle_state === 'paused') {
      if (failures >= 2) {
        return `${t('harness.lifecycle.paused')} · ${t('waits.row.repeatedFailures')}`;
      }
      if (failures === 1) {
        return `${t('harness.lifecycle.paused')} · ${t('waits.row.lastRunFailed')}`;
      }
      return t('harness.lifecycle.paused');
    }
    const prefix = problemPrefix(row, t);
    if (row.lifecycle_state === 'running') {
      return `${prefix} · ${t('harness.lifecycle.running')}`;
    }
    if (row.kind === 'task' && row.next_run_at) {
      return `${prefix} · ${t('harness.row.nextAt', { when: formatWaitTime(row.next_run_at, t, now) })}`;
    }
    if (row.kind === 'watch') {
      if (
        row.lifecycle_state === 'waiting' &&
        row.runtime?.running === false &&
        prefix !== t('harness.row.processDead')
      ) {
        return `${prefix} · ${t('harness.row.processDead')}`;
      }
      if (row.waiting_since) {
        const gap = formatWaitGap(row.waiting_since, now, t);
        if (gap) return `${prefix} · ${t('harness.row.waitingFor', { duration: gap })}`;
      }
    }
    return prefix;
  }

  if (group === 'paused' || row.lifecycle_state === 'paused') {
    return t('harness.lifecycle.paused');
  }

  if (group === 'finished' || row.lifecycle_state === 'finished') {
    const detail = row.lifecycle_detail;
    const reason =
      detail && detail !== 'normal' ? lifecycleLabel('finished', detail, t) : null;
    const timePart = row.finished_at
      ? formatWaitTime(row.finished_at, t, now)
      : t('harness.lifecycle.finished');
    if (reason) {
      return row.finished_at ? `${reason} · ${timePart}` : reason;
    }
    return timePart;
  }

  // A Task or Watch that has fired and is currently being worked on says 「运行中」
  // (never 「进程已退出」 for a one-time Watch whose waiter stopped on purpose).
  if (row.lifecycle_state === 'running') {
    return t('harness.lifecycle.running');
  }

  if (row.kind === 'task') {
    if (row.next_run_at) {
      return formatWaitTime(row.next_run_at, t, now);
    }
    if (row.waiting_since) {
      const gap = formatWaitGap(row.waiting_since, now, t);
      if (gap) return t('harness.row.waitingFor', { duration: gap });
    }
    return t('harness.lifecycle.waiting');
  }

  // Watch waiting
  if (row.lifecycle_state === 'waiting' && row.runtime?.running === false) {
    return t('harness.row.processDead');
  }
  if (row.waiting_since) {
    const gap = formatWaitGap(row.waiting_since, now, t);
    if (gap) return t('harness.row.waitingFor', { duration: gap });
  }
  return t('harness.lifecycle.waiting');
}

function rowPauseAction(row: HarnessWaitRow, group: HarnessWaitGroup): 'pause' | 'resume' | null {
  if (group === 'finished' || row.lifecycle_state === 'finished') return null;
  if (row.lifecycle_state === 'paused') return 'resume';
  // At work on its last time: nothing is left to pause.
  if (row.lifecycle_state === 'running' && (row.kind === 'watch' || !row.next_run_at)) return null;
  return 'pause';
}

export function formatWaitRow(
  row: HarnessWaitRow,
  opts: {
    group: HarnessWaitGroup;
    botsByHandle: ReadonlyMap<string, Bot>;
    mainDefaultName: string;
    t: TFunction;
    now?: number;
  },
): WaitRowViewModel {
  const { group, botsByHandle, mainDefaultName, t, now = Date.now() } = opts;
  const title = waitRowTitle(row, t);
  const whenText = formatWaitRowWhen(row, group, t, now);
  const owner = resolveWaitOwner(row.owner, {
    botsByHandle,
    mainDefaultName,
    t,
  });
  // Only rows with `problem: true` are red (`degraded` is never red on the new list).
  const problem = row.problem === true;
  // Mark 命令 only on command Tasks (never Watches; absent field draws no mark).
  const isCommand = row.kind === 'task' && row.is_command === true;
  const subtitle = [whenText, owner.label].filter(Boolean).join(' · ');
  return {
    key: waitSelectionKey(row.kind, row.id),
    kind: row.kind,
    id: row.id,
    title,
    whenText,
    owner,
    subtitle,
    problem,
    isCommand,
    pauseAction: rowPauseAction(row, group),
  };
}

/**
 * Determine the opened item's wait group.
 * Strictly reads `wait_group` from the server when present, never `lifecycle_state`
 * (about 1,200 legacy finished one-time waits carry `lifecycle_state: 'paused'`).
 */
export function openedWaitGroup(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
): HarnessWaitGroup {
  if (item.wait_group && VALID_WAIT_GROUPS.has(item.wait_group)) {
    return item.wait_group;
  }
  if (kind === 'watch') {
    const watch = item as HarnessWatch;
    if (
      watch.enabled === false &&
      !watch.retired_at &&
      Boolean(watch.last_finished_at) &&
      watch.lifecycle_state !== 'running'
    ) {
      return 'finished';
    }
  }
  if (item.lifecycle_state === 'finished') return 'finished';
  if (item.lifecycle_state === 'paused') return 'paused';
  return 'waiting';
}

function ownerFromDetailItem(
  item: HarnessTask | HarnessWatch,
  botsBySessionId: ReadonlyMap<string, Bot>,
): HarnessWaitOwner {
  if (item.owner) return item.owner;
  const state = harnessSessionState(item, item.session_id);
  if (state === 'deleted') {
    return { session_id: item.session_id, title: null, handle: null, deleted: true };
  }
  if (state === 'none') {
    return { session_id: null, title: null, handle: null, deleted: false };
  }
  const bot = item.session_id ? botsBySessionId.get(item.session_id) : undefined;
  return {
    session_id: item.session_id,
    title: item.session_title || item.session_label || null,
    handle: bot?.handle ?? null,
    deleted: false,
  };
}

function formatOpenedWhen(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  waitGroup: HarnessWaitGroup,
  isPaused: boolean,
  isRunning: boolean,
  t: TFunction,
  now: number,
  readerTimeZone?: string | null,
): { whenLines: string[]; rawSchedule: string | null } {
  if (kind === 'task') {
    const task = item as HarnessTask;
    const scheduleLine = formatSchedule(task, t, readerTimeZone);
    const secondParts: string[] = [];
    if (isRunning) {
      secondParts.push(t('harness.lifecycle.running'));
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: formatWaitTime(task.last_run_at, t, now) }));
      }
    } else if (waitGroup === 'finished') {
      secondParts.push(t('harness.lifecycle.finished'));
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: formatWaitTime(task.last_run_at, t, now) }));
      }
    } else if (isPaused) {
      secondParts.push(t('harness.lifecycle.paused'));
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: formatWaitTime(task.last_run_at, t, now) }));
      }
    } else {
      if (task.next_run_at) {
        secondParts.push(t('harness.row.nextAt', { when: formatWaitTime(task.next_run_at, t, now) }));
      }
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: formatWaitTime(task.last_run_at, t, now) }));
      }
    }
    const whenLines = [scheduleLine];
    if (secondParts.length > 0) whenLines.push(secondParts.join(' · '));
    const literal = task.cron || task.run_at;
    const rawSchedule = literal
      ? (task.timezone ? `${literal} (${task.timezone})` : literal)
      : null;
    return { whenLines, rawSchedule };
  }

  const watch = item as HarnessWatch;
  const modeLabel = t(watch.mode === 'forever' ? 'harness.row.modeForever' : 'harness.row.modeOnce');
  const whenLines: string[] = [modeLabel];
  if (isRunning) {
    whenLines.push(t('harness.lifecycle.running'));
  } else if (waitGroup === 'finished') {
    const finishedAt = watch.retired_at || watch.lifecycle_finished_at || watch.last_finished_at;
    const parts = [
      t('harness.lifecycle.finished'),
      finishedAt ? formatWaitTime(finishedAt, t, now) : null,
    ].filter(Boolean);
    whenLines.push(parts.join(' · '));
  } else if (isPaused) {
    whenLines.push(t('harness.lifecycle.paused'));
  } else if (watch.waiting_since) {
    const gap = formatWaitGap(watch.waiting_since, now, t);
    const parts = [
      `${t('harness.detail.waitingSince')} ${formatWaitTime(watch.waiting_since, t, now)}`,
      gap ? t('harness.row.waitingFor', { duration: gap }) : null,
    ].filter(Boolean);
    whenLines.push(parts.join(' · '));
  } else {
    whenLines.push(t('harness.lifecycle.waiting'));
  }
  return { whenLines, rawSchedule: null };
}

function formatOpenedDoes(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  t: TFunction,
): WaitDoesItem[] {
  if (kind === 'watch') {
    const watch = item as HarnessWatch;
    return [
      {
        label: t('harness.detail.command'),
        text: formatCommandLine(watch.shell_command, watch.command) || '—',
        mono: true,
      },
      {
        label: t('harness.detail.followUp'),
        text: watch.message || watch.prefix || '—',
        mono: false,
      },
    ];
  }

  const task = item as HarnessTask;
  const isCommand = taskIsCommand(task);
  if (!isCommand) {
    return [
      {
        label: t('harness.detail.message'),
        text: task.message || task.prompt || '—',
        mono: false,
      },
    ];
  }
  const items: WaitDoesItem[] = [
    {
      label: t('harness.detail.command'),
      text: formatCommandLine(task.shell_command, task.command) || '—',
      mono: true,
    },
  ];
  const extraMessage = task.message || task.prompt;
  if (extraMessage) {
    const failurePolicy = taskOnFailure(task);
    const escalates =
      failurePolicy === 'agent' ||
      (failurePolicy === 'auto' &&
        Boolean(task.session_id || task.session_key || task.session_policy === 'create_per_run'));
    items.push({
      label: t(escalates ? 'harness.detail.triagePrompt' : 'harness.detail.message'),
      text: extraMessage,
      mono: false,
    });
  }
  return items;
}

function formatRecentRun(run: HarnessRun, t: TFunction, now: number): WaitRecentRunViewModel {
  const when = formatWaitTime(run.started_at || run.created_at, t, now);
  let statusLabel: string;
  let tone: WaitRecentRunViewModel['tone'];
  if (run.status === 'succeeded') {
    statusLabel = run.exit_code === 0 ? t('waits.open.runOk') : runStatusLabel(run.status, t);
    tone = 'ok';
  } else if (run.status === 'failed') {
    statusLabel = t('waits.open.runFailed');
    tone = 'failed';
  } else if (run.status === 'running' || run.status === 'queued') {
    statusLabel = runStatusLabel(run.status, t);
    tone = 'active';
  } else {
    statusLabel = runStatusLabel(run.status, t);
    tone = 'neutral';
  }
  return {
    id: run.id,
    when,
    statusLabel,
    tone,
    to: `/harness?tab=runs&run=${encodeURIComponent(run.id)}`,
  };
}

function joinLocalizedSentences(sentences: readonly string[]): string {
  if (sentences.length === 0) return '';
  const separator = sentences[0].endsWith('。') ? '' : ' ';
  return sentences.join(separator);
}

function formatOpenedWhy(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  waitGroup: HarnessWaitGroup,
  t: TFunction,
): WaitWhyViewModel | null {
  if (kind === 'task') {
    const task = item as HarnessTask;
    if (task.resume_blocked?.code === 'task_owner_session_unavailable') {
      return {
        summary: t('harness.taskPauseReason.ownerSessionUnavailable'),
        tone: 'error',
        technicalDetails: task.last_error || null,
      };
    }
  }

  if (kind === 'watch') {
    const watch = item as HarnessWatch;
    if (definitionEndedByWaiter(watch)) {
      return {
        summary: t('harness.detail.endedByWaiter'),
        tone: 'neutral',
        technicalDetails: watch.last_error || null,
      };
    }
  }

  // Check missed / canceled before the general failure summary so a missed one-shot
  // or a canceled run never prints 「最近一次运行失败。」.
  if (item.lifecycle_detail === 'missed') {
    return {
      summary: lifecycleLabel('finished', 'missed', t),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }
  if (item.lifecycle_detail === 'canceled') {
    return {
      summary: lifecycleLabel('finished', 'canceled', t),
      tone: 'neutral',
      technicalDetails: item.last_error || null,
    };
  }
  if (kind === 'task' && item.metadata?.last_result_status === 'canceled') {
    return null;
  }

  const summaryKey = definitionFailureSummaryKey(item, Boolean(item.last_error));
  if (summaryKey === 'harness.failure.circuitPaused') {
    return {
      summary: t('harness.failure.circuitPaused'),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }

  if (summaryKey) {
    const sentences: string[] = [t(summaryKey)];
    if ((item.consecutive_failures ?? 0) >= 2) {
      sentences.push(t('waits.open.consecutiveFailures', { count: item.consecutive_failures }));
    }
    if (item.last_exit_code != null && definitionExitCodeTone(item) === 'failure') {
      sentences.push(t('waits.open.lastExitCodeSentence', { code: item.last_exit_code }));
    }
    return {
      summary: joinLocalizedSentences(sentences),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }

  if (waitGroup === 'finished' && item.lifecycle_detail === 'timeout') {
    return {
      summary: lifecycleLabel('finished', 'timeout', t),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }

  return null;
}

function formatAgentValue(
  item: HarnessTask | HarnessWatch,
  agent: VibeAgentBrief | undefined,
  effortMenus: Parameters<typeof displayEffortForMenu>[2] | undefined,
  t: TFunction,
): string {
  if (!item.agent_name && !item.agent_display_name && !isHarnessAgentRemoved(item)) {
    return t('harness.detail.agentInherit');
  }
  const displayName = agentDisplayName(item.agent_name, agent, t('common.removedAssistant'), item);
  const rawBackend = agent?.backend ?? null;
  const backendLabel =
    item.backend_display_name?.trim() && !isConfiguredAssistantId(item.backend_display_name)
      ? item.backend_display_name.trim()
      : agent
        ? isConfiguredAssistantId(agent.backend)
          ? harnessBackendLabel(agent.backend, agent, t('common.removedAssistant'), item)
          : agent.backend
        : null;
  const distinctBackend =
    backendLabel && !(isConfiguredAssistantId(rawBackend) && backendLabel === displayName)
      ? backendLabel
      : null;
  const effort = displayEffortForMenu(agent?.reasoning_effort, agent?.model, effortMenus ?? {});
  return [
    displayName,
    distinctBackend,
    agent?.model,
    effort ? t('harness.detail.effort', { value: effort }) : null,
  ]
    .filter(Boolean)
    .join(' · ');
}

/** To the Agent's settings; a removed one has none, and an inherited default names nobody. */
function agentLink(item: HarnessTask | HarnessWatch, agent: VibeAgentBrief | undefined): string | null {
  if (!item.agent_name || agent?.archived || isHarnessAgentRemoved(item)) return null;
  return `/agents?agent=${encodeURIComponent(item.agent_name)}`;
}

function boundSessionMoreFact(
  item: HarnessTask | HarnessWatch,
  rawOwner: HarnessWaitOwner,
  t: TFunction,
): WaitMoreFact | null {
  if (!item.session_id || item.session_id === rawOwner.session_id) return null;
  const state = harnessSessionState(item, item.session_id);
  if (state === 'none') return null;
  if (state === 'deleted') {
    return {
      label: t('harness.detail.session'),
      value: t('harness.detail.sessionDeleted'),
    };
  }
  const label = item.session_label || item.session_title || item.session_id;
  return {
    label: t('harness.detail.session'),
    value: label,
    linkTo: item.session_openable ? `/chat/${encodeURIComponent(item.session_id)}` : null,
  };
}

function formatOpenedMore(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  rawOwner: HarnessWaitOwner,
  agent: VibeAgentBrief | undefined,
  effortMenus: Parameters<typeof displayEffortForMenu>[2] | undefined,
  t: TFunction,
): WaitMoreFact[] {
  const more: WaitMoreFact[] = [];
  const boundSessionFact = boundSessionMoreFact(item, rawOwner, t);

  if (kind === 'task') {
    const task = item as HarnessTask;
    const isCommand = taskIsCommand(task);
    if (isCommand) {
      more.push({
        label: t('harness.detail.onFailure'),
        value: t(`harness.onFailure.${taskOnFailureLabelKey(task)}`),
      });
    }
    if (boundSessionFact) more.push(boundSessionFact);
    more.push({
      label: t('harness.detail.delivery'),
      value: deliveryLabel(task.post_to, t),
    });
    more.push({
      label: t('harness.detail.sessionPolicy'),
      value: sessionPolicyLabel(task.session_policy, t),
    });
    if (isCommand || task.cwd) {
      more.push({
        label: t('harness.detail.cwd'),
        value: task.cwd || t(commandCwdFallbackKey(task)),
        mono: Boolean(task.cwd),
      });
    }
    more.push({
      label: t('harness.detail.agent'),
      value: formatAgentValue(task, agent, effortMenus, t),
      linkTo: agentLink(task, agent),
    });
    if (isCommand) {
      more.push({
        label: t('harness.detail.timeout'),
        value: formatTimeout(task, t),
      });
    }
    if (task.last_exit_code != null) {
      more.push({
        label: t('harness.detail.lastExitCode'),
        value: String(task.last_exit_code),
        mono: true,
        tone: definitionExitCodeTone(task),
      });
    }
    more.push({
      label: t('waits.open.id'),
      value: task.id,
      mono: true,
    });
    return more;
  }

  const watch = item as HarnessWatch;
  if (boundSessionFact) more.push(boundSessionFact);
  more.push({
    label: t('harness.detail.delivery'),
    value: deliveryLabel(watch.post_to, t),
  });
  more.push({
    label: t('harness.detail.sessionPolicy'),
    value: sessionPolicyLabel(watch.session_policy, t),
  });
  more.push({
    label: t('harness.detail.cwd'),
    value: watch.cwd || '—',
    mono: Boolean(watch.cwd),
  });
  more.push({
    label: t('harness.detail.agent'),
    value: formatAgentValue(watch, agent, effortMenus, t),
    linkTo: agentLink(watch, agent),
  });
  const watchTimeout = watch.timeout_seconds ?? 0;
  const watchLifetime = watch.lifetime_timeout_seconds ?? 0;
  if (watchTimeout > 0 || watchLifetime > 0) {
    const parts: string[] = [];
    if (watchTimeout > 0) {
      parts.push(t('harness.detail.timeoutSeconds', { seconds: watchTimeout }));
    }
    if (watchLifetime > 0) {
      parts.push(formatElapsed(watchLifetime, t));
    }
    more.push({
      label: t('harness.detail.timeout'),
      value: parts.join(' · '),
    });
  }
  const showRuntime =
    watch.process_alive === true ||
    (watch.process_alive === false && waiterExpectedAlive(watch));
  if (showRuntime) {
    const runtimeParts = [
      t(watch.process_alive ? 'harness.row.processAlive' : 'harness.row.processDead'),
      watch.runtime?.pid != null ? `pid ${watch.runtime.pid}` : null,
      watch.runtime?.started_at ? formatLocalDateTime(watch.runtime.started_at) : null,
    ].filter(Boolean);
    more.push({
      label: t('harness.detail.runtime'),
      value: runtimeParts.join(' · '),
      tone: watch.process_alive === false ? 'failure' : 'neutral',
    });
  }
  if (watch.last_exit_code != null) {
    more.push({
      label: t('harness.detail.lastExitCode'),
      value: String(watch.last_exit_code),
      mono: true,
      tone: definitionExitCodeTone(watch),
    });
  }
  const procHealth = definitionProcessingHealth(watch);
  if (procHealth === 'failing' || procHealth === 'degraded' || procHealth === 'unknown') {
    const count =
      procHealth === 'unknown'
        ? 0
        : procHealth === 'failing'
          ? watch.processing_consecutive_failures || 0
          : watch.processing_recent_failures || 0;
    const base = t(`harness.processingHealth.${procHealth}`);
    more.push({
      label: t('harness.detail.eventProcessing'),
      value: count > 1 ? `${base} ${count}` : base,
      tone: procHealth === 'failing' ? 'failure' : 'neutral',
    });
  }
  more.push({
    label: t('waits.open.id'),
    value: watch.id,
    mono: true,
  });
  return more;
}

/** A one-time Task whose single scheduled fire is executing already has `enabled: false` and
 *  `retired_at` set: it is consumed, not paused, so 「继续」 is never offered. */
export function isConsumedOneShot(item: HarnessTask | HarnessWatch, kind: 'task' | 'watch'): boolean {
  if (kind !== 'task' || !item.retired_at || item.next_run_at) return false;
  const task = item as HarnessTask;
  return task.schedule_type === 'at' || (!task.cron && Boolean(task.run_at));
}

export function formatOpenedWait(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  runs: readonly HarnessRun[],
  opts: {
    botsByHandle: ReadonlyMap<string, Bot>;
    botsBySessionId: ReadonlyMap<string, Bot>;
    mainDefaultName: string;
    agent?: VibeAgentBrief;
    effortMenus?: Parameters<typeof displayEffortForMenu>[2];
    t: TFunction;
    now?: number;
    readerTimeZone?: string | null;
  },
): WaitOpenViewModel {
  const {
    botsByHandle,
    botsBySessionId,
    mainDefaultName,
    agent,
    effortMenus,
    t,
    now = Date.now(),
    readerTimeZone,
  } = opts;
  const waitGroup = openedWaitGroup(item, kind);
  const isRunning = item.lifecycle_state === 'running';
  const isConsumedOneShotTask = isConsumedOneShot(item, kind);
  const isSchedulingPaused =
    !isConsumedOneShotTask &&
    (waitGroup === 'paused' ||
      (kind === 'task' && waitGroup !== 'finished' && item.enabled === false) ||
      (waitGroup === 'problem' && item.enabled === false));
  const isPausedForDisplay = !isRunning && isSchedulingPaused;
  const isCommandTask = kind === 'task' && taskIsCommand(item);
  const name = definitionRowTitle(
    item,
    isCommandTask ? taskCommandPreview(item) : waitKindLabel(kind, t),
  );
  const { whenLines, rawSchedule } = formatOpenedWhen(
    item,
    kind,
    waitGroup,
    isPausedForDisplay,
    isRunning,
    t,
    now,
    readerTimeZone,
  );
  const rawOwner = ownerFromDetailItem(item, botsBySessionId);
  // `item.session_openable` and `item.session_label`/`session_title` belong to the
  // execution binding (`item.session_id`), which can differ from the creation owner
  // (`rawOwner.session_id`). Apply them only when both name the same session.
  const ownerMatchesBinding = Boolean(
    rawOwner.session_id && item.session_id && rawOwner.session_id === item.session_id,
  );
  const owner = resolveWaitOwner(rawOwner, {
    botsByHandle,
    mainDefaultName,
    t,
    fallbackTitle: ownerMatchesBinding ? (item.session_label || item.session_title) : null,
    sessionOpenable: ownerMatchesBinding ? item.session_openable : undefined,
  });
  const does = formatOpenedDoes(item, kind, t);
  const recentRuns = runs.slice(0, 5).map((run) => formatRecentRun(run, t, now));
  const why = formatOpenedWhy(item, kind, waitGroup, t);
  // A wait that fired and is currently being worked on cannot be paused meaningfully.
  // A consumed one-shot Task whose scheduled fire is executing also cannot be resumed.
  // A running cron Task whose schedule was paused (`enabled === false`) still shows
  // 「运行中」 while offering 「继续」 and hiding 「现在跑一次」 (409 task_paused).
  const pauseAction: 'pause' | 'resume' | null =
    waitGroup === 'finished' || isConsumedOneShotTask || (kind === 'watch' && isRunning)
      ? null
      : isSchedulingPaused
        ? 'resume'
        : 'pause';
  const resumeBlocked = kind === 'task' && Boolean((item as HarnessTask).resume_blocked);
  // Run now is only on Tasks, and refused by the server (409 task_paused) while disabled.
  // An ended/consumed one-time Task may still be run by hand.
  const canRunNow = kind === 'task' && !isSchedulingPaused;
  const more = formatOpenedMore(item, kind, rawOwner, agent, effortMenus, t);

  return {
    id: item.id,
    kind,
    name,
    kindLabel: waitKindLabel(kind, t),
    waitGroup,
    whenLines,
    rawSchedule,
    owner,
    does,
    recentRuns,
    why,
    pauseAction,
    resumeBlocked,
    canRunNow,
    more,
  };
}
