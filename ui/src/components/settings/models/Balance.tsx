// 余额 — what is left where a key is paid per use (`balance-summary.schema.json`).
// ui/design: models/balance/relay, models/balance/direct (approved by the owner 2026-12-24).
//
// `RelayBalance` is one relay opened: its wallet, the keys' limits, and who draws
// on it. `SourceBalance` is the block in a direct source's own detail. Every
// figure is the host's own; nothing here is added up or converted.
import * as React from 'react';
import { useTranslation } from 'react-i18next';
import { ArrowLeftRight, ChevronRight, RefreshCw } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { useVisibleNow } from '@/lib/useVisibleNow';
import { cn } from '@/lib/utils';
import {
  balanceDays,
  balanceIsLow,
  formatMoney,
  freshBalances,
  keyExpiry,
  keyRefused,
  limitLeftPct,
  limitWasReset,
  shownBalances,
  sourceBalance,
} from './balanceProjection';
import { formatNameList } from './format';
import type { BalanceAccount, BalanceLimit, BalanceSource, BalanceSummary, Source, UsageReport } from './types';
import { TimeHint } from './TimeHint';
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
  /** 「余额 $128.40，约够 9 天。」, or what the last try could not say. */
  const state = (account: BalanceAccount): string => {
    const read = account.fetched_at === null ? null : quota.ago(Date.parse(account.fetched_at));
    const fresh = freshBalances(account);
    if (account.state === 'error' || read === null) return t((account.error_key ?? 'models.balance.error.unavailable') as never) as string;
    if (account.state === 'stale') return t('settings.models.balance.state.stale', { ago: read }) as string;
    if (fresh.length === 0) {
      if (account.balances.length > 0) return t('settings.models.balance.state.stale', { ago: quota.ago(Date.parse(account.balances[0].fetched_at)) }) as string;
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
  /** The answer to 「check again」 for a screen reader. No age in it: a text that grows older would be read out again every minute. */
  const spoken = (account: BalanceAccount, failed: boolean): string => {
    if (failed || account.state !== 'ok') return t(((failed ? null : account.error_key) ?? 'models.balance.error.unavailable') as never) as string;
    if (freshBalances(account).length > 0) return state(account);
    if (account.balances.length > 0) return t('models.balance.error.unavailable') as string;
    if (account.kind === 'relay') return state(account);
    return formatNameList(account.sources.flatMap((source) => source.limits).map((limit) => `${limitName(limit)} ${left(limit) ?? ''}`.trim()), i18n.language);
  };
  return { t, i18n, quota, money, day, state, left, limitName, spoken };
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
    <div className="flex items-center justify-between gap-3">
      {/* Only the answer to 「check again」 is announced, not the age as it grows. */}
      <span className="sr-only" role="status">
        {asked && !balance.refreshing && spoken(account, balance.failed)}
      </span>
      <span className="min-w-0 text-xs text-muted">
        {at !== null && <TimeHint
          text={t(missed ? 'settings.models.balance.asked.missed' : 'settings.models.balance.asked.at', { ago: quota.ago(at) }) as string}
          exact={quota.exact(at)}
        />}
      </span>
      <Button variant="secondary" size="xs" className="shrink-0" disabled={balance.refreshing} aria-busy={balance.refreshing} onClick={() => { setAsked(true); void balance.refresh(); }}>
        <RefreshCw aria-hidden className={cn(balance.refreshing && 'animate-spin')} />
        {t('settings.models.balance.asked.again')}
      </Button>
    </div>
  );
};

const LimitRow: React.FC<{ limit: BalanceLimit; currency: string; now: number; text: BalanceText }> = ({ limit, currency, now, text }) => {
  const { t, quota, money } = text;
  const left = limitLeftPct(limit, now);
  const label = text.limitName(limit);
  if (left === null) {
    return <Fact label={label}>{t('settings.models.balance.limit.unlimited', { used: money(limit.used ?? 0, currency) })}</Fact>;
  }
  const spent = left <= 0;
  const resetsAt = limit.resets_at === null ? null : Date.parse(limit.resets_at);
  const resets = resetsAt !== null && resetsAt > now ? resetsAt : null;
  const amounts = limitWasReset(limit, now)
    ? t('settings.models.quota.reset.done')
    : limit.limit !== null && limit.used !== null
      ? t('settings.models.balance.limit.of', { used: money(limit.used, currency), limit: money(limit.limit, currency) })
      : null;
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
      {(amounts !== null || resets !== null) && <span className="flex justify-between gap-2 text-xs text-muted">
        <span className="min-w-0 truncate tabular-nums">{amounts}</span>
        {resets !== null && (
          <span className={cn('shrink-0', spent && 'font-medium text-destructive-ink')}>
            <TimeHint text={t(spent ? 'settings.models.balance.limit.back' : 'settings.models.quota.reset.in', { duration: quota.duration(resets - now) }) as string} exact={quota.exact(resets)} />
          </span>
        )}
      </span>}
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
                  ? <TimeHint text={t('settings.models.balance.expiry.soon', { count: expiry.days }) as string} exact={day(expiry.at)} />
                  : day(expiry.at)}
          </Fact>
        )}
      </div>
    </section>
  );
};

const amountTone = (account: BalanceAccount) => (freshBalances(account).some(balanceIsLow) ? 'text-destructive-ink' : 'text-muted');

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
  const old = account.balances.filter((item) => item.state === 'stale');
  const byId = new Map(sources.map((source) => [source.id, source]));
  const single = account.sources.length === 1;
  return (
    <div className="flex min-w-0 flex-col gap-5" data-balance-account={account.id}>
      <header className="flex items-start gap-3 pr-8">
        <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-edge bg-field text-foreground"><ArrowLeftRight aria-hidden className="size-5" /></span>
        <div className="flex min-w-0 flex-1 flex-col gap-0.5">
          <div className="flex min-w-0 items-baseline gap-1.5">
            <h2 ref={headingRef} tabIndex={-1} className="shrink-0 text-lg font-bold text-foreground outline-none">{t('settings.models.balance.relay')}</h2>
            <span className="min-w-0 truncate text-xs text-muted" title={account.host}>{account.host}</span>
          </div>
          <p className={cn('text-xs leading-snug', account.state === 'ok' ? amountTone(account) : 'text-muted')}>{state(account)}</p>
        </div>
      </header>
      {old.length > 0 && (
        <div className={GROUP}>
          {old.map((item) => (
            <Fact
              key={`${item.currency}:${item.source_ids[0]}`}
              label={<>{t('settings.models.balance.title')}<span className="ml-2 text-xs text-muted">{t('settings.models.balance.asked.at', { ago: quota.ago(Date.parse(item.fetched_at)) })}</span></>}
              tone={balanceIsLow(item) ? 'bad' : undefined}
            >
              {money(item.amount, item.currency)}
            </Fact>
          ))}
        </div>
      )}
      {account.sources.map((source) => (
        <KeyFacts key={source.source_id} source={source} title={single ? t('settings.models.balance.thisKey') as string : source.display_name} now={now} text={text} />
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
                <ChevronRight aria-hidden className="size-4 shrink-0 text-muted" />
              </button>
            );
          })}
        </div>
      </section>
      <Asked account={account} balance={balance} text={text} />
    </div>
  );
};

export const SourceBalance: React.FC<{
  sourceId: string;
  balance: BalanceRead;
  readMonth: () => Promise<UsageReport>;
  onOpenUsage?: () => void;
  now?: number;
}> = ({ sourceId, balance, readMonth, onOpenUsage, now: fixedNow }) => {
  const found = sourceBalance(balance.summary as BalanceSummary | null, sourceId);
  const { t } = useTranslation();
  if (found === null && balance.summary === null && balance.failed) {
    return (
      <section className="flex shrink-0 items-center justify-between gap-3 border-b border-border px-5 py-3 text-sm" data-source-balance="unread">
        <p className="text-muted" role="status">{t('models.balance.error.unavailable')}</p>
        <Button variant="secondary" size="xs" className="shrink-0" disabled={balance.refreshing} onClick={() => void balance.refresh()}>{t('settings.models.balance.asked.again')}</Button>
      </section>
    );
  }
  return found === null ? null : <SourceBalanceBlock found={found} sourceId={sourceId} balance={balance} readMonth={readMonth} onOpenUsage={onOpenUsage} now={fixedNow} />;
};

const SourceBalanceBlock: React.FC<{
  found: NonNullable<ReturnType<typeof sourceBalance>>;
  sourceId: string;
  balance: BalanceRead;
  readMonth: () => Promise<UsageReport>;
  onOpenUsage?: () => void;
  now?: number;
}> = ({ found, sourceId, balance, readMonth, onOpenUsage, now: fixedNow }) => {
  const ticking = useVisibleNow();
  const text = useBalanceText(fixedNow ?? ticking);
  const { t, money, state } = text;
  const cost = useMonthCost(sourceId, readMonth);
  const unpriced = cost !== null && cost.usd === 0 && cost.excluded;
  const account = found.kind === 'account' ? found.account : null;
  const shown = account === null ? [] : shownBalances(account);
  const only = shown.length === 1 ? shown[0] : null;
  return (
    <section className="flex shrink-0 flex-col gap-2 border-b border-border px-5 py-3 text-sm" data-source-balance={found.kind} aria-label={t(account !== null && account.balances.length === 0 ? 'settings.models.balance.thisKey' : 'settings.models.balance.title') as string}>
      {account === null
        ? <p className="text-muted">{t('settings.models.balance.unsupported')}</p>
        : <>
            {(account.state === 'error' || shown.length > 0) && <p className={cn('font-medium', amountTone(account) === 'text-muted' ? 'text-foreground' : 'text-destructive-ink')}>
              {state(account)}
              {only?.daily_fall != null && account.state === 'ok' && <span className="ml-1 font-normal text-muted">{t('settings.models.balance.dailyFall', { amount: money(only.daily_fall, only.currency) })}</span>}
            </p>}
            {account.state === 'stale' && account.sources.some(keyRefused) && <p className="model-hub-accent-ink--gold text-xs">{t('models.balance.error.refused')}</p>}
            {/* A lone total is already in the sentence, unless that says it could not be read. */}
            {(only === null || only.topped_up !== null || only.granted !== null || account.state !== 'ok') && shown.map((item) => (
              <dl key={item.currency} className="flex flex-wrap gap-x-5 gap-y-1 text-xs text-muted">
                {[
                  ['total', item.amount] as const,
                  ...(item.topped_up !== null ? [['toppedUp', item.topped_up] as const] : []),
                  ...(item.granted !== null ? [['granted', item.granted] as const] : []),
                ].map(([key, amount]) => (
                  <div key={key} className="flex gap-1.5"><dt>{t(`settings.models.balance.part.${key}`)}</dt><dd className="tabular-nums text-foreground">{money(amount, item.currency)}</dd></div>
                ))}
              </dl>
            ))}
            {account.sources.map((source) => <KeyFacts key={source.source_id} source={source} title={t('settings.models.balance.thisKey') as string} now={fixedNow ?? ticking} text={text} dated />)}
          </>}
      {cost !== null && (
        <button type="button" disabled={!onOpenUsage} onClick={onOpenUsage} className="flex min-h-8 min-w-0 items-center gap-1 self-start text-left text-xs text-muted enabled:hover:text-foreground">
          <span>
            {unpriced
              ? t('settings.models.balance.monthNoPrice')
              : t(cost.lowerBound ? 'settings.models.balance.monthAtLeast' : 'settings.models.balance.monthAtList', { amount: money(cost.usd, 'USD') })}
            {cost.excluded && !unpriced && <span className="mr-1 inline-block">{t('settings.models.balance.partlyUnpriced')}</span>}
          </span>
          <ChevronRight aria-hidden className="size-3.5 shrink-0" />
        </button>
      )}
      {account !== null && <Asked account={account} balance={balance} text={text} />}
    </section>
  );
};
