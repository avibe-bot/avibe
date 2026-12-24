// Pure view-model helpers for 通讯录 (Contacts): the partner list and a partner's card.
// ui/design: abilities/contacts/*
import type { TFunction } from 'i18next';

import type { BotCard, BotCardInterrupt, BotCardWait, HarnessWaitsCounts } from '@/lib/apiClient/types';
import { botDisplayName, botRole, botSessionPath, type Bot, type BotAvatar } from '@/lib/bots';
import { formatRelativeTime } from '@/lib/relativeTime';

export const ONE_DAY_MS = 24 * 60 * 60 * 1000;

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
  alert?: string;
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

export type PartnerCardInterruptModel =
  | { kind: 'written'; text: string; when: string | null }
  | { kind: 'empty' };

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
  interrupt: PartnerCardInterruptModel | null;
  waits: PartnerCardWaitsModel | null;
  running: PartnerCardRunningModel | null;
};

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

/**
 * Secondary line under a partner on the Contacts list:
 * 1. Failed last Turn in red ("上一轮出错了")
 * 2. Partner's own status line (plain text, single line), prefixed with its age when older than a day
 * 3. Partner's role
 * 4. Nothing
 */
export function resolvePartnerRowLine(
  partner: Pick<Bot, 'role' | 'builtin' | 'line' | 'line_set_at' | 'last_turn_failed'>,
  t: TFunction,
  now: number,
  options?: { lastTurnFailed?: boolean },
): PartnerRowLine | null {
  const failed = options?.lastTurnFailed ?? partner.last_turn_failed === true;
  if (failed) {
    return {
      text: t('contacts.partner.lastTurnFailed'),
      tone: 'failed',
    };
  }

  const ownLine = typeof partner.line === 'string' ? normalizeSingleLine(partner.line) : '';
  if (ownLine) {
    if (isOlderThanOneDay(partner.line_set_at, now)) {
      const age = formatRelativeTimestamp(partner.line_set_at, t, now);
      return {
        text: age ? `${age} · ${ownLine}` : ownLine,
        tone: 'default',
      };
    }
    return { text: ownLine, tone: 'default' };
  }

  const role = normalizeSingleLine(botRole(partner, t('bots.mainRole')));
  if (role) {
    return { text: role, tone: 'default' };
  }

  return null;
}

export function buildPartnerListRows(
  partners: readonly Bot[],
  t: TFunction,
  now: number,
  lastTurnFailedByHandle?: Readonly<Record<string, boolean>>,
): PartnerListRowModel[] {
  const mainDefault = t('bots.mainDefaultName');
  return partners.map((partner) => ({
    handle: partner.handle,
    displayName: botDisplayName(partner, mainDefault),
    avatar: partner.avatar,
    line: resolvePartnerRowLine(partner, t, now, {
      lastTurnFailed: lastTurnFailedByHandle?.[partner.handle],
    }),
    href: contactCardPath(partner.handle),
  }));
}

/**
 * Sentence under the Contacts title:
 * "N 个定时出了问题" when the reader can read waits and at least one wait has a problem;
 * otherwise no line at all (never "没有陌生人来信。").
 */
export function resolveContactsHeaderState(
  counts: HarnessWaitsCounts | null | undefined,
  canReadWaits: boolean,
  t: TFunction,
): string | undefined {
  if (!canReadWaits) return undefined;
  const problem = counts?.problem;
  if (typeof problem === 'number' && Number.isFinite(problem) && problem > 0) {
    return t('contacts.header.problemWaits', { count: problem });
  }
  return undefined;
}

/**
 * Summary row for "定时和等待" at the bottom of the Contacts list.
 * Returns null when the reader may not read waits.
 * Missing counts stay unknown (`value: undefined`), never fabricated as "0" or "没有".
 */
export function resolveWaitsRowSummary(
  counts: HarnessWaitsCounts | null | undefined,
  canReadWaits: boolean,
  t: TFunction,
  options?: { loading?: boolean },
): WaitsRowModel | null {
  if (!canReadWaits) return null;
  const problem = counts?.problem;
  const waiting = counts?.waiting;
  const alert =
    typeof problem === 'number' && Number.isFinite(problem) && problem > 0
      ? t('contacts.waitsRow.problem', { count: problem })
      : undefined;
  let value: string | undefined;
  if (typeof waiting === 'number' && Number.isFinite(waiting)) {
    value = waiting === 0 ? t('contacts.none') : String(waiting);
  }
  return {
    alert,
    value,
    href: allWaitsPath(),
    loading: Boolean(options?.loading && value === undefined),
  };
}

// ----- Partner card model -----

function resolveInterruptModel(
  when: BotCardInterrupt | null | undefined,
  allowEmptyInterrupt: boolean,
  t: TFunction,
  now: number,
): PartnerCardInterruptModel | null {
  if (typeof when === 'string') {
    const text = normalizeMultilinePlainText(when);
    if (text) return { kind: 'written', text, when: null };
  } else if (when && typeof when === 'object') {
    const raw = typeof when.text === 'string' ? when.text : typeof when.line === 'string' ? when.line : '';
    const text = normalizeMultilinePlainText(raw);
    if (text) {
      return {
        kind: 'written',
        text,
        when: formatRelativeTimestamp(when.set_at ?? when.at, t, now),
      };
    }
  }
  return allowEmptyInterrupt ? { kind: 'empty' } : null;
}

export interface PartnerCardModelInput {
  partner: Bot;
  card?: BotCard | null;
  lastTurnFailedOverride?: boolean;
  canEditSettings: boolean;
  canReadWaits: boolean;
  canReadRunning: boolean;
  /** Keep false while the server cannot accept an interruption sentence (`when: null`). */
  allowEmptyInterrupt?: boolean;
  t: TFunction;
  now: number;
}

export function resolvePartnerCardModel({
  partner,
  card,
  lastTurnFailedOverride,
  canEditSettings,
  canReadWaits,
  canReadRunning,
  allowEmptyInterrupt = false,
  t,
  now,
}: PartnerCardModelInput): PartnerCardModel {
  const merged: Bot = card ? { ...partner, ...card } : partner;
  const mainDefault = t('bots.mainDefaultName');
  const displayName = botDisplayName(merged, mainDefault);
  const roleText = normalizeMultilinePlainText(botRole(merged, t('bots.mainRole')));
  const role = roleText || null;

  const failed =
    lastTurnFailedOverride !== undefined
      ? lastTurnFailedOverride
      : (card?.last_turn_failed !== undefined ? card.last_turn_failed : partner.last_turn_failed) === true;

  let failedTurn: PartnerCardFailedTurn | null = null;
  if (failed) {
    const err = card?.last_turn_error !== undefined ? card.last_turn_error : partner.last_turn_error;
    const errText = typeof err?.text === 'string' ? normalizeMultilinePlainText(err.text) : '';
    const errCode = typeof err?.code === 'string' ? err.code.trim() : '';
    const message =
      errText ||
      (errCode
        ? t('contacts.partner.lastTurnFailedWithCode', { code: errCode })
        : t('contacts.partner.lastTurnFailed'));
    failedTurn = {
      message,
      when: formatRelativeTimestamp(err?.at, t, now),
    };
  }

  const rawLine = card?.line !== undefined ? card.line : partner.line;
  const rawLineSetAt = card?.line_set_at !== undefined ? card.line_set_at : partner.line_set_at;
  const doingText = typeof rawLine === 'string' ? normalizeMultilinePlainText(rawLine) : '';
  const doing: PartnerCardOwnLine | null = doingText
    ? {
        text: doingText,
        when: formatRelativeTimestamp(rawLineSetAt, t, now),
      }
    : null;

  const interrupt = resolveInterruptModel(card?.when, allowEmptyInterrupt, t, now);

  let waits: PartnerCardWaitsModel | null = null;
  if (canReadWaits && card?.waits && card.waits.length > 0) {
    const total =
      typeof card.wait_count === 'number' && Number.isFinite(card.wait_count)
        ? Math.max(card.wait_count, card.waits.length)
        : card.waits.length;
    waits = {
      items: card.waits,
      total,
      allHref: partnerWaitsPath(merged.session_id),
    };
  }

  let running: PartnerCardRunningModel | null = null;
  if (
    canReadRunning &&
    typeof card?.running_count === 'number' &&
    Number.isFinite(card.running_count) &&
    card.running_count > 0
  ) {
    running = {
      count: card.running_count,
      href: partnerRunningPath(merged.handle),
    };
  }

  const settingsHref =
    canEditSettings && merged.agent_name ? partnerSettingsPath(merged.agent_name) : null;

  return {
    handle: merged.handle,
    displayName,
    avatar: merged.avatar,
    role,
    conversationHref: partnerChatPath(merged),
    settingsHref,
    failedTurn,
    doing,
    interrupt,
    waits,
    running,
  };
}
