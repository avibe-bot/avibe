// Pure localized text formatters for 智能 (Intelligence).
// Separated from IntelligencePageView.tsx so the view module exports components only.
import type { TFunction } from 'i18next';

import { formatNameList, formatSentences } from '@/components/settings/models/format';
import {
  HOUR_MS,
  MINUTE_MS,
  limitLabelParts,
  quotaDuration,
  quotaPlanId,
  titleCasePlan,
} from '@/components/settings/models/quotaProjection';
import type { QuotaWindow } from '@/components/settings/models/types';
import { effortLabel } from '@/lib/effortLabel';

import {
  formatResetClock,
  type IntelligenceGatewaySummary,
  type IntelligencePartnerRow,
  type IntelligenceSubtitle,
  type PartnerStopped,
  type PartnerStoppedCause,
  type QuotaAccountTag,
  type ResetClock,
} from './intelligenceState';

export function formatAge(t: TFunction, fetchedAtMs: number, now: number): string {
  const ms = Math.max(0, now - fetchedAtMs);
  if (ms < HOUR_MS) {
    return t('settings.models.quota.ago.minutes', {
      count: Math.max(1, Math.round(ms / MINUTE_MS)),
    });
  }
  const d = quotaDuration(ms);
  const duration =
    d.unit === 'days'
      ? d.hours
        ? t('settings.models.quota.duration.days', { days: d.days, hours: d.hours })
        : t('settings.models.quota.duration.daysOnly', { days: d.days })
      : d.unit === 'hours'
        ? d.minutes
          ? t('settings.models.quota.duration.hours', { hours: d.hours, minutes: d.minutes })
          : t('settings.models.quota.duration.hoursOnly', { hours: d.hours })
        : t('settings.models.quota.duration.minutes', { minutes: d.minutes });
  return t('settings.models.quota.ago.long', { duration });
}

export function formatClock(t: TFunction, locale: string, clock: ResetClock): string {
  return formatResetClock(clock, locale, (time) => t('intelligence.quota.tomorrow', { time }));
}

export function formatPlan(
  t: TFunction,
  exists: (key: string) => boolean,
  vendor: string,
  plan: string | null,
): string | null {
  if (!plan) return null;
  const { family, id } = quotaPlanId(vendor, plan);
  const key = family ? `settings.models.quota.plan.${family}.${id}` : null;
  return key && exists(key) ? t(key as never) : titleCasePlan(id);
}

function formatUpstreamLabel(t: TFunction, label: string, isKey: boolean): string {
  if (!isKey) return label;
  return label
    .split(/(\s+)/)
    .map((token) => {
      const parts = limitLabelParts(token);
      return parts
        ? parts
            .map((part) =>
              'span' in part
                ? t(`settings.models.quota.window.span.${part.span}`, { [part.span]: part.count })
                : part.word,
            )
            .join(' ')
        : token;
    })
    .join('');
}

export function formatShortQuotaWindow(t: TFunction, window: QuotaWindow): string {
  if (window.kind === 'session') return t('intelligence.quota.window.session');
  if (window.kind === 'weekly') return t('intelligence.quota.window.weekly');
  if (window.kind === 'monthly') return t('intelligence.quota.window.monthly');
  const model = formatUpstreamLabel(t, window.scope_model ?? window.label, Boolean(window.label_is_key));
  if (window.kind === 'model_session') {
    return t('intelligence.quota.window.modelSession', { model });
  }
  if (window.kind === 'model_weekly') {
    return t('intelligence.quota.window.modelWeekly', { model });
  }
  if (window.label === 'primary_window') return t('intelligence.quota.window.primary');
  if (window.label === 'secondary_window') return t('intelligence.quota.window.secondary');
  return formatUpstreamLabel(t, window.label, Boolean(window.label_is_key));
}

export function formatBalancePeriod(t: TFunction, period: string): string {
  switch (period) {
    case '5h':
      return t('settings.models.balance.limit.5h');
    case '1d':
      return t('settings.models.balance.limit.1d');
    case '7d':
      return t('settings.models.balance.limit.7d');
    case '30d':
      return t('settings.models.balance.limit.30d');
    case 'total':
      return t('settings.models.balance.limit.total');
    default:
      return period;
  }
}

/** Whether a source's own name is an email or an address: `lin@example.com`, `relay.example.com`,
 *  `my-relay:8080`, `192.168.1.10`, `[::1]`, `localhost`. A relay nobody named is called after its host. */
export function looksLikeAddress(name: string): boolean {
  return /\S@\S|[a-z\d_-]\.[a-z]{2,}|\S:\d{2,5}(?!\d)|\d(\.\d+){3}|\[[\da-f:]+\]|\blocalhost\b/i.test(name);
}

/** A source's name in a sentence. With accounts hidden, one that is an address is not said. */
const shownName = (t: TFunction, name: string, accountsHidden: boolean) =>
  accountsHidden && looksLikeAddress(name) ? t('settings.models.upstream.hiddenDetails') : name;

export function formatStoppedCause(
  t: TFunction,
  cause: PartnerStoppedCause | null,
  accountsHidden = false,
): string | null {
  if (!cause) return null;
  const sourceName =
    'sourceName' in cause && cause.sourceName ? shownName(t, cause.sourceName, accountsHidden) : null;
  switch (cause.kind) {
    case 'credential_expired':
      return sourceName
        ? t('intelligence.partner.cause.credentialExpiredNamed', { source: sourceName })
        : t('intelligence.partner.cause.credentialExpired');
    case 'balance_exhausted':
      if (cause.isRelay) return t('intelligence.partner.cause.balanceExhaustedRelay');
      return sourceName
        ? t('intelligence.partner.cause.balanceExhaustedNamed', { source: sourceName })
        : t('intelligence.partner.cause.balanceExhausted');
    case 'no_model':
      return t('intelligence.partner.cause.noModel');
    case 'no_source':
      return t('intelligence.partner.cause.noSource');
    case 'hub_disabled':
      return t('intelligence.partner.cause.hubDisabled');
    case 'event_reason': {
      const translated = t(`chat.failureDetails.reason.${cause.code}`, { defaultValue: '' });
      return translated || null;
    }
  }
}

export function formatPartnerStoppedLine(
  t: TFunction,
  locale: string,
  stopped: PartnerStopped,
  accountsHidden = false,
): string {
  if (stopped.kind === 'waiting') {
    if (stopped.until) {
      const key =
        stopped.until.kind === 'same_day'
          ? 'intelligence.partner.stoppedUntil'
          : 'intelligence.partner.stoppedUntilDay';
      return t(key, {
        time: formatClock(t, locale, stopped.until),
      });
    }
    return t('intelligence.partner.stopped');
  }
  const cause = formatStoppedCause(t, stopped.cause, accountsHidden);
  if (cause) {
    return t('intelligence.partner.stoppedCause', { cause });
  }
  return t('intelligence.partner.stopped');
}

export function formatPartnerModelLine(
  t: TFunction,
  partner: IntelligencePartnerRow,
  accountsHidden = false,
): string | null {
  if (!partner.modelKnown) return null;
  const effortText = partner.effort ? effortLabel(t, partner.effort) : null;
  const base = !partner.model
    ? t('intelligence.partner.noModel')
    : effortText
      ? t('intelligence.partner.modelEffort', { model: partner.model, effort: effortText })
      : partner.model;
  return partner.otherSource
    ? t('intelligence.partner.withVia', { base, source: shownName(t, partner.otherSource, accountsHidden) })
    : base;
}

export const isPrivateAccountTag = (tag: QuotaAccountTag | null) =>
  tag?.kind === 'account' || (tag?.kind === 'text' && looksLikeAddress(tag.text));

export function formatAccountTag(
  t: TFunction,
  tag: QuotaAccountTag | null,
  accountsHidden = false,
): string | null {
  if (!tag) return null;
  if (accountsHidden && isPrivateAccountTag(tag)) return t('settings.models.upstream.hiddenDetails');
  if (tag.kind !== 'fallback_index') return tag.text;
  return t('intelligence.quota.accountFallback', { index: tag.index });
}

export function formatGatewayStateText(
  t: TFunction,
  gateway: IntelligenceGatewaySummary,
): string {
  switch (gateway.kind) {
    case 'unread':
      return t('intelligence.doors.gatewayUnread');
    case 'empty':
      return t('intelligence.doors.gatewayEmpty');
    case 'failing':
      return t('intelligence.doors.gatewayFailing', { count: gateway.failing });
    case 'ok':
      return t('intelligence.doors.gatewayOk', {
        models: t('intelligence.doors.modelCount', { count: gateway.models }),
        sources: t('intelligence.doors.sourceCount', { count: gateway.sources }),
      });
  }
}

export function formatSubtitleText(
  t: TFunction,
  locale: string,
  subtitle: IntelligenceSubtitle,
  accountsHidden = false,
): string {
  switch (subtitle.kind) {
    case 'viewer_unread':
      return t('intelligence.subtitle.viewerUnread');
    case 'viewer_empty':
      return t('intelligence.subtitle.viewerEmpty');
    case 'viewer_count':
      return t('intelligence.subtitle.viewerCount', { count: subtitle.count });
    case 'no_sources':
      return subtitle.singlePartnerName
        ? t('intelligence.subtitle.noSourcesSingle', { name: subtitle.singlePartnerName })
        : t('intelligence.subtitle.noSourcesAll');
    case 'unknown':
      return t('intelligence.subtitle.unknown');
    case 'stopped': {
      const names = formatNameList(subtitle.names, locale);
      const name = subtitle.names[0] ?? names;
      const count = subtitle.names.length;
      if (subtitle.until) {
        const key =
          subtitle.until.kind === 'same_day'
            ? 'intelligence.subtitle.stoppedUntil'
            : 'intelligence.subtitle.stoppedUntilDay';
        return t(key, {
          name,
          names,
          count,
          time: formatClock(t, locale, subtitle.until),
        });
      }
      const cause = formatStoppedCause(t, subtitle.cause, accountsHidden);
      if (cause) {
        return t('intelligence.subtitle.stoppedCause', { name, names, count, cause });
      }
      return t('intelligence.subtitle.stopped', { name, names, count });
    }
    case 'no_model': {
      const names = formatNameList(subtitle.names, locale);
      const name = subtitle.names[0] ?? names;
      return t('intelligence.subtitle.noModel', {
        name,
        names,
        count: subtitle.names.length,
      });
    }
    case 'ok': {
      const head = subtitle.singlePartnerName
        ? t('intelligence.subtitle.okSingle', { name: subtitle.singlePartnerName })
        : t('intelligence.subtitle.okAll', { count: subtitle.partnerCount });
      const { tail } = subtitle;
      if (tail.kind === 'none') return head;
      let second: string;
      if (tail.kind === 'quota_one') {
        const accountText = formatAccountTag(t, tail.account, accountsHidden);
        const name = shownName(t, tail.name, accountsHidden);
        const quotaName = accountText
          ? t('intelligence.subtitle.quotaNamedAccount', { name, account: accountText })
          : name;
        if (tail.resets) {
          const key =
            tail.resets.kind === 'same_day'
              ? 'intelligence.subtitle.quotaEmptyOneUntil'
              : 'intelligence.subtitle.quotaEmptyOneUntilDay';
          second = t(key, {
            name: quotaName,
            time: formatClock(t, locale, tail.resets),
          });
        } else {
          second = t('intelligence.subtitle.quotaEmptyOne', { name: quotaName });
        }
      } else if (tail.kind === 'quota_many') {
        if (tail.earliestResets) {
          const key =
            tail.earliestResets.kind === 'same_day'
              ? 'intelligence.subtitle.quotaEmptyManyUntil'
              : 'intelligence.subtitle.quotaEmptyManyUntilDay';
          second = t(key, {
            count: tail.count,
            time: formatClock(t, locale, tail.earliestResets),
          });
        } else {
          second = t('intelligence.subtitle.quotaEmptyMany', { count: tail.count });
        }
      } else {
        const { balance } = tail;
        const name = shownName(t, balance.name ?? '', accountsHidden);
        if (balance.daysLeft < 1) {
          second =
            balance.kind === 'direct' && balance.name
              ? t('intelligence.subtitle.balanceTodayDirect', { name })
              : t('intelligence.subtitle.balanceTodayRelay');
        } else {
          second =
            balance.kind === 'direct' && balance.name
              ? t('intelligence.subtitle.balanceLowDirect', {
                  name,
                  count: balance.daysLeft,
                })
              : t('intelligence.subtitle.balanceLowRelay', { count: balance.daysLeft });
        }
      }
      return formatSentences([head, second], locale);
    }
  }
}
