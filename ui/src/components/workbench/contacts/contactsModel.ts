// Pure view-model and gathering helpers for 通讯录 (Contacts): the partner list and a partner's card.
// ui/design: abilities/contacts/*
import type { TFunction } from 'i18next';

import type { TranslationKey } from '@/i18n/types';
import type { BotCard, BotCardWait, HarnessWaitsCounts } from '@/lib/apiClient/types';
import { botDisplayName, botRole, botSessionPath, type Bot, type BotAvatar } from '@/lib/bots';
import { formatRelativeTime } from '@/lib/relativeTime';

export const ONE_DAY_MS = 24 * 60 * 60 * 1000;
export const CONTACTS_GATHER_INTERVAL_MS = 5_000;
export const CONTACTS_GATHER_SETTLE_MS = 250;
export const CONTACTS_ROSTER_RETRY_MS = 60_000;

export type BotActivityFields = Pick<
  Bot,
  'line' | 'line_set_at' | 'matters' | 'last_turn_failed' | 'last_turn_error'
>;

export type TimedBotCard = {
  card: BotCard;
  requestedOrder: number;
};

export type PartnerRowLine = {
  text: string;
  tone: 'default' | 'failed';
};

export type PartnerListRowModel = {
  handle: string;
  displayName: string;
  avatar: BotAvatar | null;
  line: PartnerRowLine | null;
  href: string;
};

export type WaitsRowModel = {
  value?: string;
  href: string;
  loading?: boolean;
};

export type PartnerCardFailedTurn = {
  message: string;
  when: string | null;
};

export type PartnerCardOwnLine = {
  text: string;
  when: string | null;
};

/** One thing it has in hand: its name, where it stands, and since when these words stand. */
export type PartnerCardMatter = { name: string; line: string; when: string | null };

/** `shown`: how many of them stand there at once, the newest words first. The rest opens in place. */
export type PartnerCardMattersModel = { items: PartnerCardMatter[]; shown: number };

export type PartnerCardInterruptModel =
  | { kind: 'written'; text: string; when: string | null }
  | { kind: 'empty' };

/** What it waits for by name: for whom in one line, its own words for then, and the way to the message he has to answer. */
export type PartnerCardNextRow = { name: string; line: string; message: string; answerHref: string | null };

export type PartnerCardWaitsModel = {
  items: BotCardWait[];
  total: number;
  allHref: string;
};

export type PartnerCardRunningModel = {
  count: number;
  href: string;
};

export type PartnerCardModel = {
  handle: string;
  displayName: string;
  avatar: BotAvatar | null;
  role: string | null;
  conversationHref: string;
  settingsHref: string | null;
  failedTurn: PartnerCardFailedTurn | null;
  doing: PartnerCardOwnLine | null;
  matters: PartnerCardMattersModel | null;
  interrupt: PartnerCardInterruptModel | null;
  next: PartnerCardNextRow[];
  waits: PartnerCardWaitsModel | null;
  running: PartnerCardRunningModel | null;
};

/** Known chat failure codes mapped to the localized copy the chat already carries. */
const TURN_ERROR_CODE_KEYS: Readonly<Record<string, TranslationKey>> = {
  quota_exhausted: 'chat.failureDetails.reason.quota_exhausted',
  cooldown: 'chat.failureDetails.reason.cooldown',
  rate_limited: 'chat.failureDetails.reason.rate_limited',
  server_error: 'chat.failureDetails.reason.server_error',
  network: 'chat.failureDetails.reason.network',
  recovery: 'chat.failureDetails.reason.recovery',
  manual: 'chat.failureDetails.reason.manual',
  credential_expired: 'chat.failureDetails.reason.credential_expired',
  request_refused: 'chat.failureDetails.reason.request_refused',
  model_unavailable: 'chat.failureDetails.reason.model_unavailable',
  credential_revoked: 'chat.failureDetails.reason.credential_revoked',
  credential_unreadable: 'chat.failureDetails.reason.credential_unreadable',
  balance_exhausted: 'chat.failureDetails.reason.balance_exhausted',
  account_banned: 'chat.failureDetails.reason.account_banned',
  plan_excludes_product: 'chat.failureDetails.reason.plan_excludes_product',
  spend_limit_reached: 'chat.failureDetails.reason.spend_limit_reached',
  permission_denied: 'chat.failureDetails.reason.permission_denied',
  unclassified_error: 'chat.failureDetails.reason.unclassified_error',
  no_enabled_source: 'chat.failureDetails.reason.no_enabled_source',
  no_eligible_source: 'chat.failureDetails.reason.no_eligible_source',
  route_unconfigured: 'chat.failureDetails.reason.route_unconfigured',
  set_aside: 'chat.failureDetails.reason.set_aside',
  source_missing: 'chat.failureDetails.reason.source_missing',
  model_unsupported: 'chat.failureDetails.reason.model_unsupported',
  invalid_parameter: 'settings.models.routing.errorReason.invalid_parameter',
  protocol_error: 'settings.models.routing.errorReason.protocol_error',
  tool_incompatible: 'settings.models.routing.errorReason.tool_incompatible',
  stream_interrupted: 'settings.models.routing.errorReason.stream_interrupted',
  engine_down: 'settings.models.routing.errorReason.engine_down',
  backend_error: 'settings.models.routing.errorReason.backend_error',
  stalled: 'settings.models.routing.errorKind.stalled',
};

// ----- Gathered refresh scheduler -----

export interface GatheredRefresh {
  /** Request a gathered read (at most once every `intervalMs`, trailing edge guaranteed, hidden-suppressed). */
  request: () => void;
  /** Record that a direct read just ran (e.g. on open or handle change). */
  noteDirectRun: () => void;
  /** Called when the document returns to visible; runs one read if dirty or `force` is true. */
  onVisible: (force?: boolean) => void;
  /** Cancel pending timers. */
  dispose: () => void;
}

/**
 * Coalesces bursty workbench events so a resource is read at most once every `intervalMs` (5 s),
 * never while the page is hidden, and always runs a trailing read after the last event.
 */
export function createGatheredRefresh(
  run: () => void,
  options?: {
    intervalMs?: number;
    settleMs?: number;
    isHidden?: () => boolean;
    now?: () => number;
  },
): GatheredRefresh {
  const intervalMs = options?.intervalMs ?? CONTACTS_GATHER_INTERVAL_MS;
  const settleMs = options?.settleMs ?? CONTACTS_GATHER_SETTLE_MS;
  const isHidden = options?.isHidden ?? (() => typeof document !== 'undefined' && document.visibilityState === 'hidden');
  const now = options?.now ?? (() => Date.now());

  let lastRunAt = Number.NEGATIVE_INFINITY;
  let dirty = false;
  let dirtySince: number | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let disposed = false;

  const clearTimer = () => {
    if (timer !== null) {
      clearTimeout(timer);
      timer = null;
    }
  };

  const execute = () => {
    clearTimer();
    if (disposed) return;
    if (isHidden()) {
      dirty = true;
      if (dirtySince === null) dirtySince = now();
      return;
    }
    dirty = false;
    dirtySince = null;
    lastRunAt = now();
    run();
  };

  return {
    request() {
      if (disposed) return;
      const current = now();
      dirty = true;
      if (dirtySince === null) dirtySince = current;
      if (isHidden()) {
        clearTimer();
        return;
      }
      const minWait = Math.max(0, lastRunAt + intervalMs - current);
      const maxWait = Math.max(minWait, dirtySince + intervalMs - current);
      const delay = Math.min(maxWait, Math.max(minWait, settleMs));
      clearTimer();
      timer = setTimeout(execute, delay);
    },
    noteDirectRun() {
      if (disposed) return;
      clearTimer();
      dirty = false;
      dirtySince = null;
      lastRunAt = now();
    },
    onVisible(force = false) {
      if (disposed || isHidden()) return;
      if (force || dirty) {
        execute();
      }
    },
    dispose() {
      disposed = true;
      dirty = false;
      dirtySince = null;
      clearTimer();
    },
  };
}

const MATTERS_AT_ONCE = 5;

// ----- Shared activity reconciliation (row & card agree on the newer read) -----

/**
 * Pick `line`, `line_set_at`, `last_turn_failed`, and `last_turn_error` from whichever of
 * the roster read (`rosterOrder`) or the partner card read (`cardEntry.requestedOrder`) was
 * requested more recently, so list row and partner card never disagree.
 */
export function selectNewerActivity(
  partner: BotActivityFields,
  rosterOrder: number,
  cardEntry: TimedBotCard | null | undefined,
): BotActivityFields {
  if (!cardEntry) return partner;
  const { card, requestedOrder } = cardEntry;
  const cardHasActivity =
    card.line !== undefined ||
    card.line_set_at !== undefined ||
    card.matters !== undefined ||
    card.last_turn_failed !== undefined ||
    card.last_turn_error !== undefined;
  if (!cardHasActivity) return partner;
  if (requestedOrder > rosterOrder) {
    return {
      line: card.line !== undefined ? card.line : partner.line,
      line_set_at: card.line_set_at !== undefined ? card.line_set_at : partner.line_set_at,
      matters: card.matters ?? partner.matters,
      last_turn_failed: card.last_turn_failed !== undefined ? card.last_turn_failed : partner.last_turn_failed,
      last_turn_error: card.last_turn_error !== undefined ? card.last_turn_error : partner.last_turn_error,
    };
  }
  return partner;
}

// ----- Routes (Addresses in CONTRACT.md) -----

export function contactCardPath(handle: string): string {
  return `/contacts/${encodeURIComponent(handle)}`;
}

export function partnerChatPath(partner: Pick<Bot, 'session_id'>): string {
  return botSessionPath(partner);
}

export function partnerSettingsPath(agentName: string): string {
  return `/agents?agent=${encodeURIComponent(agentName)}`;
}

export function allWaitsPath(): string {
  return '/harness';
}

export function partnerWaitsPath(sessionId: string): string {
  return `/harness?owner=${encodeURIComponent(sessionId)}`;
}

export function partnerRunningPath(handle: string): string {
  return `/agents?tab=running&from=${encodeURIComponent(handle)}`;
}

// ----- Plain-text and time helpers -----

/** Collapse a partner's self-authored status to a single plain-text line for the list. */
export function normalizeSingleLine(text: string): string {
  return text.replace(/\s+/g, ' ').trim();
}

/** Preserve line breaks while trimming surrounding whitespace; plain text only (no Markdown). */
export function normalizeMultilinePlainText(text: string): string {
  return text.trim();
}

function parseIsoMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const ms = new Date(iso).getTime();
  return Number.isNaN(ms) ? null : ms;
}

export function isOlderThanOneDay(iso: string | null | undefined, now: number): boolean {
  const then = parseIsoMs(iso);
  if (then === null) return false;
  return now - then >= ONE_DAY_MS;
}

export function formatRelativeTimestamp(
  iso: string | null | undefined,
  t: TFunction,
  now: number,
): string | null {
  if (parseIsoMs(iso) === null) return null;
  return formatRelativeTime(iso, t, now);
}

// ----- List models -----

function resolveVisiblePartnerRole(
  partner: Pick<Bot, 'role' | 'builtin'>,
  includeRole: boolean,
  t: TFunction,
): string | null {
  if (!includeRole) return null;
  // Non-owner roster responses omit `role` (parsed as ''); never fabricate the main
  // partner's fixed role line when the server withheld `role`.
  if (!partner.role.trim()) return null;
  const resolved = normalizeMultilinePlainText(botRole(partner, t('bots.mainRole')));
  return resolved || null;
}

/**
 * Secondary line under a partner on the Contacts list:
 * 1. Failed last Turn in red ("上一轮出错了")
 * 2. Partner's own status line (plain text, single line), prefixed with its age when older than a day
 * 3. Partner's role (when permitted and present on the roster row)
 * 4. Nothing
 */
export function resolvePartnerRowLine(
  partner: Pick<Bot, 'role' | 'builtin' | 'line' | 'line_set_at' | 'matters' | 'last_turn_failed'>,
  t: TFunction,
  now: number,
  options?: { includeRole?: boolean },
): PartnerRowLine | null {
  if (partner.last_turn_failed === true) {
    return {
      text: t('contacts.partner.lastTurnFailed'),
      tone: 'failed',
    };
  }

  // Written more than a day ago, it is no longer what the partner is doing now: the row reads as if there were none.
  // What it has in hand by name it has until it says otherwise.
  const ownLine = typeof partner.line === 'string' ? normalizeSingleLine(partner.line) : '';
  if (ownLine && (partner.matters?.length || !isOlderThanOneDay(partner.line_set_at, now))) {
    return { text: ownLine, tone: 'default' };
  }

  const role = resolveVisiblePartnerRole(partner, options?.includeRole ?? true, t);
  if (role) {
    return { text: normalizeSingleLine(role), tone: 'default' };
  }

  return null;
}

export function buildPartnerListRows(
  partners: readonly Bot[],
  t: TFunction,
  now: number,
  options?: {
    includeRole?: boolean;
    rosterReadOrder?: number;
    cardsByHandle?: Readonly<Record<string, TimedBotCard>>;
  },
): PartnerListRowModel[] {
  const mainDefault = t('bots.mainDefaultName');
  const rosterOrder = options?.rosterReadOrder ?? 0;
  return partners.map((partner) => {
    const activity = selectNewerActivity(partner, rosterOrder, options?.cardsByHandle?.[partner.handle]);
    return {
      handle: partner.handle,
      displayName: botDisplayName(partner, mainDefault),
      avatar: partner.avatar,
      line: resolvePartnerRowLine({ ...partner, ...activity }, t, now, {
        includeRole: options?.includeRole,
      }),
      href: contactCardPath(partner.handle),
    };
  });
}

/**
 * Summary row for "定时和等待" at the bottom of the Contacts list.
 * Returns null when the reader may not read waits.
 * Missing counts stay unknown (`value: undefined`), never fabricated as "0" or "没有".
 * How many timers have a problem is not said here (owner, 2026-12-27): the page behind the row shows it.
 */
export function resolveWaitsRowSummary(
  counts: HarnessWaitsCounts | null | undefined,
  canReadWaits: boolean,
  t: TFunction,
  options?: { loading?: boolean },
): WaitsRowModel | null {
  if (!canReadWaits) return null;
  const waiting = counts?.waiting;
  let value: string | undefined;
  if (typeof waiting === 'number' && Number.isFinite(waiting)) {
    value = waiting === 0 ? t('contacts.none') : String(waiting);
  }
  return {
    value,
    href: allWaitsPath(),
    loading: Boolean(options?.loading && value === undefined),
  };
}

// ----- Partner card model -----

function resolveTurnErrorMessage(
  err: Bot['last_turn_error'],
  t: TFunction,
): string {
  const errText = typeof err?.text === 'string' ? normalizeMultilinePlainText(err.text) : '';
  if (errText) return errText;
  const errCode = typeof err?.code === 'string' ? err.code.trim() : '';
  const codeKey = errCode ? TURN_ERROR_CODE_KEYS[errCode] : undefined;
  if (codeKey) return t(codeKey);
  return t('contacts.partner.lastTurnFailed');
}

export interface PartnerCardModelInput {
  partner: Bot;
  card?: BotCard | null;
  /** Optional timestamped card entry paired with `rosterReadOrder` so newer activity wins. */
  cardEntry?: TimedBotCard | null;
  rosterReadOrder?: number;
  canEditSettings: boolean;
  /** Whether the reader sees the partner's role line (owner roster only; omitted for viewers). */
  canReadRole?: boolean;
  canReadWaits: boolean;
  canReadRunning: boolean;
  t: TFunction;
  now: number;
}

export function resolvePartnerCardModel({
  partner,
  card: rawCard,
  cardEntry,
  rosterReadOrder = 0,
  canEditSettings,
  canReadRole = true,
  canReadWaits,
  canReadRunning,
  t,
  now,
}: PartnerCardModelInput): PartnerCardModel {
  const card = cardEntry?.card ?? rawCard ?? null;
  const effectiveEntry: TimedBotCard | null =
    cardEntry ?? (card ? { card, requestedOrder: rosterReadOrder + 1 } : null);
  const activity = selectNewerActivity(partner, rosterReadOrder, effectiveEntry);

  const mainDefault = t('bots.mainDefaultName');
  const displayName = botDisplayName(partner, mainDefault);
  const role = resolveVisiblePartnerRole(partner, canReadRole, t);

  const failed = activity.last_turn_failed === true;
  const failedTurn: PartnerCardFailedTurn | null = failed
    ? {
        message: resolveTurnErrorMessage(activity.last_turn_error, t),
        when: formatRelativeTimestamp(activity.last_turn_error?.at, t, now),
      }
    : null;

  const inHand = activity.matters ?? [];
  const matters: PartnerCardMattersModel | null = inHand.length
    ? {
        items: inHand.map((matter) => ({
          name: normalizeSingleLine(matter.name),
          line: normalizeSingleLine(matter.line),
          when: formatRelativeTimestamp(matter.set_at, t, now),
        })),
        // By age alone nothing goes: a partner can work on a thing for days under the same words.
        shown: Math.min(MATTERS_AT_ONCE, inHand.length),
      }
    : null;

  // Beside its matters that line has nothing to say: it holds their names.
  const doingText = !matters && typeof activity.line === 'string' ? normalizeMultilinePlainText(activity.line) : '';
  const doing: PartnerCardOwnLine | null = doingText && !isOlderThanOneDay(activity.line_set_at, now)
    ? {
        text: doingText,
        when: formatRelativeTimestamp(activity.line_set_at, t, now),
      }
    : null;

  const sessionId = card?.session_id ?? partner.session_id;
  let waits: PartnerCardWaitsModel | null = null;
  if (canReadWaits && card?.waits && card.waits.length > 0) {
    const total =
      typeof card.wait_count === 'number' && Number.isFinite(card.wait_count)
        ? Math.max(card.wait_count, card.waits.length)
        : card.waits.length;
    waits = {
      items: card.waits,
      total,
      allHref: partnerWaitsPath(sessionId),
    };
  }

  const next: PartnerCardNextRow[] = (canReadWaits ? card?.next ?? [] : []).map((wait) => {
    const who = wait.who?.handle
      ? botDisplayName({ handle: wait.who.handle, display_name: wait.who.display_name ?? '', builtin: wait.who.handle === 'main' }, mainDefault)
      : wait.who?.title?.trim() || t('workbench.untitledSession');
    return {
      name: normalizeSingleLine(wait.name),
      line: wait.answer
        ? t('contacts.card.nextHis')
        : wait.of
          ? t('contacts.card.nextOn', { who, matter: wait.of })
          : t('contacts.card.nextHears', { who }),
      message: normalizeMultilinePlainText(wait.message),
      answerHref: wait.answer
        ? `/chat/${encodeURIComponent(wait.answer.session_id)}?msg=${encodeURIComponent(wait.answer.message_id)}`
        : null,
    };
  });

  let running: PartnerCardRunningModel | null = null;
  if (
    canReadRunning &&
    typeof card?.running_count === 'number' &&
    Number.isFinite(card.running_count) &&
    card.running_count > 0
  ) {
    running = {
      count: card.running_count,
      href: partnerRunningPath(partner.handle),
    };
  }

  const settingsHref =
    canEditSettings && partner.agent_name ? partnerSettingsPath(partner.agent_name) : null;

  return {
    handle: partner.handle,
    displayName,
    avatar: partner.avatar,
    role,
    conversationHref: partnerChatPath(partner),
    settingsHref,
    failedTurn,
    doing,
    matters,
    // Server contract sends `when: null`; section stays hidden until the server supports writing one.
    interrupt: null,
    next,
    waits,
    running,
  };
}
