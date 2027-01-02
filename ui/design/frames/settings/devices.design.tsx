// Settings · Devices (src/components/devices/DevicesPageView.tsx), at `/settings/remote-access`,
// where Settings · Remote access was. One page answers "which devices can open this Avibe, from
// where, and what may each do": how this Avibe is reached (set once, no pairing key), the devices
// in the lists the instance names (mine, other people's, notification devices with no known
// owner), what each offers, who was signed out and what avibe.bot did about it, and recent
// activity. Every frame draws the shipped view with the data `DevicesPage` would feed it.
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { DESIGN_NOW } from '../../shell/clock';
import { frames, type FrameSpec } from '../../frame';
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { Device, DeviceActivity, DeviceFunction, Reach } from '@/components/devices/types';
import { devicesFromWire, tunnelFromStatus } from '@/components/devices/wire';
// Copied from tests/fixtures/device_storage/answers.json (merged in #4903).
import deviceStorageAnswers from '@/components/devices/__fixtures__/device_storage_answers.json';
import type { RemoteAccessStatus } from '@/context/ApiContext';
import en from '@/i18n/en.json';
import { MovedPage, SignInNotFinishedPage } from '../../kit/devices-pages';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/remote-access';
const account = 'max@example.test';
const host = 'max-app.avibe.bot';

const fixtures = (extra: WorkbenchFixtures = {}) => settingsFixtures({}, extra);

/** An instant `minutes` before the design clock. */
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;

const macbook = (extra: Partial<Device> = {}): Device => ({
  id: 'host', group: 'mine', kind: 'host', name: 'Max 的 MacBook Pro', client: { kind: 'runtime', version: '3.2.8', platform: 'macOS' },
  functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: true }],
  ...extra,
});

const iphoneFunctions: DeviceFunction[] = [
  { kind: 'notifications', on: true, canChange: true },
  { kind: 'health', on: true, canChange: true, data: ['steps', 'activity', 'workouts', 'sleep'], syncedAt: ago(468) },
  { kind: 'schedule', on: true, canChange: true },
];

const iphone = (extra: Partial<Device> = {}): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  online: { path: 'punched', family: 'ipv6', ms: 38 }, signedInAt: ago(10 * DAY),
  functions: iphoneFunctions,
  recent: [
    { id: 'r1', deviceId: 'iphone', at: ago(468), device: 'iPhone 15 Pro', event: { kind: 'healthRead', data: ['steps', 'sleep'], fromDay: '2026-11-15', toDay: '2026-11-21', task: '晨间简报' } },
    { id: 'r2', deviceId: 'iphone', at: ago(1040), device: 'iPhone 15 Pro', event: { kind: 'alarmCreated', label: '06:30 起床', confirmed: true } },
  ],
  ...extra,
});

/** Avibe Desktop as it reports itself (`device.describe`): the computer's name, then the app's own
 *  version (from its release tag, `gh-v3.2.9rc1` → `3.2.9-rc.1`) and the system's. */
const DESKTOP_VERSION = '3.2.9-rc.1';
const macMini: Device = {
  id: 'mini', group: 'mine', kind: 'desktop', name: 'Mac mini（办公室）', account, client: { kind: 'desktop', version: DESKTOP_VERSION, platform: 'macOS 26.1' },
  online: { path: 'tunnel', ms: 120 }, signedInAt: ago(379), functions: [],
};
const chrome: Device = {
  id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome · Windows', account, client: { kind: 'browser' },
  lastActiveAt: ago(3 * DAY + 60), signedInAt: ago(14 * DAY), functions: [],
};
const safari: Device = {
  id: 'safari', group: 'mine', kind: 'browser', name: 'Safari · iPad', account, client: { kind: 'homeScreen' },
  lastActiveAt: ago(1125), signedInAt: ago(30 * DAY),
  functions: [{ kind: 'notifications', on: true, canChange: true }],
};
/** A browser that never reported a name: the page names its kind. */
const unnamed: Device = {
  id: 'unnamed', group: 'mine', kind: 'browser', name: null, account, client: { kind: 'browser' },
  lastActiveAt: ago(6 * DAY), signedInAt: ago(20 * DAY), functions: [],
};
const sara: Device = {
  id: 'sara', group: 'others', kind: 'browser', name: 'Chrome · macOS', client: { kind: 'browser' }, account: 'sara@example.test', person: 'sara@example.test',
  online: { path: 'tunnel' }, signedInAt: ago(358),
  // Someone else's: what it offers is listed, never switched, from here.
  functions: [{ kind: 'notifications', on: true, canChange: false }],
};
const saraPhone: Device = {
  id: 'sara-phone', group: 'others', kind: 'iphone', name: 'Sara 的 iPhone', client: { kind: 'app', version: '3.2.7' }, account: 'sara@example.test', person: 'sara@example.test',
  lastActiveAt: ago(200), signedInAt: ago(4 * DAY),
  functions: [{ kind: 'notifications', on: true, canChange: false }, { kind: 'schedule', on: false, canChange: false }],
};
/** No sign-in left, only a notification registration. */
const pushOnly: Device = {
  id: 'push-ipad', group: 'mine', kind: 'browser', name: 'Safari · iPad mini', account, client: { kind: 'homeScreen' }, pushOnly: true,
  lastActiveAt: ago(40 * DAY), functions: [{ kind: 'notifications', on: true, canChange: true }],
};
const orphan: Device = {
  id: 'orphan', group: 'unattributed', kind: 'browser', name: null, client: { kind: 'browser' }, pushOnly: true,
  lastActiveAt: ago(70 * DAY), functions: [{ kind: 'notifications', on: true, canChange: true }],
};

const activity: DeviceActivity[] = [
  { id: 'a1', deviceId: 'mini', at: ago(379), device: 'Mac mini（办公室）', event: { kind: 'signedIn' } },
  { id: 'a2', deviceId: 'iphone', at: ago(468), device: 'iPhone 15 Pro', event: { kind: 'healthRead', data: ['steps', 'sleep'], fromDay: '2026-11-15', toDay: '2026-11-21', task: '晨间简报' } },
  { id: 'a3', deviceId: 'iphone', at: ago(1040), device: 'iPhone 15 Pro', event: { kind: 'alarmCreated', label: '06:30 起床', confirmed: true } },
  { id: 'a4', at: ago(1257), device: null, event: { kind: 'signedOut', actor: 'Max 的 MacBook Pro' } },
];
const fullActivity: DeviceActivity[] = [
  ...activity,
  { id: 'a5', deviceId: 'iphone', at: ago(2 * DAY + 30), device: 'iPhone 15 Pro', event: { kind: 'reminderCreated', confirmed: false } },
  { id: 'a6', deviceId: 'sara', at: ago(3 * DAY), device: 'Chrome · macOS', event: { kind: 'signedIn' } },
  { id: 'a7', deviceId: 'iphone', at: ago(9 * DAY), device: 'iPhone 15 Pro', event: { kind: 'healthRead', data: ['sleep'], fromDay: '2026-11-12', toDay: '2026-11-12' } },
  { id: 'a8', deviceId: 'iphone', at: ago(10 * DAY + 34), device: 'iPhone 15 Pro', event: { kind: 'signedIn' } },
  { id: 'a9', deviceId: 'host', at: ago(16 * DAY), device: 'Max 的 MacBook Pro', event: { kind: 'remoteAccessOff' } },
  { id: 'a10', deviceId: 'host', at: ago(30 * DAY + 204), device: 'Max 的 MacBook Pro', event: { kind: 'remoteAccessOn' } },
];

type On = Extract<Reach, { state: 'on' }>;
/** At the computer that runs Avibe: its session carries no account, so none is shown. */
const on: On = { state: 'on', host, tunnel: 'up', ms: 120, direct: true };
/** What a member reads: whether direct is on is the owner's to see, so the line does not say it. */
const onForMember: On = { ...on, direct: false };
/** From another device of the owner's: the account is the one that device is signed in as. */
const onRemote: On = { ...on, account };
const remote = { reach: onRemote, viewerAccount: account };

/** The tunnel exactly as `/api/remote-access/status` can report it, read by the page's own mapping. */
const quality = (extra: Record<string, unknown>) => ({
  schema_version: 2, state: 'healthy', grade: 'good', sampled_at: new Date(DESIGN_NOW - 20_000).toISOString(), protocol: 'quic',
  connector_count: 1, ha_connections: 4, rtt_ms: { min: 90, median: 120, max: 160 }, baseline_median_rtt_ms: 100,
  edge_locations: [], window_seconds: 60, request_errors_per_minute: 0, packet_loss_per_minute: 0,
  recovery: { state: 'idle', last_attempt_at: null, next_attempt_at: null },
  ...extra,
});
const reported = (status: Record<string, unknown>, justStarted = false): On => {
  const tunnel = tunnelFromStatus({ ok: true, enabled: true, paired: true, running: true, public_url: `https://${host}`, ...status } as unknown as RemoteAccessStatus, DESIGN_NOW, justStarted);
  return { ...on, tunnel: tunnel.state, ms: tunnel.ms };
};
/** The connector registered no connection: there is in fact no tunnel. */
const down = reported({ tunnel_quality: quality({ state: 'degraded', grade: 'critical', ha_connections: 0, rtt_ms: null }) });
/** Connected, with a round trip over the "very slow" line: slow, not unreachable. */
const slow = reported({ tunnel_quality: quality({ grade: 'critical', rtt_ms: { min: 380, median: 420, max: 520 } }) });
/** Connected, short of its four connections: unsteady, not unreachable. */
const unsteady = reported({ tunnel_quality: quality({ state: 'degraded', grade: 'fair', ha_connections: 2 }) });
/** A better route is being evaluated on a tunnel that is up: said as that, not as a fault. */
const optimizing = reported({ tunnel_quality: quality({ state: 'recovering', recovery: { state: 'evaluating', last_attempt_at: null, next_attempt_at: null } }) });
/** This page turned it on or bound it a moment ago: nothing read from the connector yet. */
const connecting = reported({ tunnel_quality: quality({ state: 'unknown', grade: 'unknown', ha_connections: 0, rtt_ms: null }) }, true);
/** Connected, its round trip not measured yet. */
const measuring = reported({ tunnel_quality: quality({ grade: 'unknown', ha_connections: 2, rtt_ms: null }) });
/** The connector's process cannot be read: unknown, said as unknown. */
const unreadable = reported({ running: false, pid_state: 'unknown' });
const all = (self: string): Device[] => [macbook(), iphone(), macMini, safari, chrome].map((each) => (each.id === self ? { ...each, self: true } : each));
const onlyHost = [macbook({ self: true })];
/** The list as last read, after remote access was closed from afar: no path is said any more. */
const afterOff = all('mini').map((each) => ({ ...each, online: undefined }));

const memberDevices: Device[] = [
  { ...sara, group: 'mine', person: undefined, self: true },
  { ...saraPhone, group: 'mine', person: undefined, functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'schedule', on: true, canChange: true }] },
];


/** Avibe Desktop on another Mac, viewing this instance: it describes itself (`device.describe`), so every
 *  sign-in it makes here is one row, under the computer's own name. */
const desktopApp: Device = {
  id: 'desktop-app', group: 'mine', kind: 'desktop', name: 'Max 的 MacBook Air', account, client: { kind: 'desktop', version: DESKTOP_VERSION, platform: 'macOS 26.1' },
  online: { path: 'tunnel', ms: 95 }, signedInAt: ago(2 * DAY), self: true, functions: [],
};
/** A browser that signed in twice: each sign-in is its own row, as a browser reports nothing of itself. */
const chromeMac = (id: string, lastActive: number, signedIn: number): Device => ({
  id, group: 'mine', kind: 'browser', name: 'Chrome · macOS', account, client: { kind: 'browser' },
  lastActiveAt: ago(lastActive), signedInAt: ago(signedIn), functions: [],
});
const safariMac: Device = {
  id: 'safari-mac', group: 'mine', kind: 'browser', name: 'Safari · macOS', account, client: { kind: 'browser' },
  lastActiveAt: ago(5 * DAY), signedInAt: ago(12 * DAY), functions: [],
};
const ownerSet: Device[] = [macbook(), desktopApp, iphone(), chromeMac('chrome-1', 40, 3 * DAY), chromeMac('chrome-2', 2 * DAY, 9 * DAY), safariMac];
const ownerActivity: DeviceActivity[] = [
  { id: 'o1', deviceId: 'desktop-app', at: ago(2 * DAY), device: 'Max 的 MacBook Air', event: { kind: 'signedIn' } },
  ...activity.filter((each) => each.deviceId === 'iphone'),
];

const at = (height: number) => ({ width: 1440, height });
const TALL = at(1000);
const PHONE = { width: 375, height: 820 };

function frame(
  name: string,
  title: string,
  size: { width: number; height: number; safeArea?: { top: number; bottom: number } },
  props: DevicesPageViewProps,
  extra: Partial<FrameSpec> & { app?: boolean } = {},
): FrameSpec {
  const { app, ...spec } = extra;
  return {
    name,
    title,
    ...size,
    status: 'shipped',
    themes: ['light'],
    route,
    fixtures: fixtures(app ? { nativeShell: IOS_APP_CAPABILITIES } : {}),
    render: settingsPage('remote-access', <DevicesPageView {...props} />),
    ...spec,
  };
}

/** The list after one browser signed in again: it keeps its row, only the sign-in is new. */
const webkit: Device = {
  id: 'webkit', group: 'mine', kind: 'other', name: 'WebKit · macOS', account, client: { kind: 'other' },
  lastActiveAt: ago(2 * DAY), signedInAt: ago(9 * DAY), functions: [],
};
/** Rows that never reported a name, told apart by when each signed in. */
const unrecognizedRows: Device[] = [
  { ...unnamed, id: 'u1', lastActiveAt: ago(35), signedInAt: ago(140) },
  { ...unnamed, id: 'u2', kind: 'other', client: { kind: 'other' }, lastActiveAt: ago(DAY + 200), signedInAt: ago(DAY + 260) },
  { ...unnamed, id: 'u3', lastActiveAt: ago(6 * DAY), signedInAt: ago(20 * DAY) },
];
const named = [macbook({ self: true }), iphone(), macMini, chrome, safari, webkit];
const signedInAgain = [macbook({ self: true }), iphone(), macMini, { ...chrome, online: { path: 'tunnel' as const, ms: 120 }, lastActiveAt: undefined, signedInAt: ago(2) }];
const signedInAgainActivity: DeviceActivity[] = [
  { id: 'again', deviceId: 'chrome', at: ago(2), device: 'Chrome · Windows', event: { kind: 'signedIn' } },
  ...activity,
];
const PHONE_390 = { width: 390, height: 1100 };

const designFrames = frames([
  // 1. Remote access off: one action, no key.
  frame('off', '未开启 · 浏览器：一个动作，去 avibe.bot 起名后自动回来', at(700),
    { reach: { state: 'off', surface: 'browser' }, devices: onlyHost }),
  // Back from avibe.bot with more than a new address of his own: said once, in the terminal's words. A new address says nothing here.
  frame('claimed-address', '刚从 avibe.bot 回来：换过来一个已有的地址，别人本来就能打开它', at(900),
    { reach: { state: 'on', host, tunnel: 'connecting' }, devices: onlyHost, claimDone: { host, email: account, replaces: 'MacBook Air', shared: true } }),
  frame('claimed-organization', '同上 · 绑到组织：现在只有他能打开', at(900),
    { reach: { state: 'on', host, tunnel: 'connecting' }, devices: onlyHost, claimDone: { host, email: account, organization: 'Example Studio' } }),
  frame('claimed-address-phone', '同上 · 375 宽', PHONE,
    { reach: { state: 'on', host, tunnel: 'connecting' }, devices: onlyHost, claimDone: { host, email: account, replaces: 'MacBook Air', shared: true, organization: 'Example Studio' } }),
  frame('off-network-open', '未绑定 · 监听地址是网络地址：本机那一行下面一句，和「只允许这台电脑」（在这台电脑上看）', at(700),
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ self: true, networkOpen: true })] }),
  frame('off-this-computer-only', '同上 · 在这台电脑上按下之后（不问，直接生效）：这一行只说事实，只有这台电脑能打开，没有按钮', at(700),
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ self: true, networkOpen: false })] }),
  frame('off-this-computer-only-phone', '同上 · 375 宽', PHONE,
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ self: true, networkOpen: false })] }),
  frame('off-network-open-from-afar', '同上 · 从同一网络上的另一台设备看（这一行不是「本设备」）', at(700),
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ networkOpen: true })] }),
  frame('off-network-open-phone', '同上 · 375 宽', PHONE,
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ networkOpen: true })] }),
  frame('off-network-open-confirm', '从另一台设备上按「只允许这台电脑」：先问一句', at(700),
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ networkOpen: true })], confirm: 'this-computer-only' }),
  frame('off-network-open-confirm-phone', '同上 · 375 宽', PHONE,
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ networkOpen: true })], confirm: 'this-computer-only' }),
  frame('off-restricted-from-afar', '确认并得到回答以后：这台设备已经打不开，页面说明，不再提供那个按钮', at(700),
    // What was last read (not bound, open to the network) is still in hand, and is not offered.
    { reach: { state: 'off', surface: 'browser' }, devices: [macbook({ networkOpen: true })], problem: 'restrictedFromAfar' }),
  frame('off-organization', '未开启 · 这台电脑自己的记录说它是组织的 Avibe：不提供个人的开启，一句话', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'organization' } }, devices: onlyHost }),
  frame('off-phone', '未开启 · 375 宽', PHONE, { reach: { state: 'off', surface: 'browser' }, devices: onlyHost }),
  frame('off-sending', '未开启 · 点了开启，正在向本机要这次请求', at(700),
    { reach: { state: 'off', surface: 'browser', busy: true }, devices: onlyHost }),
  frame('off-link-required', '未开启 · 从隧道或代理地址打开：这里开不了，一句话说去哪开', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'link_required' } }, devices: onlyHost }),
  frame('off-link-required-no-terminal', '未开启 · 同上，在还没有 vibe remote rebind 的版本上：不提终端命令', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'link_required' } }, devices: onlyHost, rebindOffered: false }),
  frame('off-claim-in-progress', '未开启 · 另一个标签页已有请求：先完成或取消那一个', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'claim_in_progress', claimId: 'c1' } }, devices: onlyHost }),
  frame('off-invalid-return', '未开启 · 从 avibe.bot 回来的这一步没有通过验证', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'invalid_return' } }, devices: onlyHost }),
  frame('off-agent-opened', '未开启 · 这个窗口是 Agent 打开的：什么都没变，说清楚两条能走的路', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'agent_opened_this' } }, devices: onlyHost }),
  frame('off-agent-opened-390', '未开启 · 这个窗口是 Agent 打开的 · 390 宽', { width: 390, height: 900 },
    { reach: { state: 'off', surface: 'browser', problem: { code: 'agent_opened_this' } }, devices: onlyHost }),
  frame('off-name-taken', '未开启 · 绑定完成前这个名字已被注册：说明什么都没有绑定，请再开启并换一个名字', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'name_taken' } }, devices: onlyHost }),
  frame('off-name-taken-390', '未开启 · 绑定完成前这个名字已被注册 · 390 宽', { width: 390, height: 900 },
    { reach: { state: 'off', surface: 'browser', problem: { code: 'name_taken' } }, devices: onlyHost }),
  frame('off-active-elsewhere', '未开启 · avibe.bot 拒绝：那个 Avibe 15 分钟内还在另一台电脑上活跃', at(760),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'active_pairing_recent' } }, devices: onlyHost }),
  frame('off-unknown-code', '未开启 · 这一页不认识的拒绝：照实说，带代码', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'unknown', raw: 'local_claim_unavailable' } }, devices: onlyHost }),
  frame('off-unreachable', '未开启 · 点了开启，但连不上 avibe.bot', at(700),
    { reach: { state: 'off', surface: 'browser', problem: { code: 'unreachable' } }, devices: onlyHost }),
  frame('off-desktop', '未开启 · 在 Avibe Desktop 里：一个动作，请壳打开认领弹窗（App 自己的登录、起名）', at(700),
    { reach: { state: 'off', surface: 'desktop' }, devices: onlyHost }),
  frame('off-desktop-refused', '未开启 · 在 Avibe Desktop 里：点了开启，App 这次没有打开弹窗', at(700),
    { reach: { state: 'off', surface: 'desktop', refused: true }, devices: onlyHost }),
  frame('waiting', '请求已发出，avibe.bot 上还没有确认：可以取消', at(640),
    { reach: { state: 'starting', waiting: true }, devices: onlyHost }),
  frame('retrying', '请求还开着，实例暂时连不上 avibe.bot、在重试：不说「等待确认」', at(640),
    { reach: { state: 'starting', retrying: true }, devices: onlyHost }),
  frame('list-unknown', '设备列表读不到：说读不到，不说「还没有设备」', at(640), { reach: on, devices: [], list: 'unknown' }),
  frame('starting', '从 avibe.bot 自动回来：正在开启', at(640), { reach: { state: 'starting' }, devices: onlyHost }),
  frame('loading', '第一次读状态', at(600), { reach: { state: 'loading' }, devices: onlyHost }),
  frame('unknown', '读不到远程访问的状态：照实说，可以重试', at(640), { reach: { state: 'unknown' }, devices: onlyHost }),
  ...(['zh', 'en'] as const).flatMap((lang) => {
    const copy = lang === 'en' ? { copy: copyFor(en) } : {};
    const suffix = lang === 'zh' ? '' : '-en';
    const extra = { themes: ['light', 'dark'] as ('light' | 'dark')[], fixtures: fixtures(copy) };
    const refused: Reach = { state: 'refused', host };
    return [
      frame(`binding-refused${suffix}`, `绑定已失效：单一真实结果，不显示开关/复制/打开，按钮跳去重新绑定 · ${lang}`, at(720),
        { reach: refused, devices: all('host'), activity }, extra),
      frame(`binding-refused-phone${suffix}`, `绑定已失效 · 390 宽 · ${lang}`, PHONE_390,
        { reach: refused, devices: all('host'), activity }, extra),
    ];
  }),

  // 2. Bound from a private-network address: this browser is no longer this computer.
  frame('moved', '从局域网另一台电脑绑定成功：请打开新地址（本机接口说过新地址）', at(640),
    { reach: { state: 'moved', host }, devices: [] }, { themes: ['light', 'dark'] }),
  frame('moved-phone', '请打开新地址 · 375 宽', { width: 375, height: 700 }, { reach: { state: 'moved', host }, devices: [] }),
  frame('moved-unknown', '请打开新地址 · 读不到新地址：链接指向 avibe.bot', at(640), { reach: { state: 'moved' }, devices: [] }),
  frame('moved-unknown-phone', '请打开新地址 · 读不到新地址 · 375 宽', { width: 375, height: 700 }, { reach: { state: 'moved' }, devices: [] }),

  // 3. On, with devices.
  // The account under the domain is the signed-in session's own: it shows where the owner opens
  // the page from a signed-in device, and not at the computer itself, which has no sign-in.
  frame('on', '已开启 · 在运行 Avibe 的电脑上看（这里没有登录账号，所以域名下面不显示账号）：主机、iPhone（打洞直连）、另一台电脑（Cloudflare 隧道）、两个浏览器', TALL,
    { reach: on, devices: all('host'), activity, bulk: 'all_remote' }, { themes: ['light', 'dark'] }),
  ...(['zh', 'en'] as const).flatMap((lang) => {
    const copy = lang === 'en' ? { copy: copyFor(en) } : {};
    const wait = { pid: 41827, label: 'python main.py', since: ago(3) };
    const longWait = {
      pid: 41827,
      label: 'process module vibe.service_main',
      since: ago(3),
    };
    const extra = { themes: ['light', 'dark'] as ('light' | 'dark')[], fixtures: fixtures(copy) };
    return [
      frame(
        `device-channel-wait-${lang}`,
        `设备功能等待另一个程序结束 · 仅次要文字一行，无徽章/图标/按钮 · ${lang}`,
        TALL,
        { reach: on, devices: all('host'), activity, bulk: 'all_remote', deviceChannelWait: wait },
        extra,
      ),
      frame(
        `device-channel-wait-phone-${lang}`,
        `设备功能等待另一个程序结束 · 390 宽 · ${lang}`,
        PHONE_390,
        { reach: on, devices: all('host'), activity, bulk: 'all_remote', deviceChannelWait: wait },
        extra,
      ),
      frame(
        `device-channel-wait-long-phone-${lang}`,
        `设备功能等待另一个程序结束 · 最长合法标签 · 390 宽 · ${lang}`,
        PHONE_390,
        { reach: on, devices: all('host'), activity, bulk: 'all_remote', deviceChannelWait: longWait },
        { themes: ['light'], fixtures: fixtures(copy) },
      ),
    ];
  }),
  frame('on-proxy-declared', '已开启 · 这台电脑声明了自有反向代理：经它进来的浏览器不登录、不在名单里，「我的设备」最后一行平实地说明', TALL,
    { reach: on, devices: all('host'), activity, bulk: 'all_remote', proxyAccess: { origins: ['https://avibe.example.com'], peerScope: 'single_address' } }),
  frame('on-proxy-declared-range', '同上 · 受信任的代理写的是一段地址：多一句，只有这一句用警告色', TALL,
    { reach: on, devices: all('host'), activity, bulk: 'all_remote', proxyAccess: { origins: ['https://avibe.example.com', 'https://home.example.net:8443'], peerScope: 'range' } }),
  frame('on-proxy-declared-phone', '同上 · 375 宽', { ...PHONE, height: 1100 },
    { reach: on, devices: all('host'), activity, bulk: 'all_remote', proxyAccess: { origins: ['https://avibe.example.com'], peerScope: 'range' } }),
  frame('on-phone', '已开启 · 所有者在 iPhone App 里看（已登录，所以域名下面是这次登录的账号）', { ...IPHONE_17_PRO, height: 1240 },
    { ...remote, devices: all('iphone'), activity, bulk: 'other_sessions' }, { app: true }),
  frame('on-remote', '已开启 · 从另一台电脑远程看：可以退出我的其他设备', TALL,
    { ...remote, devices: all('mini'), activity, bulk: 'other_sessions' }),
  frame('on-shared', '已开启 · 有别人的设备、认不出主人的通知设备、只接收通知的设备：各在自己的一组', at(1500),
    { reach: on, devices: [...all('host'), pushOnly, unnamed, sara, saraPhone, orphan], activity, bulk: 'all_remote' }),
  frame('on-shared-phone', '三组设备 · 375 宽', { width: 375, height: 1900 },
    { reach: on, devices: [...all('host'), pushOnly, unnamed, sara, saraPhone, orphan], activity, bulk: 'all_remote' }),
  // Device list fixes (11-25): every row has a name, an unnamed one says when it signed in, and a
  // browser that signs in again keeps its one row.
  frame('list-named', '设备的名字：浏览器、主屏 App、认不出浏览器的 WebKit（叫「WebKit · macOS」）、Avibe Desktop', TALL,
    { reach: on, devices: named, activity, bulk: 'all_remote' }),
  frame('list-named-phone', '同上 · 390 宽', PHONE_390, { reach: on, devices: named, activity, bulk: 'all_remote' }),
  frame('list-unrecognized', '没有名字的行：「未识别的客户端」，第二行写什么时候登录的，几行之间分得开', TALL,
    { reach: on, devices: [macbook({ self: true }), iphone(), ...unrecognizedRows], activity, bulk: 'all_remote' }),
  frame('list-unrecognized-phone', '同上 · 390 宽', PHONE_390,
    { reach: on, devices: [macbook({ self: true }), iphone(), ...unrecognizedRows], activity, bulk: 'all_remote' }),
  frame('list-signed-in-again', '同一个浏览器再登录一次：还是原来那一行，最近活动多一条「登录」', TALL,
    { reach: on, devices: signedInAgain, activity: signedInAgainActivity, bulk: 'all_remote' }),
  frame('list-signed-in-again-phone', '同上 · 390 宽', PHONE_390,
    { reach: on, devices: signedInAgain, activity: signedInAgainActivity, bulk: 'all_remote' }),
  frame('member-operate', '能管理这个 Avibe 的成员：自己的设备，加上远程访问开关、连接方式和「优化线路」；绑定、域名、别人的设备都没有', at(760),
    { reach: onForMember, viewer: 'member', operate: true, viewerAccount: 'sara@example.test', bulk: 'other_sessions', devices: memberDevices }),
  frame('member-operate-phone', '能管理的成员 · 375 宽', PHONE,
    { reach: onForMember, viewer: 'member', operate: true, viewerAccount: 'sara@example.test', bulk: 'other_sessions', devices: memberDevices }),
  frame('member-operate-waiting', '能管理的成员 · 「优化线路」下面一行：自动优化什么时候重试', at(760),
    { reach: onForMember, viewer: 'member', operate: true, viewerAccount: 'sara@example.test', devices: memberDevices, optimize: { wait: { kind: 'automatic', time: '10:42:00' } } }),
  frame('member-operate-turn-off', '能管理的成员从远处关闭远程访问：同样先确认', at(860),
    { reach: onForMember, viewer: 'member', operate: true, viewerAccount: 'sara@example.test', devices: memberDevices, confirm: 'turn-off' }),
  frame('member-operate-paused', '能管理的成员 · 远程访问关着（在本机网络里看）：可以再打开', at(700),
    { reach: { state: 'paused', host }, viewer: 'member', operate: true, viewerAccount: 'sara@example.test', devices: memberDevices }),
  frame('member', '不能管理的成员：只看到自己的设备，没有实例的控制项', at(640),
    { reach: onForMember, viewer: 'member', viewerAccount: 'sara@example.test', bulk: 'other_sessions',
      devices: memberDevices }),
  frame('tunnel-unknown', '已开启 · 连接器的进程读不出来：说读不到，不说连不上', at(700), { reach: unreadable, devices: all('host') }),
  frame('tunnel-slow', '已开启 · 隧道连着但很慢（延迟过了「很慢」那条线）：说慢，不说连不上', at(760), { reach: slow, devices: all('host') }),
  frame('tunnel-slow-phone', '隧道慢 · 375 宽', PHONE, { reach: slow, devices: all('host') }),
  frame('tunnel-unsteady', '已开启 · 隧道连着但四条连接没连满：说不太稳定', at(760), { reach: unsteady, devices: all('host') }),
  frame('tunnel-optimizing', '已开启 · 正在优化线路：隧道连着，照实说在优化', at(760), { reach: optimizing, devices: all('host') }),
  frame('tunnel-connecting', '已开启 · 这一页刚开启或刚绑定（一分钟内），连接器还没读到：说正在连接，不说连不上、不给重试', at(760), { reach: connecting, devices: all('host') }),
  frame('tunnel-measuring', '已开启 · 连上了，延迟还没测出来：说已连接，不带数字，不说读不到', at(760), { reach: measuring, devices: all('host') }),
  frame('tunnel-down', '已开启 · 连接器一条连接都没有登记上：这才是连不上 Cloudflare', at(760),
    { reach: down, devices: [macbook({ self: true }), iphone({ online: undefined, lastActiveAt: ago(12) }), { ...macMini, online: undefined, lastActiveAt: ago(12) }] }),
  frame('tunnel-down-phone', '连不上 Cloudflare · 375 宽：域名完整显示，按钮和开关换到下一行', PHONE,
    { reach: down, devices: [macbook({ self: true }), iphone({ online: undefined, lastActiveAt: ago(12) }), { ...macMini, online: undefined, lastActiveAt: ago(12) }] }),
  frame('paused', '关闭后：域名保留，一个开关就能再开', at(700),
    { reach: { state: 'paused', host }, devices: [macbook({ self: true }), iphone({ online: undefined, lastActiveAt: ago(120) })] }),

  // 4. A device's detail.
  frame('detail-iphone', '设备详情 · iPhone：连接、三项功能各一个开关、最近、退出这台设备', TALL,
    { reach: on, devices: all('host'), activity, detail: 'iphone' }),
  frame('detail-iphone-phone', '设备详情 · 手机宽度（底部面板）', { ...IPHONE_17_PRO, height: 900 },
    { ...remote, devices: all('safari'), activity, detail: 'iphone' }),
  frame('detail-health-off', '设备详情 · 健康没有连接：只说状态和去哪连，没有开关', TALL,
    { reach: on, activity, detail: 'iphone', devices: [macbook({ self: true }), iphone({ functions: [iphoneFunctions[0], { kind: 'health', on: false, canChange: false, data: [] }, iphoneFunctions[2]] })] }),
  ...(() => {
    const iphoneUpdateRequired = iphone({
      functions: [
        iphoneFunctions[0],
        { kind: 'health', on: true, canChange: true, data: ['steps', 'activity', 'workouts', 'sleep'], syncedAt: ago(468), awaitingAdoption: true },
        iphoneFunctions[2],
      ],
    });
    const withUpdateRequired = (self: string): Device[] =>
      [macbook(), iphoneUpdateRequired, macMini, safari, chrome].map((each) => (each.id === self ? { ...each, self: true } : each));
    return [
      frame('health-update-required', '设备详情 · 旧版 App 手机：健康行副文案换为更新提示（纯次要文字，无徽章/红字/按钮）', TALL,
        { reach: on, devices: withUpdateRequired('host'), activity, detail: 'iphone', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-update-required-phone', '设备详情 · 旧版 App 手机 · 390 宽', { width: 390, height: 900 },
        { ...remote, devices: withUpdateRequired('safari'), activity, detail: 'iphone', healthHistory: true, deviceClearAction: 'health' }),
    ];
  })(),
  frame('detail-browser', '设备详情 · 浏览器：退出不需要确认，和所有设备一样', at(860),
    { reach: on, devices: all('host'), activity, detail: 'chrome' }),
  frame('detail-host', '设备详情 · 运行 Avibe 的电脑：没有「退出」；电脑操作只读', at(860),
    { reach: on, devices: all('host'), activity, detail: 'host' }),
  frame('detail-host-needs-permission', '设备详情 · 从别的设备看主机：电脑操作需要授权', at(860),
    { ...remote, activity, detail: 'host', devices: all('mini').map((each) => (each.id === 'host'
      ? macbook({ functions: [{ kind: 'computerUse', status: 'needs_permission' }, { kind: 'notifications', on: true, canChange: false }] })
      : each)) }),
  frame('detail-other-person', '设备详情 · 别人的设备：功能只读，只结束这次访问', at(1080),
    { reach: on, devices: [...all('host'), sara, saraPhone], activity, detail: 'sara-phone' }),
  frame('detail-push-only', '设备详情 · 只接收通知、没有登录的设备：停止通知', at(900),
    { reach: on, devices: [...all('host'), pushOnly], activity, detail: 'push-ipad' }),

  // 5. Confirmations: asked only where something is lost or cannot be undone from here.
  frame('confirm-health-off', '关闭 iPhone 的健康：同步停止，已同步的数据保留，先确认', at(860),
    { reach: on, devices: all('host'), activity, detail: 'iphone', confirm: 'health-off' }),
  frame('confirm-health-off-phone', '关闭健康 · 375 宽', PHONE, { reach: on, devices: all('host'), activity, detail: 'iphone', confirm: 'health-off' }),
  frame('confirm-turn-off-remote', '远程关闭远程访问：会把自己关在外面，所以先确认', at(860),
    { ...remote, devices: all('mini'), activity, confirm: 'turn-off' }),
  frame('confirm-sign-out-others', '退出其他所有设备：不包括发出请求的这一台', at(860),
    { ...remote, devices: all('mini'), activity, bulk: 'other_sessions', confirm: 'remove-others' }),
  frame('confirm-sign-out-all-remote', '在运行 Avibe 的电脑上退出所有远程设备：包括别人的', at(860),
    { reach: on, devices: [...all('host'), sara], activity, bulk: 'all_remote', confirm: 'remove-all-remote' }),

  // 6. Signing out (owner, 2026-11-25): one toast, 已退出「…」, where the App shows toasts; it leaves
  //    by itself and the row leaves at once. Nothing else, whatever avibe.bot did.
  ...(['zh', 'en'] as const).flatMap((lang) => {
    const copy = lang === 'en' ? { copy: copyFor(en) } : {};
    const remaining = all('host').filter((each) => each.id !== 'chrome');
    const values = { device: 'Chrome · Windows' };
    const toast = { fixtures: fixtures({ ...copy, toasts: [{ key: 'devices.signedOut.toast', values }] }) };
    return [
      frame(`sign-out-toast-${lang}`, `刚退出（无论 avibe.bot 那边怎样）：一个提示条，那一行马上不见，提示条自己消失 · ${lang}`, at(900), { reach: on, devices: remaining, activity }, toast),
      frame(`sign-out-toast-390-${lang}`, `刚退出 · 390 宽 · ${lang}`, PHONE_390, { reach: on, devices: remaining, activity }, toast),
    ];
  }),

  // 7. Health connections no listed device is proven to own; things that did not happen.
  frame('unlinked-health', '未对应到设备的健康连接：各自一行，按自己的编号断开', at(1100),
    { reach: on, devices: all('host'), activity, unlinkedHealth: [
      { id: 'p1', device: 'iPhone 13 mini', data: ['steps', 'sleep'], lastSeenAt: ago(9 * DAY) },
      { id: 'p2', device: '', data: [], lastSeenAt: undefined },
    ] }),
  frame('unlinked-health-confirm', '断开一条未对应的健康连接：同步停止，已同步的数据保留，先确认', at(1100),
    { reach: on, devices: all('host'), activity, confirm: { unlinkedHealth: 'p1' }, unlinkedHealth: [{ id: 'p1', device: 'iPhone 13 mini', data: ['steps', 'sleep'], lastSeenAt: ago(9 * DAY) }] }),

  // 7b. Clearing Health data (desktop 1440 and 390 wide, shot in zh and en).
  ...(() => {
    const iphoneHealthOff = iphone({ functions: [iphoneFunctions[0], iphoneFunctions[2]] });
    const devicesWithoutHealth = [macbook({ self: true }), iphoneHealthOff, macMini, safari, chrome];
    const clearedToast = { fixtures: fixtures({ toasts: [{ key: 'devices.health.clearedToast', type: 'success' }] }) };
    return [
      frame('health-clear-detail', '设备详情 · 健康已连接：开关下安静的「清空健康数据」', TALL,
        { reach: on, devices: all('host'), activity, detail: 'iphone', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-detail-phone', '设备详情 · 健康已连接 · 390 宽', { width: 390, height: 900 },
        { ...remote, devices: all('safari'), activity, detail: 'iphone', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-confirm', '清空健康数据 · 确认弹窗：一句平实说明，取消和清空', at(860),
        { reach: on, devices: all('host'), activity, detail: 'iphone', confirm: 'health-clear', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-confirm-phone', '清空健康数据 · 确认弹窗 · 390 宽', { width: 390, height: 820 },
        { ...remote, devices: all('safari'), activity, detail: 'iphone', confirm: 'health-clear', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-after', '清空健康数据后：健康回到无数据未连接状态，带平实提示条', TALL,
        { reach: on, devices: devicesWithoutHealth, activity, detail: 'iphone', healthHistory: false, deviceClearAction: 'health' }, clearedToast),
      frame('health-clear-after-phone', '清空健康数据后 · 390 宽', { width: 390, height: 900 },
        { ...remote, devices: devicesWithoutHealth.map((each) => ({ ...each, self: each.id === 'safari' || undefined })), activity, detail: 'iphone', healthHistory: false, deviceClearAction: 'health' }, clearedToast),
      frame('health-clear-no-phone', '没有手机连接健康但仍有健康历史：设备列表下安静的一行', TALL,
        { reach: on, devices: devicesWithoutHealth, activity, bulk: 'all_remote', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-no-phone-phone', '没有手机连接健康但仍有健康历史 · 390 宽', PHONE_390,
        { reach: on, devices: devicesWithoutHealth, activity, bulk: 'all_remote', healthHistory: true, deviceClearAction: 'health' }),
      frame('health-clear-unlinked', '已有未关联健康配对：UnlinkedHealthPanel 页脚的「清空健康数据」', at(1200),
        { reach: on, devices: devicesWithoutHealth, activity, bulk: 'all_remote', healthHistory: true, deviceClearAction: 'health', unlinkedHealth: [
          { id: 'p1', device: 'iPhone 13 mini', data: ['steps', 'sleep'], lastSeenAt: ago(9 * DAY) },
          { id: 'p2', device: '', data: [], lastSeenAt: undefined },
        ] }),
      frame('health-clear-unlinked-phone', '已有未关联健康配对 · 390 宽', { width: 390, height: 1450 },
        { reach: on, devices: devicesWithoutHealth, activity, bulk: 'all_remote', healthHistory: true, deviceClearAction: 'health', unlinkedHealth: [
          { id: 'p1', device: 'iPhone 13 mini', data: ['steps', 'sleep'], lastSeenAt: ago(9 * DAY) },
          { id: 'p2', device: '', data: [], lastSeenAt: undefined },
        ] }),
    ];
  })(),
  frame('problem-function', '开关没有改成：要先在那台设备上打开这一项', TALL,
    { reach: on, devices: all('host'), activity, problem: 'functionNeedsDevice' }),
  frame('problem-gone', '要操作的设备已经不在列表里', TALL, { reach: on, devices: all('host'), activity, problem: 'gone' }),
  frame('problem-lost', '退出或断开的应答丢了：结果不知道，重新读过了，不说失败', TALL, { ...remote, devices: all('mini'), activity, problem: 'lost' }),
  frame('off-from-afar', '从远处关闭远程访问之后：收不到回答正是关成功的样子，照实这样说', at(760),
    { reach: { state: 'unknown' }, viewerAccount: account, devices: afterOff, problem: 'offFromAfar' }),
  frame('off-from-afar-phone', '从远处关闭之后 · 375 宽', PHONE,
    { reach: { state: 'unknown' }, viewerAccount: account, devices: afterOff, problem: 'offFromAfar' }),
  frame('closed-from-afar', '从远处关闭、关闭的请求说已完成，之后读不到：说已关闭', at(760),
    { reach: { state: 'unknown' }, viewerAccount: account, devices: afterOff, problem: 'closedFromAfar' }),
  frame('closed-from-afar-phone', '从远处关闭、说已完成之后 · 375 宽', PHONE,
    { reach: { state: 'unknown' }, viewerAccount: account, devices: afterOff, problem: 'closedFromAfar' }),
  frame('unknown-kind', '一种这一页还不认识的设备：照样列出来，叫「设备」', at(760),
    { reach: on, devices: [...all('host'), { id: 'watch', group: 'mine', kind: 'other', name: null, client: { kind: 'other' }, lastActiveAt: ago(90), functions: [] }] }),
  // Without binding again on the instance (before #4133) the notice says the fact and sends the
  // owner to support; with it, it says to bind again and take the name back.
  frame('outside-change', '地址在这台 Avibe 之外被改了 · 实例还没有重新绑定（#4133 之前）：说事实，请联系 support@avibe.bot', at(1100),
    { reach: { ...on, host: 'sam-app.avibe.bot' }, devices: all('host'), activity, unrecognizedChange: { hostname: 'sam-app.avibe.bot' }, rebindOffered: false }),
  frame('outside-change-phone', '地址在别处被改了 · 实例还没有重新绑定 · 375 宽', { width: 375, height: 1500 },
    { reach: { ...on, host: 'sam-app.avibe.bot' }, devices: all('host'), activity, unrecognizedChange: { hostname: 'sam-app.avibe.bot' }, rebindOffered: false }),
  frame('outside-change-rebind', '地址在别处被改了 · 实例有重新绑定：原来那句，加「去重新绑定」', at(1100),
    { reach: { ...on, host: 'sam-app.avibe.bot' }, devices: all('host'), activity, unrecognizedChange: { hostname: 'sam-app.avibe.bot' }, rebindOffered: true }),
  ...(['zh', 'en'] as const).flatMap((lang) => {
    const suffix = lang === 'zh' ? '' : '-en';
    const extra = {
      themes: ['light', 'dark'] as ('light' | 'dark')[],
      fixtures: fixtures(lang === 'en' ? { copy: copyFor(en) } : {}),
    };
    return [
      frame(
        `renewed-elsewhere${suffix}`,
        `另一份拷贝接走了远程访问 · 在运行 Avibe 的电脑上：提示加「重新绑定」 · ${lang}`,
        at(1120),
        { reach: on, devices: all('host'), activity, tunnelRenewedElsewhere: true, rebindOffered: true },
        extra,
      ),
      frame(
        `renewed-elsewhere-phone${suffix}`,
        `另一份拷贝接走了远程访问 · 在手机或另一台电脑上：无按钮，说明要回到那台电脑做 · 375 宽 · ${lang}`,
        { width: 375, height: 1460 },
        { ...remote, devices: all('iphone'), activity, tunnelRenewedElsewhere: true, remote: true, rebindOffered: false },
        extra,
      ),
      frame(
        `renewed-elsewhere-organization${suffix}`,
        `另一份拷贝接走了远程访问 · 组织的 Avibe：由所有者在运行它的电脑上运行 vibe remote login 重新绑定，无按钮 · ${lang}`,
        at(1120),
        { reach: on, devices: all('host'), activity, tunnelRenewedElsewhere: true, organization: true, rebindOffered: true },
        extra,
      ),
      frame(
        `renewed-elsewhere-organization-phone${suffix}`,
        `另一份拷贝接走了远程访问 · 组织的 Avibe · 375 宽 · ${lang}`,
        { width: 375, height: 1460 },
        { ...remote, devices: all('iphone'), activity, tunnelRenewedElsewhere: true, remote: true, organization: true, rebindOffered: false },
        extra,
      ),
    ];
  }),

  // 7b. Service-first device storage states (all four states: ready, waiting, unusable with Clear, reset_pending + Clear confirm):
  // zh phone width first, then full en/zh + desktop/phone + light/dark set.
  ...(['zh', 'en'] as const).flatMap((lang) => {
    const suffix = lang === 'zh' ? '' : '-en';
    const extra = {
      themes: ['light', 'dark'] as ('light' | 'dark')[],
      fixtures: fixtures(lang === 'en' ? { copy: copyFor(en) } : {}),
    };
    const hostOnly = [macbook({ self: true, name: lang === 'en' ? "Max's MacBook Pro" : 'Max 的 MacBook Pro' })];
    const windowsHostOnly = [macbook({
      self: true,
      name: lang === 'en' ? "Max's Windows PC" : 'Max 的 Windows 电脑',
      client: { kind: 'runtime', version: '3.3.0', platform: 'Windows' },
    })];
    const hostWithPhone = [...hostOnly, iphone()];
    const readySnap = devicesFromWire(deviceStorageAnswers.ready.devices_page[lang]);
    const waitingSnap = devicesFromWire(deviceStorageAnswers.waiting.devices_page[lang]);
    const windowsUnavailableSnap = devicesFromWire({
      ...deviceStorageAnswers.waiting.devices_page[lang],
      device_storage: {
        state: 'waiting',
        next: lang === 'en'
          ? "Alarms, reminders and Health on your iPhone don't work with Avibe on Windows yet. We're fixing it. Opening Avibe and chatting work as usual."
          : 'iPhone 上的闹钟、提醒和健康，在 Windows 上暂时还用不了，正在修。打开 Avibe、聊天都不受影响。',
      },
    });
    const unusableSnap = devicesFromWire(deviceStorageAnswers.unusable.devices_page[lang]);
    const resetSnap = devicesFromWire(deviceStorageAnswers.reset_pending.devices_page[lang]);
    const lightOnly = {
      themes: ['light'] as ('light' | 'dark')[],
      fixtures: fixtures(lang === 'en' ? { copy: copyFor(en) } : {}),
    };
    return [
      frame(
        `storage-ready-phone${suffix}`,
        `设备数据就绪 · 手机宽度 · ${lang}`,
        { width: 390, height: 1020 },
        { reach: on, devices: hostOnly, deviceStorage: readySnap.deviceStorage, deviceClearAction: readySnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting-phone${suffix}`,
        `设备数据等待重启恢复 · 手机宽度 · ${lang}`,
        { width: 390, height: 1180 },
        { reach: on, devices: hostOnly, deviceStorage: waitingSnap.deviceStorage, deviceClearAction: waitingSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting-android-phone${suffix}`,
        `设备数据等待重启恢复 · 安卓手机页 · 手机宽度 · ${lang}`,
        { width: 390, height: 1180 },
        { reach: on, devices: hostOnly, add: 'android', deviceStorage: waitingSnap.deviceStorage, deviceClearAction: waitingSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting-narrow-phone${suffix}`,
        `设备数据等待重启恢复 · 320px 最长名字 · ${lang}`,
        { width: 320, height: 1320 },
        {
          reach: { ...on, host: 'alexandra-engineering-workstation-primary.avibe.bot' },
          viewerAccount: 'alexandra.montgomery-fitzwilliam@engineering-example.com',
          devices: [macbook({
            self: true,
            name: lang === 'en'
              ? 'Alexandra Montgomery-Fitzwilliam’s MacBook Pro 16-inch Workstation'
              : '亚历山德拉·蒙哥马利-菲茨威廉的 MacBook Pro 16 英寸工作站',
          })],
          deviceStorage: waitingSnap.deviceStorage,
          deviceClearAction: waitingSnap.deviceClearAction,
        },
        extra,
      ),
      frame(
        `storage-windows-unavailable-phone${suffix}`,
        `Windows 暂时还用不了手机功能 · 手机宽度 · ${lang}`,
        { width: 390, height: 1220 },
        { reach: on, devices: windowsHostOnly, deviceStorage: windowsUnavailableSnap.deviceStorage, deviceClearAction: windowsUnavailableSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-unusable-phone${suffix}`,
        `设备数据不可用（带清空操作） · 手机宽度 · ${lang}`,
        { width: 390, height: 1040 },
        { reach: on, devices: hostOnly, deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-unusable-linked-phone${suffix}`,
        `设备数据不可用（仍列有已连接手机） · 手机宽度 · ${lang}`,
        { width: 390, height: 840 },
        { reach: on, devices: hostWithPhone, deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction },
        lightOnly,
      ),
      frame(
        `storage-clear-failed-phone${suffix}`,
        `清空设备数据失败提示 · 手机宽度 · ${lang}`,
        { width: 390, height: 1180 },
        { reach: on, devices: hostOnly, problem: 'storageClearFailed', deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction },
        lightOnly,
      ),
      frame(
        `storage-reset-pending-phone${suffix}`,
        `重置待完成（仅按契约返回，无清空操作） · 手机宽度 · ${lang}`,
        { width: 390, height: 900 },
        { reach: on, devices: hostOnly, deviceStorage: resetSnap.deviceStorage, deviceClearAction: resetSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-clear-confirm-phone${suffix}`,
        `清空设备数据 · 确认弹窗 · 手机宽度 · ${lang}`,
        { width: 390, height: 820 },
        { reach: on, devices: hostOnly, deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction, confirm: 'storage-clear' },
        extra,
      ),
      frame(
        `storage-ready${suffix}`,
        `设备数据就绪 · 桌面 · ${lang}`,
        at(820),
        { reach: on, devices: hostOnly, deviceStorage: readySnap.deviceStorage, deviceClearAction: readySnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting${suffix}`,
        `设备数据等待重启恢复 · 桌面 · ${lang}`,
        at(900),
        { reach: on, devices: hostOnly, deviceStorage: waitingSnap.deviceStorage, deviceClearAction: waitingSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting-android${suffix}`,
        `设备数据等待重启恢复 · 安卓手机页 · 桌面 · ${lang}`,
        at(900),
        { reach: on, devices: hostOnly, add: 'android', deviceStorage: waitingSnap.deviceStorage, deviceClearAction: waitingSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-waiting-dialog${suffix}`,
        `设备数据等待重启恢复 · 添加设备弹窗 · 桌面 · ${lang}`,
        at(820),
        { reach: on, devices: hostWithPhone, add: 'iphone', deviceStorage: waitingSnap.deviceStorage, deviceClearAction: waitingSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-windows-unavailable${suffix}`,
        `Windows 暂时还用不了手机功能 · 桌面 · ${lang}`,
        at(920),
        { reach: on, devices: windowsHostOnly, deviceStorage: windowsUnavailableSnap.deviceStorage, deviceClearAction: windowsUnavailableSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-unusable${suffix}`,
        `设备数据不可用（带清空操作） · 桌面 · ${lang}`,
        at(760),
        { reach: on, devices: hostOnly, deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-reset-pending${suffix}`,
        `重置待完成（仅按契约返回，无清空操作） · 桌面 · ${lang}`,
        at(700),
        { reach: on, devices: hostOnly, deviceStorage: resetSnap.deviceStorage, deviceClearAction: resetSnap.deviceClearAction },
        extra,
      ),
      frame(
        `storage-clear-confirm${suffix}`,
        `清空设备数据 · 确认弹窗 · 桌面 · ${lang}`,
        at(780),
        { reach: on, devices: hostOnly, deviceStorage: unusableSnap.deviceStorage, deviceClearAction: unusableSnap.deviceClearAction, confirm: 'storage-clear' },
        extra,
      ),
    ];
  }),

  // 8. Adding a device.
  frame('empty', '刚开启，只有主机：「添加设备」直接摆在列表里（iPhone）', at(760), { reach: on, devices: onlyHost }),
  frame('empty-phone', '只有主机 · 375 宽', { width: 375, height: 1000 }, { reach: on, devices: onlyHost }),
  // A quiet home left unmoved at its start: the one line above the steps says to restart once.
  frame('empty-restart', '刚开启，只有主机，且这个家没有在启动时迁移：「添加设备」的 iPhone 页第一行（二维码之上）「重启一次 Avibe，手机功能就能用了。」', at(760),
    { reach: on, devices: onlyHost, deviceChannelRestart: true }),
  frame('empty-restart-phone', '同上 · 375 宽', { width: 375, height: 1040 },
    { reach: on, devices: onlyHost, deviceChannelRestart: true }),
  frame('empty-android', '添加设备 · 安卓手机：没有 App，如实给网页加主屏幕', at(760), { reach: on, devices: onlyHost, add: 'android' }),
  frame('empty-computer', '添加设备 · 另一台电脑：Desktop App 下载页，或直接用浏览器', at(760), { reach: on, devices: onlyHost, add: 'computer' }),
  frame('add', '已有其他设备后：标题旁一个安静的「添加设备」，点开是同一块内容', TALL,
    { reach: on, devices: all('host'), activity, add: 'iphone' }),

  // 9. Activity.
  frame('activity', '活动：登录、退出和功能使用，新的在上；已不在列表里的设备照实说', at(960),
    { reach: on, devices: all('host'), activity: fullActivity, view: 'activity' }),
  frame('activity-more', '活动 · 实例里还有更早的：一页一页往前读', at(1000),
    { reach: on, devices: all('host'), activity: fullActivity, view: 'activity', moreActivity: 'available' }),
  frame('activity-phone', '活动 · 375 宽', { width: 375, height: 1100 }, { reach: on, devices: all('host'), activity: fullActivity, view: 'activity' }),
  frame('activity-empty', '活动：还没有', at(500), { reach: on, devices: all('host'), activity: [], view: 'activity' }),

  // 10. Avibe Desktop names itself: one row for the computer, however often it opened this instance.
  frame('desktop-described', '我的设备 · 在 Avibe Desktop 里看：这台 Mac 一行（电脑名 · Avibe Desktop 版本 · macOS 版本），iPhone App 一行，浏览器每次登录各一行', TALL,
    { ...remote, devices: ownerSet, activity: ownerActivity, bulk: 'other_sessions' }),
  frame('desktop-described-phone', '同上 · 390 宽', { width: 390, height: 1300 },
    { ...remote, devices: ownerSet, activity: ownerActivity, bulk: 'other_sessions' }),

  // 11. Whole pages the instance itself answers with (plain HTML from the Runtime): the design record.
  { name: 'page-moved', title: '旧地址 · 等待期内打开：清掉本机数据后，一句话加 avibe.bot 的链接（实例直接返回的页面）', width: 1440, height: 800, status: 'proposed', themes: ['light'],
    fixtures: fixtures(), render: () => <MovedPage /> },
  { name: 'page-signed-out', title: '被退出的设备在撤销完成前回来：「这台设备已被退出」（实例直接返回的页面）', width: 1440, height: 800, status: 'proposed', themes: ['light'],
    fixtures: fixtures(), render: () => <SignInNotFinishedPage /> },
]);

export default designFrames;
