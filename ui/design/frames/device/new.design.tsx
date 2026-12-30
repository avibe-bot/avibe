// SCRATCH (a new device), never merged. A device never seen before, as the owner decided it on 2026-12-30:
// a switch, off by default, on 设置 › 设备 (new devices need his yes); the moment of turning it on; the new
// device that waits, with three ways in; the question on a known device; the mail, in both cases; the page
// the mail's link opens. One device, the same words in every place.
// The pictures each run on a state of their own. The page to hold (`try`) puts its panes (`try-*`: the
// known device, the new device, the mail, the computer that runs Avibe) one at a time on a phone and side
// by side on a wide screen; they share one state, and the page itself is what answers a pane that opens late.
// Every name, address and sentence of a person here is made up. 203.0.113.0/24 is an address range kept for
// examples; the city beside it is made up too.
import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react';
import { Navigate, Route, Routes } from 'react-router-dom';
import { useTranslation } from 'react-i18next';

import logo from '@/assets/logo.png';
import { AppShell } from '@/components/AppShell';
import { DevicesPageView } from '@/components/devices/DevicesPageView';
import { KnockCard, KnockPlace, StrikePage, WaitingPage, newDeviceLine, type NewDevice, type StrikeState } from '@/components/devices/NewDevice';
import type { Device, DeviceActivity, DeviceRecord, Reach } from '@/components/devices/types';
import { SettingsLayout } from '@/components/settings/SettingsLayout';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { InboxPage } from '@/components/workbench/InboxPage';
import { useToast } from '@/context/ToastContext';

import { frames, type FrameSpec, type FrameStep } from '../../frame';
import { LockScreen } from '../../kit/live-activity';
import { DESIGN_NOW } from '../../shell/clock';
import { teamFixtures } from '../../shell/teamFixtures';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { settingsFixtures } from '../settings/fixtures';
import { FRESH, NEW_ID, useOwnLab, useSharedLab, type Lab, type LabState } from './lab-store';
import { MailReader, NewDeviceMail, mailSubject, type MailCase } from './mail';

// ----- The cast -----

const ACCOUNT = 'max@example.test';
const HOST = 'max-app.avibe.bot';
const MINUTE = 60_000;
const DAY = 24 * 60;
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * MINUTE).toISOString();
/** The lab's steps as instants, three to a minute; the 600th is "now". A page to hold begins at the 560th. */
const step = (n: number) => new Date(DESIGN_NOW - (600 - n) * 20_000).toISOString();

const NEW_NAME = 'Safari · iPhone';
const NEW_FROM = { city: '上海', ip: '203.0.113.24', seen: 'tunnel' as const };
const PHONE_NAME = 'iPhone 15 Pro';
const HOST_NAME = 'Max 的 MacBook Pro';

const base: Device[] = [
  {
    id: 'host', group: 'mine', kind: 'host', name: HOST_NAME, client: { kind: 'runtime', version: '3.3.0', platform: 'macOS' },
    functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: false }],
  },
  {
    id: 'iphone', group: 'mine', kind: 'iphone', name: PHONE_NAME, account: ACCOUNT, client: { kind: 'app', version: '3.3.0', platform: 'iOS 26.1' },
    online: { path: 'punched', ms: 38 }, signedInAt: ago(21 * DAY),
    functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'schedule', on: true, canChange: true }],
  },
  {
    id: 'mini', group: 'mine', kind: 'desktop', name: 'Mac mini（办公室）', account: ACCOUNT, client: { kind: 'desktop', version: '3.3.0', platform: 'macOS 26.1' },
    lastActiveAt: ago(379), signedInAt: ago(9 * DAY), functions: [{ kind: 'notifications', on: true, canChange: true }],
  },
  {
    id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome · Windows', account: ACCOUNT, client: { kind: 'browser' },
    lastActiveAt: ago(2 * DAY + 80), signedInAt: ago(2 * DAY + 95), functions: [],
  },
];
const seededActivity: DeviceActivity[] = [
  { id: 's1', deviceId: 'mini', at: ago(379), device: 'Mac mini（办公室）', event: { kind: 'signedIn' } },
  { id: 's2', deviceId: 'chrome', at: ago(2 * DAY + 95), device: 'Chrome · Windows', event: { kind: 'signedIn' } },
];

const recordOf = (state: LabState): DeviceRecord => ({ at: step(state.cameAt), ...NEW_FROM, ...(state.yes ? { yes: state.yes } : {}) });
const newDeviceOf = (state: LabState): NewDevice => ({ id: NEW_ID, name: NEW_NAME, kind: 'browser', account: ACCOUNT, record: recordOf(state) });
/** A member's first device, which the owner answers for. */
const membersDevice: NewDevice = {
  id: 'sara-new', name: 'Chrome · macOS', kind: 'browser', account: 'sara@example.test',
  record: { at: ago(1), city: '杭州', ip: '203.0.113.80', seen: 'direct' },
};

/** The list as the page of a known device reads it. */
function devicesOf(state: LabState, self: 'iphone' | 'host'): Device[] {
  const kept = base.filter((each) => !state.signedOut.includes(each.id)).map((each) => {
    const own = each.id === self ? { ...each, self: true } : each;
    // Signed in when the switch was turned on: known from that moment.
    return state.guard && own.kind !== 'host' ? { ...own, record: { at: own.signedInAt ?? ago(DAY), yes: { by: 'guardOn' as const } } } : own;
  });
  const mine: Device = {
    id: NEW_ID, group: 'mine', kind: 'browser', name: NEW_NAME, account: ACCOUNT, client: { kind: 'browser' }, functions: [], record: recordOf(state),
  };
  if (state.stage === 'waiting') return [...kept, { ...mine, waiting: { until: new Date(Date.parse(step(state.cameAt)) + DAY * MINUTE).toISOString() } }];
  if (state.stage === 'in') return [...kept, { ...mine, online: { path: 'tunnel', ms: 120 }, signedInAt: step(state.cameAt) }];
  return kept;
}
const activityOf = (state: LabState): DeviceActivity[] => [
  ...state.log.map((each) => ({ id: `l${each.n}`, deviceId: each.deviceId, at: step(each.n), device: each.device, event: each.event })),
  ...seededActivity,
];

// ----- The known device: his Avibe, with the question on top of whatever page is open -----

function DevicesLab({ lab, self }: { lab: Lab; self: 'iphone' | 'host' }) {
  const { state, act } = lab;
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [detail, setDetail] = useState<string | undefined>();
  const [view, setView] = useState<'page' | 'activity'>('page');
  const devices = devicesOf(state, self);
  const actor = self === 'host' ? HOST_NAME : PHONE_NAME;
  const reach: Reach = self === 'host'
    ? { state: 'on', host: HOST, tunnel: 'up', ms: 120, direct: true }
    : { state: 'on', host: HOST, account: ACCOUNT, tunnel: 'up', ms: 120, direct: true };
  return (
    <DevicesPageView
      reach={reach}
      viewerAccount={self === 'host' ? undefined : ACCOUNT}
      devices={devices}
      activity={activityOf(state)}
      bulk={self === 'host' ? 'all_remote' : 'other_sessions'}
      view={view}
      detail={devices.some((each) => each.id === detail) ? detail : undefined}
      // The lines speak of the moment it was turned on: what was signed in then, never what came after.
      guard={{ on: state.guard, justOn: state.guard && state.justOn ? { known: state.justOn.length, passkey: state.passkey } : undefined }}
      onGuardChange={(on) => act({ type: 'guard', on, actor, known: devices.filter((each) => each.kind !== 'host' && !each.waiting).map((each) => each.id) })}
      onDismissGuardNote={() => act({ type: 'dismissJustOn' })}
      // Staged: in the product this leads to where a passkey is made; here one tap stands for having made it.
      onMakePasskey={() => {
        act({ type: 'passkeyOwned', owned: true });
        showToast('演示：通行密钥建好了', 'success');
      }}
      onAnswerKnock={(_id, yes) => {
        setDetail(undefined);
        act({ type: 'answer', yes, actor, host: self === 'host', device: NEW_NAME });
      }}
      onOpenDevice={setDetail}
      onCloseDevice={() => setDetail(undefined)}
      onSignOutDevice={(id) => {
        const gone = devices.find((each) => each.id === id);
        setDetail(undefined);
        act({ type: 'signOut', id, name: gone?.name ?? '', actor, isNew: id === NEW_ID });
        showToast(t('devices.signedOut.toast', { device: gone?.name ?? '' }), 'success');
      }}
      onShowActivity={() => setView('activity')}
      onBack={() => setView('page')}
    />
  );
}

/** The card on top of the page, for as long as the question stands or its answer is being read. */
function Knock({ lab, self }: { lab: Lab; self: 'iphone' | 'host' }) {
  const { state, act } = lab;
  const actor = self === 'host' ? HOST_NAME : PHONE_NAME;
  const answered = state.cardAnswer;
  // What was let in is said for a moment and leaves by itself; what was kept out stays until it is read.
  useEffect(() => {
    if (answered !== 'yes' || state.cardClosed) return undefined;
    const timer = window.setTimeout(() => act({ type: 'closeCard' }), 2600);
    return () => window.clearTimeout(timer);
  }, [act, answered, state.cardClosed]);
  if (!state.guard && !answered) return null;
  if (state.cardClosed || (state.stage !== 'waiting' && !answered)) return null;
  return (
    <KnockPlace>
      <KnockCard
        device={newDeviceOf(state)}
        viewerAccount={ACCOUNT}
        answer={answered ?? undefined}
        onAnswer={(yes) => act({ type: 'answer', yes, actor, host: self === 'host', device: NEW_NAME })}
        onClose={() => act({ type: 'closeCard' })}
      />
    </KnockPlace>
  );
}

/** A door of the shell that leads out of the lab leads back to 设备. */
const Elsewhere = () => <Navigate to="/settings/remote-access" replace />;

function KnownPhone({ lab }: { lab: Lab }) {
  return (
    <>
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
          <Route path="/settings" element={<SettingsLayout />}>
            <Route path="remote-access" element={<DevicesLab lab={lab} self="iphone" />} />
            <Route path="*" element={<Elsewhere />} />
          </Route>
          <Route path="*" element={<Elsewhere />} />
        </Route>
      </Routes>
      <Knock lab={lab} self="iphone" />
    </>
  );
}
/** The computer that runs Avibe: no sign-in there, and the same card. */
function KnownHost({ lab }: { lab: Lab }) {
  return (
    <>
      <Routes>
        <Route path="/settings" element={<SettingsLayout />}>
          <Route path="remote-access" element={<DevicesLab lab={lab} self="host" />} />
          <Route path="*" element={<Elsewhere />} />
        </Route>
        <Route path="*" element={<Elsewhere />} />
      </Routes>
      <Knock lab={lab} self="host" />
    </>
  );
}

// ----- What is staged around the product: said under a black label -----

function Staged({ children }: { children: ReactNode }) {
  return <span className="inline-flex w-fit items-center rounded-md bg-foreground px-2 py-1 text-[11px] font-medium leading-none text-background">{children}</span>;
}

// ----- The new device -----

/** What belongs to one sign-in (a passkey that did not pass) starts over with the next. */
function NewDevicePane({ lab }: { lab: Lab }) {
  return <NewDeviceOnce key={lab.state.cameAt} lab={lab} />;
}
function NewDeviceOnce({ lab }: { lab: Lab }) {
  const { state, act } = lab;
  const [asking, setAsking] = useState(false);
  const [failed, setFailed] = useState(false);
  const device = newDeviceOf(state);
  if (state.stage === 'in') {
    // It is in: this is his Avibe now.
    return (
      <Routes>
        <Route element={<AppShell />}>
          <Route path="/inbox" element={<InboxPage onOpenSearch={() => {}} />} />
          <Route path="*" element={<Navigate to="/inbox" replace />} />
        </Route>
      </Routes>
    );
  }
  if (state.stage === 'idle' || (state.stage === 'out' && state.wasIn)) {
    return (
      <main data-new-device="idle" className="flex min-h-screen items-center justify-center bg-background px-6 text-foreground">
        <div className="flex w-full max-w-sm flex-col gap-4">
          <Staged>演示 · 这一页是编的</Staged>
          <h1 className="text-xl font-semibold">一台没见过的设备</h1>
          <p className="text-[14px] leading-relaxed text-muted">
            {state.stage === 'out' ? '它刚被退出，回到了登录之前。' : `这是 ${NEW_NAME}，这个 Avibe 没见过它。`}
            在 avibe.bot 登录 {ACCOUNT} 之后会怎样，点一下看。
          </p>
          <Button variant="brand" data-new-sign-in="" onClick={() => act({ type: 'signIn', device: NEW_NAME, city: NEW_FROM.city, ip: NEW_FROM.ip })}>登录</Button>
        </div>
      </main>
    );
  }
  return (
    <>
      <WaitingPage
        device={device}
        state={state.stage === 'out' ? 'refused' : 'waiting'}
        until={new Date(Date.parse(device.record.at) + DAY * MINUTE).toISOString()}
        passkey={state.passkey}
        passkeyFailed={failed}
        onPasskey={() => {
          setFailed(false);
          setAsking(true);
        }}
        onSignOut={() => act({ type: 'leave' })}
        onAgain={() => act({ type: 'leave' })}
      />
      <Dialog open={asking} onOpenChange={setAsking}>
        <DialogContent className="max-w-sm" closeLabel="关闭">
          <DialogHeader>
            <Staged>演示</Staged>
            <DialogTitle className="mt-2">这里是系统自己的通行密钥窗口</DialogTitle>
            <DialogDescription>真用的时候，是这台设备的面容、指纹或屏幕锁。由你家里那台 Avibe 自己验，不经过 avibe.bot。</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="ghost" data-passkey-fail="" onClick={() => { setAsking(false); setFailed(true); }}>没通过</Button>
            <Button data-passkey-pass="" onClick={() => { setAsking(false); act({ type: 'passkey', device: NEW_NAME }); }}>通过</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

// ----- The mail, and the page its link opens -----

/** A new letter is a new row in the inbox: where he stood in the last one does not stay in front of it. */
function MailPane({ lab, start }: { lab: Lab; start?: 'inbox' | 'mail' | 'link' }) {
  return <MailOnce key={lab.state.mail ? lab.state.cameAt : 'none'} lab={lab} start={start} />;
}
function MailOnce({ lab, start = 'inbox' }: { lab: Lab; start?: 'inbox' | 'mail' | 'link' }) {
  const { state, act } = lab;
  const [view, setView] = useState(start);
  // Where the device stood when he tapped the button: inside (signed out) or still outside (kept out).
  const [struck, setStruck] = useState<null | 'in' | 'waiting'>(null);
  const device = newDeviceOf(state);
  const kind: MailCase | null = state.mail;
  if (!kind) {
    return (
      <main data-mail-pane="empty" className="flex min-h-screen flex-col gap-3 bg-background px-5 py-6 text-foreground">
        <Staged>演示 · 他的邮箱</Staged>
        <p className="text-[14px] leading-relaxed text-muted">还没有信。在「新设备」上登录一次，信就到这里。</p>
      </main>
    );
  }
  if (view === 'link') {
    const strike: StrikeState = struck ? 'done' : state.linkUsed ? 'used' : state.stage === 'out' || state.stage === 'idle' ? 'gone' : 'ask';
    return (
      <div className="relative">
        <button type="button" onClick={() => setView('mail')} className="absolute left-4 top-3 z-10 font-mono text-[11px] text-muted hover:text-foreground">‹ 回到邮件</button>
        <StrikePage
          device={device}
          host={HOST}
          waiting={struck ? struck === 'waiting' : state.stage === 'waiting'}
          state={strike}
          onStrike={() => {
            setStruck(state.stage === 'waiting' ? 'waiting' : 'in');
            act({ type: 'strike', device: NEW_NAME });
          }}
        />
      </div>
    );
  }
  if (view === 'inbox') {
    return (
      <main data-mail-pane="inbox" className="flex min-h-screen flex-col bg-background text-foreground">
        <div className="flex items-center gap-2 border-b border-border px-4 py-3"><Staged>演示 · 他的邮箱</Staged></div>
        <button type="button" data-mail-row="" onClick={() => setView('mail')} className="flex flex-col gap-0.5 border-b border-border px-4 py-3 text-left hover:bg-field/60">
          <span className="flex items-baseline justify-between gap-3">
            <span className="text-[13px] font-semibold text-foreground">avibe.bot</span>
            <span className="text-[11px] tabular-nums text-muted">刚刚</span>
          </span>
          <span className="text-[13px] text-foreground">{mailSubject(kind)}</span>
          <span className="truncate text-[12px] text-muted">{NEW_NAME}，{NEW_FROM.city}</span>
        </button>
      </main>
    );
  }
  return (
    <MailReader kind={kind} at={device.record.at} onBack={() => setView('inbox')}>
      <NewDeviceMail kind={kind} device={device} host={HOST} onOpen={() => setView('link')} />
    </MailReader>
  );
}

// ----- The notification, as a phone and a Mac show it -----

function PhoneNotice({ title, body, time }: { title: string; body: string; time: string }) {
  return (
    <div className="flex gap-3 rounded-2xl border border-edge bg-popover/90 p-3 text-popover-foreground shadow-elevation-2">
      <img src={logo} alt="" className="size-9 shrink-0 rounded-lg" />
      <div className="min-w-0 flex-1">
        <div className="flex items-baseline justify-between gap-2">
          <span className="truncate text-sm font-semibold text-foreground">{title}</span>
          <span className="shrink-0 text-xs text-muted">{time}</span>
        </div>
        <p className="text-xs leading-snug text-foreground/90">{body}</p>
      </div>
    </div>
  );
}
function Notices() {
  const { t, i18n } = useTranslation();
  const device = newDeviceOf({ ...FRESH, cameAt: 600 });
  const line = newDeviceLine(t, i18n.language, device);
  return (
    <LockScreen time="16:00">
      <PhoneNotice title={t('devices.guard.notify.asks')} body={line} time="现在" />
      <PhoneNotice title={t('devices.guard.notify.signedIn')} body={line} time="现在" />
    </LockScreen>
  );
}

// ----- The frames -----

const fixtures: WorkbenchFixtures = settingsFixtures(teamFixtures.api as Record<string, unknown>, {
  projects: teamFixtures.projects,
  sessionsByProject: teamFixtures.sessionsByProject,
  bots: teamFixtures.bots,
  botStatus: {},
  unreadBySession: teamFixtures.unreadBySession,
  inboxSessions: teamFixtures.inboxSessions,
});

const PHONE = { width: 390, height: 844 };
const TALL = { width: 390, height: 1180 };
const DESK = { width: 1440, height: 900 };
const DEVICES = '/settings/remote-access';
const SWITCH = '[data-guard] [role="switch"]';
const ROW = (name: string) => `button:has-text("${name}")`;

type Pane = 'known' | 'host' | 'new' | 'mail' | 'link';
function Picture({ pane, preset, mailStart }: { pane: Pane; preset: Partial<LabState>; mailStart?: 'mail' | 'link' }) {
  const lab = useOwnLab(preset);
  if (pane === 'known') return <KnownPhone lab={lab} />;
  if (pane === 'host') return <KnownHost lab={lab} />;
  if (pane === 'new') return <NewDevicePane lab={lab} />;
  return <MailPane lab={lab} start={mailStart ?? (pane === 'link' ? 'link' : 'mail')} />;
}
function Shared({ pane }: { pane: Pane }) {
  const lab = useSharedLab();
  if (pane === 'known') return <KnownPhone lab={lab} />;
  if (pane === 'host') return <KnownHost lab={lab} />;
  if (pane === 'new') return <NewDevicePane lab={lab} />;
  return <MailPane lab={lab} />;
}

// ----- The page around the panes: what he holds -----

type HeldPane = 'known' | 'new' | 'mail';
type HeldTheme = 'light' | 'dark';
const HELD: ReadonlyArray<{ id: HeldPane; label: string; wide: string }> = [
  { id: 'known', label: '常用设备', wide: '常用的设备（他的手机）' },
  { id: 'new', label: '新设备', wide: '新设备' },
  { id: 'mail', label: '邮件', wide: '他的邮箱' },
];
const HOST_PANE = { width: 1280, height: 800 };
/** A pane is a frame of this same address. */
const paneSrc = (pane: string, theme: HeldTheme) =>
  new URL(`?${new URLSearchParams({ frame: `device/new/try-${pane}`, lang: 'zh', theme }).toString()}`, window.location.href).href;
const BAR = '#101014';

/** The canvas answers an iframe's `src` from the frame's fixtures, so that a frame reaches nothing outside
 *  itself. The lab's panes are its own documents: each is opened by its window's address instead. */
function PaneFrame({ pane, theme, title, style }: { pane: string; theme: HeldTheme; title: string; style: CSSProperties }) {
  const ref = useRef<HTMLIFrameElement>(null);
  useEffect(() => {
    ref.current?.contentWindow?.location.replace(paneSrc(pane, theme));
  }, [pane, theme]);
  return <iframe ref={ref} data-pane={pane} title={title} style={style} />;
}

function Pick<T extends string>({ value, options, onChange, name }: { value: T; options: ReadonlyArray<{ id: T; label: string }>; onChange: (next: T) => void; name: string }) {
  return (
    <div data-around-pick={name} className="inline-flex shrink-0 rounded-full border border-border bg-surface p-0.5">
      {options.map((each) => (
        <button
          key={each.id}
          type="button"
          aria-pressed={value === each.id}
          onClick={() => onChange(each.id)}
          className={`whitespace-nowrap rounded-full px-3.5 py-1.5 text-[13px] font-medium transition-colors ${value === each.id ? 'bg-foreground text-background' : 'text-muted hover:text-foreground'}`}
        >
          {each.label}
        </button>
      ))}
    </div>
  );
}

/** The whole lab. It holds the panes' one state itself, so a pane that opens later is told where things
 *  stand; its own controls (he has a passkey or not, from the start) act on that state like any pane. */
function Around() {
  const { state, act } = useSharedLab();
  const [theme, setTheme] = useState<HeldTheme>(() => (new URLSearchParams(window.location.search).get('theme') === 'dark' ? 'dark' : 'light'));
  const [width, setWidth] = useState(() => window.innerWidth);
  const [pane, setPane] = useState<HeldPane>('known');
  // On a phone a pane is loaded when first opened and then stays, each where he left it.
  const [opened, setOpened] = useState<HeldPane[]>(['known']);
  const [round, setRound] = useState(0);
  const [seenMail, setSeenMail] = useState(0);
  useEffect(() => {
    const onResize = () => setWidth(window.innerWidth);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
  }, [theme]);
  const open = (next: HeldPane) => {
    if (next === 'mail') setSeenMail(state.cameAt);
    setOpened((had) => (had.includes(next) ? had : [...had, next]));
    setPane(next);
  };
  const fromStart = () => {
    act({ type: 'reset' });
    // Every pane starts over too: its own place (an open letter, a sheet) belongs to the round before.
    setRound((had) => had + 1);
    setOpened(['known']);
    setPane('known');
    setSeenMail(0);
  };
  const setPasskey = (owned: boolean) => act({ type: 'passkeyOwned', owned });
  // Where something waits for him: a question on the known device, a letter he has not opened.
  const waits: Record<HeldPane, boolean> = {
    known: state.guard && state.stage === 'waiting' && !state.cardClosed,
    new: false,
    mail: Boolean(state.mail) && state.cameAt > seenMail,
  };

  if (width < 1000) {
    const small = { flexShrink: 0, height: 30, padding: '0 8px', borderRadius: 999, border: '1px solid rgba(255,255,255,0.3)', background: 'transparent', color: '#fff', fontSize: 12 } as const;
    return (
      <div data-around="phone" style={{ position: 'fixed', inset: 0, background: BAR }}>
        <div data-around-bar="" style={{ position: 'fixed', inset: '0 0 auto 0', height: 44, zIndex: 5, display: 'flex', alignItems: 'center', gap: 4, padding: '0 6px', background: BAR, color: '#fff', fontSize: 13 }}>
          {HELD.map((each) => (
            <button
              key={each.id}
              type="button"
              data-around-tab={each.id}
              aria-pressed={pane === each.id}
              onClick={() => open(each.id)}
              style={{ position: 'relative', flex: 1, minWidth: 0, height: 30, borderRadius: 999, border: 0, fontSize: 13, fontWeight: 600, whiteSpace: 'nowrap', background: pane === each.id ? '#fff' : 'transparent', color: pane === each.id ? BAR : '#fff' }}
            >
              {each.label}
              {waits[each.id] && pane !== each.id && <span data-around-dot="" style={{ position: 'absolute', top: 4, right: 6, width: 7, height: 7, borderRadius: 999, background: '#f5b942' }} />}
            </button>
          ))}
          <button type="button" data-around-passkey="" aria-pressed={state.passkey} onClick={() => setPasskey(!state.passkey)} style={small}>{state.passkey ? '有密钥' : '无密钥'}</button>
          <button type="button" data-around-reset="" onClick={fromStart} style={small}>重来</button>
        </div>
        {HELD.filter((each) => opened.includes(each.id)).map((each) => (
          <PaneFrame
            key={`${each.id}-${round}-${theme}`}
            pane={each.id}
            theme={theme}
            title={each.label}
            style={{ position: 'fixed', inset: '44px 0 0 0', width: '100%', height: 'calc(100% - 44px)', border: 0, visibility: pane === each.id ? 'visible' : 'hidden', pointerEvents: pane === each.id ? 'auto' : 'none' }}
          />
        ))}
      </div>
    );
  }

  const scale = Math.max(0.4, Math.min(1, (width - 64) / HOST_PANE.width));
  const order: HeldPane[] = ['new', 'known', 'mail'];
  return (
    <main data-around="wide" className="h-screen overflow-y-auto bg-background px-8 py-6 text-foreground">
      <header className="mb-5 flex flex-wrap items-center gap-x-3 gap-y-3">
        <div className="min-w-0 flex-1 basis-[420px]">
          <Staged>演示 · 名字、地址、城市都是编的</Staged>
          <h1 className="mt-2 text-xl font-semibold">一台新设备</h1>
          <p className="mt-1 max-w-3xl text-[13px] leading-relaxed text-muted">
            都可以点，四块连着：在「新设备」上登录，看「常用的设备」和「邮件」里出现什么。先不开开关试一次，再到「常用的设备」里打开「新设备要我点头」试一次。
          </p>
        </div>
        <Pick name="passkey" value={state.passkey ? 'yes' : 'no'} onChange={(next) => setPasskey(next === 'yes')} options={[{ id: 'no', label: '他没有通行密钥' }, { id: 'yes', label: '他有通行密钥' }]} />
        <Pick name="theme" value={theme} onChange={setTheme} options={[{ id: 'light', label: '浅色' }, { id: 'dark', label: '深色' }]} />
        <Button variant="outline" size="sm" data-around-reset="" onClick={fromStart}>从头再来</Button>
      </header>
      <div className="flex flex-wrap items-start gap-8">
        {order.map((id) => {
          const each = HELD.find((it) => it.id === id)!;
          return (
            <section key={id} className="shrink-0">
              <h2 className="mb-2 text-[13px] font-medium text-muted">{each.wide}</h2>
              <div className="overflow-hidden rounded-3xl border border-border" style={PHONE}>
                <PaneFrame key={`${round}-${theme}`} pane={id} theme={theme} title={each.wide} style={{ ...PHONE, border: 0, display: 'block' }} />
              </div>
            </section>
          );
        })}
      </div>
      <section className="mt-8 pb-8">
        <h2 className="mb-2 text-[13px] font-medium text-muted">运行 Avibe 的那台电脑：这里不用登录，同样会问</h2>
        <div className="overflow-hidden rounded-xl border border-border" style={{ width: Math.round(HOST_PANE.width * scale), height: Math.round(HOST_PANE.height * scale) }}>
          <PaneFrame key={`${round}-${theme}`} pane="host" theme={theme} title="运行 Avibe 的那台电脑" style={{ ...HOST_PANE, border: 0, display: 'block', transform: `scale(${scale})`, transformOrigin: '0 0' }} />
        </div>
      </section>
    </main>
  );
}

const shot = (
  name: string, title: string, size: { width: number; height: number }, pane: Pane, preset: Partial<LabState>,
  more: { route?: string; click?: FrameStep[]; wait?: number } = {},
): FrameSpec => ({
  name, title, ...size, status: 'proposed', route: more.route ?? DEVICES, fixtures,
  click: more.click, wait: more.wait ?? (more.click ? 500 : undefined),
  render: () => <Picture pane={pane} preset={preset} />,
});
/** A frame is drawn in a box of its declared size, which is what a picture needs. Held in a hand, the lab's
 *  pages take the size of whatever shows them: a phone is not always 390 wide, a window not 844 high. */
const Fill = () => <style>{'[data-frame-root^="device/new/try"] { width: 100% !important; height: 100vh !important; height: 100dvh !important; }'}</style>;
const hold = (name: string, title: string, size: { width: number; height: number }, pane: Pane, route = DEVICES): FrameSpec => ({
  name, title, ...size, status: 'proposed', route, fixtures, render: () => <><Fill /><Shared pane={pane} /></>,
});

const on: Partial<LabState> = { guard: true };
const waiting: Partial<LabState> = { guard: true, passkey: true, stage: 'waiting', mail: 'asks', cameAt: 600, n: 600 };
const waitingBare: Partial<LabState> = { ...waiting, passkey: false };
const asked = { kind: 'asked' as const, city: NEW_FROM.city, ip: NEW_FROM.ip };
const letIn: Partial<LabState> = { ...waiting, cameAt: 546, stage: 'in', wasIn: true, yes: { by: 'device', device: PHONE_NAME }, log: [
  { n: 510, device: null, event: { kind: 'guardOn', actor: PHONE_NAME } },
  { n: 546, device: NEW_NAME, deviceId: NEW_ID, event: asked },
  { n: 549, device: NEW_NAME, deviceId: NEW_ID, event: { kind: 'letIn', actor: PHONE_NAME } },
], n: 549 };
const keptOut: Partial<LabState> = { ...waiting, stage: 'out', cardAnswer: 'no' };
const signedIn: Partial<LabState> = { guard: false, stage: 'in', wasIn: true, mail: 'signedIn', cameAt: 600, n: 600 };
const afterAll: Partial<LabState> = { ...letIn, cameAt: 591, yes: { by: 'passkey' }, log: [
  ...(letIn.log ?? []),
  { n: 561, device: NEW_NAME, event: { kind: 'signedOut', link: true } },
  { n: 570, device: NEW_NAME, deviceId: NEW_ID, event: asked },
  { n: 573, device: NEW_NAME, event: { kind: 'keptOut', actor: PHONE_NAME } },
  { n: 591, device: NEW_NAME, deviceId: NEW_ID, event: asked },
  { n: 594, device: NEW_NAME, deviceId: NEW_ID, event: { kind: 'letIn', passkey: true } },
], n: 594 };

const designFrames = frames([
  // To hold: the page, and the panes of one state it puts one at a time or side by side.
  { name: 'try', title: '拿在手里 · 整页：手机上一次一块，宽屏上并排', ...PHONE, status: 'proposed', route: DEVICES, fixtures, render: () => <><Fill /><Around /></> },
  hold('try-known', '拿在手里 · 常用的设备（手机）', PHONE, 'known'),
  hold('try-host', '拿在手里 · 运行 Avibe 的那台电脑', { width: 1280, height: 800 }, 'host'),
  hold('try-new', '拿在手里 · 新设备', PHONE, 'new'),
  hold('try-mail', '拿在手里 · 他的邮箱', PHONE, 'mail'),

  // 1 · The row with the switch.
  shot('switch-off-phone', '1 · 手机 · 设置 › 设备：地址下面多一行「新设备要我点头」，默认关着', TALL, 'known', {}),
  shot('switch-off-desktop', '1 · 桌面 · 同一行', DESK, 'host', {}),
  // 2 · The moment of turning it on.
  shot('switch-on-phone', '2 · 手机 · 打开的那一刻：下面这几台从现在起算认识的；没有通行密钥的人多读一句', TALL, 'known', {}, { click: [SWITCH] }),
  shot('switch-on-passkey-phone', '2 · 手机 · 已经有通行密钥：只有第一句', TALL, 'known', { passkey: true }, { click: [SWITCH] }),
  shot('switch-on-desktop', '2 · 桌面 · 打开的那一刻', DESK, 'host', {}, { click: [SWITCH] }),
  shot('switch-on-detail-phone', '2 · 手机 · 点开一台：多一行「点头」，写着它是怎么算认识的；不认识就退出它', TALL, 'known', on, { click: [ROW('Chrome · Windows')] }),
  // 3 · The new device that waits.
  shot('wait-phone', '3 · 手机 · 新设备登录以后停在这里：三条路', PHONE, 'new', waiting),
  shot('wait-desktop', '3 · 桌面 · 三条路并排', { width: 1280, height: 800 }, 'new', waiting),
  shot('wait-bare-phone', '3 · 手机 · 没有通行密钥：只有两条', PHONE, 'new', waitingBare),
  shot('wait-bare-desktop', '3 · 桌面 · 没有通行密钥：两条并排', { width: 1280, height: 800 }, 'new', waitingBare),
  shot('wait-passkey-failed-phone', '3 · 手机 · 通行密钥没有通过：一行字', PHONE, 'new', waiting, { click: ['[data-wait-passkey]', '[data-passkey-fail]'] }),
  shot('wait-refused-phone', '3 · 手机 · 他点了「不是我」：这台只读到一句', PHONE, 'new', keptOut),
  // 4 · The question on a known device.
  shot('card-phone', '4 · 手机 · 常用的设备上，不管开着哪一页：最上面一张卡', PHONE, 'known', waiting, { route: '/inbox' }),
  shot('card-desktop', '4 · 桌面 · 运行 Avibe 的那台电脑上：同一张卡', DESK, 'host', waiting),
  shot('card-yes-phone', '4 · 手机 · 点了「是我」：按钮的位置换成一句，自己消失', PHONE, 'known', waiting, { route: '/inbox', click: ['[data-knock-yes]'], wait: 300 }),
  shot('card-no-phone', '4 · 手机 · 点了「不是我」：没让它进来，接着该做什么', PHONE, 'known', waiting, { route: '/inbox', click: ['[data-knock-no]'], wait: 300 }),
  shot('list-waiting-phone', '4 · 手机 · 卡收起以后：它在设备列表最上面等着', TALL, 'known', { ...waiting, cardClosed: true }),
  shot('list-waiting-detail-phone', '4 · 手机 · 点开它：同样的四样，同样的两个回答', TALL, 'known', { ...waiting, cardClosed: true }, { click: [ROW(NEW_NAME)] }),
  shot('list-known-detail-phone', '4 · 手机 · 进来以后点开它：第一次来是哪天、从哪里、谁点的头；退出它的那句话也跟着变了', TALL, 'known', letIn, { click: [ROW(NEW_NAME)] }),
  shot('activity-phone', '4 · 手机 · 活动：每一步都留着一行，退出的那台也在', TALL, 'known', afterAll, { click: ['button:has-text("{t:devices.list.all}")'] }),
  {
    name: 'card-member-desktop', title: '4 · 桌面 · 别人的第一台设备：同一张卡，写着是谁，由所有者回答', ...DESK, status: 'proposed', route: DEVICES, fixtures,
    render: () => (
      <>
        <Picture pane="host" preset={on} />
        <KnockPlace><KnockCard device={membersDevice} viewerAccount={ACCOUNT} /></KnockPlace>
      </>
    ),
  },
  { name: 'notify-phone', title: '4 · 手机 · 通知：两种情况，都写着是哪台、在哪里、几点', ...PHONE, status: 'proposed', fixtures, render: () => <Notices /> },
  // 5 · The mail, both cases.
  shot('mail-signed-in-phone', '5 · 手机 · 开关关着：它已经进来了，信这样写', TALL, 'mail', signedIn),
  shot('mail-asks-phone', '5 · 手机 · 开关开着：它还在门外，信这样写', TALL, 'mail', waiting),
  shot('mail-asks-desktop', '5 · 桌面 · 同一封信', { width: 1000, height: 1100 }, 'mail', waiting),
  // 6 · The link in the mail, opened.
  shot('link-phone', '6 · 手机 · 点了信里的按钮：他自己的 Avibe 的一页，只有一个按钮；打开它什么都不会发生', PHONE, 'link', signedIn),
  shot('link-done-phone', '6 · 手机 · 点了「让它退出」：它退出了，接着该做什么', PHONE, 'link', signedIn, { click: ['[data-strike]'] }),
  shot('link-waiting-phone', '6 · 手机 · 它还在门外时打开这一页：挡住它', PHONE, 'link', waiting),
  shot('link-waiting-done-phone', '6 · 手机 · 点了「挡住它」：挡住了', PHONE, 'link', waiting, { click: ['[data-strike]'] }),
  shot('link-used-phone', '6 · 手机 · 这个链接用过了：一句话', PHONE, 'link', { ...signedIn, stage: 'out', linkUsed: true }),
  shot('link-desktop', '6 · 桌面 · 同一页', { width: 1280, height: 800 }, 'link', signedIn),
]);

export default designFrames;
