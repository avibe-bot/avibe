import type { MailCheckCard, WorkbenchMessage } from '@/context/ApiContext';
import { transcriptOrderTimeMs } from '@/lib/transcriptOrder';

export const MAIL_CHECK_BLOCK_RETENTION_MS = 14 * 24 * 60 * 60 * 1000;

export function isMailCheckBlockRetentionExpired(answeredAt: string | null, nowMs: number = Date.now()): boolean {
  if (!answeredAt) return false;
  const answeredMs = Date.parse(answeredAt);
  if (Number.isNaN(answeredMs)) return false;
  return nowMs - answeredMs >= MAIL_CHECK_BLOCK_RETENTION_MS;
}

export interface MailCheckPlacement {
  /** Cards placed at the start of the loaded window (before the first message, when !hasOlder). */
  beforeFirst: MailCheckCard[];
  /** Cards placed immediately after a specific message id in the loaded window. */
  afterMessageId: Map<string, MailCheckCard[]>;
  /** Cards placed at the end of the transcript (empty chat, or placed_at >= last message). */
  atEnd: MailCheckCard[];
  /** Open cards whose placed_at predates the loaded window while older messages remain unloaded. */
  aboveWindowOpen: MailCheckCard[];
}

const EMPTY_AFTER = new Map<string, MailCheckCard[]>();
const EMPTY_LIST: MailCheckCard[] = [];
const EMPTY_PLACEMENT: MailCheckPlacement = {
  beforeFirst: EMPTY_LIST,
  afterMessageId: EMPTY_AFTER,
  atEnd: EMPTY_LIST,
  aboveWindowOpen: EMPTY_LIST,
};

function sortByPlacedAtAsc(checks: readonly MailCheckCard[]): MailCheckCard[] {
  return [...checks].sort((a, b) => {
    const ta = Date.parse(a.placed_at);
    const tb = Date.parse(b.placed_at);
    if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) return ta - tb;
    if (a.placed_at !== b.placed_at) return a.placed_at.localeCompare(b.placed_at);
    return a.instance_id.localeCompare(b.instance_id);
  });
}

/**
 * Place a Bot chat's mail correspondent check cards at their `placed_at` timestamps.
 * Cards stay at their recorded place as messages arrive; an open card older than the
 * currently loaded window is tracked in `aboveWindowOpen` so the composer bar still
 * surfaces it.
 */
export function placeMailChecks(
  messages: readonly WorkbenchMessage[],
  checks: readonly MailCheckCard[],
  options?: { hasOlder?: boolean },
): MailCheckPlacement {
  if (checks.length === 0) return EMPTY_PLACEMENT;
  const ordered = sortByPlacedAtAsc(checks);
  if (messages.length === 0) {
    return {
      beforeFirst: EMPTY_LIST,
      afterMessageId: EMPTY_AFTER,
      atEnd: ordered,
      aboveWindowOpen: EMPTY_LIST,
    };
  }

  const hasOlder = options?.hasOlder === true;
  const times = messages.map((message) => transcriptOrderTimeMs(message));
  const firstTime = times.find((t) => !Number.isNaN(t)) ?? Number.NaN;
  const lastTime = [...times].reverse().find((t) => !Number.isNaN(t)) ?? Number.NaN;

  const beforeFirst: MailCheckCard[] = [];
  const afterMessageId = new Map<string, MailCheckCard[]>();
  const atEnd: MailCheckCard[] = [];
  const aboveWindowOpen: MailCheckCard[] = [];

  for (const check of ordered) {
    const placedMs = Date.parse(check.placed_at);
    if (Number.isNaN(placedMs) || Number.isNaN(lastTime) || placedMs >= lastTime) {
      atEnd.push(check);
      continue;
    }
    if (!Number.isNaN(firstTime) && placedMs < firstTime) {
      if (!hasOlder) {
        beforeFirst.push(check);
      } else if (check.state === 'open') {
        aboveWindowOpen.push(check);
      }
      continue;
    }
    let anchorId: string | null = null;
    for (let i = 0; i < messages.length; i += 1) {
      const t = times[i];
      if (!Number.isNaN(t) && t <= placedMs) {
        anchorId = messages[i].id;
      }
    }
    if (anchorId === null) {
      beforeFirst.push(check);
    } else {
      const bucket = afterMessageId.get(anchorId);
      if (bucket) bucket.push(check);
      else afterMessageId.set(anchorId, [check]);
    }
  }

  return { beforeFirst, afterMessageId, atEnd, aboveWindowOpen };
}
