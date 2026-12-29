// Folds runs of consecutive status/failure notices in a chat transcript so only
// the newest notice shows by default and earlier ones open upward above it.
//
// A run is two or more consecutive foldable notice rows with no visible row
// between them (no user message, Agent reply, visible Harness row, or Agent
// Activity chip). Conversation-reset dividers and mobile health-request cards
// carry `row.kind === 'notify'` for message-type routing, but render as their
// own surfaces rather than status pills, so they stay out of runs.
import type { WorkbenchMessage } from '../context/ApiContext';
import { isBotProfileChangedNotice, isContextReturnedNotice, isConversationResetNotice, isTopicLifecycleNotice } from './chatMessageTypes';
import { chatRowKind } from './chatRowKind';
import { isUnshownInput } from './chatTrigger';
import type { TranscriptItem } from './harnessGroups';
import { readHealthRequest } from './healthRequests';

type Message = Pick<WorkbenchMessage, 'id' | 'type' | 'author' | 'source' | 'content' | 'metadata'>
  & Partial<Pick<WorkbenchMessage, 'author_name'>>;

export type GroupedTranscriptItem<M extends Message = WorkbenchMessage> =
  | TranscriptItem<M>
  | { kind: 'noticeGroup'; members: { message: M; index: number }[] };

/**
 * Whether a transcript row renders as a status/failure notice pill that can
 * participate in a consecutive notice run.
 *
 * Excludes conversation-reset and restore dividers (`metadata.event`)
 * and mobile health-request cards (`author === 'harness'` with a valid
 * `metadata.mobile_request`), both of which map to `row.kind === 'notify'` in
 * `chatRowKind` but draw dedicated non-notice UI.
 */
export function isFoldableNoticeRow(message: Message): boolean {
  if (chatRowKind(message).kind !== 'notify') return false;
  if (isConversationResetNotice(message) || isContextReturnedNotice(message)) return false;
  if (isBotProfileChangedNotice(message) || isTopicLifecycleNotice(message)) return false;
  if (message.author === 'harness' && readHealthRequest(message.metadata?.mobile_request)) {
    return false;
  }
  return true;
}

export interface GroupNoticeRunsOptions {
  /** Disable folding for notice-feed sessions such as Workspace Notices (`visibility: 'system'`). */
  enabled?: boolean;
  /** True when a visible Agent Activity chip renders directly above this message. */
  hasBeforeActivity?: (messageId: string) => boolean;
  /** True when a visible Agent Activity chip renders directly below this message. */
  hasAfterActivity?: (messageId: string) => boolean;
}

/**
 * Fold runs of 2+ consecutive foldable notices in a visible transcript item list.
 *
 * Runs operate on the post-Harness-filtering items so hidden Harness rows do not
 * break a run while visible Harness rows (lone or grouped) do. A visible Activity
 * chip anchored after notice A or before notice B sits between A and B and breaks
 * the run there.
 */
export function groupNoticeRuns<M extends Message>(
  items: readonly TranscriptItem<M>[],
  options: GroupNoticeRunsOptions = {},
): GroupedTranscriptItem<M>[] {
  const { enabled = true, hasBeforeActivity, hasAfterActivity } = options;
  if (!enabled) return [...items];

  const out: GroupedTranscriptItem<M>[] = [];
  let run: { message: M; index: number }[] = [];

  const flush = () => {
    if (run.length >= 2) {
      out.push({ kind: 'noticeGroup', members: run });
    } else {
      for (const member of run) out.push({ kind: 'message', ...member });
    }
    run = [];
  };

  for (const item of items) {
    if (
      item.kind === 'message'
      && isUnshownInput(item.message)
      && !hasBeforeActivity?.(item.message.id)
      && !hasAfterActivity?.(item.message.id)
    ) {
      // A Retry press's input with no Activity chip draws nothing: it neither
      // breaks a run nor needs a place of its own.
      continue;
    }
    if (item.kind !== 'message' || !isFoldableNoticeRow(item.message)) {
      flush();
      out.push(item);
      continue;
    }

    if (run.length > 0 && hasBeforeActivity?.(item.message.id)) {
      flush();
    }
    run.push({ message: item.message, index: item.index });
    if (hasAfterActivity?.(item.message.id)) {
      flush();
    }
  }

  flush();
  return out;
}

/**
 * React keys for notice runs that survive growth at either end (a new notice
 * joining live at the bottom, or an older page loading above), so the fold bar
 * keeps its element and scroll anchor across updates.
 */
export function stableNoticeGroupKeys<M extends Message>(
  items: readonly GroupedTranscriptItem<M>[],
  previous: ReadonlyMap<string, string>,
): Map<string, string> {
  const next = new Map<string, string>();
  const used = new Set<string>();
  for (const item of items) {
    if (item.kind !== 'noticeGroup') continue;
    const inherited = item.members
      .map(({ message }) => previous.get(message.id))
      .find((key): key is string => key !== undefined && !used.has(key));
    let key = inherited ?? `notice-group:${item.members[0].message.id}`;
    while (used.has(key)) key = `${key}+`;
    used.add(key);
    for (const { message } of item.members) next.set(message.id, key);
  }
  return next;
}

/**
 * Return `messageId` when it belongs to the folded earlier portion of a notice
 * run (i.e. any member except the always-visible newest notice), or `null`
 * otherwise. Used to auto-open the containing run for Chat Find and deep links.
 */
export function findFoldedNoticeId<M extends Message>(
  items: readonly GroupedTranscriptItem<M>[],
  messageId: string | null | undefined,
): string | null {
  if (!messageId) return null;
  for (const item of items) {
    if (item.kind !== 'noticeGroup') continue;
    for (let i = 0; i < item.members.length - 1; i += 1) {
      if (item.members[i].message.id === messageId) return messageId;
    }
  }
  return null;
}
