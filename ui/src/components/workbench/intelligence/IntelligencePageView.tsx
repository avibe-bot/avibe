// Pure presentation view for 智能 (Intelligence). Props only; zero data hooks.
// ui/design: abilities/intelligence/*
import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { ArrowLeftRight, Bot as BotIcon, ChevronRight, Plus } from 'lucide-react';

import { formatMoney } from '@/components/settings/models/balanceProjection';
import { SourcePrivacyToggle, SourcePrivateValue } from '@/components/settings/models/SourcePrivacy';
import { useSourceDetailsHidden } from '@/components/settings/models/sourcePrivacyPreference';
import { VendorGlyph } from '@/components/settings/models/vendorGlyph';
import { Badge } from '@/components/ui/badge';
import { BotAvatar } from '@/components/ui/bot-avatar';
import { Button } from '@/components/ui/button';
import { PageSectionTitle } from '@/components/workbench/PageSectionTitle';
import { WorkbenchPageHeader } from '@/components/workbench/WorkbenchPageHeader';

import {
  formatAccountTag,
  formatAge,
  formatBalancePeriod,
  formatClock,
  formatGatewayStateText,
  formatPartnerModelLine,
  formatPartnerStoppedLine,
  formatPlan,
  formatShortQuotaWindow,
  formatSubtitleText,
  isPrivateAccountTag,
  looksLikeAddress,
} from './intelligenceCopy';
import {
  quotaTone,
  type IntelligenceBalanceRow,
  type IntelligenceGatewaySummary,
  type IntelligencePartnerRow,
  type IntelligenceQuotaRow,
  type IntelligenceSubtitle,
} from './intelligenceState';

const GROUP_CLASS =
  'card-rows divide-y divide-border overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0';

const ROW_BUTTON_CLASS =
  'relative flex w-full items-center gap-3 text-left transition hover:bg-surface-wash focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-mint/60';

const TONE_TEXT = {
  empty: 'text-destructive-ink',
  low: 'text-gold-ink',
  ok: 'text-foreground',
} as const;

const TONE_BAR = {
  empty: 'bg-destructive',
  low: 'bg-gold',
  ok: 'bg-mint',
} as const;

export type IntelligenceSectionStatus = 'ready' | 'unread' | 'loading';

/** An account or a host in a row's head: hidden and shown together with those in the Model Hub. */
function PrivateTag({ value }: { value: string }) {
  return <SourcePrivateValue value={value} className="font-sans text-xs text-muted" />;
}

/** The provider's name; a source of the user's own may be called after its address. */
function RowTitle({ name }: { name: string }) {
  return looksLikeAddress(name) ? (
    <SourcePrivateValue value={name} className="font-sans text-base font-semibold text-foreground" />
  ) : (
    <span className="shrink-0 text-base font-semibold text-foreground">{name}</span>
  );
}

function Arrow() {
  return <ChevronRight aria-hidden className="size-4 shrink-0 text-muted/70" />;
}

function Tile({ vendor, children }: { vendor?: string | null; children?: ReactNode }) {
  return (
    <span className="grid size-10 shrink-0 place-items-center rounded-lg border border-edge bg-field text-foreground">
      {vendor ? <VendorGlyph vendor={vendor} className="size-5" /> : children}
    </span>
  );
}

function RelayTile() {
  return (
    <Tile>
      <ArrowLeftRight aria-hidden className="size-5" />
    </Tile>
  );
}

function Meter({
  windowLabel,
  leftPct,
  resets,
}: {
  windowLabel: string;
  leftPct: number;
  resets: string | null;
}) {
  const { t } = useTranslation();
  const tone = quotaTone(leftPct);
  const usedPct = Math.max(0, Math.min(100, 100 - leftPct));
  return (
    <>
      <span
        className="block h-1.5 overflow-hidden rounded-full bg-wash"
        role="meter"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={usedPct}
        aria-label={t('settings.models.quota.meter', { label: windowLabel, pct: usedPct })}
      >
        <span className={clsx('block h-full rounded-full', TONE_BAR[tone])} style={{ width: `${usedPct}%` }} />
      </span>
      <span className="flex justify-between gap-2 text-xs text-muted">
        <span className="truncate">{windowLabel}</span>
        {resets ? (
          <span className={clsx('shrink-0', tone === 'empty' && 'font-medium text-destructive-ink')}>
            {leftPct <= 0
              ? t('intelligence.quota.backAt', { time: resets })
              : t('intelligence.quota.resets', { time: resets })}
          </span>
        ) : null}
      </span>
    </>
  );
}

function PartnerRow({
  partner,
  bare,
  selected,
  onSelect,
}: {
  partner: IntelligencePartnerRow;
  bare: boolean;
  selected: boolean;
  onSelect?: (partner: IntelligencePartnerRow) => void;
}) {
  const { t, i18n } = useTranslation();
  const accountsHidden = useSourceDetailsHidden();
  const modelLine = formatPartnerModelLine(t, partner, accountsHidden);

  return (
    <button
      type="button"
      data-partner={partner.handle}
      aria-current={selected ? 'true' : undefined}
      onClick={() => onSelect?.(partner)}
      className={clsx(ROW_BUTTON_CLASS, 'px-3.5 py-3', selected && 'card-row-selected')}
    >
      <BotAvatar avatar={partner.avatar} name={partner.name} size={40} inList />
      <span className="flex min-w-0 flex-1 flex-col gap-0.5">
        <span className="flex min-w-0 items-center gap-1.5">
          <span className="min-w-0 truncate text-base font-semibold text-foreground">
            {partner.name}
          </span>
          {partner.main ? (
            <Badge variant="success" className="shrink-0 px-1.5 py-0">
              {t('bots.mainBadge')}
            </Badge>
          ) : null}
        </span>
        {bare ? null : partner.stopped ? (
          <span data-stopped className="truncate text-xs text-destructive-ink">
            {formatPartnerStoppedLine(t, i18n.language, partner.stopped, accountsHidden)}
          </span>
        ) : modelLine !== null ? (
          <span className="truncate text-xs text-muted">{modelLine}</span>
        ) : null}
      </span>
      <Arrow />
    </button>
  );
}

export function QuotaRow({
  quota,
  now,
  onOpen,
}: {
  quota: IntelligenceQuotaRow;
  now: number;
  onOpen?: (to: string, quota: IntelligenceQuotaRow) => void;
}) {
  const { t, i18n } = useTranslation();
  const tone = quotaTone(quota.leftPct);
  const planText = formatPlan(t, (k) => i18n.exists(k), quota.vendor, quota.plan);
  const accountText = formatAccountTag(t, quota.account);

  const head = (
    <span className="flex min-w-0 items-baseline gap-1.5">
      <RowTitle name={quota.name} />
      {planText ? <span className="shrink-0 text-xs text-muted">{planText}</span> : null}
      {accountText && isPrivateAccountTag(quota.account) ? (
        <PrivateTag value={accountText} />
      ) : accountText ? (
        <span className="min-w-0 truncate text-xs text-muted">{accountText}</span>
      ) : null}
    </span>
  );

  let body: ReactNode;
  if (quota.state === 'nodata') {
    body = (
      <>
        {head}
        <span className="text-xs text-muted">{t('settings.models.quota.unread.unsupported')}</span>
      </>
    );
  } else if (quota.state === 'error_unread') {
    body = (
      <>
        {head}
        <span className="text-xs text-muted">{t('settings.models.quota.unread.error')}</span>
      </>
    );
  } else if (quota.state === 'reauth') {
    body = (
      <>
        <span className="flex items-baseline justify-between gap-2">
          {head}
          <span className="shrink-0 text-xs font-semibold text-gold-ink">
            {t('settings.models.quota.status.reauth')}
          </span>
        </span>
        <span className="text-xs text-muted">
          {quota.fetchedAtMs !== null
            ? t('intelligence.quota.reauthAged', { age: formatAge(t, quota.fetchedAtMs, now) })
            : t('settings.models.quota.unread.auth_expired')}
        </span>
      </>
    );
  } else {
    const leftText = quota.wasReset
      ? t('settings.models.quota.reset.done')
      : quota.leftPct <= 0
        ? t('intelligence.quota.usedUp')
        : t('intelligence.quota.leftPct', { pct: quota.leftPct });
    const windowLabel = quota.window ? formatShortQuotaWindow(t, quota.window) : '';
    const resets =
      quota.state === 'stale' || !quota.resets
        ? null
        : formatClock(t, i18n.language, quota.resets);

    body = (
      <>
        <span className="flex items-baseline justify-between gap-2">
          {head}
          <span
            className={clsx(
              'shrink-0 text-xs font-semibold',
              quota.wasReset ? 'text-muted' : TONE_TEXT[tone],
            )}
          >
            {leftText}
          </span>
        </span>
        <Meter windowLabel={windowLabel} leftPct={quota.leftPct} resets={resets} />
        {quota.state === 'stale' && quota.fetchedAtMs !== null ? (
          <span className="text-xs text-muted">
            {t('intelligence.quota.staleAged', { age: formatAge(t, quota.fetchedAtMs, now) })}
          </span>
        ) : null}
        {quota.cards > 0 ? (
          <span className="text-xs text-muted">
            {t('intelligence.quota.resetCards', { count: quota.cards })}
          </span>
        ) : null}
      </>
    );
  }

  return (
    <button
      type="button"
      data-quota={quota.id}
      onClick={() => onOpen?.(quota.to, quota)}
      className={clsx(ROW_BUTTON_CLASS, 'px-3.5 py-3')}
    >
      <Tile vendor={quota.vendor} />
      <span className="flex min-w-0 flex-1 flex-col gap-1.5">{body}</span>
      <Arrow />
    </button>
  );
}

export function BalanceRow({
  balance,
  now,
  onOpen,
}: {
  balance: IntelligenceBalanceRow;
  now: number;
  onOpen?: (to: string, balance: IntelligenceBalanceRow) => void;
}) {
  const { t, i18n } = useTranslation();
  const title = balance.name ?? t('intelligence.balance.relay');
  const short = balance.lastsDays !== null && balance.lastsDays < 3;

  const head = (
    <span className="flex min-w-0 items-baseline gap-1.5">
      <RowTitle name={title} />
      {balance.host ? <PrivateTag value={balance.host} /> : null}
    </span>
  );

  return (
    <button
      type="button"
      data-balance={balance.id}
      onClick={() => onOpen?.(balance.to, balance)}
      className={clsx(ROW_BUTTON_CLASS, 'px-3.5 py-3')}
    >
      {balance.vendor ? <Tile vendor={balance.vendor} /> : <RelayTile />}
      <span className="flex min-w-0 flex-1 flex-col gap-1.5">
        {balance.limit ? (
          <>
            <span className="flex items-baseline justify-between gap-2">
              {head}
              <span
                className={clsx(
                  'shrink-0 text-xs font-semibold',
                  balance.limit.wasReset ? 'text-muted' : TONE_TEXT[quotaTone(balance.limit.leftPct)],
                )}
              >
                {balance.limit.wasReset
                  ? t('settings.models.quota.reset.done')
                  : balance.limit.leftPct <= 0
                    ? t('intelligence.quota.usedUp')
                    : t('intelligence.quota.leftPct', { pct: balance.limit.leftPct })}
              </span>
            </span>
            <Meter
              windowLabel={formatBalancePeriod(t, balance.limit.period)}
              leftPct={balance.limit.leftPct}
              resets={
                balance.staleFetchedAtMs !== null || !balance.limit.resets
                  ? null
                  : formatClock(t, i18n.language, balance.limit.resets)
              }
            />
            {balance.staleFetchedAtMs !== null ? (
              <span className="text-xs text-muted">
                {t('intelligence.balance.staleFigure', {
                  age: formatAge(t, balance.staleFetchedAtMs, now),
                })}
              </span>
            ) : null}
          </>
        ) : (
          <>
            <span className="flex items-baseline justify-between gap-2">
              {head}
              <span className="flex shrink-0 items-baseline gap-1.5 text-sm font-semibold tabular-nums text-foreground">
                {balance.amounts.map((entry, index) => {
                  const formatted = formatMoney(entry.amount, entry.currency, i18n.language);
                  return (
                    <span key={`${entry.currency}-${index}`} className="inline-flex items-baseline gap-1.5">
                      {index > 0 ? (
                        <span aria-hidden className="inline-block size-[2.5px] self-center rounded-full bg-muted" />
                      ) : null}
                      <span className={entry.empty ? 'text-destructive-ink' : undefined}>
                        {formatted}
                      </span>
                    </span>
                  );
                })}
              </span>
            </span>
            {balance.unreadKey !== null ? (
              <span className="text-xs text-muted">{t(balance.unreadKey as never) as string}</span>
            ) : balance.staleFetchedAtMs !== null ? (
              <span className="text-xs text-muted">
                {t('intelligence.balance.staleFigure', {
                  age: formatAge(t, balance.staleFetchedAtMs, now),
                })}
              </span>
            ) : balance.lastsDays !== null ? (
              <span className={clsx('text-xs', short ? 'text-destructive-ink' : 'text-muted')}>
                {balance.lastsDays < 1
                  ? t('intelligence.balance.runsOutToday')
                  : t('intelligence.balance.daysLeft', { count: balance.lastsDays })}
              </span>
            ) : null}
          </>
        )}
      </span>
      <Arrow />
    </button>
  );
}

export function IntelligenceDoor({
  id,
  title,
  state,
  bad = false,
  onClick,
}: {
  id: string;
  title: string;
  state: ReactNode;
  bad?: boolean;
  onClick?: () => void;
}) {
  return (
    <button
      type="button"
      data-door={id}
      onClick={onClick}
      className={clsx(ROW_BUTTON_CLASS, 'min-h-12 px-3.5 py-2.5')}
    >
      <span className="flex shrink-0 items-center gap-1.5 text-sm text-foreground">{title}</span>
      <span
        className={clsx(
          'min-w-0 flex-1 truncate text-right text-sm tabular-nums',
          bad ? 'text-destructive-ink' : 'text-muted',
        )}
      >
        {state}
      </span>
      <Arrow />
    </button>
  );
}

function SectionPlaceholder({ title, testAttr }: { title: string; testAttr: 'quota' | 'balance' }) {
  return (
    <section className="flex flex-col gap-1.5" data-section-placeholder={testAttr} aria-busy="true">
      <PageSectionTitle title={title} />
      <div className={GROUP_CLASS} aria-hidden>
        <div className="flex items-center gap-3 px-3.5 py-3">
          <span className="size-10 shrink-0 animate-pulse rounded-lg bg-wash" />
          <span className="flex min-w-0 flex-1 flex-col gap-2">
            <span className="h-3.5 w-24 animate-pulse rounded bg-wash" />
            <span className="h-1.5 w-full animate-pulse rounded-full bg-wash" />
            <span className="h-3 w-32 animate-pulse rounded bg-wash" />
          </span>
        </div>
      </div>
    </section>
  );
}

function SectionUnread({
  title,
  message,
  testAttr,
}: {
  title: string;
  message: string;
  testAttr: 'quota' | 'balance';
}) {
  return (
    <section className="flex flex-col gap-1.5" data-section-unread={testAttr}>
      <PageSectionTitle title={title} />
      <div className={GROUP_CLASS}>
        <div className="px-3.5 py-3 text-xs text-muted">{message}</div>
      </div>
    </section>
  );
}

export function QuotaRowsGroup({
  rows,
  now,
  status = 'ready',
  action,
  onOpen,
  onPointerHoldChange,
}: {
  rows: readonly IntelligenceQuotaRow[];
  now: number;
  status?: IntelligenceSectionStatus;
  /** Stands at the right end of the title once there are rows. */
  action?: ReactNode;
  onOpen?: (to: string, quota: IntelligenceQuotaRow) => void;
  onPointerHoldChange?: (held: boolean) => void;
}) {
  const { t } = useTranslation();
  const title = t('intelligence.sections.quota');
  if (status === 'loading' && rows.length === 0) {
    return <SectionPlaceholder title={title} testAttr="quota" />;
  }
  if (status === 'unread' && rows.length === 0) {
    return <SectionUnread title={title} message={t('intelligence.quota.sectionUnread')} testAttr="quota" />;
  }
  if (rows.length === 0) return null;
  const holdHandlers = onPointerHoldChange
    ? {
        onPointerEnter: () => onPointerHoldChange(true),
        onPointerLeave: () => onPointerHoldChange(false),
        onTouchStart: () => onPointerHoldChange(true),
        onTouchEnd: () => onPointerHoldChange(false),
        onTouchCancel: () => onPointerHoldChange(false),
      }
    : undefined;
  return (
    <section className="flex flex-col gap-1.5" {...holdHandlers}>
      <PageSectionTitle title={title} action={action} />
      <div className={GROUP_CLASS}>
        {rows.map((row) => (
          <QuotaRow key={row.id} quota={row} now={now} onOpen={onOpen} />
        ))}
      </div>
    </section>
  );
}

export function BalanceRowsGroup({
  rows,
  now,
  status = 'ready',
  action,
  onOpen,
  onPointerHoldChange,
}: {
  rows: readonly IntelligenceBalanceRow[];
  now: number;
  status?: IntelligenceSectionStatus;
  /** Stands at the right end of the title once there are rows. */
  action?: ReactNode;
  onOpen?: (to: string, balance: IntelligenceBalanceRow) => void;
  onPointerHoldChange?: (held: boolean) => void;
}) {
  const { t } = useTranslation();
  const title = t('intelligence.sections.balance');
  if (status === 'loading' && rows.length === 0) {
    return <SectionPlaceholder title={title} testAttr="balance" />;
  }
  if (status === 'unread' && rows.length === 0) {
    return <SectionUnread title={title} message={t('intelligence.balance.sectionUnread')} testAttr="balance" />;
  }
  if (rows.length === 0) return null;
  const holdHandlers = onPointerHoldChange
    ? {
        onPointerEnter: () => onPointerHoldChange(true),
        onPointerLeave: () => onPointerHoldChange(false),
        onTouchStart: () => onPointerHoldChange(true),
        onTouchEnd: () => onPointerHoldChange(false),
        onTouchCancel: () => onPointerHoldChange(false),
      }
    : undefined;
  return (
    <section className="flex flex-col gap-1.5" {...holdHandlers}>
      <PageSectionTitle title={title} action={action} />
      <div className={GROUP_CLASS}>
        {rows.map((row) => (
          <BalanceRow key={row.id} balance={row} now={now} onOpen={onOpen} />
        ))}
      </div>
    </section>
  );
}

export function GatewayDoorsGroup({
  gateways,
  onOpen,
}: {
  gateways: readonly IntelligenceGatewaySummary[];
  onOpen?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className={GROUP_CLASS}>
      {gateways.map((gateway, index) => (
        <IntelligenceDoor
          key={`${gateway.kind}-${index}`}
          id={`gateway-${index}`}
          title={t('intelligence.doors.gateway')}
          bad={gateway.kind === 'failing'}
          state={formatGatewayStateText(t, gateway)}
          onClick={onOpen}
        />
      ))}
    </div>
  );
}

function IntelligenceSkeleton({ wide, topSlot }: { wide: boolean; topSlot?: ReactNode }) {
  const { t } = useTranslation();
  const header = (
    <WorkbenchPageHeader
      icon={<BotIcon className="size-5" />}
      title={t('intelligence.title')}
    />
  );
  const rowsBlock = (count: number) => (
    <div className={GROUP_CLASS} aria-hidden>
      {Array.from({ length: count }, (_, idx) => (
        <div key={idx} className="flex items-center gap-3 px-3.5 py-3">
          <span className="size-10 shrink-0 animate-pulse rounded-lg bg-wash" />
          <span className="flex min-w-0 flex-1 flex-col gap-2">
            <span className="h-3.5 w-28 animate-pulse rounded bg-wash" />
            <span className="h-3 w-44 animate-pulse rounded bg-wash" />
          </span>
        </div>
      ))}
    </div>
  );
  const doorsBlock = (count: number) => (
    <div className={GROUP_CLASS} aria-hidden>
      {Array.from({ length: count }, (_, idx) => (
        <div key={idx} className="flex min-h-12 items-center justify-between gap-3 px-3.5 py-2.5">
          <span className="h-3.5 w-20 animate-pulse rounded bg-wash" />
          <span className="h-3.5 w-16 animate-pulse rounded bg-wash" />
        </div>
      ))}
    </div>
  );

  if (wide) {
    return (
      <div
        data-intelligence-skeleton
        aria-busy="true"
        className="mx-auto flex w-full max-w-5xl flex-col gap-6 py-2"
      >
        {header}
        <div className="grid grid-cols-2 items-start gap-10">
          <div className="flex flex-col gap-5">
            {rowsBlock(3)}
            {doorsBlock(2)}
          </div>
          <div className="flex flex-col gap-5">
            {rowsBlock(2)}
            {doorsBlock(1)}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      data-intelligence-skeleton
      aria-busy="true"
      className="mx-auto flex w-full max-w-xl flex-col gap-5 py-2"
    >
      {topSlot}
      {header}
      {rowsBlock(3)}
      {doorsBlock(3)}
    </div>
  );
}

export interface IntelligencePageViewProps {
  wide?: boolean;
  loading?: boolean;
  topSlot?: ReactNode;
  subtitle: IntelligenceSubtitle;
  partners: readonly IntelligencePartnerRow[];
  quota: readonly IntelligenceQuotaRow[];
  quotaStatus?: IntelligenceSectionStatus;
  balance: readonly IntelligenceBalanceRow[];
  balanceStatus?: IntelligenceSectionStatus;
  gateway: IntelligenceGatewaySummary;
  running: number | null;
  templates: number | null;
  now: number;
  canManageBots: boolean;
  canReadModels: boolean;
  canReadRunning: boolean;
  canReadTemplates: boolean;
  selectedHandle?: string | null;
  detail?: ReactNode;
  onAddPartner?: () => void;
  onSelectPartner?: (partner: IntelligencePartnerRow) => void;
  onOpenQuota?: (to: string, quota: IntelligenceQuotaRow) => void;
  onOpenBalance?: (to: string, balance: IntelligenceBalanceRow) => void;
  onOpenGateway?: () => void;
  onOpenRunning?: () => void;
  onOpenTemplates?: () => void;
  onPointerHoldChange?: (held: boolean) => void;
}

export function IntelligencePageView({
  wide = false,
  loading = false,
  topSlot,
  subtitle,
  partners,
  quota,
  quotaStatus = 'ready',
  balance,
  balanceStatus = 'ready',
  gateway,
  running,
  templates,
  now,
  canManageBots,
  canReadModels,
  canReadRunning,
  canReadTemplates,
  selectedHandle = null,
  detail,
  onAddPartner,
  onSelectPartner,
  onOpenQuota,
  onOpenBalance,
  onOpenGateway,
  onOpenRunning,
  onOpenTemplates,
  onPointerHoldChange,
}: IntelligencePageViewProps) {
  const { t, i18n } = useTranslation();
  const accountsHidden = useSourceDetailsHidden();

  if (loading) {
    return <IntelligenceSkeleton wide={wide} topSlot={topSlot} />;
  }

  const stateText = formatSubtitleText(t, i18n.language, subtitle, accountsHidden);
  const isFirstUse = canReadModels && gateway.kind === 'empty';

  const holdHandlers = onPointerHoldChange
    ? {
        onPointerEnter: () => onPointerHoldChange(true),
        onPointerLeave: () => onPointerHoldChange(false),
        onTouchStart: () => onPointerHoldChange(true),
        onTouchEnd: () => onPointerHoldChange(false),
        onTouchCancel: () => onPointerHoldChange(false),
      }
    : undefined;

  const header = (
    <WorkbenchPageHeader
      icon={<BotIcon className="size-5" />}
      title={t('intelligence.title')}
      subtitle={stateText}
      actions={
        canManageBots ? (
          <Button variant="secondary" size="xs" onClick={onAddPartner}>
            <Plus />
            {t('intelligence.add')}
          </Button>
        ) : undefined
      }
    />
  );

  // One eye for the page: at the first list that stands and, where only a sentence above carries an
  // address, at 伙伴. None where there is nothing to hide.
  const listsStand = canReadModels && !isFirstUse && !(wide && detail);
  const quotaStands = listsStand && quota.length > 0;
  const balanceStands = listsStand && balance.length > 0;
  const sentences = (hidden: boolean) => [
    formatSubtitleText(t, i18n.language, subtitle, hidden),
    ...(canReadModels ? partners : []).map((partner) =>
      partner.stopped
        ? formatPartnerStoppedLine(t, i18n.language, partner.stopped, hidden)
        : formatPartnerModelLine(t, partner, hidden),
    ),
  ].join('\n');
  const canHide =
    (quotaStands && quota.some((row) => isPrivateAccountTag(row.account) || looksLikeAddress(row.name))) ||
    (balanceStands && balance.some((row) => Boolean(row.host) || looksLikeAddress(row.name ?? ''))) ||
    sentences(true) !== sentences(false);
  // A finger gets 44 px; the drawn button keeps the size it has in the Model Hub.
  const eye = canHide ? (
    <SourcePrivacyToggle className="relative after:absolute after:-inset-2.5 after:content-['']" />
  ) : undefined;

  const who =
    partners.length > 0 ? (
      <section className="flex flex-col gap-1.5" {...holdHandlers}>
        <PageSectionTitle
          title={t('intelligence.sections.partners')}
          action={quotaStands || balanceStands ? undefined : eye}
        />
        <div className={GROUP_CLASS}>
          {partners.map((partner) => (
            <PartnerRow
              key={partner.handle}
              partner={partner}
              bare={!canReadModels}
              selected={wide && selectedHandle === partner.handle}
              onSelect={onSelectPartner}
            />
          ))}
        </div>
      </section>
    ) : null;

  const quotaSection =
    canReadModels && !isFirstUse ? (
      <QuotaRowsGroup
        rows={quota}
        now={now}
        status={quotaStatus}
        action={eye}
        onOpen={onOpenQuota}
        onPointerHoldChange={onPointerHoldChange}
      />
    ) : null;

  const balanceSection =
    canReadModels && !isFirstUse ? (
      <BalanceRowsGroup
        rows={balance}
        now={now}
        status={balanceStatus}
        action={quotaStands ? undefined : eye}
        onOpen={onOpenBalance}
        onPointerHoldChange={onPointerHoldChange}
      />
    ) : null;

  const gatewayDoor = canReadModels ? (
    <IntelligenceDoor
      id="gateway"
      title={t('intelligence.doors.gateway')}
      bad={gateway.kind === 'failing'}
      state={formatGatewayStateText(t, gateway)}
      onClick={onOpenGateway}
    />
  ) : null;

  const runningDoor = canReadRunning ? (
    <IntelligenceDoor
      id="running"
      title={t('intelligence.doors.running')}
      state={running === null ? t('intelligence.doors.unread') : running}
      onClick={onOpenRunning}
    />
  ) : null;

  const templatesDoor = canReadTemplates ? (
    <IntelligenceDoor
      id="templates"
      title={t('intelligence.doors.templates')}
      state={templates === null ? t('intelligence.doors.unread') : templates}
      onClick={onOpenTemplates}
    />
  ) : null;

  if (wide) {
    const hasLowerLeftDoors = Boolean(runningDoor || templatesDoor);
    const hasRightColumn = Boolean(detail || canReadModels);
    return (
      <div className="mx-auto flex w-full max-w-5xl flex-col gap-6 py-2">
        {header}
        <div className="grid grid-cols-2 items-start gap-10">
          <div className="flex flex-col gap-5">
            {who}
            {hasLowerLeftDoors ? (
              <div className={GROUP_CLASS}>
                {runningDoor}
                {templatesDoor}
              </div>
            ) : null}
          </div>
          {hasRightColumn ? (
            <div className="flex flex-col gap-5">
              {detail ? (
                detail
              ) : (
                <>
                  {quotaSection}
                  {balanceSection}
                  {gatewayDoor ? <div className={GROUP_CLASS}>{gatewayDoor}</div> : null}
                </>
              )}
            </div>
          ) : null}
        </div>
      </div>
    );
  }

  const hasBottomDoors = Boolean((!isFirstUse && gatewayDoor) || runningDoor || templatesDoor);

  return (
    <div className="mx-auto flex w-full max-w-xl flex-col gap-5 py-2">
      {topSlot}
      {header}
      {who}
      {isFirstUse && gatewayDoor ? <div className={GROUP_CLASS}>{gatewayDoor}</div> : null}
      {quotaSection}
      {balanceSection}
      {hasBottomDoors ? (
        <div className={GROUP_CLASS}>
          {!isFirstUse ? gatewayDoor : null}
          {runningDoor}
          {templatesDoor}
        </div>
      ) : null}
    </div>
  );
}
