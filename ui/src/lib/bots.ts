// Bots (docs/plans/bots.md): an enabled Vibey Agent plus one permanent Session.
// The Web contract is `GET /api/bots`; this module holds the pure parts every
// surface shares — the payload shapes, the Session-id namespace, and the
// default avatar a Bot shows before one is chosen.

import { parseContactLabels, type ContactLabels } from './contactLabels';

/** What `GET /api/bots` says a Bot looks like. `null` means no avatar chosen. */
export type BotAvatar =
  | { kind: 'mascot' }
  | { kind: 'emoji'; emoji: string; hue: number }
  | { kind: 'image'; url: string };

/** Monotonic sequence shared by `GET /api/bots` and `GET /api/bots/<handle>/card` reads
 *  so a view can always pick activity fields from the newer request, even within one ms. */
let botActivityReadSeq = 0;
export function nextBotActivityReadOrder(): number {
  botActivityReadSeq += 1;
  return botActivityReadSeq;
}

/** Error details for a Bot's latest finished turn (`GET /api/bots`, `GET /api/bots/<handle>/card`). */
export type BotTurnError = {
  text?: string | null;
  code?: string | null;
  at: string | null;
};

/** Bound IM room counts for a Bot (`GET /api/bots`, `GET /api/bots/<handle>/card`). */
export type BotRooms = {
  groups: number;
  direct: number;
};

export type Bot = {
  /** Lowercase ASCII, frozen once the Bot exists (D2). */
  handle: string;
  /** Any language. Empty means the main Bot's localized default name. */
  display_name: string;
  avatar: BotAvatar | null;
  /** The Agent's description (D1). */
  role: string;
  agent_name: string;
  /** Always `ses_<handle>`. */
  session_id: string;
  /** The main Bot: always first, never removed. */
  builtin: boolean;
  /** "Hide details" in the Bot's conversation (`conversationDetails`); on unless turned off. */
  hide_details: boolean;
  /** The voice it speaks with (`BOT_VOICES`), the default until one is chosen; for who manages Bots, and
   *  absent from a server older than the voices. */
  voice?: string;
  /** The user's own labels on it, for who manages Bots. Absent where it has none. */
  labels?: ContactLabels;
  /** Optional initial Session `agent_status` included on non-owner roster rows; live events
   *  remain authoritative after load. */
  agent_status?: 'idle' | 'running' | 'failed';
  /** Present when this partner was promoted from an ordinary chat; `project_name` is null if
   *  the chat had no Project or its former Project was archived/deleted. */
  from_chat?: { title: string | null; project_name: string | null } | null;
  /** When it was added (ISO); owner rows only. */
  created_at?: string | null;
  /** When the user last wrote to it (ISO); owner rows only. */
  last_user_message_at?: string;
  /** The partner's own status line (out of its closing slip). Absent means not known (never "none"). */
  line?: string | null;
  /** ISO timestamp when `line` was set. Absent means not known. */
  line_set_at?: string | null;
  /** What it has in hand, the newest words first. `line` then holds only their names. Absent when not permitted or not known. */
  matters?: BotMatter[];
  /** Whether the partner's latest finished turn failed. Absent means not known. */
  last_turn_failed?: boolean;
  /** Error summary for the latest failed turn, or `null` when none. Absent means not known. */
  last_turn_error?: BotTurnError | null;
  /** Bound IM rooms (`groups` and `direct`). Absent means not known. */
  rooms?: BotRooms | null;
};

/** The places for custom Bots, as `GET /api/bots` sends them beside the list
 *  (docs/plans/bots.md D12): `count` current custom Bots of at most `max`. The
 *  server owns what counts (`core.bots.counts_toward_limit`); the main Bot and
 *  the system Bots do not. An install from before the limit can be over it. */
export type BotLimit = { count: number; max: number };

/** Closed diagnostic codes `GET /api/bots` attaches for an owner when the main
 *  Bot cannot be opened (same codes `GET /api/sessions/main` returns with 409). */
export const MAIN_BOT_UNAVAILABLE_CODES = [
  'builtin_agent_unavailable',
  'main_session_archived',
  'main_session_invalid',
] as const;

export type MainBotUnavailableCode = (typeof MAIN_BOT_UNAVAILABLE_CODES)[number];

export function parseMainBotUnavailable(value: unknown): MainBotUnavailableCode | null {
  return typeof value === 'string' && (MAIN_BOT_UNAVAILABLE_CODES as readonly string[]).includes(value)
    ? (value as MainBotUnavailableCode)
    : null;
}

/** Whether adding a Bot waits until one is removed. Unknown limits never block:
 *  the server still refuses, and the add dialog then says why. */
export function botLimitReached(limit: BotLimit | null | undefined): boolean {
  return limit != null && limit.count >= limit.max;
}

export function parseBotLimit(value: unknown): BotLimit | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (typeof raw.count !== 'number' || typeof raw.max !== 'number') return null;
  return { count: raw.count, max: raw.max };
}

/** The Bot an Agent is, as Agent lists carry it. */
export type AgentBotSummary = {
  handle: string;
  display_name: string;
  builtin: boolean;
};

/** An emoji avatar as the API accepts it (`PATCH`/`POST` `avatar`). */
export type BotEmojiAvatarInput = { emoji: string; hue: number };

/** What stops when a Bot is removed: `waits` pause and can go on later, `stoppedCommands` end. */
export type BotRemovalCounts = { waits: number; stoppedCommands: number; groups: number; direct: number; topics: number };

/** Generated Session ids are `ses` plus characters without `_`, so `ses_` is the
 *  Bots' namespace alone (D2). Whether a Bot still owns the id is the list's call. */
export const BOT_SESSION_ID_PREFIX = 'ses_';
export const MAIN_BOT_SESSION_ID = 'ses_main';
/** The main Bot's handle (D9): its Agent is the built-in Bot with this handle. */
export const MAIN_BOT_HANDLE = 'main';

const keptSessionToHandle = new Map<string, string>();
const handleToKeptSession = new Map<string, string>();

/** Sync the live partner roster's kept Session ids (`from-chat` partners) so non-hook helpers
 *  such as localStore, archive guards, and design frames recognize them alongside `ses_<handle>`. */
export function notePartnerSessions(bots: readonly Bot[]): void {
  keptSessionToHandle.clear();
  handleToKeptSession.clear();
  for (const each of bots) {
    if (each.session_id && each.session_id !== `${BOT_SESSION_ID_PREFIX}${each.handle}`) {
      keptSessionToHandle.set(each.session_id, each.handle);
      handleToKeptSession.set(each.handle, each.session_id);
    }
  }
}

export function isBotSessionId(sessionId: string | null | undefined): boolean {
  return typeof sessionId === 'string' && (sessionId.startsWith(BOT_SESSION_ID_PREFIX) || keptSessionToHandle.has(sessionId));
}

export function botHandleForSessionId(sessionId: string | null | undefined): string | null {
  if (typeof sessionId !== 'string' || !sessionId) return null;
  const kept = keptSessionToHandle.get(sessionId);
  if (kept) return kept;
  return sessionId.startsWith(BOT_SESSION_ID_PREFIX) ? sessionId.slice(BOT_SESSION_ID_PREFIX.length) || null : null;
}

export function botSessionIdForHandle(handle: string | null | undefined): string {
  const clean = typeof handle === 'string' ? handle.trim() : '';
  if (!clean) return '';
  return handleToKeptSession.get(clean) ?? `${BOT_SESSION_ID_PREFIX}${clean}`;
}

/** Whether an Agent can be set as a Bot from the Web (D1, D5): an enabled Vibey
 *  Agent that is not archived and not a Bot already. Built-in Agents are left
 *  out: the default `vibey` Agent stays an ordinary worker (D9), and the main
 *  Bot's Agent is one already. */
export function eligibleForBot(agent: {
  backend: string;
  enabled: boolean;
  archived?: boolean;
  source?: string;
  bot?: AgentBotSummary | null;
}): boolean {
  return agent.backend === 'vibey' && agent.enabled && !agent.archived && !agent.bot && agent.source !== 'builtin';
}

/** The Agents of the Bots as the live list knows them, or `null` until the server
 *  has returned the Owner's full list (a failed read is not "no Bots", and a
 *  non-Owner's readable roster omits `agent_name`): Agent rows are a snapshot,
 *  and a Bot added or removed since they were read moves its Agent at once. */
export function liveBotAgentNames(live: {
  bots: readonly Pick<Bot, 'agent_name'>[];
  listed: boolean;
  canManage?: boolean;
}): Set<string> | null {
  if (!live.listed || live.canManage === false) return null;
  const names = live.bots.map((bot) => bot.agent_name).filter(Boolean);
  if (live.bots.length > 0 && names.length === 0) return null;
  return new Set(names);
}

/** Whether a picker offers an Agent (docs/plans/bots.md D1): enabled, not archived,
 *  and not a Bot's Agent, the main Bot's included. A Bot's Agent is internal to its
 *  Bot, so users pick the Bot, never its Agent; a removed Bot's Agent is an ordinary
 *  Agent again. `botAgents` is the live list's answer (`liveBotAgentNames`), else
 *  the row's own `bot` field decides. Mirrors `core.vibe_agents.is_selectable_agent`,
 *  whose server guards refuse moving a Session, Project, or IM scope onto a Bot's Agent. */
export function isSelectableAgent(
  agent: { name: string; enabled: boolean; archived?: boolean; bot?: AgentBotSummary | null },
  botAgents?: ReadonlySet<string> | null,
): boolean {
  if (!agent.enabled || agent.archived) return false;
  return botAgents ? !botAgents.has(agent.name) : !agent.bot;
}

/** The name a Bot goes by: its display name, the localized default for the main
 *  Bot, else its handle. */
export function botDisplayName(bot: Pick<Bot, 'display_name' | 'builtin' | 'handle'>, mainDefault: string): string {
  return bot.display_name.trim() || (bot.builtin ? mainDefault : bot.handle);
}

/** Resolve the user-facing title for any Session, matching the chat header:
 *  a Bot's permanent conversation shows its Bot display name, an ordinary
 *  Session shows its trimmed title, and `fallback` applies only when neither
 *  is present. */
export function resolveSessionDisplayTitle(opts: {
  sessionId: string | null | undefined;
  title?: string | null;
  botForSession: (sessionId: string | null | undefined) => Bot | undefined;
  botDisplayName: (bot: Bot) => string;
  fallback: string;
}): string {
  const bot = opts.botForSession(opts.sessionId);
  if (bot) {
    const name = opts.botDisplayName(bot).trim();
    if (name) return name;
  }
  const trimmed = opts.title?.trim();
  return trimmed || opts.fallback;
}

/** What a Bot's conversation shows besides the conversation itself (owner decision
 *  2026-11-02). With "Hide details" on, the default, it reads like talking to a
 *  person: no execution process (Activity chips and cards, the running card
 *  included), no Harness messages (queued ones included), and no background-task
 *  banner; the Bot's own messages, the user's queued ones, and the thinking bubble
 *  while it works always show. With it off,
 *  Harness messages and the banner show, and the execution process follows the
 *  Settings switch "Show Agent Activity" as in any Session. */
export function conversationDetails(hideDetails: boolean, showAgentActivity: boolean): {
  executionProcess: boolean;
  harnessMessages: boolean;
  backgroundTasks: boolean;
} {
  return {
    executionProcess: !hideDetails && showAgentActivity,
    harnessMessages: !hideDetails,
    backgroundTasks: !hideDetails,
  };
}

/** What a Bot is for: its Agent's description (D1). The main Bot's is a built-in
 *  English line, so it reads as `mainRole`, the reader's-language copy. */
export function botRole(bot: Pick<Bot, 'role' | 'builtin'>, mainRole: string): string {
  return bot.builtin ? mainRole : bot.role;
}

export function botSessionPath(bot: Pick<Bot, 'session_id'>): string {
  return `/chat/${encodeURIComponent(bot.session_id)}`;
}

/** D2's handle grammar, for the pre-creation edit: 2 to 24 characters, a letter
 *  first, and no trailing hyphen (an Agent name never ends in one). */
export const BOT_HANDLE_RE = /^[a-z][a-z0-9-]{0,22}[a-z0-9]$/;

/** The hues the avatar picker offers; a name-derived default draws from them too. */
export const BOT_AVATAR_HUES = [200, 42, 150, 330, 265, 12, 180, 90] as const;

/** The emoji the avatar picker leads with, one per role people give a Bot, in
 *  rows of eight; any other emoji is one "More" away. All are Emoji 12 or older,
 *  so every current system draws them, and fully qualified (with U+FE0F where
 *  Unicode asks for it), so a pick reads the same here and in the full set. */
export const BOT_AVATAR_EMOJIS = [
  // security, product, research, writing, design, data, engineering, operations
  '🛡️', '🧭', '🔬', '🖋️', '🎨', '📊', '💻', '🛠️',
  // testing, launches, marketing, partners and people, support, finance, legal, schedule
  '🧪', '🚀', '📣', '🤝', '🎧', '💰', '⚖️', '📅',
  // admin, translation, review, ideas, coaching, learning, health, fitness
  '🗂️', '🌐', '🔍', '💡', '🎯', '📚', '🩺', '💪',
  // travel, home, cooking, growth, media, and two for any role
  '✈️', '🏠', '🍳', '🌱', '🎬', '🤖', '🦉',
] as const;

/** A stable hue from the name, so the default avatar keeps its color as the
 *  Bot is renamed only when the name itself changes. */
export function nameHue(name: string): number {
  let hash = 0;
  for (const char of name.trim()) {
    hash = (hash * 31 + (char.codePointAt(0) ?? 0)) >>> 0;
  }
  return BOT_AVATAR_HUES[hash % BOT_AVATAR_HUES.length];
}

/** The first character of the name (a whole grapheme for CJK and emoji). */
export function nameInitial(name: string): string {
  const trimmed = name.trim();
  if (!trimmed) return '?';
  const Segmenter = (Intl as { Segmenter?: typeof Intl.Segmenter }).Segmenter;
  const first = Segmenter
    ? new Segmenter(undefined, { granularity: 'grapheme' }).segment(trimmed)[Symbol.iterator]().next().value?.segment
    : Array.from(trimmed)[0];
  return (first ?? '?').toLocaleUpperCase();
}

/** `bots` in the order `held` names them (handles), for a list the user's hand is on:
 *  each Bot shows its latest details in the place it had, and a Bot `held` does not name
 *  follows, in its order in `bots` (docs/plans/bots.md D13). */
export function keepBotOrder(bots: readonly Bot[], held: readonly string[]): Bot[] {
  const place = new Map(held.map((handle, index) => [handle, index]));
  return [...bots].sort((a, b) => (place.get(a.handle) ?? held.length) - (place.get(b.handle) ?? held.length));
}

export function parseBotTurnError(value: unknown): BotTurnError | null | undefined {
  if (value === null) return null;
  if (!value || typeof value !== 'object') return undefined;
  const raw = value as Record<string, unknown>;
  const text = typeof raw.text === 'string' ? raw.text : raw.text === null ? null : undefined;
  const code = typeof raw.code === 'string' ? raw.code : raw.code === null ? null : undefined;
  if (text === undefined && code === undefined) return undefined;
  const at = typeof raw.at === 'string' ? raw.at : null;
  return {
    ...(text !== undefined ? { text } : {}),
    ...(code !== undefined ? { code } : {}),
    at,
  };
}

export function parseBotRooms(value: unknown): BotRooms | null | undefined {
  if (value === null) return null;
  if (!value || typeof value !== 'object') return undefined;
  const raw = value as Record<string, unknown>;
  if (typeof raw.groups !== 'number' || typeof raw.direct !== 'number') return undefined;
  if (!Number.isFinite(raw.groups) || !Number.isFinite(raw.direct)) return undefined;
  return { groups: raw.groups, direct: raw.direct };
}

/** One thing a partner has in hand, in its own words. */
export type BotMatter = {
  name: string;
  line: string;
  /** Since when these words stand. */
  set_at: string | null;
};

export function parseBotMatters(value: unknown): BotMatter[] | undefined {
  if (!Array.isArray(value)) return undefined;
  return value.flatMap((item) => {
    const raw = (item ?? {}) as Record<string, unknown>;
    if (typeof raw.name !== 'string' || !raw.name.trim()) return [];
    return [{
      name: raw.name.trim(),
      line: typeof raw.line === 'string' ? raw.line.trim() : '',
      set_at: typeof raw.set_at === 'string' ? raw.set_at : null,
    }];
  });
}

export function parseBot(value: unknown): Bot | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (typeof raw.handle !== 'string' || !raw.handle) return null;
  const status = raw.agent_status === 'idle' || raw.agent_status === 'running' || raw.agent_status === 'failed'
    ? raw.agent_status
    : undefined;
  const line = 'line' in raw
    ? (typeof raw.line === 'string' ? raw.line : raw.line === null ? null : undefined)
    : undefined;
  const lineSetAt = 'line_set_at' in raw
    ? (typeof raw.line_set_at === 'string' ? raw.line_set_at : raw.line_set_at === null ? null : undefined)
    : undefined;
  const matters = parseBotMatters(raw.matters);
  const lastTurnFailed = typeof raw.last_turn_failed === 'boolean' ? raw.last_turn_failed : undefined;
  const lastTurnError = 'last_turn_error' in raw ? parseBotTurnError(raw.last_turn_error) : undefined;
  const labels = parseContactLabels(raw.labels);
  const rooms = 'rooms' in raw ? parseBotRooms(raw.rooms) : undefined;
  const rawFromChat = raw.from_chat && typeof raw.from_chat === 'object' ? (raw.from_chat as Record<string, unknown>) : null;
  const fromChat = rawFromChat
    ? {
        title: typeof rawFromChat.title === 'string' && rawFromChat.title.trim() ? rawFromChat.title.trim() : null,
        project_name:
          typeof rawFromChat.project_name === 'string' && rawFromChat.project_name.trim()
            ? rawFromChat.project_name.trim()
            : null,
      }
    : undefined;
  return {
    handle: raw.handle,
    display_name: typeof raw.display_name === 'string' ? raw.display_name : '',
    avatar: parseBotAvatar(raw.avatar),
    role: typeof raw.role === 'string' ? raw.role : '',
    agent_name: typeof raw.agent_name === 'string' ? raw.agent_name : '',
    session_id: typeof raw.session_id === 'string' ? raw.session_id : `${BOT_SESSION_ID_PREFIX}${raw.handle}`,
    builtin: raw.builtin === true,
    // A server from before the switch sends none: details stay hidden, as there.
    hide_details: raw.hide_details !== false,
    ...(typeof raw.voice === 'string' && raw.voice ? { voice: raw.voice } : {}),
    ...(labels ? { labels } : {}),
    ...(status ? { agent_status: status } : {}),
    ...(fromChat ? { from_chat: fromChat } : {}),
    ...(typeof raw.created_at === 'string' ? { created_at: raw.created_at } : {}),
    ...(typeof raw.last_user_message_at === 'string' ? { last_user_message_at: raw.last_user_message_at } : {}),
    ...(line !== undefined ? { line } : {}),
    ...(lineSetAt !== undefined ? { line_set_at: lineSetAt } : {}),
    ...(matters ? { matters } : {}),
    ...(lastTurnFailed !== undefined ? { last_turn_failed: lastTurnFailed } : {}),
    ...(lastTurnError !== undefined ? { last_turn_error: lastTurnError } : {}),
    ...(rooms !== undefined ? { rooms } : {}),
  };
}

function parseBotAvatar(value: unknown): BotAvatar | null {
  if (!value || typeof value !== 'object') return null;
  const raw = value as Record<string, unknown>;
  if (raw.kind === 'mascot') return { kind: 'mascot' };
  if (raw.kind === 'emoji' && typeof raw.emoji === 'string' && typeof raw.hue === 'number') {
    return { kind: 'emoji', emoji: raw.emoji, hue: raw.hue };
  }
  if (raw.kind === 'image' && typeof raw.url === 'string') return { kind: 'image', url: raw.url };
  return null;
}

/** The Bots at places that never move, for a pick the hand learns: the main one first, then as
 *  they were added. Lists that show who is talking keep the server's order (`BotsState.bots`). */
export function botsInFixedOrder(bots: readonly Bot[]): Bot[] {
  const place = (bot: Bot) => `${bot.builtin ? 0 : 1} ${bot.created_at ?? ''} ${bot.handle}`;
  return [...bots].sort((a, b) => (place(a) < place(b) ? -1 : place(a) > place(b) ? 1 : 0));
}
