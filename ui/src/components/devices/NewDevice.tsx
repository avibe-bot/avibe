// A device this Avibe had not seen before, wherever it is spoken of: the row in 设置 › 设备, and the page the
// link in the mail opens. What is said is what this Avibe itself wrote down when the device came.
// Views only: what is recorded and answered is handed in. design: device/new
import { useEffect, useRef, type ReactNode } from 'react';
import { Globe, Laptop, LoaderCircle, Monitor, MonitorSmartphone, Smartphone } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { Button } from '../ui/button';
import { recordFrom, timeParts } from './format';
import type { DeviceKind, DeviceRecord } from './types';

/** A device as it is spoken of everywhere. */
export type NewDevice = {
  /** 「Safari · iPhone」: the name it has in the list. */
  name: string;
  kind: DeviceKind;
  account: string;
  record: DeviceRecord;
};

const SECURITY_URL = 'https://avibe.bot/app/account/security';
const kindIcon = { host: Laptop, iphone: Smartphone, desktop: Monitor, browser: Globe, other: MonitorSmartphone } as const;

/** How this Avibe knows the address. */
export const recordSeen = (t: TFunction, record: DeviceRecord): string | null =>
  record.seen ? t(record.seen === 'direct' ? 'devices.guard.seen.direct' : 'devices.guard.seen.tunnel') : null;
/** A time with its date, for what is read on another day than it was written. */
const datedTime = (t: TFunction, language: string, iso: string): string => {
  const parts = timeParts(iso, language);
  return parts ? t('devices.time.dated', { date: parts.date, time: parts.time }) : iso;
};

/** The record, row by row, as the mail says it. */
export function RecordFacts({ device, className = '' }: { device: NewDevice; className?: string }) {
  const { t, i18n } = useTranslation();
  const from = recordFrom(t, i18n.language, device.record);
  const seen = recordSeen(t, device.record);
  const rows: Array<[string, ReactNode]> = [
    [t('devices.guard.facts.device'), device.name],
    [t('devices.guard.facts.account'), device.account],
    [t('devices.guard.facts.time'), datedTime(t, i18n.language, device.record.at)],
  ];
  if (from || seen) {
    rows.push([t('devices.guard.facts.from'), (
      <>
        {from}
        {seen && <span className="block text-[11px] leading-relaxed text-muted">{seen}</span>}
      </>
    )]);
  }
  return (
    <dl data-record-facts="" className={`grid grid-cols-[52px_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-[12px] ${className}`}>
      {rows.map(([label, value]) => (
        <div key={label} className="contents">
          <dt className="text-muted">{label}</dt>
          <dd className="min-w-0 break-words text-foreground">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export type StrikeState = 'ask' | 'busy' | 'done' | 'used' | 'expired' | 'gone' | 'failed';

/** What the link in the mail opens: a page of his own Avibe with one button. Opening it does nothing; the
 *  button signs this one device out, and nothing else can be done from here. No sign-in is asked. */
export function StrikePage({ device, other = false, host, state: told = 'ask', onStrike }: {
  /** Null where the link names no device (any more), or was cut: whether the device is still in cannot be said then,
   *  so it is the link that is over, with the way to the list. */
  device: NewDevice | null;
  /** Another account's: what to do about one's own account is left out. */
  other?: boolean;
  /** This Avibe's address, as the browser shows it. */
  host?: string;
  state?: StrikeState;
  onStrike?: () => void;
}) {
  const { t } = useTranslation();
  const Icon = kindIcon[device?.kind ?? 'other'];
  const state = device ? told : 'expired';
  const over = !device || state === 'done' || state === 'used' || state === 'expired' || state === 'gone';
  const overKeys = { done: 'devices.guard.strike.doneIn', used: 'devices.guard.strike.used', expired: 'devices.guard.strike.expired' } as const;
  // After the press the button is gone: what became of it is read out, and the focus stands there.
  const said = useRef<HTMLHeadingElement>(null);
  const asked = useRef(!over);
  useEffect(() => {
    if (over && asked.current) said.current?.focus();
    asked.current = !over;
  }, [over]);
  return (
    <main data-strike-page={state} className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
      <div className="w-full max-w-md">
        {host && <div className="mb-5 font-mono text-[12px] text-muted">{host}</div>}
        <div className="mb-5 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
        {over ? (
          <>
            <h1 ref={said} tabIndex={-1} className="text-xl font-semibold text-foreground outline-none">
              {t(state === 'done' || state === 'used' || state === 'expired' ? overKeys[state] : 'devices.guard.strike.gone')}
            </h1>
            {state === 'expired' && <p className="mt-2 text-[14px] leading-relaxed text-muted">{t('devices.guard.strike.expiredLead')}</p>}
            {device && <RecordFacts device={device} className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />}
            {state === 'done' && !other && (
              <p className="mt-5 text-[13px] leading-relaxed text-foreground">
                <Trans
                  i18nKey="devices.guard.strike.then"
                  components={{ go: <a href={SECURITY_URL} target="_blank" rel="noreferrer" className="whitespace-nowrap font-medium text-cyan-ink underline underline-offset-2" /> }}
                />
              </p>
            )}
          </>
        ) : (
          <>
            <h1 className="text-xl font-semibold text-foreground">{t('devices.guard.strike.titleIn')}</h1>
            <p className="mt-2 text-[14px] leading-relaxed text-muted">{t('devices.guard.strike.leadIn')}</p>
            <RecordFacts device={device} className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />
            {state === 'failed' && <p role="alert" className="mt-3 text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.strike.failed')}</p>}
            <Button variant="destructive" className="mt-6 w-full" disabled={state === 'busy'} data-strike="" onClick={onStrike}>
              {state === 'busy' && <LoaderCircle className="motion-safe:animate-spin" />}
              {t('devices.guard.strike.actionIn')}
            </Button>
          </>
        )}
      </div>
    </main>
  );
}
