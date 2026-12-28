// The words of the quota report, shared with the balance beside it.
import * as React from 'react';
import { useTranslation } from 'react-i18next';

import { formatCost, formatCount, formatUsd } from './format';
import {
  HOUR_MS,
  MINUTE_MS,
  limitLabelParts,
  quotaDuration,
  quotaPlanId,
  titleCasePlan,
  windowIsScoped,
  type QuotaPace,
} from './quotaProjection';
import type { PricedUsage, QuotaWindow } from './types';

/** The copy helpers every panel shares, bound to one `now`. */
export const useQuotaText = (now: number) => {
  const { t, i18n } = useTranslation();
  const duration = React.useCallback((ms: number) => {
    const d = quotaDuration(ms);
    // A zero second part says nothing: 「5 天」, not 「5 天 0 小时」.
    if (d.unit === 'days') {
      return d.hours
        ? t('settings.models.quota.duration.days', { days: d.days, hours: d.hours }) as string
        : t('settings.models.quota.duration.daysOnly', { days: d.days }) as string;
    }
    if (d.unit === 'hours') {
      return d.minutes
        ? t('settings.models.quota.duration.hours', { hours: d.hours, minutes: d.minutes }) as string
        : t('settings.models.quota.duration.hoursOnly', { hours: d.hours }) as string;
    }
    return t('settings.models.quota.duration.minutes', { minutes: d.minutes }) as string;
  }, [t]);
  /** The exact local moment, weekday included, for the tooltip behind a countdown. */
  const exact = React.useCallback((at: number) => new Intl.DateTimeFormat(i18n.language, {
    weekday: 'short', year: 'numeric', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  }).format(at), [i18n.language]);
  /** A host-calendar day (`YYYY-MM-DD`) with its weekday, read as that day wherever the browser is. */
  const exactDay = React.useCallback((day: string) => {
    const at = Date.parse(`${day}T00:00:00Z`);
    return Number.isNaN(at) ? day : new Intl.DateTimeFormat(i18n.language, {
      weekday: 'short', year: 'numeric', month: 'numeric', day: 'numeric', timeZone: 'UTC',
    }).format(at);
  }, [i18n.language]);
  /**
   * A plan's display name. The badge sits beside the account's own name, which
   * already says whose plan it is, so the name is the tier alone (「Pro 5x」).
   */
  const planLabel = React.useCallback((vendor: string, plan: string) => {
    const { family, id } = quotaPlanId(vendor, plan);
    const key = family ? `settings.models.quota.plan.${family}.${id}` : null;
    return key && i18n.exists(key) ? t(key as never) as string : titleCasePlan(id);
  }, [i18n, t]);
  const ago = React.useCallback((at: number) => {
    const ms = Math.max(0, now - at);
    return ms < HOUR_MS
      ? t('settings.models.quota.ago.minutes', { count: Math.max(1, Math.round(ms / MINUTE_MS)) }) as string
      : t('settings.models.quota.ago.long', { duration: duration(ms) }) as string;
  }, [duration, now, t]);
  /**
   * An upstream name as shown. Display text stays as written; a name the server
   * marks as an upstream id (`seven_day_cowork`) reads as words, its spans in this
   * product's window wording (「7-day Cowork」). A composed name (`feature_id · 1h`)
   * reads each id in it the same way.
   */
  const upstreamName = React.useCallback((label: string, isKey: boolean) => (isKey
    ? label.split(/(\s+)/).map((token) => {
      const parts = limitLabelParts(token);
      return parts ? parts.map((part) => ('span' in part
        ? t(`settings.models.quota.window.span.${part.span}`, { [part.span]: part.count }) as string
        : part.word)).join(' ') : token;
    }).join('')
    : label), [t]);
  /** A window's name: the vendor's own model name, framed in this product's words. */
  const windowLabel = React.useCallback((window: QuotaWindow) => {
    if (window.kind === 'session') return t('settings.models.quota.window.session') as string;
    if (window.kind === 'weekly') return t('settings.models.quota.window.weekly') as string;
    if (window.kind === 'monthly') return t('settings.models.quota.window.monthly') as string;
    const model = upstreamName(window.scope_model ?? window.label, Boolean(window.label_is_key));
    if (window.kind === 'model_session') return t('settings.models.quota.window.modelSession', { model }) as string;
    if (window.kind === 'model_weekly') return t('settings.models.quota.window.model', { model }) as string;
    if (window.label === 'primary_window') return t('settings.models.quota.window.primary') as string;
    if (window.label === 'secondary_window') return t('settings.models.quota.window.secondary') as string;
    return upstreamName(window.label, Boolean(window.label_is_key));
  }, [t, upstreamName]);
  const windowHint = React.useCallback((window: QuotaWindow) => {
    if (windowIsScoped(window)) return t('settings.models.quota.hint.model', { model: upstreamName(window.scope_model ?? window.label, Boolean(window.label_is_key)) }) as string;
    if (window.kind === 'session' || window.kind === 'weekly' || window.kind === 'monthly') return t('settings.models.quota.hint.shared') as string;
    return null;
  }, [t, upstreamName]);
  const paceText = React.useCallback((pace: QuotaPace) => {
    switch (pace.kind) {
      case 'paused': return t('settings.models.quota.pace.paused') as string;
      case 'reset': return t('settings.models.quota.pace.reset') as string;
      case 'exhausted': return pace.remainingMs !== null
        ? t('settings.models.quota.pace.exhausted', { duration: duration(pace.remainingMs) }) as string
        : t('settings.models.quota.pace.exhaustedUnknown') as string;
      case 'fast': return t('settings.models.quota.pace.fast', { duration: duration(Math.max(0, pace.runsOutAt - now)) }) as string;
      case 'slightly_fast': return t('settings.models.quota.pace.slightlyFast') as string;
      default: return t('settings.models.quota.pace.ok') as string;
    }
  }, [duration, now, t]);
  /** Plain dollars, for a figure only shown when its period is exact (a shortfall). */
  const dollars = React.useCallback((amount: number) => formatUsd(amount, i18n.language), [i18n.language]);
  /** A priced figure, 「≥」 whenever the server marks it a floor. */
  const usd = React.useCallback((value: PricedUsage) => (
    formatCost(value.api_cost_usd, value.api_cost_lower_bound, i18n.language)
  ), [i18n.language]);
  const tokens = React.useCallback((value: number) => formatCount(value, i18n.language), [i18n.language]);
  /** A multiple to one decimal, rounded down so 0.99× never reads as 「1.0 倍」. */
  const multiple = React.useCallback((value: number) => new Intl.NumberFormat(i18n.language, {
    minimumFractionDigits: 1, maximumFractionDigits: 1,
  }).format(Math.floor(value * 10) / 10), [i18n.language]);
  return { duration, exact, exactDay, planLabel, ago, windowLabel, windowHint, paceText, dollars, usd, tokens, multiple };
};

export type QuotaText = ReturnType<typeof useQuotaText>;
