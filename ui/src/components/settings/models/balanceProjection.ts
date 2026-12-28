// What a balance reading says, before any copy (`balance-summary.schema.json`).
import type { AccountBalance, BalanceAccount, BalanceLimit, BalanceSource, Source } from './types';
import { DAY_MS } from './quotaProjection';

/** Below this many days a balance reads as running out. */
export const BALANCE_LOW_DAYS = 3;
const EXPIRY_SOON_DAYS = 7;

/** An amount in its own currency, never converted; a plain zero is 「$0」. */
export function formatMoney(value: number, currency: string, locale: string): string {
  const format = (amount: number, digits: number) => new Intl.NumberFormat(locale, {
    style: 'currency', currency, currencyDisplay: 'narrowSymbol', minimumFractionDigits: digits, maximumFractionDigits: digits,
  }).format(amount);
  if (value === 0) return format(0, 0);
  if (Math.abs(value) < 0.005) return value > 0 ? `<${format(0.01, 2)}` : format(-0.01, 2);
  return format(value, 2);
}

/** Whole days, rounded down: 「约够 9 天」 is never more than the server said. */
export const balanceDays = (balance: AccountBalance): number | null => (
  balance.days_left === null ? null : Math.floor(balance.days_left)
);

/**
 * The balances worth naming. An account asked directly may hold a second, empty
 * currency, which says nothing beside a full one; an empty wallet on a relay does.
 */
export const shownBalances = (account: BalanceAccount): AccountBalance[] => (
  account.kind === 'direct' && account.balances.some((item) => item.amount > 0)
    ? account.balances.filter((item) => item.amount !== 0)
    : account.balances
);

/** The ones read at the last try. One key's answer does not make another wallet's old figure new. */
export const freshBalances = (account: BalanceAccount): AccountBalance[] => shownBalances(account).filter((item) => item.state === 'ok');

/** The daily fall is called 「近 7 天」 from the seventh day of readings on. */
export const coversAWeek = (balance: AccountBalance): boolean => (balance.pace_days ?? 0) >= 6;

/** Providers whose API tells an ordinary key no balance at all; for any other, it is Avibe that cannot check. */
const TELLS_NO_BALANCE: ReadonlySet<string> = new Set([
  'openai', 'anthropic', 'gemini', 'xai', 'qwen', 'volcengine', 'together', 'fireworks', 'groq',
]);

export const providerTellsNoBalance = (source: Pick<Source, 'vendor' | 'base_url'>): boolean => (
  !source.base_url && TELLS_NO_BALANCE.has(source.vendor)
);

/** When a limit is reset, by the reader's clock: 「21:30」, 「明天 00:00」, a weekday, then a date. */
export function resetClock(at: number, now: number, locale: string, tomorrow: (time: string) => string): string {
  const time = new Intl.DateTimeFormat(locale, { hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(at);
  const start = (value: number) => new Date(value).setHours(0, 0, 0, 0);
  const days = Math.round((start(at) - start(now)) / DAY_MS);
  if (days <= 0) return time;
  if (days === 1) return tomorrow(time);
  const day = new Intl.DateTimeFormat(locale, days < 7 ? { weekday: 'short' } : { month: 'numeric', day: 'numeric' }).format(at);
  return `${day} ${time}`;
}

/** A key the host turned away, whatever became of the others: only a person can mend that. */
/** Why nothing was read. Of several keys on a relay, the row of the refused one says that it was. */
export const balanceFailureKey = (account: BalanceAccount): string => {
  const refusedOne = account.kind === 'relay' && account.sources.length > 1 && account.error_key === 'models.balance.error.refused';
  return (refusedOne ? null : account.error_key) ?? 'models.balance.error.unavailable';
};

export const keyRefused = (source: BalanceSource): boolean => source.state !== 'ok' && source.error_key === 'models.balance.error.refused';

export const limitWasReset = (limit: BalanceLimit, now: number): boolean => limit.resets_at !== null && Date.parse(limit.resets_at) <= now;

/** When a used-up limit comes back; one without a time counts as the latest, or the other's return would be a promise. */
const comesBack = (limit: BalanceLimit): number => (limit.resets_at === null ? Infinity : Date.parse(limit.resets_at));

/** The limit that ends first: the least left; of several used up, the one that comes back last. */
export function tightestLimit(source: BalanceSource, now: number): BalanceLimit | null {
  let tightest: { limit: BalanceLimit; left: number } | null = null;
  for (const limit of source.limits) {
    const left = limitLeftPct(limit, now);
    if (left === null) continue;
    if (tightest === null || left < tightest.left
      || (left === 0 && tightest.left === 0 && comesBack(limit) > comesBack(tightest.limit))) tightest = { limit, left };
  }
  return tightest?.limit ?? null;
}

/** What is left of a limit, in whole percent; a reset that has passed gave it back. Null is unlimited. */
export function limitLeftPct(limit: BalanceLimit, now: number): number | null {
  if (limit.used_pct === null) return null;
  if (limitWasReset(limit, now)) return 100;
  if (limit.used_pct >= 100) return 0;
  return Math.max(1, Math.round(100 - limit.used_pct));
}

export type KeyExpiry = { kind: 'never' } | { kind: 'date'; at: number } | { kind: 'soon'; at: number; days: number } | { kind: 'past'; at: number };

/** Null when the host does not say: 「never expires」 would then be a guess. */
export function keyExpiry(source: BalanceSource, now: number): KeyExpiry | null {
  if (!source.expiry_known) return null;
  if (source.expires_at === null) return { kind: 'never' };
  const at = Date.parse(source.expires_at);
  if (Number.isNaN(at)) return null;
  if (at <= now) return { kind: 'past', at };
  const days = Math.ceil((at - now) / DAY_MS);
  return days <= EXPIRY_SOON_DAYS ? { kind: 'soon', at, days } : { kind: 'date', at };
}
