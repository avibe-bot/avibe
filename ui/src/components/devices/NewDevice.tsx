// A device this Avibe had not seen before, wherever it is spoken of: the row in 设置 › 设备, and the page the
// link in the mail opens. What is said is what this Avibe itself wrote down when the device came.
// Views only: what is recorded and answered is handed in. design: device/new
import { useEffect, useRef, type ReactNode } from 'react';
import { Globe, Laptop, LoaderCircle, Monitor, MonitorSmartphone, ShieldCheck, Smartphone, X } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { cn } from '@/lib/utils';
import { Button } from '../ui/button';
import { KeptTail } from '../ui/kept-tail';
import { deviceTime, recordFrom, regionName, timeParts } from './format';
import { IconTile } from './parts';
import type { DeviceKind, DeviceRecord, GuardState } from './types';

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

/** Who said yes. */
export const recordYes = (t: TFunction, record: DeviceRecord): string | null => {
  const { yes } = record;
  if (!yes) return null;
  if (yes.by === 'device') return t('devices.guard.yesBy.device', { device: yes.device ?? t('devices.kindName.other') });
  return t(yes.by === 'host' ? 'devices.guard.yesBy.host' : 'devices.guard.yesBy.guardOn');
};
/** How this Avibe knows the address. */
export const recordSeen = (t: TFunction, record: DeviceRecord): string | null =>
  record.seen ? t(record.seen === 'direct' ? 'devices.guard.seen.direct' : 'devices.guard.seen.tunnel') : null;
/** A time with its date, for what is read on another day than it was written. */
const datedTime = (t: TFunction, language: string, iso: string): string => {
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

/** 「新设备需要我确认」 in the panel that says how this Avibe is reached, under the address and its switch. Turned
 *  on, the lines under it say what counts as known from now; they stay until he has looked. */
export function GuardRow({ guard, desktopFirst = false, onChange, onDismiss }: {
  guard: GuardState;
  desktopFirst?: boolean;
  onChange?: (on: boolean) => void;
  onDismiss?: () => void;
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
          {desktopFirst && <div className="mt-0.5 text-[11px] leading-relaxed text-muted"><KeptTail text={t('devices.guard.desktopFirst')} /></div>}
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

/** What he reads after a no: the device is out, and, where the account is his own, what to do about it. */
export function AfterNo({ said, other = false }: { said: string; other?: boolean }) {
  return (
    <div className="flex flex-col gap-1 text-[12px] leading-relaxed">
      <p className="font-medium text-foreground">{said}</p>
      {!other && (
        <p className="text-muted">
          <Trans
            i18nKey="devices.guard.card.then"
            components={{ go: <a href={SECURITY_URL} target="_blank" rel="noreferrer" className="whitespace-nowrap font-medium text-cyan-ink underline underline-offset-2" /> }}
          />
        </p>
      )}
    </div>
  );
}

export const knockTitle = (t: TFunction, account: string, other: boolean) =>
  other ? t('devices.guard.card.titleOther', { account }) : t('devices.guard.card.title');

/** The question, on top of whatever page a known device has open, and on the computer that runs Avibe. It
 *  stays until it is answered or put away; put away, the device still waits in 设置 › 设备. */
export function KnockCard({ device, other = false, answer, more = 0, busy, onAnswer, onClose }: {
  device: NewDevice;
  /** Another account's device: asked about by that account's name, and the owner answers for it. */
  other?: boolean;
  answer?: KnockAnswer;
  /** How many more wait behind this one. */
  more?: number;
  busy?: boolean;
  onAnswer?: (yes: boolean) => void;
  onClose?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const Icon = kindIcon[device.kind];
  // How the address was learned stands in the detail, the mail and the link's page, not here.
  const from = recordFrom(t, i18n.language, device.record);
  return (
    <div
      // It takes no focus, so it is no dialog: `NewDeviceAsk` says aloud that it is here and what became of it.
      role="region"
      aria-label={knockTitle(t, device.account, other)}
      data-knock-card={answer ?? 'asks'}
      className="pointer-events-auto flex w-full flex-col gap-3 rounded-xl border border-gold/40 bg-popover px-4 py-3.5 text-popover-foreground shadow-elevation-2"
    >
      <div className="flex items-start gap-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-gold/10 text-gold-ink"><Icon size={18} /></span>
        <div className="min-w-0 flex-1">
          <div className="text-[13px] font-semibold text-foreground">{knockTitle(t, device.account, other)}</div>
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
        <p className="text-[12px] leading-relaxed text-mint-ink">{t(other ? 'devices.guard.card.letInOther' : 'devices.guard.card.letIn')}</p>
      ) : answer === 'no' ? (
        <AfterNo said={t('devices.guard.card.keptOut')} other={other} />
      ) : answer === 'expired' ? (
        <p className="text-[12px] leading-relaxed text-muted">{t('devices.guard.card.expired')}</p>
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

/** Where the card stands: on top of the page, clear of the status bar and of the Desktop app's title bar, never wider than a phone.
 *  A press on it is none on the page: a dialog that is open under it stays open, with what he has typed. */
export function KnockPlace({ children }: { children: ReactNode }) {
  const place = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const at = place.current;
    const mine = (event: Event) => event.stopPropagation();
    at?.addEventListener('pointerdown', mine);
    return () => at?.removeEventListener('pointerdown', mine);
  }, []);
  return (
    <div ref={place} data-settings-interaction-owner="true" className="pointer-events-none fixed inset-x-3 top-[calc(var(--shell-titlebar-inset,0px)+max(0.75rem,env(safe-area-inset-top)))] z-[70] flex justify-center">
      <div className="w-full max-w-[420px] motion-pop-in">{children}</div>
    </div>
  );
}

export type WaitState = 'waiting' | 'refused' | 'expired' | 'left' | 'full';

/** What the new device itself shows after the sign-in, before anything of this Avibe: that it is new, by
 *  which name it is asked about, and the ways in, one beside the other. Both are answered elsewhere and need
 *  nothing here. */
export function WaitingPage({ device, state = 'waiting', until, known = true, invited = false, offline = false, failed = false, onSignOut, onAgain }: {
  /** Null where nothing was written down, because too many wait already. */
  device: NewDevice | null;
  state?: WaitState;
  /** Until when the request stands. */
  until?: string;
  /** This account has a confirmed device of its own. */
  known?: boolean;
  /** The account is not the owner's: the computer is not his, and the owner may answer. */
  invited?: boolean;
  /** Signing out did not go through. */
  failed?: boolean;
  offline?: boolean;
  onSignOut?: () => void;
  onAgain?: () => void;
}) {
  const { t, i18n } = useTranslation();
  const Icon = kindIcon[device?.kind ?? 'other'];
  const signOut = (
    <button type="button" onClick={onSignOut} className="text-[12px] text-muted underline-offset-2 hover:text-foreground hover:underline">{t('devices.guard.wait.signOut')}</button>
  );
  const failure = failed && <p role="alert" className="mt-4 text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.failed')}</p>;
  // It changes by itself while nobody touches it: what it says now is read out.
  const said = useRef<HTMLHeadingElement>(null);
  const over = state !== 'waiting' || !device;
  const waited = useRef(!over);
  useEffect(() => {
    if (over && waited.current) said.current?.focus();
    waited.current = !over;
  }, [over]);
  if (state !== 'waiting' || !device) {
    return (
      <main data-wait-page={state} className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="w-full max-w-md">
          <div className="mb-6 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
          <h1 ref={said} tabIndex={-1} className="text-balance text-[15px] font-normal leading-relaxed text-foreground outline-none">
            {t(state === 'refused' ? 'devices.guard.wait.refused' : state === 'left' ? 'devices.guard.wait.left' : state === 'full' ? 'devices.guard.wait.full' : 'devices.guard.wait.expired')}
          </h1>
          {failure}
          <div className="mt-7 flex flex-wrap items-center gap-4">
            {state !== 'refused' && <Button variant="brand" onClick={onAgain}>{t('devices.guard.wait.again')}</Button>}
            {state !== 'left' && state !== 'full' && signOut}
          </div>
        </div>
      </main>
    );
  }
  const ways: Array<{ id: string; icon: typeof Globe; name: string; how: string; off?: boolean }> = [
    ...(known || !invited ? [{ id: 'known', icon: Smartphone, name: t('devices.guard.wait.known'), how: t(known ? 'devices.guard.wait.knownHow' : 'devices.guard.wait.knownNone'), off: !known }] : []),
    invited
      ? { id: 'owner', icon: ShieldCheck, name: t('devices.guard.wait.owner'), how: t('devices.guard.wait.ownerHow') }
      : { id: 'host', icon: Laptop, name: t('devices.guard.wait.host'), how: t('devices.guard.wait.hostHow') },
  ];
  const either = ways.filter((way) => !way.off).length > 1;
  // With a device of his own that may answer, he needs nobody.
  const byOwner = invited && !known;
  return (
    <main data-wait-page="waiting" className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
      <div className="w-full max-w-md md:max-w-2xl">
        {offline && <p role="alert" className="mb-5 rounded-lg border border-gold/40 bg-gold/10 px-3.5 py-2 text-[12px] leading-relaxed text-foreground">{t('devices.guard.wait.offline')}</p>}
        <div className="mb-5 grid size-12 place-items-center rounded-2xl border border-edge bg-field"><Icon className="size-5 text-muted" /></div>
        <h1 className="text-xl font-semibold text-foreground">{t('devices.guard.wait.title')}</h1>
        <p className="mt-2 text-[14px] leading-relaxed text-muted">{t(byOwner ? 'devices.guard.wait.leadInvited' : 'devices.guard.wait.lead')}</p>
        <p className="mt-4 text-[13px] text-foreground">
          <span className="text-muted">{t('devices.guard.wait.thisDevice')}</span>
          <span className="ml-2 font-medium">{[device.name, device.record.country && regionName(device.record.country, i18n.language)].filter(Boolean).join(t('devices.partSeparator'))}</span>
        </p>
        <div className="mt-6 flex items-center justify-between gap-3">
          {either ? <span data-wait-ways="" className="text-[12px] font-semibold text-muted">{t('devices.guard.wait.ways')}</span> : <span />}
          {!offline && <span role="status" data-wait-listening="" className="inline-flex items-center gap-1.5 text-[12px] text-muted">
            <span className="relative flex size-2">
              <span className="absolute inline-flex size-full rounded-full bg-mint opacity-60 motion-safe:animate-ping" />
              <span className="relative inline-flex size-2 rounded-full bg-mint" />
            </span>
            {t(byOwner ? 'devices.guard.wait.listeningOwner' : 'devices.guard.wait.listening')}
          </span>}
        </div>
        {/* One beside the other where there is room, one under the other on a phone; one surface, hairlines between. */}
        <ul className={cn('mt-2 overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', ways.length > 1 && 'md:grid md:grid-cols-2')}>
          {ways.map((way) => (
            <li key={way.id} data-wait-way={way.id} className="flex items-center gap-3 border-b border-border px-4 py-3 last:border-b-0 md:flex-col md:items-start md:gap-2.5 md:border-b-0 md:border-r md:px-4 md:py-4 md:last:border-r-0">
              <span className={`flex size-9 shrink-0 items-center justify-center rounded-lg ${way.off ? 'bg-field text-muted/60' : 'bg-field text-muted'}`}><way.icon size={18} /></span>
              <span className="min-w-0 flex-1">
                <span className={`block text-[13px] font-medium ${way.off ? 'text-muted' : 'text-foreground'}`}>{way.name}</span>
                <span className="block text-[11px] leading-relaxed text-muted">{way.how}</span>
              </span>
            </li>
          ))}
        </ul>
        {!invited && <p className="mt-2.5 text-[12px] leading-relaxed text-muted">
          <Trans i18nKey="devices.guard.wait.noScreen" components={{ command: <code className="whitespace-nowrap rounded bg-field px-1 py-0.5 font-mono text-[11px] text-foreground" /> }} />
        </p>}
        {failure}
        <div className="mt-5 flex flex-wrap items-center justify-between gap-3">
          {until ? <span className="text-[12px] text-muted">{t('devices.guard.wait.until', { time: untilText(t, i18n.language, until) })}</span> : <span />}
          {signOut}
        </div>
      </div>
    </main>
  );
}

export type StrikeState = 'ask' | 'busy' | 'done' | 'used' | 'expired' | 'gone' | 'failed';

/** What the link in the mail opens: a page of his own Avibe with one button. Opening it does nothing; the
 *  button signs this one device out, or refuses it while it still waits, and nothing else can be done from here. No sign-in is asked. */
export function StrikePage({ device, other = false, host, waiting = false, state: told = 'ask', onStrike }: {
  /** Null where the link names no device (any more), or was cut: whether the device is still in cannot be said then,
   *  so it is the link that is over, with the way to the list. */
  device: NewDevice | null;
  /** Another account's: what to do about one's own account is left out. */
  other?: boolean;
  /** This Avibe's address, as the browser shows it. */
  host?: string;
  /** The device is still outside, or was when the button was pressed: it is refused, not signed out. */
  waiting?: boolean;
  state?: StrikeState;
  onStrike?: () => void;
}) {
  const { t } = useTranslation();
  const Icon = kindIcon[device?.kind ?? 'other'];
  const state = device ? told : 'expired';
  const over = !device || state === 'done' || state === 'used' || state === 'expired' || state === 'gone';
  const overKeys = { done: waiting ? 'devices.guard.strike.doneWaiting' : 'devices.guard.strike.doneIn', used: 'devices.guard.strike.used', expired: 'devices.guard.strike.expired' } as const;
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
            <h1 className="text-xl font-semibold text-foreground">{t(waiting ? 'devices.guard.strike.titleWaiting' : 'devices.guard.strike.titleIn')}</h1>
            <p className="mt-2 text-[14px] leading-relaxed text-muted">{t(waiting ? 'devices.guard.strike.leadWaiting' : 'devices.guard.strike.leadIn')}</p>
            <RecordFacts device={device} className="mt-5 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />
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
