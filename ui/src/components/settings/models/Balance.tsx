// 余额 — what is left where a key is paid per use (`balance-summary.schema.json`).
// ui/design: models/balance/relay, models/balance/direct (approved by the owner 2026-12-24:
// places, order and words are his; a departure goes to him before it is built).
//
// `RelayBalance` is one relay opened: its wallet, the keys' limits, and who draws
// on it. `DirectBalance` is a provider asked directly, `NoBalance` one that tells
// nothing. Every figure is the host's own; nothing here is added up or converted.
import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeftRight, ChevronRight, RefreshCw } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { useVisibleNow } from '@/lib/useVisibleNow';
import { cn } from '@/lib/utils';
import {
  balanceDays,
  coversAWeek,
  formatMoney,
  freshBalances,
  keyExpiry,
  keyRefused,
  limitLeftPct,
  limitWasReset,
  providerTellsNoBalance,
  resetClock,
  shownBalances,
  tightestLimit,
} from './balanceProjection';
import { formatNameList, formatSentences } from './format';
import type { BalanceAccount, BalanceLimit, BalanceSource, Source, UsageReport } from './types';
import type { BalanceRead } from './useBalance';
import { useMonthCost } from './useMonthCost';
import { useQuotaText } from './useQuotaText';
import { VendorGlyph } from './vendorGlyph';

const GROUP = 'divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';

const useBalanceText = (now: number) => {
  const { t, i18n } = useTranslation();
  const quota = useQuotaText(now);
  const money = (value: number, currency: string) => formatMoney(value, currency, i18n.language);
  const day = (at: number) => {
    const date = new Date(at);
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
  };
  /** Why nothing was read. Of several keys on a relay, the row of the refused one says that it was. */
  const failure = (account: BalanceAccount): string => {
    const refusedOne = account.kind === 'relay' && account.sources.length > 1 && account.error_key === 'models.balance.error.refused';
    return t(((refusedOne ? null : account.error_key) ?? 'models.balance.error.unavailable') as never) as string;
  };
  /** 「余额 $128.40，约够 9 天。」, or what the last try could not say. */
  const state = (account: BalanceAccount): string => {
    const read = account.fetched_at === null ? null : quota.ago(Date.parse(account.fetched_at));
    const fresh = freshBalances(account);
    if (account.state === 'error' || read === null) return failure(account);
    const kept = shownBalances(account);
    if (fresh.length === 0 && kept.length > 0) {
      return t('settings.models.balance.state.amountOld', {
        amount: formatNameList(kept.map((item) => money(item.amount, item.currency)), i18n.language),
        ago: quota.ago(Math.min(...kept.map((item) => Date.parse(item.fetched_at)))),
      }) as string;
    }
    if (account.state === 'stale') return t('settings.models.balance.state.stale', { ago: read }) as string;
    if (fresh.length === 0) {
      if (account.sources.every((source) => source.limits.length === 0)) return t('settings.models.balance.state.nothing') as string;
      return t(account.sources.length === 1 ? 'settings.models.balance.state.limitsOnlyOne' : 'settings.models.balance.state.limitsOnly') as string;
    }
    const amount = formatNameList(fresh.map((item) => money(item.amount, item.currency)), i18n.language);
    const days = fresh.length === 1 ? balanceDays(fresh[0]) : null;
    return (days === null
      ? t('settings.models.balance.state.amount', { amount })
      : days === 0
        ? t('settings.models.balance.state.amountUnderADay', { amount })
        : t('settings.models.balance.state.amountDays', { amount, count: days })) as string;
  };
  const left = (limit: BalanceLimit): string | null => {
    const pct = limitLeftPct(limit, now);
    if (pct === null) return null;
    return (pct <= 0 ? t('settings.models.balance.limit.spent') : t('settings.models.balance.limit.left', { pct })) as string;
  };
  const limitName = (limit: BalanceLimit) => t(`settings.models.balance.limit.${limit.period}` as never) as string;
  /** The words of a limit's row, as they stand inside a sentence. */
  const leftInline = (limit: BalanceLimit, currency: string | null): string => {
    const pct = limitLeftPct(limit, now);
    if (pct === null) return t('settings.models.balance.limit.unlimitedInline', { used: money(limit.used ?? 0, currency ?? 'USD') }) as string;
    return (pct === 0 ? t('settings.models.balance.limit.spentInline') : t('settings.models.balance.limit.left', { pct })) as string;
  };
  /** The answer to 「check again」 for a screen reader. No age in it: a text that grows older would be read out again every minute. */
  const spoken = (account: BalanceAccount, failed: boolean): string => {
    if (failed) return t('models.balance.error.unavailable') as string;
    if (account.state !== 'ok') return failure(account);
    if (freshBalances(account).length > 0) return state(account);
    if (account.balances.length > 0) return t('models.balance.error.unavailable') as string;
    if (account.kind === 'relay') return state(account);
    const limits = account.sources.flatMap((source) => source.limits.map((limit) => `${limitName(limit)} ${leftInline(limit, source.currency)}`));
    return limits.length > 0 ? formatNameList(limits, i18n.language) : t('settings.models.balance.unsupported') as string;
  };
  /** 「21:30 重置」, or 「21:30 恢复」 for one that is used up; null when that time is unknown or past. */
  const resets = (limit: BalanceLimit): string | null => {
    const at = limit.resets_at === null ? NaN : Date.parse(limit.resets_at);
    if (!(at > now)) return null;
    const time = resetClock(at, now, i18n.language, (clock) => t('settings.models.balance.limit.tomorrow', { time: clock }) as string);
    return t(limitLeftPct(limit, now) === 0 ? 'settings.models.balance.limit.back' : 'settings.models.balance.limit.resets', { time }) as string;
  };
  /** 「每周 14% 剩余，周三 14:00 重置。」: what a provider without a balance says under its name. */
  const limitState = (source: BalanceSource): string | null => {
    if (source.limits.length === 0) return t('settings.models.balance.unsupported') as string;
    const limit = tightestLimit(source, now);
    if (limit === null) return null;
    const said = { name: limitName(limit), left: leftInline(limit, source.currency) };
    const clock = resets(limit);
    return (clock === null
      ? t('settings.models.balance.state.limit', said)
      : t('settings.models.balance.state.limitClock', { ...said, clock })) as string;
  };
  return { t, i18n, quota, money, day, state, left, limitName, limitState, resets, spoken };
};

type BalanceText = ReturnType<typeof useBalanceText>;

const Fact: React.FC<{ label: React.ReactNode; tone?: 'bad' | 'warn'; children: React.ReactNode }> = ({ label, tone, children }) => (
  <div className="flex min-h-12 items-center gap-3 px-3.5 py-2.5">
    <span className="min-w-0 flex-1 text-sm text-foreground">{label}</span>
    <span className={cn('shrink-0 text-right text-sm tabular-nums', tone === 'bad' ? 'text-destructive-ink' : tone === 'warn' ? 'model-hub-accent-ink--gold' : 'text-muted')}>{children}</span>
  </div>
);

/** How old the figures are, and asking again. While it asks, the figures stay. */
const Asked: React.FC<{ account: BalanceAccount; balance: BalanceRead; text: BalanceText }> = ({ account, balance, text }) => {
  const { t, quota, spoken } = text;
  const [asked, setAsked] = React.useState(false);
  const at = account.fetched_at === null ? null : Date.parse(account.fetched_at);
  const missed = balance.failed || account.state !== 'ok';
  return (
    <div className="flex items-center justify-between gap-3 px-1">
      {/* Only the answer to 「check again」 is announced, not the age as it grows. */}
      <span className="sr-only" role="status">
        {asked && !balance.refreshing && spoken(account, balance.failed)}
      </span>
      <span className="min-w-0 text-xs text-muted">
        {at !== null && t(missed ? 'settings.models.balance.asked.missed' : 'settings.models.balance.asked.at', { ago: quota.ago(at) })}
      </span>
      <Button variant="secondary" size="xs" className="shrink-0" disabled={balance.refreshing} aria-busy={balance.refreshing} onClick={() => { setAsked(true); void balance.refresh(); }}>
        <RefreshCw aria-hidden className={cn(balance.refreshing && 'animate-spin')} />
        {t('settings.models.balance.asked.again')}
      </Button>
    </div>
  );
};

const LimitRow: React.FC<{ limit: BalanceLimit; currency: string; now: number; text: BalanceText }> = ({ limit, currency, now, text }) => {
  const { t, money } = text;
  const left = limitLeftPct(limit, now);
  const label = text.limitName(limit);
  if (left === null) {
    return <Fact label={label}>{t('settings.models.balance.limit.unlimited', { used: money(limit.used ?? 0, currency) })}</Fact>;
  }
  const spent = left <= 0;
  const resets = text.resets(limit);
  return (
    <div className="flex flex-col gap-1.5 px-3.5 py-3">
      <span className="flex items-center justify-between gap-2">
        <span className="min-w-0 truncate text-sm text-foreground">{label}</span>
        <span className={cn('shrink-0 text-xs font-semibold', spent ? 'text-destructive-ink' : left <= 20 ? 'model-hub-accent-ink--gold' : 'text-foreground')}>
          {text.left(limit)}
        </span>
      </span>
      <span
        className="block h-1.5 overflow-hidden rounded-full bg-wash"
        role="meter"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={100 - left}
        aria-label={t('settings.models.quota.meter', { label, pct: 100 - left }) as string}
      >
        <span className={cn('block h-full rounded-full', spent ? 'bg-destructive' : left <= 20 ? 'bg-gold' : 'bg-mint')} style={{ width: `${100 - left}%` }} />
      </span>
      {limitWasReset(limit, now)
        ? <span className="text-xs text-muted">{t('settings.models.quota.reset.done')}</span>
        : resets !== null && (
          <span className={cn('self-end text-xs tabular-nums', spent ? 'font-medium text-destructive-ink' : 'text-muted')}>
            {resets}
          </span>
        )}
    </div>
  );
};

/** One key's limits and its end; nothing when the relay told neither. */
const KeyFacts: React.FC<{ source: BalanceSource; title: string; now: number; text: BalanceText; /** The age stands beside it already. */ dated?: boolean }> = ({ source, title, now, text, dated }) => {
  const { t, day, quota } = text;
  const expiry = keyExpiry(source, now);
  if (source.limits.length === 0 && expiry === null) return null;
  return (
    <section className="flex flex-col gap-1.5" data-balance-key={source.source_id}>
      <PageSectionTitle title={title} />
      <div className={GROUP}>
        {/* Another key's answer does not make this one's figures new. */}
        {!dated && source.state === 'stale' && source.fetched_at !== null && (
          <p className="px-3.5 py-2.5 text-xs text-muted">{t('settings.models.balance.asked.missed', { ago: quota.ago(Date.parse(source.fetched_at)) })}</p>
        )}
        {source.limits.map((limit) => <LimitRow key={limit.period} limit={limit} currency={source.currency ?? 'USD'} now={now} text={text} />)}
        {expiry && (
          <Fact label={t('settings.models.balance.expiry.label')} tone={expiry.kind === 'past' ? 'bad' : expiry.kind === 'soon' ? 'warn' : undefined}>
            {expiry.kind === 'never'
              ? t('settings.models.balance.expiry.never')
              : expiry.kind === 'past'
                ? t('settings.models.balance.expiry.past')
                : expiry.kind === 'soon'
                  ? t('settings.models.balance.expiry.soon', { count: expiry.days })
                  : day(expiry.at)}
          </Fact>
        )}
      </div>
    </section>
  );
};

const Head: React.FC<{ tile: React.ReactNode; title: string; small?: string; headingRef?: React.Ref<HTMLHeadingElement>; state: string | null }> = ({ tile, title, small, headingRef, state }) => (
  <header className={cn('flex gap-3', state ? 'items-start' : 'items-center')}>
    <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-edge bg-field text-foreground">{tile}</span>
    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
      <div className="flex min-w-0 items-baseline gap-1.5">
        <h1 ref={headingRef} tabIndex={-1} className={cn('text-lg font-bold text-foreground outline-none', small ? 'shrink-0' : 'min-w-0 truncate')} title={title}>{title}</h1>
        {small && <span className="min-w-0 truncate text-xs text-muted" title={small}>{small}</span>}
      </div>
      {state && <p className="text-xs leading-snug text-muted">{state}</p>}
    </div>
  </header>
);

/** What 30 days of use cost at list price; it leads to 用量 where the caller has a way there. */
const MonthUse: React.FC<{ sourceId: string; readMonth: () => Promise<UsageReport>; onOpen?: () => void; text: BalanceText }> = ({ sourceId, readMonth, onOpen, text }) => {
  const { t, money } = text;
  const cost = useMonthCost(sourceId, readMonth);
  if (cost === null) return null;
  const unpriced = cost.usd === 0 && cost.excluded;
  // Use without a price is named below the label; any other gap is said by the amount itself.
  const value = cost.lowerBound && !cost.excluded ? 'settings.models.balance.monthAtLeast' : 'settings.models.balance.monthValue';
  const row = <>
    <span className="flex min-w-0 flex-1 flex-col">
      <span className="text-sm text-foreground">{t('settings.models.balance.monthUsed')}</span>
      {cost.excluded && !unpriced && <span className="text-xs text-muted">{t('settings.models.balance.partlyUnpriced')}</span>}
    </span>
    <span className="shrink-0 text-sm tabular-nums text-muted">
      {unpriced ? t('settings.models.quota.value.noPrice') : t(value, { amount: money(cost.usd, 'USD') })}
    </span>
  </>;
  const shape = 'flex min-h-12 w-full items-center gap-3 px-3.5 py-2.5 text-left';
  return (
    <div className={GROUP}>
      {onOpen
        ? <button type="button" onClick={onOpen} className={cn(shape, 'hover:bg-wash')}>{row}<ChevronRight aria-hidden className="model-hub-ink-muted-b3 size-4 shrink-0" /></button>
        : <div className={shape}>{row}</div>}
    </div>
  );
};

export const RelayBalance: React.FC<{
  account: BalanceAccount;
  balance: BalanceRead;
  sources: readonly Source[];
  onOpenSource: (sourceId: string) => void;
  headingRef?: React.Ref<HTMLHeadingElement>;
  /** Fixes the clock; the panel ticks its own when absent. */
  now?: number;
}> = ({ account, balance, sources, onOpenSource, headingRef, now: fixedNow }) => {
  const ticking = useVisibleNow();
  const now = fixedNow ?? ticking;
  const text = useBalanceText(now);
  const { t, quota, money, state } = text;
  // An old balance is in the sentence; it needs a row only beside one that is fresh.
  const old = freshBalances(account).length > 0 ? account.balances.filter((item) => item.state === 'stale') : [];
  const byId = new Map(sources.map((source) => [source.id, source]));
  const single = account.sources.length === 1;
  return (
    <div className="flex min-w-0 flex-col gap-5" data-balance-account={account.id}>
      <Head headingRef={headingRef} tile={<ArrowLeftRight aria-hidden className="size-5" />} title={t('settings.models.balance.relay') as string} small={account.host} state={state(account)} />
      {old.length > 0 && (
        <div className={GROUP}>
          {old.map((item) => (
            <Fact
              key={`${item.currency}:${item.source_ids[0]}`}
              label={<>{t('settings.models.balance.title')}<span className="ml-2 text-xs text-muted">{t('settings.models.balance.asked.at', { ago: quota.ago(Date.parse(item.fetched_at)) })}</span></>}
            >
              {money(item.amount, item.currency)}
            </Fact>
          ))}
        </div>
      )}
      {account.sources.map((source) => (
        <KeyFacts key={source.source_id} source={source} title={t(single ? 'settings.models.balance.thisKey' : 'settings.models.balance.keyOf', { name: source.display_name }) as string} now={now} text={text} />
      ))}
      <section className="flex flex-col gap-1.5">
        <PageSectionTitle title={t('settings.models.balance.relaySources') as string} />
        <div className={GROUP}>
          {account.sources.map((source) => {
            // A relay that did not answer says so once, above; here only what is wrong with one key.
            const wrong = keyRefused(source) || (account.state === 'ok' && source.state !== 'ok' && source.error_key !== null);
            const models = byId.get(source.source_id)?.models.filter((model) => !model.retired) ?? [];
            return (
              <button key={source.source_id} type="button" onClick={() => onOpenSource(source.source_id)} className="flex w-full min-w-0 items-center gap-3 px-3.5 py-3 text-left hover:bg-wash">
                <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-edge bg-field text-foreground"><VendorGlyph vendor={source.vendor} className="size-5" /></span>
                <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                  <span className="truncate text-base font-semibold text-foreground">{source.display_name}</span>
                  <span className={cn('truncate text-xs', wrong ? 'model-hub-accent-ink--gold' : 'text-muted')}>
                    {wrong
                      ? t(source.error_key as never)
                      : models.length > 0 && (models.length === 1
                        ? models[0].id
                        : t('settings.models.balance.models', { model: models[0].id, count: models.length }))}
                  </span>
                </span>
                {!wrong && <span className="flex shrink-0 flex-col items-end gap-0.5 text-xs tabular-nums text-muted">
                  {source.today_spend !== null && <span>{t('settings.models.balance.today', { amount: money(source.today_spend, source.currency ?? 'USD') })}</span>}
                  {source.month_spend !== null && <span>{t('settings.models.balance.month', { amount: money(source.month_spend, source.currency ?? 'USD') })}</span>}
                </span>}
                <ChevronRight aria-hidden className="model-hub-ink-muted-b3 size-4 shrink-0" />
              </button>
            );
          })}
        </div>
      </section>
      <Asked account={account} balance={balance} text={text} />
    </div>
  );
};

export const DirectBalance: React.FC<{
  account: BalanceAccount;
  balance: BalanceRead;
  readMonth: () => Promise<UsageReport>;
  onOpenUsage: () => void;
  headingRef?: React.Ref<HTMLHeadingElement>;
  now?: number;
}> = ({ account, balance, readMonth, onOpenUsage, headingRef, now: fixedNow }) => {
  const ticking = useVisibleNow();
  const now = fixedNow ?? ticking;
  const text = useBalanceText(now);
  const { t, i18n, money, state } = text;
  const source = account.sources[0];
  const [first, ...others] = shownBalances(account);
  // As drawn: the sentence speaks of the first balance; another currency is a row of its own.
  const main = { ...account, balances: first === undefined ? [] : [first] };
  const said = account.state === 'error' || first !== undefined
    ? formatSentences([
      state(main),
      ...(first !== undefined && first.daily_fall !== null && account.state === 'ok'
        ? [t(coversAWeek(first) ? 'settings.models.balance.dailyFallWeek' : 'settings.models.balance.dailyFall', { amount: money(first.daily_fall, first.currency) }) as string]
        : []),
    ], i18n.language)
    : account.state === 'ok' ? text.limitState(source) : null;
  return (
    <div className="flex min-w-0 flex-col gap-5" data-balance-account={account.id}>
      <Head headingRef={headingRef} tile={<VendorGlyph vendor={source.vendor} className="size-5" />} title={account.display_name ?? source.display_name} state={said} />
      {account.state === 'stale' && account.sources.some(keyRefused) && <p className="model-hub-accent-ink--gold text-xs">{t('models.balance.error.refused')}</p>}
      {first !== undefined && (
        <div className={GROUP}>
          <Fact label={t('settings.models.balance.part.total')}>{money(first.amount, first.currency)}</Fact>
          {first.topped_up !== null && <Fact label={t('settings.models.balance.part.toppedUp')}>{money(first.topped_up, first.currency)}</Fact>}
          {first.granted !== null && <Fact label={t('settings.models.balance.part.granted')}>{money(first.granted, first.currency)}</Fact>}
          {others.map((item) => <Fact key={item.currency} label={t('settings.models.balance.part.other')}>{money(item.amount, item.currency)}</Fact>)}
        </div>
      )}
      {account.sources.map((item) => <KeyFacts key={item.source_id} source={item} title={t(item.basis === 'plan' ? 'settings.models.balance.plan' : 'settings.models.balance.thisKey') as string} now={now} text={text} dated />)}
      <MonthUse sourceId={source.source_id} readMonth={readMonth} onOpen={onOpenUsage} text={text} />
      <Asked account={main} balance={balance} text={text} />
    </div>
  );
};

/** A provider without a balance to show: which of the two it is, and what was used. */
export const NoBalance: React.FC<{
  source: Source;
  readMonth: () => Promise<UsageReport>;
  headingRef?: React.Ref<HTMLHeadingElement>;
}> = ({ source, readMonth, headingRef }) => {
  const text = useBalanceText(useVisibleNow());
  return (
    <div className="flex min-w-0 flex-col gap-5">
      <Head
        headingRef={headingRef}
        tile={<VendorGlyph vendor={source.vendor} className="size-5" />}
        title={source.display_name}
        state={text.t(providerTellsNoBalance(source) ? 'settings.models.balance.untold' : 'settings.models.balance.unsupported') as string}
      />
      <MonthUse sourceId={source.id} readMonth={readMonth} text={text} />
    </div>
  );
};
