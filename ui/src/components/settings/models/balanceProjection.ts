// What a balance reading says, before any copy (`balance-summary.schema.json`).
import type { AccountBalance, BalanceAccount, BalanceLimit, BalanceSource, BalanceSummary } from './types';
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

export const balanceIsLow = (balance: AccountBalance): boolean => (
  balance.amount <= 0 || (balance.days_left !== null && balance.days_left < BALANCE_LOW_DAYS)
);

/** What is left of a limit, in whole percent; a reset that has passed gave it back. Null is unlimited. */
export function limitLeftPct(limit: BalanceLimit, now: number): number | null {
  if (limit.used_pct === null) return null;
  const resetsAt = limit.resets_at === null ? NaN : Date.parse(limit.resets_at);
  if (resetsAt <= now) return 100;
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

export type SourceBalance =
  | { kind: 'account'; account: BalanceAccount }
  | { kind: 'unsupported' };

/** What a Source's own detail says of its balance: a direct account, or that the vendor tells none. */
export function sourceBalance(summary: BalanceSummary | null, sourceId: string): SourceBalance | null {
  if (summary === null) return null;
  if (summary.unsupported.includes(sourceId)) return { kind: 'unsupported' };
  const account = summary.accounts.find((item) => item.kind === 'direct' && item.sources.some((source) => source.source_id === sourceId));
  return account ? { kind: 'account', account } : null;
}
