// A device this Avibe had not seen before, wherever it is spoken of: the row in 设置 › 设备, and the page the
// link in the mail opens. What is said is what this Avibe itself wrote down when the device came.
// Views only: what is recorded and answered is handed in. design: device/new
import { useEffect, useRef, type ReactNode } from 'react';
import { ChevronRight, Globe, KeyRound, Laptop, LoaderCircle, Monitor, MonitorSmartphone, ShieldAlert, ShieldCheck, Smartphone, X } from 'lucide-react';
import { Trans, useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';

import { ToggleSwitch } from '../settings/SettingsPrimitives';
import { cn } from '@/lib/utils';
import { Button } from '../ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '../ui/dialog';
import { KeptTail } from '../ui/kept-tail';
import { deviceTime, recordFrom, recordSeen, regionName, timeParts } from './format';
import { IconTile } from './parts';
import { knockTitle, untilText } from './rules';
import type { DeviceKind, DeviceRecord, GuardState, PasskeyEntry } from './types';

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

/** 「新设备需要我确认」 in the panel that says how this Avibe is reached, under the address and its switch. Turned
 *  on, the lines under it say what counts as known from now; they stay until he has looked. */
export function GuardRow({ guard, desktopFirst = false, passkey = false, onChange, onDismiss }: {
  guard: GuardState;
  desktopFirst?: boolean;
  /** A key was made, so the computer is no longer the only way left. */
  passkey?: boolean;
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
          <div className="mt-0.5 text-[11px] leading-relaxed text-muted"><KeptTail text={t(passkey ? 'devices.guard.lastWayPasskey' : 'devices.guard.lastWay')} /></div>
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

/** A button that is not to be pressed just now, and keeps the focus. */
const RESTING = 'aria-disabled:cursor-not-allowed aria-disabled:opacity-50 aria-disabled:shadow-none';

/** `in`: confirmed, while the way through the sign-in opens this Avibe. */
export type WaitState = 'waiting' | 'in' | 'refused' | 'expired' | 'left' | 'full';

/** Where the third way stands on the waiting page. `offered`: it can be pressed. `busy`: on the way to the page that
 *  asks for the key, or its answer is back and this Avibe is checking it. `failed`: the answer was not taken, it can be
 *  pressed again. `unopened`: that page did not open. `ended`: five answers were not taken, so this request has no
 *  third way any more. */
export type WaitPasskey = 'offered' | 'busy' | 'failed' | 'unopened' | 'ended';

/** What the new device itself shows after the sign-in, before anything of this Avibe: that it is new, by
 *  which name it is asked about, and the ways in, one beside the other. Two are answered elsewhere and need
 *  nothing here; the third, his passkey, is begun here and is there only where one was made. */
export function WaitingPage({ device, state = 'waiting', until, known = true, invited = false, offline = false, failed = false, passkey, onPasskey, onSignOut, onAgain }: {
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
  /** The third way. Absent where there is none: no key was made, the account is not the owner's, the place
   *  cannot open that page. Then nothing is said of it. */
  passkey?: WaitPasskey;
  onPasskey?: () => void;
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
            {t(state === 'in' ? 'devices.guard.wait.opening' : state === 'refused' ? 'devices.guard.wait.refused' : state === 'left' ? 'devices.guard.wait.left' : state === 'full' ? 'devices.guard.wait.full' : 'devices.guard.wait.expired')}
          </h1>
          {failure}
          <div className="mt-7 flex flex-wrap items-center gap-4">
            {state !== 'refused' && state !== 'in' && <Button variant="brand" onClick={onAgain}>{t('devices.guard.wait.again')}</Button>}
            {state !== 'left' && state !== 'full' && state !== 'in' && signOut}
          </div>
        </div>
      </main>
    );
  }
  const ways: Array<{ id: string; icon: typeof Globe; name: string; how: string; off?: boolean; action?: ReactNode }> = [
    ...(known || !invited ? [{ id: 'known', icon: Smartphone, name: t('devices.guard.wait.known'), how: t(known ? 'devices.guard.wait.knownHow' : 'devices.guard.wait.knownNone'), off: !known }] : []),
    invited
      ? { id: 'owner', icon: ShieldCheck, name: t('devices.guard.wait.owner'), how: t('devices.guard.wait.ownerHow') }
      : { id: 'host', icon: Laptop, name: t('devices.guard.wait.host'), how: t('devices.guard.wait.hostHow') },
  ];
  if (passkey && !invited) {
    const ended = passkey === 'ended';
    ways.push({
      id: 'passkey', icon: KeyRound, name: t('devices.guard.wait.passkey'), off: ended,
      how: t(ended ? 'devices.guard.wait.passkeyEnded' : 'devices.guard.wait.passkeyHow'),
      // The answer to the press stands where the button stood: busy while this Avibe checks what came back.
      action: ended ? undefined : (
        // Not `disabled`: the focus stays on it while it is busy.
        <Button variant="brand" size="sm" aria-disabled={passkey === 'busy' || offline} data-wait-passkey="" onClick={() => { if (passkey !== 'busy' && !offline) onPasskey?.(); }} className={cn('max-md:shrink-0 md:w-full', RESTING)}>
          {passkey === 'busy' && <LoaderCircle className="motion-safe:animate-spin" />}
          {t(passkey === 'busy' ? 'devices.guard.wait.passkeyChecking' : 'devices.guard.wait.passkeyAction')}
        </Button>
      ),
    });
  }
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
        <ul className={cn('mt-2 overflow-hidden rounded-xl border border-edge bg-surface shadow-elevation-0', ways.length === 2 && 'md:grid md:grid-cols-2', ways.length > 2 && 'md:grid md:grid-cols-3')}>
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
        {/* An answer that was not taken, or a page that did not open: directly under the ways. */}
        {(passkey === 'failed' || passkey === 'unopened') && <p role="alert" data-wait-passkey-failed="" className="mt-2 text-[12px] leading-relaxed text-gold-ink">{t(passkey === 'failed' ? 'devices.guard.wait.passkeyFailed' : 'devices.guard.wait.passkeyUnopened')}</p>}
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

// ----- The passkey as third way -----

/** An answer by passkey came back into a browser that had asked for none: the one sign that somebody tries to
 *  borrow his touch. This Avibe has ended that request; the page says so, in the form of the page the mail's
 *  link opens. `device`: what was written down of the request that was ended, shown once and only where the
 *  answer was signed by a key of his own; loaded again, the sentences stand alone. Of the record the page shows
 *  the device's name, the account, the time and the country, and no network address, whatever it was given. */
export function StrayConfirmPage({ device, host, onOpenDevices }: {
  device: NewDevice | null;
  /** This Avibe's address, as the browser shows it. */
  host?: string;
  onOpenDevices?: () => void;
}) {
  const { t } = useTranslation();
  // It takes the place of an empty page: it is read out, and the focus stands there.
  const said = useRef<HTMLHeadingElement>(null);
  useEffect(() => said.current?.focus(), []);
  return (
    <main data-stray-page="" className="flex min-h-screen items-center justify-center bg-background px-5 py-8 text-foreground">
      <div className="w-full max-w-md">
        {host && <div className="mb-5 font-mono text-[12px] text-muted">{host}</div>}
        <div className="mb-5 grid size-12 place-items-center rounded-2xl border border-gold/40 bg-gold/10"><ShieldAlert className="size-5 text-gold-ink" /></div>
        <h1 ref={said} tabIndex={-1} className="text-pretty text-xl font-semibold leading-snug text-foreground outline-none">{t('devices.guard.stray.title')}</h1>
        <p className="mt-2 text-[14px] leading-relaxed text-foreground">
          <Trans
            i18nKey="devices.guard.stray.lead"
            components={{ go: <a href={SECURITY_URL} target="_blank" rel="noreferrer" className="whitespace-nowrap font-medium text-cyan-ink underline underline-offset-2" /> }}
          />
        </p>
        {device && (
          <>
            <div className="mt-6 text-[12px] font-semibold text-muted">{t('devices.guard.stray.refused')}</div>
            <RecordFacts device={{ ...device, record: { at: device.record.at, country: device.record.country } }} className="mt-2 rounded-xl border border-edge bg-surface px-4 py-3.5 shadow-elevation-0" />
          </>
        )}
        <Button variant="secondary" className="mt-6 w-full" data-stray-devices="" onClick={onOpenDevices}>{t('devices.guard.stray.devices')}</Button>
      </div>
    </main>
  );
}

/** 「通行密钥」 under the switch for new devices, in the form of 「连接方式」: whether one was made, and the way
 *  to the sheet. Drawn only while new devices need his yes, or while a key exists. */
export function PasskeyDoor({ count, onOpen }: { count: number; onOpen?: () => void }) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      data-passkey-door=""
      onClick={onOpen}
      className="flex w-full items-center justify-between gap-3 border-t border-border px-5 py-2.5 text-left text-[12px] text-muted transition-colors hover:bg-field/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
    >
      <span>{t('devices.guard.passkey.title')}</span>
      <span className="flex items-center gap-1.5">
        <span className={count > 0 ? 'text-foreground' : undefined}>{count > 0 ? t('devices.guard.passkey.count', { count }) : t('devices.guard.passkey.none')}</span>
        <ChevronRight className="size-4" />
      </span>
    </button>
  );
}

/** A question that has just come under the pointer takes no answer yet. */
export const NO_ANSWER_MS = 700;

/** The most keys this Avibe keeps for confirming. */
export const PASSKEY_LIMIT = 5;

/** The sheet behind 「通行密钥」: what it is for, the keys that were made (what each says of itself, and its
 *  day), taking one away, and making one. Where a key goes with its keeper is said on the page that makes it. Making is
 *  only for the person at the computer that runs Avibe; elsewhere the sheet says so. Taking away asks once, in the
 *  row's own place. */
export function PasskeysDialog({ open, onOpenChange, keys, canCreate, asking = null, busy = false, failed = false, onCreate, onAskRemove, onRemove }: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  keys: readonly PasskeyEntry[];
  /** The person at the computer that runs Avibe. False elsewhere; absent where none is made just now. */
  canCreate?: boolean;
  /** The key he is asked about before it is taken away. */
  asking?: string | null;
  busy?: boolean;
  failed?: boolean;
  onCreate?: () => void;
  onAskRemove?: (id: string | null) => void;
  onRemove?: (id: string) => void;
}) {
  const { t, i18n } = useTranslation();
  const full = keys.length >= PASSKEY_LIMIT;
  const sheet = useRef<HTMLDivElement>(null);
  // The second press stands where the first did: it takes no answer before the question could be read.
  const read = useRef(false);
  useEffect(() => {
    read.current = false;
    const timer = window.setTimeout(() => { read.current = true; }, NO_ANSWER_MS);
    return () => window.clearTimeout(timer);
  }, [asking]);
  const press = (id: string) => {
    if (busy) return;
    if (asking !== id) onAskRemove?.(id);
    else if (read.current) onRemove?.(id);
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        ref={sheet} className="outline-none sm:max-w-md" closeLabel={t('common.close')}
        // Not on the first 「删除」; and a key that is held down presses once.
        onOpenAutoFocus={(event) => { event.preventDefault(); sheet.current?.focus(); }}
        onKeyDown={(event) => { if (event.repeat && event.key === 'Enter') event.preventDefault(); }}
      >
        <DialogHeader>
          <DialogTitle>{t('devices.guard.passkey.title')}</DialogTitle>
          <DialogDescription>{t('devices.guard.passkey.lead')}</DialogDescription>
        </DialogHeader>
        {keys.length > 0 && (
          // Lines of the sheet itself, hairlines between: no box inside the box.
          <ul data-passkey-list="" className="divide-y divide-border border-y border-border">
            {keys.map((key) => {
              const asked = asking === key.id;
              return (
                <li key={key.id} data-passkey={key.id} className="flex min-h-[56px] items-center gap-3 py-2.5">
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-lg bg-field text-muted"><KeyRound size={18} /></span>
                  <span className="min-w-0 flex-1">
                    <span id={`passkey-${key.id}`} className={cn('block text-[13px] font-medium text-foreground', asked ? '[overflow-wrap:anywhere]' : 'truncate')}>{key.name}</span>
                    {asked ? (
                      // Which key is asked about stays said: the question takes the day's line.
                      <span role="alert" className="block text-[11px] leading-relaxed text-foreground">{t('devices.guard.passkey.removeAsk')}</span>
                    ) : (
                      <span className={cn('block text-[11px] leading-relaxed', key.fresh ? 'text-mint-ink' : 'text-muted')}>
                        {key.fresh ? t('devices.guard.passkey.fresh') : t('devices.guard.passkey.made', { date: deviceTime(key.at, t, i18n.language, 'date') })}
                      </span>
                    )}
                  </span>
                  {asked && <Button variant="ghost" size="xs" aria-disabled={busy} className={RESTING} onClick={() => { if (!busy) onAskRemove?.(null); }}>{t('common.cancel')}</Button>}
                  <Button
                    variant={asked ? 'destructive' : 'ghost'} size="xs" aria-disabled={busy} id={`remove-${key.id}`} aria-labelledby={`remove-${key.id} passkey-${key.id}`}
                    data-passkey-remove="" className={cn(RESTING, !asked && 'text-muted')} onClick={() => press(key.id)}
                  >
                    {t('devices.guard.passkey.remove')}
                  </Button>
                </li>
              );
            })}
          </ul>
        )}
        {failed && <p role="alert" className="text-[12px] leading-relaxed text-gold-ink">{t('devices.guard.failed')}</p>}
        {canCreate ? (
          <div className="flex flex-col gap-2">
            <Button variant={keys.length ? 'secondary' : 'default'} disabled={full} aria-disabled={busy} data-passkey-create="" className={RESTING} onClick={() => { if (!busy) onCreate?.(); }}>
              <KeyRound />
              {t('devices.guard.passkey.create')}
            </Button>
            {full && <p className="text-[12px] leading-relaxed text-muted">{t('devices.guard.passkey.full', { count: PASSKEY_LIMIT })}</p>}
          </div>
        ) : canCreate === false && (
          <p data-passkey-elsewhere="" className="text-[12px] leading-relaxed text-foreground">{t('devices.guard.passkey.onlyAtHost')}</p>
        )}
      </DialogContent>
    </Dialog>
  );
}
