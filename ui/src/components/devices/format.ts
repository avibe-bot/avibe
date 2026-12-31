// How the Devices views say a time, a client, a path, and a list, in the page's own locale.
import type { TFunction } from 'i18next';

import type { TranslationKey } from '@/i18n/types';
import { formatRelativeTime } from '@/lib/relativeTime';
import type { ClientKind, Device, DeviceClient, DeviceConnection, DeviceRecord, HealthData, PathKind } from './types';

const DAY = 86_400_000;

const startOfDay = (at: number, offset = 0) => {
  const day = new Date(at);
  day.setDate(day.getDate() + offset);
  day.setHours(0, 0, 0, 0);
  return day.getTime();
};

/** Which day an instant falls on, seen from `now`, with its time and date in the locale. */
export function timeParts(iso: string, language: string, now: number = Date.now()) {
  const at = Date.parse(iso);
  // An instant that does not parse has no time to say: callers leave the time out.
  if (!Number.isFinite(at)) return null;
  const time = new Intl.DateTimeFormat(language, { hour: '2-digit', minute: '2-digit', hour12: false }).format(at);
  const date = new Intl.DateTimeFormat(language, { month: 'short', day: 'numeric' }).format(at);
  const today = startOfDay(now);
  const day = at >= today ? 'today' as const : at >= startOfDay(now, -1) ? 'yesterday' as const : 'other' as const;
  return { at, time, date, day };
}

/**
 * `stamp`: 「今天 09:41」, 「昨天 22:40」, then the date with its time. `date`: the same, without a
 * time once it is older than yesterday. `ago`: 「12 分钟前」 within the day, then as `stamp` for
 * yesterday, then 「3 天前」 for a week, then the date. For a time inside a sentence, use the
 * sentence's own `Today` / `Yesterday` / `Dated` templates with `timeParts` instead.
 */
export function deviceTime(
  iso: string,
  t: TFunction,
  language: string,
  style: 'stamp' | 'date' | 'ago',
  now: number = Date.now(),
): string {
  const parts = timeParts(iso, language, now);
  if (!parts) return iso;
  const { at, time, date, day } = parts;
  if (style === 'ago' && day === 'today') return formatRelativeTime(iso, t, now);
  if (day === 'today') return t('devices.time.today', { time });
  if (day === 'yesterday') return t('devices.time.yesterday', { time });
  if (style === 'ago' && at >= startOfDay(now) - 6 * DAY) return formatRelativeTime(iso, t, now, { alwaysRelative: true });
  return style === 'stamp' ? t('devices.time.dated', { date, time }) : date;
}

/** 「中国」, China: a country by its two letters, in the page's language; null for letters that name none. */
export function regionName(code: string, language: string): string | null {
  try {
    return new Intl.DisplayNames([language], { type: 'region', fallback: 'none' }).of(code) ?? null;
  } catch {
    return null;
  }
}

/** 「中国 · 203.0.113.24」; what is not known is left out. */
export const recordFrom = (t: TFunction, language: string, record: Pick<DeviceRecord, 'country' | 'ip'>): string | null =>
  [record.country && regionName(record.country, language), record.ip].filter(Boolean).join(t('devices.partSeparator')) || null;

/** How this Avibe knows the address. */
export const recordSeen = (t: TFunction, record: DeviceRecord): string | null =>
  record.seen ? t(record.seen === 'direct' ? 'devices.guard.seen.direct' : 'devices.guard.seen.tunnel') : null;

const clientKeys = {
  runtime: 'devices.client.runtime',
  app: 'devices.client.app',
  desktop: 'devices.client.desktop',
  browser: 'devices.client.browser',
  homeScreen: 'devices.client.homeScreen',
  other: 'devices.kindName.other',
} as const satisfies Record<ClientKind, TranslationKey>;

/** 「Avibe App 3.2.8 · iOS 26.1」, 「浏览器」. */
export function clientText(t: TFunction, client: DeviceClient): string {
  const name = client.version ? t('devices.client.versioned', { name: t(clientKeys[client.kind]), version: client.version }) : t(clientKeys[client.kind]);
  return joinParts(t, [name, client.platform]);
}

const pathKeys = {
  tunnel: 'remoteAccess.direct.usingTunnel',
  relay: 'remoteAccess.direct.usingRelay',
  lan: 'remoteAccess.direct.usingLan',
  punched: 'remoteAccess.direct.usingPunched',
  direct: 'remoteAccess.direct.usingDirect',
} as const satisfies Record<PathKind, TranslationKey>;

export const pathName = (t: TFunction, path: PathKind) => t(pathKeys[path]);

/** The path a device is on, with its address family and round trip when known. */
export function connectionText(t: TFunction, connection: DeviceConnection, withDetail: boolean): string {
  let text = connection.path ? pathName(t, connection.path) : t('devices.list.online');
  if (!withDetail) return text;
  if (connection.family && (connection.path === 'lan' || connection.path === 'punched' || connection.path === 'direct')) {
    const family = t(connection.family === 'ipv4' ? 'remoteAccess.direct.familyIpv4' : 'remoteAccess.direct.familyIpv6');
    text = t('remoteAccess.direct.withDetail', { path: text, detail: family });
  }
  if (connection.ms !== undefined) {
    text = t('remoteAccess.direct.withDetail', { path: text, detail: t('remoteAccess.direct.legMs', { ms: connection.ms }) });
  }
  return text;
}

const healthKeys = {
  steps: 'devices.health.steps',
  activity: 'devices.health.activity',
  workouts: 'devices.health.workouts',
  sleep: 'devices.health.sleep',
  heart_rate: 'devices.health.heartRate',
  resting_heart_rate: 'devices.health.restingHeartRate',
  hrv: 'devices.health.hrv',
} as const satisfies Record<HealthData, TranslationKey>;

/** Parts of one line, 「Avibe App 3.2.8 · iOS 26.1」; empty parts are left out. */
export const joinParts = (t: TFunction, parts: Array<string | null | undefined | false>) =>
  parts.filter(Boolean).join(t('devices.partSeparator'));

/** 「步数、活动和睡眠」, "steps, activity, and sleep": the locale's own conjunction. */
export const healthText = (t: TFunction, language: string, data: HealthData[]) =>
  new Intl.ListFormat(language, { type: 'conjunction' }).format(data.map((each) => t(healthKeys[each])));

/** Capitalise a list that opens a line (English names are lower-case inside a sentence). */
export const upperFirst = (text: string) => text.charAt(0).toUpperCase() + text.slice(1);

/** A calendar day (`2026-11-21`) as the locale writes a date, with no time and no time zone shift. */
export function dayText(day: string, language: string): string {
  const [year, month, date] = day.split('-').map(Number);
  if (!year || !month || !date) return day;
  return new Intl.DateTimeFormat(language, { month: 'short', day: 'numeric' }).format(new Date(year, month - 1, date));
}

/** A day with its month written out (「12 月 23 日」, December 23): a date a person is told to remember. */
export function longDay(iso: string, language: string): string {
  const at = Date.parse(iso);
  if (!Number.isFinite(at)) return iso;
  return new Intl.DateTimeFormat(language, { month: 'long', day: 'numeric' }).format(at);
}

const kindNameKeys = {
  runtime: 'devices.kindName.runtime',
  app: 'devices.kindName.app',
  desktop: 'devices.kindName.desktop',
  browser: 'devices.kindName.browser',
  homeScreen: 'devices.kindName.homeScreen',
  other: 'devices.kindName.other',
} as const satisfies Record<ClientKind, TranslationKey>;

/** No name of its own, and a kind that says nothing more than "something signed in". */
export const unrecognized = (device: Pick<Device, 'name' | 'client'>) =>
  device.name === null && (device.client.kind === 'browser' || device.client.kind === 'other');

/** A device's name: its own when it reported one, else what kind of device it is. */
export const deviceName = (t: TFunction, device: Pick<Device, 'name' | 'client'>) =>
  device.name ?? t(unrecognized(device) ? 'devices.kindName.unrecognized' : kindNameKeys[device.client.kind]);

/** 「今天 09:41 登录」, 「11月24日 登录」: what tells unnamed rows apart. */
export function signedInText(t: TFunction, iso: string, language: string, now: number = Date.now()): string | null {
  const parts = timeParts(iso, language, now);
  if (!parts) return null;
  const { time, date, day } = parts;
  if (day === 'today') return t('devices.list.signedInToday', { time });
  if (day === 'yesterday') return t('devices.list.signedInYesterday', { time });
  return t('devices.list.signedInDated', { date });
}
