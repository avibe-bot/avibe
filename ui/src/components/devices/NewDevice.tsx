// SCRATCH (a new device), a proposal, never merged as it is. A device never seen before: this Avibe itself
// recognises it, writes down who, which device, when and from where, and reports it. With 「新设备要我点头」 on
// it waits outside until he says yes: on a device he uses, on the computer that runs Avibe, or with his
// passkey on the new device itself. One set of words for the device, wherever it is spoken of: the card on
// a known device, the row in 设置 › 设备, the new device's own page, the page the mail's link opens.
// Views only: what is asked, answered and recorded is handed in.
import { type ReactNode } from 'react';
import { Globe, KeyRound, Laptop, LoaderCircle, Monitor, MonitorSmartphone, ShieldCheck, Smartphone, X } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { Button } from '../ui/button';
import { KeptTail } from '../ui/kept-tail';
import { deviceTime, timeParts } from './format';
import { IconTile } from './parts';
import type { DeviceKind, DeviceRecord, GuardState } from './types';

/** A device this Avibe has not seen before, as it is spoken of everywhere. */
export type NewDevice = {
  id: string;
  /** 「Safari · iPhone」: the name it will have in the list. */
  name: string;
  kind: DeviceKind;
  account: string;
  record: DeviceRecord;
};

export const SECURITY_URL = 'https://avibe.bot/app/account/security';
const kindIcon = { host: Laptop, iphone: Smartphone, desktop: Monitor, browser: Globe, other: MonitorSmartphone } as const;

/** 「上海 · 203.0.113.24」; what is not known is left out. */
export const recordFrom = (t: TFunction, record: DeviceRecord): string | null =>
  [record.city, record.ip].filter(Boolean).join(t('devices.partSeparator')) || null;
/** How this Avibe knows the address. */
export const recordSeen = (t: TFunction, record: DeviceRecord): string | null =>
  record.seen ? t(record.seen === 'direct' ? 'devices.guard.seen.direct' : 'devices.guard.seen.tunnel') : null;
/** Who said yes. */
export const recordYes = (t: TFunction, record: DeviceRecord): string | null => {
  const { yes } = record;
  if (!yes) return null;
  if (yes.by === 'device') return t('devices.guard.yesBy.device', { device: yes.device });
  return t(yes.by === 'passkey' ? 'devices.guard.yesBy.passkey' : yes.by === 'host' ? 'devices.guard.yesBy.host' : 'devices.guard.yesBy.guardOn');
};
/** A time with its date, for what is read on another day than it was written. */
export const datedTime = (t: TFunction, language: string, iso: string): string => {
  const parts = timeParts(iso, language);
  return parts ? t('devices.time.dated', { date: parts.date, time: parts.time }) : iso;
};
/** A time that is still to come: today's by its hour, a later day's with its date. */
export const untilText = (t: TFunction, language: string, iso: string): string => {
  const parts = timeParts(iso, language);
  if (!parts) return iso;
  const sameDay = new Date(parts.at).toDateString() === new Date(Date.now()).toDateString();
  return sameDay ? t('devices.time.today', { time: parts.time }) : t('devices.time.dated', { date: parts.date, time: parts.time });
};
/** One line for where there is room for one: a notification, a subject. 「Safari · iPhone，上海，16:00」 */
export const newDeviceLine = (t: TFunction, language: string, device: NewDevice): string => {
  const time = timeParts(device.record.at, language)?.time ?? '';
  return device.record.city
    ? t('devices.guard.line', { device: device.name, city: device.record.city, time })
    : t('devices.guard.linePlain', { device: device.name, time });
};

/** The record, row by row: the same four wherever a device is asked about. */
export function RecordFacts({ device, absolute = false, className = '' }: {
  device: NewDevice;
  /** Read later than it was written (a mail's page): the day by its date, never 「今天」. */
  absolute?: boolean;
  className?: string;
}) {
  const { t, i18n } = useTranslation();
  const from = recordFrom(t, device.record);
  const seen = recordSeen(t, device.record);
  const rows: Array<[string, ReactNode]> = [
    [t('devices.guard.facts.device'), device.name],
    [t('devices.guard.facts.account'), device.account],
    [t('devices.guard.facts.time'), absolute ? datedTime(t, i18n.language, device.record.at) : deviceTime(device.record.at, t, i18n.language, 'stamp')],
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

/** 「新设备要我点头」 in the panel that says how this Avibe is reached, under the address and its switch. Turned
 *  on, the lines under it say what counts as known from now; they stay until he has looked. */
export function GuardRow({ guard, onChange, onDismiss, onMakePasskey }: {
  guard: GuardState;
  onChange?: (on: boolean) => void;
  onDismiss?: () => void;
  onMakePasskey?: () => void;
}) {
  const { t } = useTranslation();
  const title = t('devices.guard.title');
  return (
    <div data-guard="" className="border-t border-border">
      <div className="flex items-center gap-3.5 px-5 py-3.5">
        <IconTile tone={guard.on ? 'on' : 'plain'}><ShieldCheck size={18} /></IconTile>
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-medium text-foreground">{title}</div>
          <div className="mt-0.5 text-[11px] leading-relaxed text-muted"><KeptTail text={t('devices.guard.lead')} /></div>
        </div>
        <ToggleSwitch enabled={guard.on} disabled={guard.busy} onClick={() => onChange?.(!guard.on)} label={title} />
      </div>
      {guard.failed && (
        <p role="alert" className="px-5 pb-3 pl-[70px] text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.failed')}</p>
      )}
      {guard.on && guard.justOn && (
        <div data-guard-just-on="" role="status" className="flex flex-col gap-2 border-t border-border bg-mint/[0.05] px-5 py-3 md:flex-row md:items-start md:gap-4">
          <div className="min-w-0 flex-1 text-[12px] leading-relaxed text-foreground">
            <p><KeptTail text={t('devices.guard.justOn', { count: guard.justOn.known })} /></p>
            {!guard.justOn.passkey && (
              <p className="mt-1.5 text-muted">
                <KeptTail text={t('devices.guard.noPasskey')} />{' '}
                <button type="button" onClick={onMakePasskey} className="font-medium text-cyan-ink underline-offset-2 hover:underline">{t('devices.guard.makePasskey')}</button>
              </p>
            )}
          </div>
          <Button variant="secondary" size="xs" className="shrink-0 self-start" onClick={onDismiss}>{t('devices.guard.justOnDismiss')}</Button>
        </div>
      )}
    </div>
  );
}

/** What stands in the two answers' place once one was given. */
export type KnockAnswer = 'yes' | 'no' | 'expired' | 'failed';

/** The two answers. They weigh the same: nothing on the card pushes one of them. `other`: the device is
 *  another account's, and the owner answers for it. */
export function KnockAnswers({ other = false, busy = false, onAnswer }: { other?: boolean; busy?: boolean; onAnswer?: (yes: boolean) => void }) {
  const { t } = useTranslation();
  return (
    <div className="grid grid-cols-2 gap-2">
      <Button variant="outline" size="sm" disabled={busy} data-knock-no="" onClick={() => onAnswer?.(false)}>{t(other ? 'devices.guard.card.noOther' : 'devices.guard.card.no')}</Button>
      <Button variant="outline" size="sm" disabled={busy} data-knock-yes="" onClick={() => onAnswer?.(true)}>{t(other ? 'devices.guard.card.yesOther' : 'devices.guard.card.yes')}</Button>
    </div>
  );
}

/** What he reads after 「不是我」: the device is out, and what to do about the account. */
export function AfterNo({ said }: { said: string }) {
  return (
    <div className="flex flex-col gap-1 text-[12px] leading-relaxed">
      <p className="font-medium text-foreground">{said}</p>
      <p className="text-muted">
        <Trans
          i18nKey="devices.guard.card.then"
          components={{ go: <a href={SECURITY_URL} target="_blank" rel="noreferrer" className="whitespace-nowrap font-medium text-cyan-ink underline underline-offset-2" /> }}
        />
      </p>
    </div>
  );
}

/** The question, on top of whatever page a known device has open, and on the computer that runs Avibe. It
 *  stays until it is answered or put away; put away, the device still waits in 设置 › 设备. */
export function KnockCard({ device, viewerAccount, answer, more = 0, busy, onAnswer, onClose }: {
  device: NewDevice;
  /** The account of whoever looks: a device of another account is asked about by its name. */
  viewerAccount?: string;
  answer?: KnockAnswer;
  /** How many more wait behind this one. */
  more?: number;
  busy?: boolean;
  onAnswer?: (yes: boolean) => void;
  onClose?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const Icon = kindIcon[device.kind];
  const other = Boolean(viewerAccount) && device.account !== viewerAccount;
  // How the address was learned stands in the detail, the mail and the link's page, not here.
  const from = recordFrom(t, device.record);
  return (
    <div
      role="alertdialog"
      aria-label={t('devices.guard.card.title')}
      data-knock-card={answer ?? 'asks'}
      className="pointer-events-auto flex w-full flex-col gap-3 rounded-xl border border-gold/40 bg-popover px-4 py-3.5 text-popover-foreground shadow-elevation-2"
    >
      <div className="flex items-start gap-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/10 text-gold-ink"><Icon size={18} /></span>
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-semibold text-foreground">
            {other ? t('devices.guard.card.titleOther', { account: device.account }) : t('devices.guard.card.title')}
          </div>
          <div className="mt-0.5 truncate text-[13px] text-foreground">{device.name}</div>
          <div className="mt-0.5 text-[11px] leading-relaxed text-muted">
            {[other ? null : device.account, deviceTime(device.record.at, t, i18n.language, 'stamp')].filter(Boolean).join(t('devices.partSeparator'))}
          </div>
          {from && <div className="text-[11px] leading-relaxed text-muted">{from}</div>}
        </div>
        <button type="button" onClick={onClose} aria-label={t('devices.guard.card.close')} title={t('devices.guard.card.close')} className="-mr-1 -mt-1 grid size-7 shrink-0 place-items-center rounded-md text-muted transition hover:bg-wash hover:text-foreground">
          <X className="size-4" />
        </button>
      </div>
      {answer === 'yes' ? (
        <p role="status" className="text-[12px] leading-relaxed text-mint-ink">{t('devices.guard.card.letIn')}</p>
      ) : answer === 'no' ? (
        <div role="status"><AfterNo said={t('devices.guard.card.keptOut')} /></div>
      ) : answer === 'expired' ? (
        <p role="status" className="text-[12px] leading-relaxed text-muted">{t('devices.guard.card.expired')}</p>
      ) : (
        <>
          {answer === 'failed' && <p role="alert" className="text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.card.failed')}</p>}
          <KnockAnswers other={other} busy={busy} onAnswer={onAnswer} />
          {more > 0 && <p className="text-center text-[11px] text-muted">{t('devices.guard.card.more', { count: more })}</p>}
        </>
      )}
    </div>
  );
}

/** Where the card stands: on top of the page, clear of the status bar, never wider than a phone. */
export function KnockPlace({ children }: { children: ReactNode }) {
  return (
    <div className="pointer-events-none fixed inset-x-3 top-[max(0.75rem,env(safe-area-inset-top))] z-[70] flex justify-center">
      <div className="w-full max-w-[420px] motion-pop-in">{children}</div>
    </div>
  );
}

export type WaitState = 'waiting' | 'refused' | 'expired';

/** What the new device itself shows after the sign-in, before anything of this Avibe: that it is new, by
 *  which name it is asked about, and the ways in, one beside the other. Two of them are answered elsewhere
 *  and need nothing here; the third is done here, and is not listed for whoever has no passkey: a way that
 *  is not there helps nobody who stands outside. */
export function WaitingPage({ device, state = 'waiting', until, known = true, passkey = true, passkeyBusy = false, passkeyFailed = false, offline = false, onPasskey, onSignOut, onAgain }: {
  device: NewDevice;
  state?: WaitState;
  /** Until when the request stands. */
  until?: string;
  /** He has a device that may answer. */
  known?: boolean;
  /** He has a passkey this Avibe knows. */
  passkey?: boolean;
  passkeyBusy?: boolean;
  passkeyFailed?: boolean;
  offline?: boolean;
  onPasskey?: () => void;
  onSignOut?: () => void;
  onAgain?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const Icon = kindIcon[device.kind];
  const signOut = (
    <button type="button" onClick={onSignOut} className="text-[12px] text-muted underline-offset-2 hover:text-foreground hover:underline">{t('devices.guard.wait.signOut')}</button>
  );
  if (state !== 'waiting') {
    return (
      <main data-wait-page={state} className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md">
          <div className="mb-6 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
          <p className="text-balance text-[15px] leading-relaxed text-foreground">{t(state === 'refused' ? 'devices.guard.wait.refused' : 'devices.guard.wait.expired')}</p>
          <div className="mt-7 flex flex-wrap items-center gap-4">
            {state === 'expired' && <Button variant="brand" onClick={onAgain}>{t('devices.guard.wait.again')}</Button>}
            {signOut}
          </div>
        </div>
      </main>
    );
  }
  const ways: Array<{ id: string; icon: typeof Globe; name: string; how: string; off?: boolean; action?: ReactNode }> = [
    { id: 'known', icon: Smartphone, name: t('devices.guard.wait.known'), how: t(known ? 'devices.guard.wait.knownHow' : 'devices.guard.wait.knownNone'), off: !known },
    { id: 'host', icon: Laptop, name: t('devices.guard.wait.host'), how: t('devices.guard.wait.hostHow') },
  ];
  if (passkey) {
    ways.push({
      id: 'passkey', icon: KeyRound, name: t('devices.guard.wait.passkey'), how: t('devices.guard.wait.passkeyHow'),
      action: (
        <Button variant="brand" size="sm" disabled={passkeyBusy} data-wait-passkey="" onClick={onPasskey} className="max-md:shrink-0 md:w-full">
          {passkeyBusy && <LoaderCircle className="motion-safe:animate-spin" />}
          {t('devices.guard.wait.passkeyAction')}
        </Button>
      ),
    });
  }
  return (
    <main data-wait-page="waiting" className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
      <div className="w-full max-w-md md:max-w-2xl">
        {offline && <p role="alert" className="mb-5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2 text-[12px] leading-relaxed text-foreground">{t('devices.guard.wait.offline')}</p>}
        <div className="mb-5 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
        <h1 className="text-xl font-semibold text-foreground">{t('devices.guard.wait.title')}</h1>
        <p className="mt-2 text-[14px] leading-relaxed text-muted">{t('devices.guard.wait.lead')}</p>
        <p className="mt-4 text-[13px] text-foreground">
          <span className="text-muted">{t('devices.guard.wait.thisDevice')}</span>
          <span className="ml-2 font-medium">{[device.name, device.record.city].filter(Boolean).join(t('devices.partSeparator'))}</span>
        </p>
        <div className="mt-6 flex items-center justify-between gap-3">
          <span data-wait-ways="" className="text-[12px] font-semibold text-muted">{t(ways.length === 3 ? 'devices.guard.wait.ways' : 'devices.guard.wait.waysFew')}</span>
          <span role="status" data-wait-listening="" className="inline-flex items-center gap-1.5 text-[12px] text-muted">
            <span className="relative flex size-2">
              <span className="absolute inline-flex size-full rounded-full bg-mint opacity-60 motion-safe:animate-ping" />
              <span className="relative inline-flex size-2 rounded-full bg-mint" />
            </span>
            {t('devices.guard.wait.listening')}
          </span>
        </div>
        {/* One beside the other where there is room, one under the other on a phone; one surface, hairlines between. */}
        <ul className={`mt-2 overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0 md:grid ${ways.length === 3 ? 'md:grid-cols-3' : 'md:grid-cols-2'}`}>
          {ways.map((way) => (
            <li key={way.id} data-wait-way={way.id} className="flex items-center gap-3 border-b border-border px-4 py-3 last:border-b-0 md:flex-col md:items-start md:gap-2.5 md:border-b-0 md:border-r md:px-4 md:py-4 md:last:border-r-0">
              <span className={`flex size-9 shrink-0 items-center justify-center rounded-lg ${way.off ? 'bg-field text-muted/60' : 'bg-field text-muted'}`}><way.icon size={18} /></span>
              <span className="min-w-0 flex-1">
                <span className={`block text-[13px] font-medium ${way.off ? 'text-muted' : 'text-foreground'}`}>{way.name}</span>
                <span className="block text-[11px] leading-relaxed text-muted">{way.how}</span>
              </span>
              {way.action}
            </li>
          ))}
        </ul>
        {passkeyFailed && <p role="alert" className="mt-2 text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.wait.passkeyFailed')}</p>}
        <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
          {until ? <span className="text-[12px] text-muted">{t('devices.guard.wait.until', { time: untilText(t, i18n.language, until) })}</span> : <span />}
          {signOut}
        </div>
      </div>
    </main>
  );
}

export type StrikeState = 'ask' | 'busy' | 'done' | 'used' | 'gone' | 'failed';

/** What the link in the mail opens: a page of his own Avibe with one button. Opening it does nothing; the
 *  button signs this one device out, or keeps it out while it still waits, and nothing else can be done
 *  from here. No sign-in is asked. */
export function StrikePage({ device, host, waiting = false, state = 'ask', onStrike }: {
  device: NewDevice;
  /** This Avibe's address, as the browser shows it. */
  host?: string;
  /** The device is still outside, or was when the button was tapped: it is kept out, not signed out. */
  waiting?: boolean;
  state?: StrikeState;
  onStrike?: () => void;
}) {
  const { t } = useTranslation();
  const Icon = kindIcon[device.kind];
  const over = state === 'done' || state === 'used' || state === 'gone';
  return (
    <main data-strike-page={state} className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
      <div className="w-full max-w-md">
        {host && <div className="mb-5 font-mono text-[12px] text-muted">{host}</div>}
        <div className="mb-5 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
        {over ? (
          <>
            <h1 className="text-xl font-semibold text-foreground">
              {state === 'done' ? t(waiting ? 'devices.guard.strike.doneWaiting' : 'devices.guard.strike.doneIn') : t(state === 'used' ? 'devices.guard.strike.used' : 'devices.guard.strike.gone')}
            </h1>
            <RecordFacts device={device} absolute className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />
            {state === 'done' && (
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
            <h1 className="text-xl font-semibold text-foreground">{t(waiting ? 'devices.guard.strike.titleWaiting' : 'devices.guard.strike.titleIn')}</h1>
            <p className="mt-2 text-[14px] leading-relaxed text-muted">{t(waiting ? 'devices.guard.strike.leadWaiting' : 'devices.guard.strike.leadIn')}</p>
            <RecordFacts device={device} absolute className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />
            {state === 'failed' && <p role="alert" className="mt-3 text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.strike.failed')}</p>}
            <Button variant="destructive" className="mt-6 w-full" disabled={state === 'busy'} data-strike="" onClick={onStrike}>
              {state === 'busy' && <LoaderCircle className="motion-safe:animate-spin" />}
              {t(waiting ? 'devices.guard.strike.actionWaiting' : 'devices.guard.strike.actionIn')}
            </Button>
          </>
        )}
      </div>
    </main>
  );
}
