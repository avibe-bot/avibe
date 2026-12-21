import {
  ASK_TIERS,
  type AskCounts,
  type AskGroup,
  type AskTail,
  type AskTier,
  type EnvelopeRow,
} from './types';

/**
 * Classify an open envelope row into its display tier:
 * - `answered_at` set -> `answered` (你回过)
 * - `expects === 'read'` -> `read` (看一眼)
 * - `when === 'blocked'` (and `expects === 'reply'`, not answered) -> `blocked` (停着等)
 * - `when === 'today'` -> `today` (今天)
 * - otherwise -> `whenever` (不急)
 */
export function tierOfAsk(
  row: Pick<EnvelopeRow, 'expects' | 'when' | 'answered_at'>,
): AskTier {
  if (row.answered_at) return 'answered';
  if (row.expects === 'read') return 'read';
  if (row.when === 'blocked') return 'blocked';
  if (row.when === 'today') return 'today';
  return 'whenever';
}

/**
 * Filter envelope rows by lane:
 * - `botHandle === undefined`: all rows (unscoped).
 * - `botHandle === null`: rows in no Bot's lane (`(row.lane_bot_handle ?? row.bot_handle) === null`).
 * - `botHandle` string: rows in that Bot's lane (`(row.lane_bot_handle ?? row.bot_handle) === botHandle`).
 */
export function filterAsksByBot(
  rows: readonly EnvelopeRow[],
  botHandle?: string | null,
): EnvelopeRow[] {
  if (botHandle === undefined) return [...rows];
  return rows.filter(
    (row) => (row.lane_bot_handle ?? row.bot_handle) === botHandle,
  );
}

function timestampMs(iso: string): number {
  const ms = Date.parse(iso);
  return Number.isNaN(ms) ? -Infinity : ms;
}

/** Order rows newest-first by `created_at`, with a deterministic tie-break on `message_id`. */
export function compareAsksNewestFirst(a: EnvelopeRow, b: EnvelopeRow): number {
  const diff = timestampMs(b.created_at) - timestampMs(a.created_at);
  if (diff !== 0) return diff;
  if (a.created_at !== b.created_at) {
    return a.created_at < b.created_at ? 1 : -1;
  }
  if (a.message_id === b.message_id) return 0;
  return a.message_id < b.message_id ? 1 : -1;
}

/**
 * Group open envelope rows into the five 找你 tiers in priority order, sorted newest-first
 * inside each group. Empty groups are omitted.
 *
 * `heldTiers` optionally pins a just-tapped row in its original tier for the brief in-place
 * confirmation hold (~1 s) before it moves down to `answered`.
 */
export function groupAsks(
  rows: readonly EnvelopeRow[],
  _now: number = Date.now(),
  heldTiers?: ReadonlyMap<string, AskTier>,
): AskGroup[] {
  const buckets = new Map<AskTier, EnvelopeRow[]>();
  for (const tier of ASK_TIERS) buckets.set(tier, []);

  for (const row of rows) {
    const tier = heldTiers?.get(row.message_id) ?? tierOfAsk(row);
    buckets.get(tier)!.push(row);
  }

  const groups: AskGroup[] = [];
  for (const tier of ASK_TIERS) {
    const bucket = buckets.get(tier)!;
    if (bucket.length === 0) continue;
    bucket.sort(compareAsksNewestFirst);
    groups.push({ tier, rows: bucket });
  }
  return groups;
}

/** Format a count made from the ask list, appending `+` while the read was truncated. */
export function formatAskCount(count: number, truncated = false): string {
  return truncated ? `${count}+` : String(count);
}

/**
 * Count open asks for summary badges and tails.
 * Only rows that still want a reply (`expects === 'reply'` and not answered) count in `reply`
 * (used by 「N 件找你」 / 「还有 N 件」); `read` and `answered` are counted separately.
 */
export function askCounts(rows: readonly EnvelopeRow[], truncated = false): AskCounts {
  let blocked = 0;
  let today = 0;
  let whenever = 0;
  let read = 0;
  let answered = 0;

  for (const row of rows) {
    const tier = tierOfAsk(row);
    if (tier === 'blocked') blocked += 1;
    else if (tier === 'today') today += 1;
    else if (tier === 'whenever') whenever += 1;
    else if (tier === 'read') read += 1;
    else answered += 1;
  }

  return {
    reply: blocked + today + whenever,
    blocked,
    today,
    whenever,
    read,
    answered,
    total: rows.length,
    truncated: Boolean(truncated),
  };
}

/**
 * Pick the summary tail line beyond `shown` already-rendered reply lines:
 * - if `counts.reply - shown > 0` -> `reply` (`还有 N 件` / `N 件找你`)
 * - else if any `read` rows exist -> `read` (`N 条看一眼`)
 * - else if any `answered` rows exist -> `answered` (`你回过 N 件`)
 * - else -> `null` (nothing listed)
 */
export function askTail(
  input: readonly EnvelopeRow[] | AskCounts,
  shown = 0,
  truncated?: boolean,
): AskTail {
  const counts = 'reply' in input ? input : askCounts(input, truncated ?? false);
  const isTruncated = truncated ?? counts.truncated;
  const rest = counts.reply - shown;
  if (rest > 0) return { kind: 'reply', count: rest, truncated: isTruncated };
  if (counts.read > 0) return { kind: 'read', count: counts.read, truncated: isTruncated };
  if (counts.answered > 0) return { kind: 'answered', count: counts.answered, truncated: isTruncated };
  return null;
}

/** Flat list of asks ordered by tier priority (`ASK_TIERS`), then newest-first within each tier. */
export function listed(
  rows: readonly EnvelopeRow[],
  botHandle?: string | null,
): EnvelopeRow[] {
  const scoped = filterAsksByBot(rows, botHandle);
  return [...scoped].sort((a, b) => {
    const tierDiff = ASK_TIERS.indexOf(tierOfAsk(a)) - ASK_TIERS.indexOf(tierOfAsk(b));
    return tierDiff !== 0 ? tierDiff : compareAsksNewestFirst(a, b);
  });
}

/** Asks that still want a reply (`expects === 'reply'` and not answered). */
export function open(rows: readonly EnvelopeRow[]): EnvelopeRow[] {
  return rows.filter((row) => row.expects === 'reply' && !row.answered_at);
}

/** Aliases aligned with `ui/design/kit/board/asks.ts`. */
export const tierOf = tierOfAsk;
export const tail = askTail;

/** In-app route to the Agent's message in its chat (`ChatPage` reads `?msg=<id>`). */
export function askMessagePath(row: Pick<EnvelopeRow, 'session_id' | 'message_id'>): string {
  return `/chat/${encodeURIComponent(row.session_id)}?msg=${encodeURIComponent(row.message_id)}`;
}

/**
 * Build the "who raised it" label for a row:
 * - In a single-lane list (`scopedBotHandle` is a Bot handle or `null` for 其他会话): omit any
 *   Bot name prefix and show `session_title` when raised by a non-Bot Session (`row.bot_handle` is null).
 * - In an all-Bots list (`scopedBotHandle === undefined`): lead with the Bot's display name,
 *   followed by ` › <session_title>` when raised by a dispatched Session.
 */
export function formatAskAuthor(
  row: Pick<EnvelopeRow, 'lane_bot_handle' | 'bot_handle' | 'session_title'>,
  options: {
    scopedBotHandle?: string | null;
    botNameFor?: (handle: string | null) => string | null;
  } = {},
): string | null {
  const isBotOwnSession = Boolean(row.bot_handle);
  const raisedBy = !isBotOwnSession && row.session_title?.trim() ? row.session_title.trim() : null;
  if (options.scopedBotHandle !== undefined) {
    return raisedBy;
  }
  const handle = row.lane_bot_handle ?? row.bot_handle;
  const botName = options.botNameFor ? options.botNameFor(handle) : handle;
  const parts = [botName?.trim() || null, raisedBy].filter((part): part is string => Boolean(part));
  return parts.length > 0 ? parts.join(' › ') : null;
}
