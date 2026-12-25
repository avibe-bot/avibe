// 余额, cases the balance pages (ui/design: models/balance/*) draw otherwise today, proposed in the form
// of those pages. For pictures the owner decides on; the builder of the balance pages builds what he nods
// to into the shipped component, and this kit goes then.
//   RelayCase    a relay opened: its state line, an old balance, one block per key, who draws on it
//   DirectCase   a provider asked directly that tells limits and no balance
// The words are the product's own wherever it has them. NEW: a key's block named 「{来源} 的密钥」, a
// plan's block named 「套餐」, a state line made of the tightest limit, 「这把密钥被拒绝了」, and an old
// balance whose amount stays in the state line (the row with its age only where two wallets stand on
// one relay, one read and one not).
// Static: no handlers, no effects. Draft copy, inline in both languages.
import type { ReactNode } from 'react';
import { ArrowLeftRight, ChevronRight, RefreshCw } from 'lucide-react';
import clsx from 'clsx';

import { VendorGlyph } from '@/components/settings/models/vendorGlyph';
import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';

import { useDraft } from './draft';

type Draft = ReturnType<typeof useDraft>;

const group = 'divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';
const Arrow = () => <ChevronRight aria-hidden className="size-4 shrink-0 text-muted/70" />;

const tone = (leftPct: number) => (leftPct <= 0 ? 'empty' : leftPct <= 20 ? 'low' : 'ok');
const TONE_TEXT = { empty: 'text-destructive-ink', low: 'text-gold-ink', ok: 'text-foreground' } as const;
const TONE_BAR = { empty: 'bg-destructive', low: 'bg-gold', ok: 'bg-mint' } as const;
const leftText = (t: Draft, leftPct: number) => (leftPct <= 0 ? t('已用完', 'Used up') : t(`${leftPct}% 剩余`, `${leftPct}% left`));

const Tile = ({ vendor }: { vendor?: string }) => (
  <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-edge bg-field text-foreground">
    {vendor ? <VendorGlyph vendor={vendor} className="size-5" /> : <ArrowLeftRight aria-hidden className="size-5" />}
  </span>
);

const Head = ({ vendor, title, small, state }: { vendor?: string; title: string; small?: string; state?: string }) => (
  <div className={clsx('flex gap-3', state ? 'items-start' : 'items-center')}>
    <Tile vendor={vendor} />
    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
      <div className="flex min-w-0 items-baseline gap-1.5">
        <span className="shrink-0 text-lg font-bold text-foreground">{title}</span>
        {small ? <span className="min-w-0 truncate text-xs text-muted">{small}</span> : null}
      </div>
      {state ? <p className="text-xs leading-snug text-muted">{state}</p> : null}
    </div>
  </div>
);

const Fact = ({ label, value, warn }: { label: ReactNode; value: ReactNode; warn?: boolean }) => (
  <div className="flex min-h-12 items-center gap-3 px-3.5 py-2.5">
    <span className="min-w-0 flex-1 text-sm text-foreground">{label}</span>
    <span className={clsx('shrink-0 text-sm tabular-nums', warn ? 'text-gold-ink' : 'text-muted')}>{value}</span>
  </div>
);

export interface CaseLimit {
  /** 「5 小时」, 「每周」: the product's own names. */
  window: string;
  /** Absent: the host set no limit here and told only what was used. */
  leftPct?: number;
  /** Absent: the host told no reset time. */
  resets?: string;
  /** With no limit: what was used. */
  used?: string;
}

function LimitRow({ limit }: { limit: CaseLimit }) {
  const t = useDraft();
  if (limit.leftPct === undefined) return <Fact label={limit.window} value={t(`不限，已用 ${limit.used}`, `Unlimited, ${limit.used} used`)} />;
  const kind = tone(limit.leftPct);
  return (
    <div className="flex flex-col gap-1.5 px-3.5 py-3">
      <span className="flex items-center justify-between gap-2">
        <span className="text-sm text-foreground">{limit.window}</span>
        <span className={clsx('shrink-0 text-xs font-semibold', TONE_TEXT[kind])}>{leftText(t, limit.leftPct)}</span>
      </span>
      <span className="block h-1.5 overflow-hidden rounded-full bg-wash">
        <span className={clsx('block h-full rounded-full', TONE_BAR[kind])} style={{ width: `${Math.min(100, 100 - limit.leftPct)}%` }} />
      </span>
      {limit.resets ? (
        <span className={clsx('self-end text-xs tabular-nums', kind === 'empty' ? 'font-medium text-destructive-ink' : 'text-muted')}>
          {kind === 'empty' ? t(`${limit.resets} 恢复`, `back ${limit.resets}`) : t(`${limit.resets} 重置`, `resets ${limit.resets}`)}
        </span>
      ) : null}
    </div>
  );
}

export interface CaseKey {
  /** The block's heading. */
  title: string;
  limits: CaseLimit[];
  /** A date, 「不过期」, or 「还有 5 天到期」 (then `soon`). Absent: the host does not say. */
  expires?: string;
  soon?: boolean;
}

function KeyBlock({ block }: { block: CaseKey }) {
  const t = useDraft();
  return (
    <section className="flex flex-col gap-1.5">
      <PageSectionTitle title={block.title} />
      <div className={group}>
        {block.limits.map((limit) => (
          <LimitRow key={limit.window} limit={limit} />
        ))}
        {block.expires ? <Fact label={t('到期', 'Expires')} value={block.expires} warn={block.soon} /> : null}
      </div>
    </section>
  );
}

/** How old the figures are, and asking again. `missed`: the last try got nothing. */
function Asked({ age, missed }: { age: string; missed?: boolean }) {
  const t = useDraft();
  return (
    <div className="flex items-center justify-between gap-3 px-1">
      <span className="min-w-0 text-xs text-muted">{missed ? t(`没查到，还是 ${age}的数字`, `Could not be read; still the figures from ${age}`) : t(`${age}读的`, `Read ${age}`)}</span>
      <Button variant="secondary" size="xs" className="shrink-0">
        <RefreshCw />
        {t('重新查询', 'Ask again')}
      </Button>
    </div>
  );
}

export interface CaseSource {
  vendor: string;
  name: string;
  models?: string;
  today?: string;
  month?: string;
  /** What is wrong with this key, in the product's words; then the row has no figures. */
  wrong?: string;
}

/** A relay opened, in the order he saw: the state line, the keys' blocks, who draws on it, the age. */
export function RelayCase({ host, state, old, keys = [], sources, age, missed }: {
  host: string;
  state: string;
  /** A balance not read at the last try: a row of its own, with its age. */
  old?: { amount: string; age: string };
  keys?: CaseKey[];
  sources: CaseSource[];
  age: string;
  missed?: boolean;
}) {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-5 py-2">
      <Head title={t('中转站', 'Relay')} small={host} state={state} />
      {old ? (
        <div className={group}>
          <Fact
            label={
              <>
                {t('余额', 'Balance')}
                <span className="ml-2 text-xs text-muted">{t(`${old.age}读的`, `Read ${old.age}`)}</span>
              </>
            }
            value={old.amount}
          />
        </div>
      ) : null}
      {keys.map((block) => (
        <KeyBlock key={block.title} block={block} />
      ))}
      <section className="flex flex-col gap-1.5">
        <PageSectionTitle title={t('用这个中转站的来源', 'Sources on this relay')} />
        <div className={group}>
          {sources.map((source) => (
            <div key={source.name} className="flex items-center gap-3 px-3.5 py-3">
              <Tile vendor={source.vendor} />
              <span className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="truncate text-base font-semibold text-foreground">{source.name}</span>
                {source.wrong ? <span className="truncate text-xs text-gold-ink">{source.wrong}</span> : <span className="truncate text-xs text-muted">{source.models}</span>}
              </span>
              {source.wrong ? null : (
                <span className="flex shrink-0 flex-col items-end gap-0.5 text-xs tabular-nums text-muted">
                  <span>{t(`今天 ${source.today}`, `today ${source.today}`)}</span>
                  <span>{t(`近 30 天 ${source.month}`, `30 days ${source.month}`)}</span>
                </span>
              )}
              <Arrow />
            </div>
          ))}
        </div>
      </section>
      <Asked age={age} missed={missed} />
    </div>
  );
}

export interface CaseProvider {
  vendor: string;
  name: string;
  /** The line under the name. Absent: the name stands alone, as the page that ships has it today. */
  state?: string;
  block: CaseKey;
  /** 「约 $36.40（按标价估）」 */
  month: string;
  age: string;
}

/** Providers asked directly that tell limits and no balance, one under the other as in the scene he saw. */
export function DirectCase({ providers }: { providers: CaseProvider[] }) {
  const t = useDraft();
  return (
    <div className="flex flex-col gap-5 py-2">
      {providers.map((provider, index) => (
        <div key={provider.name} className="flex flex-col gap-5">
          {index > 0 ? <div className="h-px bg-border" /> : null}
          <Head vendor={provider.vendor} title={provider.name} state={provider.state} />
          <KeyBlock block={provider.block} />
          <div className={group}>
            <div className="flex min-h-12 items-center gap-3 px-3.5 py-2.5">
              <span className="min-w-0 flex-1 text-sm text-foreground">{t('近 30 天用了', 'Used in 30 days')}</span>
              <span className="shrink-0 text-sm tabular-nums text-muted">{provider.month}</span>
              <Arrow />
            </div>
          </div>
          <Asked age={provider.age} />
        </div>
      ))}
    </div>
  );
}
