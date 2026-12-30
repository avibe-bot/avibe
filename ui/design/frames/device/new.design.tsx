// SCRATCH (a new device), never merged. A device never seen before, as the owner decided it on 2026-12-30:
// a switch, off by default, on 设置 › 设备 (new devices need his yes); the moment of turning it on; the new
// device that waits, with three ways in; the question on a known device; the mail, in both cases; the page
// the mail's link opens. One device, the same words in every place.
// The pictures each run on a state of their own. The page to hold (`try-*`) shares one state between its
// panes, which the page around it puts side by side: the known device, the new device, the mail.
// Every name, address and sentence of a person here is made up. 203.0.113.0/24 is an address range kept for
// examples; the city beside it is made up too.
import { useEffect, useState, type ReactNode } from 'react';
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
      guard={{ on: state.guard, justOn: state.guard && state.justOn ? { known: devices.filter((each) => each.kind !== 'host' && !each.waiting).length, passkey: state.passkey } : undefined }}
      onGuardChange={(on) => act({ type: 'guard', on, actor })}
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

function NewDevicePane({ lab }: { lab: Lab }) {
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
            {state.stage === 'out' ? '它刚被拿掉了，回到了登录之前。' : `这是 ${NEW_NAME}，这个 Avibe 没见过它。`}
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

function MailPane({ lab, start = 'inbox' }: { lab: Lab; start?: 'inbox' | 'mail' | 'link' }) {
  const { state, act } = lab;
  const [view, setView] = useState(start);
  const [struck, setStruck] = useState(false);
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
          waiting={state.stage === 'waiting'}
          state={strike}
          onStrike={() => {
            setStruck(true);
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

const shot = (
  name: string, title: string, size: { width: number; height: number }, pane: Pane, preset: Partial<LabState>,
  more: { route?: string; click?: FrameStep[]; wait?: number } = {},
): FrameSpec => ({
  name, title, ...size, status: 'proposed', route: more.route ?? DEVICES, fixtures,
  click: more.click, wait: more.wait ?? (more.click ? 500 : undefined),
  render: () => <Picture pane={pane} preset={preset} />,
});
const hold = (name: string, title: string, size: { width: number; height: number }, pane: Pane, route = DEVICES): FrameSpec => ({
  name, title, ...size, status: 'proposed', route, fixtures, render: () => <Shared pane={pane} />,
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
  // To hold: three panes of one state. The page around them puts them side by side.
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
  shot('wait-bare-phone', '3 · 手机 · 没有通行密钥：那一条灰着，写着为什么', PHONE, 'new', waitingBare),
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
  shot('activity-phone', '4 · 手机 · 活动：每一步都留着一行，拿掉的那台也在', TALL, 'known', afterAll, { click: ['button:has-text("{t:devices.list.all}")'] }),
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
  shot('link-done-phone', '6 · 手机 · 点了「拿掉它」：拿掉了，接着该做什么', PHONE, 'link', signedIn, { click: ['[data-strike]'] }),
  shot('link-waiting-phone', '6 · 手机 · 它还在门外时打开这一页', PHONE, 'link', waiting),
  shot('link-used-phone', '6 · 手机 · 这个链接用过了：一句话', PHONE, 'link', { ...signedIn, stage: 'out', linkUsed: true }),
  shot('link-desktop', '6 · 桌面 · 同一页', { width: 1280, height: 800 }, 'link', signedIn),
]);

export default designFrames;
