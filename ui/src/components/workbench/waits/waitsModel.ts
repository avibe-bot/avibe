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
  humanizeGap,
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

function formatSchedule(task: HarnessTask, t: TFunction): string {
  if (task.cron) return humanizeCron(task.cron, t);
  if (task.run_at) {
    if (task.next_run_at) return humanizeTime(task.next_run_at, t);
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

export const WAIT_GROUPS: readonly HarnessWaitGroup[] = [
  'waiting',
  'problem',
  'paused',
  'finished',
] as const;

export const DEFAULT_WAIT_GROUP: HarnessWaitGroup = 'waiting';

const VALID_WAIT_GROUPS = new Set<string>(WAIT_GROUPS);

export type WaitKey = {
  kind: 'task' | 'watch';
  id: string;
};

export function waitSelectionKey(kind: 'task' | 'watch', id: string): string {
  return `${kind}:${id}`;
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
  if (failures >= 2) return t('harness.health.failing');
  if (failures === 1) return t('waits.row.lastRunFailed');
  if (row.kind === 'watch' && row.runtime?.running === false) {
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
    const prefix = problemPrefix(row, t);
    if (row.lifecycle_state === 'paused') {
      return prefix;
    }
    if (row.kind === 'task' && row.next_run_at) {
      return `${prefix} · ${t('harness.row.nextAt', { when: humanizeTime(row.next_run_at, t, now) })}`;
    }
    if (row.kind === 'watch') {
      if (row.runtime?.running === false && prefix !== t('harness.row.processDead')) {
        return `${prefix} · ${t('harness.row.processDead')}`;
      }
      if (row.waiting_since) {
        const gap = humanizeGap(row.waiting_since, now, t);
        if (gap) return `${prefix} · ${t('harness.row.waitingFor', { duration: gap })}`;
      }
    }
    return prefix;
  }

  if (group === 'paused' || row.lifecycle_state === 'paused') {
    return t('harness.lifecycle.paused');
  }

  if (group === 'finished' || row.lifecycle_state === 'finished') {
    return row.finished_at
      ? humanizeTime(row.finished_at, t, now)
      : t('harness.lifecycle.finished');
  }

  if (row.kind === 'task') {
    if (row.lifecycle_state === 'running') {
      return t('harness.lifecycle.running');
    }
    if (row.next_run_at) {
      return humanizeTime(row.next_run_at, t, now);
    }
    if (row.waiting_since) {
      const gap = humanizeGap(row.waiting_since, now, t);
      if (gap) return t('harness.row.waitingFor', { duration: gap });
    }
    return t('harness.lifecycle.waiting');
  }

  // Watch waiting
  if (row.runtime?.running === false) {
    return t('harness.row.processDead');
  }
  if (row.waiting_since) {
    const gap = humanizeGap(row.waiting_since, now, t);
    if (gap) return t('harness.row.waitingFor', { duration: gap });
  }
  return t('harness.lifecycle.waiting');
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
  t: TFunction,
  now: number,
): { whenLines: string[]; rawSchedule: string | null } {
  if (kind === 'task') {
    const task = item as HarnessTask;
    const scheduleLine = formatSchedule(task, t);
    const secondParts: string[] = [];
    if (waitGroup === 'finished') {
      secondParts.push(t('harness.lifecycle.finished'));
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: humanizeTime(task.last_run_at, t, now) }));
      }
    } else if (isPaused) {
      secondParts.push(t('harness.lifecycle.paused'));
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: humanizeTime(task.last_run_at, t, now) }));
      }
    } else {
      if (task.next_run_at) {
        secondParts.push(t('harness.row.nextAt', { when: humanizeTime(task.next_run_at, t, now) }));
      }
      if (task.last_run_at) {
        secondParts.push(t('harness.row.lastRun', { when: humanizeTime(task.last_run_at, t, now) }));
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
  if (waitGroup === 'finished') {
    const finishedAt = watch.retired_at || watch.lifecycle_finished_at || watch.last_finished_at;
    const parts = [
      t('harness.lifecycle.finished'),
      finishedAt ? humanizeTime(finishedAt, t, now) : null,
    ].filter(Boolean);
    whenLines.push(parts.join(' · '));
  } else if (isPaused) {
    whenLines.push(t('harness.lifecycle.paused'));
  } else if (watch.waiting_since) {
    const gap = humanizeGap(watch.waiting_since, now, t);
    const parts = [
      `${t('harness.detail.waitingSince')} ${humanizeTime(watch.waiting_since, t, now)}`,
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
    const items: WaitDoesItem[] = [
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
    return items;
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
  const when = humanizeTime(run.started_at || run.created_at, t, now);
  let statusLabel: string;
  let tone: WaitRecentRunViewModel['tone'];
  if (run.status === 'succeeded') {
    statusLabel = t('waits.open.runOk');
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

  const summaryKey = definitionFailureSummaryKey(item, Boolean(item.last_error));
  if (summaryKey === 'harness.failure.circuitPaused') {
    return {
      summary: t('harness.failure.circuitPaused'),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }

  if (summaryKey || item.last_error) {
    const sentences: string[] = [];
    if (summaryKey) sentences.push(t(summaryKey));
    if ((item.consecutive_failures ?? 0) >= 2) {
      sentences.push(t('waits.open.consecutiveFailures', { count: item.consecutive_failures }));
    }
    if (item.last_exit_code != null && definitionExitCodeTone(item) === 'failure') {
      sentences.push(t('waits.open.lastExitCodeSentence', { code: item.last_exit_code }));
    }
    return {
      summary: sentences.join(' ') || t('harness.failure.generic'),
      tone: 'error',
      technicalDetails: item.last_error || null,
    };
  }

  if (waitGroup === 'finished' && item.lifecycle_detail === 'missed') {
    return {
      summary: lifecycleLabel('finished', 'missed', t),
      tone: 'error',
      technicalDetails: null,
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

function formatOpenedMore(
  item: HarnessTask | HarnessWatch,
  kind: 'task' | 'watch',
  agent: VibeAgentBrief | undefined,
  effortMenus: Parameters<typeof displayEffortForMenu>[2] | undefined,
  t: TFunction,
): WaitMoreFact[] {
  const more: WaitMoreFact[] = [];

  if (kind === 'task') {
    const task = item as HarnessTask;
    const isCommand = taskIsCommand(task);
    if (isCommand) {
      more.push({
        label: t('harness.detail.onFailure'),
        value: t(`harness.onFailure.${taskOnFailureLabelKey(task)}`),
      });
    }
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
  } = opts;
  const waitGroup = openedWaitGroup(item, kind);
  const isPaused = waitGroup === 'paused' || (waitGroup === 'problem' && item.enabled === false);
  const isCommandTask = kind === 'task' && taskIsCommand(item);
  const name = definitionRowTitle(
    item,
    isCommandTask ? taskCommandPreview(item) : waitKindLabel(kind, t),
  );
  const { whenLines, rawSchedule } = formatOpenedWhen(item, kind, waitGroup, isPaused, t, now);
  const rawOwner = ownerFromDetailItem(item, botsBySessionId);
  const owner = resolveWaitOwner(rawOwner, {
    botsByHandle,
    mainDefaultName,
    t,
    fallbackTitle: item.session_label || item.session_title,
    sessionOpenable: item.session_openable,
  });
  const does = formatOpenedDoes(item, kind, t);
  const recentRuns = runs.slice(0, 5).map((run) => formatRecentRun(run, t, now));
  const why = formatOpenedWhy(item, kind, waitGroup, t);
  const pauseAction: 'pause' | 'resume' | null =
    waitGroup === 'finished' ? null : isPaused ? 'resume' : 'pause';
  const resumeBlocked = kind === 'task' && Boolean((item as HarnessTask).resume_blocked);
  // Run now is only on Tasks, and refused by the server (409 task_paused) while paused.
  // An ended one-time Task may still be run by hand.
  const canRunNow = kind === 'task' && !isPaused;
  const more = formatOpenedMore(item, kind, agent, effortMenus, t);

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
