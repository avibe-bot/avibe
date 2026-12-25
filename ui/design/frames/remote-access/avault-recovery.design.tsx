// Remote access after its three credentials (`tunnel_token`, `instance_secret`, `session_secret`) move
// into avault: shipped surfaces for each recovery state in Chinese (both themes) and English (`-en`, light).
import { AccessBlocked } from '@/components/AccessBlocked';
import { RemoteAccessPausedNotice } from '@/components/AppShell';
import { ConnectionPageView, type ConnectionPageViewProps } from '@/components/devices/ConnectionPageView';
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { AddressState, Device, Reach } from '@/components/devices/types';
import { Workbench } from '@/components/Workbench';
import type { RuntimeManager } from '@/lib/apiClient/types';
import en from '@/i18n/en.json';

import { frames, type FrameSpec } from '../../frame';
import {
  DraftLanguage, PausedNotification, PausedTrayMenu, type DraftLang,
} from '../../kit/remote-access-avault';
import { DESIGN_NOW } from '../../shell/clock';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { PatchedScreen } from '../../shell/PatchedScreen';
import { agentsApi, mainRunningFixtures } from '../../shell/teamFixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { homeFactsApi, phoneShell, workbenchFixtures } from '../workbench/fixtures';

const LANGS: DraftLang[] = ['zh', 'en'];
const suffix = (lang: DraftLang) => (lang === 'en' ? '-en' : '');
const say = (lang: DraftLang) => (zh: string, english: string) => (lang === 'en' ? english : zh);
/** The shipped strings in English for an `-en` frame, whatever language the canvas is in. */
const shipped = (lang: DraftLang): NonNullable<WorkbenchFixtures['copy']> => (lang === 'en' ? copyFor(en) : {});
const inLang = (lang: DraftLang, node: React.ReactNode) => (lang === 'en' ? <DraftLanguage lang="en">{node}</DraftLanguage> : node);
const themes = (lang: DraftLang): FrameSpec['themes'] => (lang === 'en' ? ['light'] : undefined);
const titled = (lang: DraftLang, title: string) => (lang === 'en' ? `${title} · en` : title);

type RemoteCredentialState = 'ok' | 'needs_mac_approval' | 'outside_gui_session' | 'needs_reentry';
const health = (remote: RemoteCredentialState) => ({
  '/api/health': { ok: true, system_credentials: { state: remote, affected_platforms: [], remote_access: remote } },
});
const loginSession = (state: 'healthy' | 'outside_gui_session' | 'stale_login_session', manager: RuntimeManager) => ({
  '/api/macos/login-session': { ok: true, state, runtime_manager: manager },
});

// ── Settings · Devices ──────────────────────────────────────────────────────────────────────────

const route = '/settings/remote-access';
const host = 'max-app.avibe.bot';
const account = 'max@example.test';
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;

const computer = (lang: DraftLang, extra: Partial<Device> = {}): Device => ({
  id: 'host', group: 'mine', kind: 'host', name: say(lang)('Max 的 MacBook Pro', "Max's MacBook Pro"),
  client: { kind: 'runtime', version: '3.2.8', platform: 'macOS' },
  functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: true }],
  ...extra,
});
const iphone = (extra: Partial<Device> = {}): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  signedInAt: ago(10 * DAY),
  functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'schedule', on: true, canChange: true }],
  ...extra,
});
const office = (lang: DraftLang, extra: Partial<Device> = {}): Device => ({
  id: 'mini', group: 'mine', kind: 'desktop', name: say(lang)('Mac mini（办公室）', 'Mac mini (office)'), account,
  client: { kind: 'desktop', version: '3.2.9-rc.1', platform: 'macOS 26.1' }, signedInAt: ago(3 * DAY), functions: [],
  ...extra,
});

const cutOff = (lang: DraftLang): Device[] => [computer(lang, { self: true }), iphone({ lastActiveAt: ago(12) }), office(lang, { lastActiveAt: ago(12) })];
const back = (lang: DraftLang): Device[] => [
  computer(lang, { self: true }), iphone({ online: { path: 'punched', family: 'ipv6', ms: 38 } }), office(lang, { online: { path: 'tunnel', ms: 120 } }),
];

type On = Extract<Reach, { state: 'on' }>;
const on: On = { state: 'on', host, tunnel: 'up', ms: 120, direct: true };

const DESKTOP = { width: 1440, height: 760 };
const PHONE = { width: 375, height: 900 };

function devicesFrame(
  name: string,
  title: string,
  size: { width: number; height: number },
  lang: DraftLang,
  api: Record<string, unknown>,
  props: DevicesPageViewProps,
  extra: WorkbenchFixtures = {},
): FrameSpec {
  return {
    name: `${name}${suffix(lang)}`,
    title: titled(lang, title),
    ...size,
    status: 'shipped',
    themes: themes(lang),
    route,
    fixtures: settingsFixtures(api, { ...extra, copy: shipped(lang) }),
    render: settingsPage('remote-access', <DevicesPageView {...props} />),
  };
}

const deviceFrames = LANGS.flatMap((lang): FrameSpec[] => [
  devicesFrame('card-paused', '设置 · 设备 · 远程访问在等钥匙串：域名和开关原样，一句「仍然绑定着」，一个解锁按钮', DESKTOP, lang, health('needs_mac_approval'),
    { reach: { ...on, held: 'locked' }, devices: cutOff(lang) }),
  devicesFrame('card-paused-phone', '等钥匙串 · 375 宽：按钮换到说明下面，和文字对齐', PHONE, lang, health('needs_mac_approval'),
    { reach: { ...on, held: 'locked' }, devices: cutOff(lang) }),
  devicesFrame('card-unlocking', '点了解锁 · macOS 的对话框开着：按钮等着，页面照常可用，说清在对话框里做什么', DESKTOP, lang, health('needs_mac_approval'),
    { reach: { ...on, held: 'locked', unlocking: true }, devices: cutOff(lang) }),
  devicesFrame('card-unlock-failed', '对话框被拒绝或关掉：一句原因，「再试一次」，不说重新绑定', DESKTOP, lang, health('needs_mac_approval'),
    { reach: { ...on, held: 'locked', unlockFailure: 'not_completed' }, devices: cutOff(lang) }),
  devicesFrame('card-reconnecting', '解锁成功 · 隧道自己重新连接（已上线的「正在连接…」，不用重启 Avibe）', DESKTOP, lang, health('ok'),
    { reach: { ...on, tunnel: 'connecting', ms: undefined }, devices: cutOff(lang) }),
  devicesFrame('card-reconnected', '已恢复：卡片回到平常的样子，设备重新连上，一个提示条说一声就走', DESKTOP, lang, health('ok'),
    { reach: on, devices: back(lang) },
    { toasts: [{ key: 'devices.reach.held.restoredToast', type: 'success' }] }),
  devicesFrame('card-outside-session', '桌面会话之外（outside_gui_session）· vibe 启动的运行时：没有按钮，只说那一步，在桌面的终端里 vibe restart', DESKTOP, lang,
    { ...health('outside_gui_session'), ...loginSession('outside_gui_session', 'cli') },
    { reach: { ...on, held: 'outside', runtimeManager: 'cli' }, devices: cutOff(lang) }),
  devicesFrame('card-stale-session', '已结束的登录会话（stale_login_session）· vibe 启动的运行时：同一步，原因换一句', DESKTOP, lang,
    { ...health('outside_gui_session'), ...loginSession('stale_login_session', 'cli') },
    { reach: { ...on, held: 'stale', runtimeManager: 'cli' }, devices: cutOff(lang) }),
  devicesFrame('card-stale-session-desktop-managed', '已结束的登录会话 · Avibe 桌面端自己的运行时：退出桌面端再重新打开，不叫人运行 vibe restart', DESKTOP, lang,
    { ...health('outside_gui_session'), ...loginSession('stale_login_session', 'desktop') },
    { reach: { ...on, held: 'stale', runtimeManager: 'desktop' }, devices: cutOff(lang) }),
  devicesFrame('card-damaged', '信封损坏（needs_reentry）：解锁也恢复不了，重新绑定会换地址、旧地址可以试着领回、工作区和对话都在，给「去重新绑定」', DESKTOP, lang, health('needs_reentry'),
    { reach: { ...on, held: 'damaged' }, devices: cutOff(lang) }),
]);

// ── Settings · Devices · 连接方式: where a damaged envelope is recovered, with no terminal ─────────

const address: AddressState = { hostname: host, eligible: false, ineligibleReason: 'address_state_unknown', retired: [], healthConnected: false };
const connection: ConnectionPageViewProps = {
  load: 'ready',
  connection: {
    settings: { transport_protocol: 'auto', auto_recovery: true, optimization_profile: 'balanced', edge_ip_version: 'auto', edge_bind_address: '' },
    interfaces: [{ id: 'en0', name: 'Wi-Fi', address: '192.168.1.24', ip_version: '4' }],
    direct: 'ready',
  },
  tunnel: { state: 'down' },
  remote: false,
  host,
  address,
  rebind: { state: 'damaged' },
};

const connectionFrames = LANGS.flatMap((lang): FrameSpec[] => [
  {
    name: `connection-damaged${suffix(lang)}`,
    title: titled(lang, '连接方式 · 信封损坏：就在这一页恢复，不用终端。按钮前先说清会变什么、什么都在，按钮是已上线的「作为一台新电脑重新绑定」'),
    width: 1440, height: 1300, status: 'shipped', themes: ['light'], route: `${route}/connection`,
    fixtures: settingsFixtures(health('needs_reentry'), { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', <ConnectionPageView {...connection} />),
  },
  ...([false, true] as const).map((synced): FrameSpec => ({
    name: `connection-damaged-confirm${synced ? '-health' : ''}${suffix(lang)}`,
    title: titled(lang, synced
      ? '连接方式 · 按下之后 · 这台电脑上有手机同步来的健康数据：多一条「会清空」，不说会再同步（要在 iPhone 上重新连接）'
      : '连接方式 · 按下之后：已上线的确认，第一句换成原因，把丢掉的逐条列全，最后才是不可撤回的那一下'),
    width: 1440, height: 900, status: 'shipped', themes: synced ? ['light'] : themes(lang), route: `${route}/connection`,
    fixtures: settingsFixtures(health('needs_reentry'), { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebindDialog={{ kind: 'asNewLocal', healthConnected: synced, damaged: true }}
      />
    )),
  })),
]);

// ── The notice at the top of the shell ──────────────────────────────────────────────────────────

const home = phoneShell('/', <Workbench />);
const homeFixtures = (lang: DraftLang, remote: RemoteCredentialState = 'needs_mac_approval'): WorkbenchFixtures => ({
  ...workbenchFixtures(
    { ...agentsApi, ...homeFactsApi({ model: true, push: false, computerUse: true, chatApps: true, paired: true }), ...health(remote) },
    mainRunningFixtures,
  ),
  copy: shipped(lang),
});
const SHELL_SETTLE = 400;
// `banner` and `banner-phone` render the live AppShell banner directly from `/api/health`;
// `banner-unlocking` shows the in-flight state before a real POST returns by replacing the live
// health fixture with the shipped component in its `unlocking` prop.
const withUnlockingNotice = () => (
  <PatchedScreen
    patches={[{ key: 'remote-access-paused', find: (root) => root.querySelector('main'), place: 'prepend', node: <RemoteAccessPausedNotice unlocking /> }]}
  >
    {home()}
  </PatchedScreen>
);

const noticeFrames = LANGS.flatMap((lang): FrameSpec[] => [
  {
    name: `banner${suffix(lang)}`,
    title: titled(lang, '在这台 Mac 上打开 Avibe · 顶部一条：两句话（锁着、解锁后自己连上、本机照常），一个解锁按钮'),
    width: 1440, height: 900, status: 'shipped', themes: themes(lang), wait: SHELL_SETTLE, fixtures: homeFixtures(lang), render: home,
  },
  {
    name: `banner-phone${suffix(lang)}`,
    title: titled(lang, '顶部一条 · 390 宽：按钮在说明下面'),
    width: 390, height: 844, status: 'shipped', themes: themes(lang), wait: SHELL_SETTLE, fixtures: homeFixtures(lang), render: home,
  },
  {
    name: `banner-unlocking${suffix(lang)}`,
    title: titled(lang, '顶部一条 · 点了解锁：按钮等着，说清在 macOS 的对话框里做什么'),
    width: 1440, height: 900, status: 'shipped', themes: ['light'], wait: SHELL_SETTLE, fixtures: homeFixtures(lang, 'ok'), render: withUnlockingNotice,
  },
]);

// ── What a remote browser gets (HTTP 503) ───────────────────────────────────────────────────────

const blockedFixtures = (lang: DraftLang): WorkbenchFixtures => ({
  bots: [],
  // Keep `/api/session` returning 503 in the design canvas so the 15 s visible auto-reprobe never reloads the frame.
  api: {
    '/api/session': new Response(
      JSON.stringify({ ok: false, error: 'remote_access_credentials_locked' }),
      { status: 503, headers: { 'content-type': 'application/json' } },
    ),
  },
  copy: shipped(lang),
});

const blockedFrames = LANGS.flatMap((lang): FrameSpec[] => [
  {
    name: `blocked${suffix(lang)}`,
    title: titled(lang, '远程浏览器 · 那台 Mac 的钥匙串锁着（503 remote_access_credentials_locked）：不再说「重新绑定」'),
    width: 1440, height: 800, status: 'shipped', themes: themes(lang),
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_credentials_locked" />,
  },
  {
    name: `blocked-phone${suffix(lang)}`,
    title: titled(lang, '手机上打开自己的地址 · 钥匙串锁着'),
    width: 390, height: 844, status: 'shipped', themes: themes(lang),
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_credentials_locked" />,
  },
  {
    name: `blocked-outside-phone${suffix(lang)}`,
    title: titled(lang, '手机上打开自己的地址 · 运行时读不到钥匙串（503 remote_access_outside_gui_session，runtime_manager = cli）：在桌面的终端里 vibe restart'),
    width: 390, height: 844, status: 'shipped', themes: ['light'],
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_outside_gui_session" runtimeManager="cli" />,
  },
  {
    name: `blocked-outside-phone-desktop-managed${suffix(lang)}`,
    title: titled(lang, '同一个代码 · runtime_manager = desktop：退出 Avibe 桌面端再重新打开'),
    width: 390, height: 844, status: 'shipped', themes: ['light'],
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_outside_gui_session" runtimeManager="desktop" />,
  },
]);

// ── Avibe Desktop (illustrations: macOS draws the menu and the notification) ────────────────────

const desktopFixtures = (lang: DraftLang): WorkbenchFixtures => ({
  desktopShell: true,
  api: { '/api/session': { remote: false }, ...health('needs_mac_approval') },
  copy: shipped(lang),
});

const desktopFrames = LANGS.flatMap((lang): FrameSpec[] => [
  {
    name: `desktop-tray${suffix(lang)}`,
    title: titled(lang, 'Avibe Desktop · 菜单栏：运行时那一行下面多一行状态、一行操作，图标不变（示意）'),
    width: 960, height: 440, status: 'approved', themes: themes(lang),
    fixtures: desktopFixtures(lang),
    render: () => inLang(lang, <PausedTrayMenu />),
  },
  {
    name: `desktop-notification${suffix(lang)}`,
    title: titled(lang, 'Avibe Desktop · 每次暂停只发一条的系统通知（示意）'),
    width: 960, height: 320, status: 'approved', themes: themes(lang),
    fixtures: desktopFixtures(lang),
    render: () => inLang(lang, <PausedNotification />),
  },
]);

const designFrames = frames([...noticeFrames, ...deviceFrames, ...connectionFrames, ...blockedFrames, ...desktopFrames]);

export default designFrames;
