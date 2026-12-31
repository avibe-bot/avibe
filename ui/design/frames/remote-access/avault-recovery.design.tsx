// Remote access when the saved binding is damaged or missing (`needs_reentry`):
// shipped surfaces in Chinese (both themes) and English (`-en`, light).
import { AccessBlocked } from '@/components/AccessBlocked';
import { ConnectionPageView, type ConnectionPageViewProps } from '@/components/devices/ConnectionPageView';
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { AddressState, Device, Reach } from '@/components/devices/types';
import en from '@/i18n/en.json';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import type { WorkbenchFixtures } from '../../shell/fixtures';
import { copyFor } from '../desktop/instances-fixtures';
import { settingsFixtures, settingsPage } from '../settings/fixtures';

type DraftLang = 'zh' | 'en';
const LANGS: DraftLang[] = ['zh', 'en'];
const suffix = (lang: DraftLang) => (lang === 'en' ? '-en' : '');
const say = (lang: DraftLang) => (zh: string, english: string) => (lang === 'en' ? english : zh);
/** The shipped strings in English for an `-en` frame, whatever language the canvas is in. */
const shipped = (lang: DraftLang): NonNullable<WorkbenchFixtures['copy']> => (lang === 'en' ? copyFor(en) : {});
const themes = (lang: DraftLang): FrameSpec['themes'] => (lang === 'en' ? ['light'] : undefined);
const titled = (lang: DraftLang, title: string) => (lang === 'en' ? `${title} · en` : title);

const damagedHealth = {
  '/api/health': { ok: true, system_credentials: { state: 'needs_reentry', affected_platforms: [], remote_access: 'needs_reentry' } },
};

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

const damagedReach: Reach = { state: 'paused', host, damaged: true };
const signInReach: Reach = { state: 'paused', host, damaged: true, damagedSignIn: { phase: 'idle' } };
const signInOrgReach: Reach = { state: 'paused', host, damaged: true, organization: true, damagedSignIn: { phase: 'idle' } };
const signInWaitingReach: Reach = {
  state: 'paused',
  host,
  damaged: true,
  damagedSignIn: { phase: 'waiting', userUrl: 'https://avibe.bot/connect/ABCD-1234' },
};
const healedReach: Reach = { state: 'on', host, account, tunnel: 'up', ms: 120, direct: true };

const DESKTOP = { width: 1440, height: 760 };
const PHONE = { width: 375, height: 900 };

function devicesFrame(
  name: string,
  title: string,
  size: { width: number; height: number },
  lang: DraftLang,
  props: DevicesPageViewProps,
): FrameSpec {
  return {
    name: `${name}${suffix(lang)}`,
    title: titled(lang, title),
    ...size,
    status: 'shipped',
    themes: themes(lang),
    route,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access', <DevicesPageView {...props} />),
  };
}

const deviceFrames = LANGS.flatMap((lang): FrameSpec[] => [
  devicesFrame('card-damaged-sign-in', '设置 · 设备 · 绑定信息损坏（新路径）：红条给「重新登录」，下方小字清除绑定', DESKTOP, lang,
    { reach: signInReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-sign-in-phone', '绑定信息损坏（新路径） · 375 宽：重新登录按钮和小字清除入口依次排在文字下', PHONE, lang,
    { reach: signInReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-sign-in-org', '设置 · 设备 · 组织电脑绑定信息损坏（新路径）：提示由所有者重新登录', DESKTOP, lang,
    { reach: signInOrgReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-sign-in-waiting', '设置 · 设备 · 等待 avibe.bot 确认：显示等待状态、重新打开登录页和取消', DESKTOP, lang,
    { reach: signInWaitingReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-sign-in-health-reconnect', '设置 · 设备 · 重新登录完成且有健康连接：回到原地址平常页，下方一条重连健康提示', DESKTOP, lang,
    { reach: healedReach, devices: [computer(lang, { self: true })], healthReconnectNotice: true }),
  devicesFrame('card-damaged', '设置 · 设备 · 绑定信息损坏（旧路径回退 can_sign_in=false）：给「去重新绑定」', DESKTOP, lang,
    { reach: damagedReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-phone', '绑定信息损坏（旧路径回退） · 375 宽：按钮换到说明下面，和文字对齐', PHONE, lang,
    { reach: damagedReach, devices: cutOff(lang) }),
  devicesFrame('card-damaged-org', '设置 · 设备 · 组织电脑绑定信息损坏（旧路径回退）：不承诺旧地址，工作区和对话都在', DESKTOP, lang,
    { reach: { state: 'paused', host, damaged: true, organization: true }, devices: cutOff(lang) }),
]);

// ── Settings · Devices · 连接方式: where a damaged binding is recovered, with no terminal ──────────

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
    name: `connection-damaged-sign-in${suffix(lang)}`,
    title: titled(lang, '连接方式 · 绑定信息损坏（新路径）：重新登录按钮与下方小字清除入口'),
    width: 1440, height: 1300, status: 'shipped', themes: themes(lang), route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebind={{ state: 'damaged', canSignIn: true }}
        damagedSignIn={{ phase: 'idle' }}
      />
    )),
  },
  {
    name: `connection-damaged-sign-in-waiting${suffix(lang)}`,
    title: titled(lang, '连接方式 · 绑定信息损坏（新路径 · 等待确认）：显示等待状态、重新打开登录页和取消'),
    width: 1440, height: 1300, status: 'shipped', themes: ['light'], route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebind={{ state: 'damaged', canSignIn: true }}
        damagedSignIn={{ phase: 'waiting', userUrl: 'https://avibe.bot/connect/ABCD-1234' }}
      />
    )),
  },
  {
    name: `connection-damaged${suffix(lang)}`,
    title: titled(lang, '连接方式 · 绑定信息损坏：就在这一页恢复，不用终端。按钮前先说清会变什么、什么都在，按钮是已上线的「作为一台新电脑重新绑定」'),
    width: 1440, height: 1300, status: 'shipped', themes: ['light'], route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', <ConnectionPageView {...connection} />),
  },
  {
    name: `connection-damaged-confirm-sign-in${suffix(lang)}`,
    title: titled(lang, '清除绑定确认（提供重新登录时）：说明清除后旧地址留在原账号，登录原账号可接回'),
    width: 1440, height: 900, status: 'shipped', themes: themes(lang), route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebind={{ state: 'damaged', canSignIn: true }}
        damagedSignIn={{ phase: 'idle' }}
        rebindDialog={{ kind: 'asNewLocal', healthConnected: true, damaged: true, canSignIn: true }}
      />
    )),
  },
  ...([false, true] as const).map((synced): FrameSpec => ({
    name: `connection-damaged-confirm${synced ? '-health' : ''}${suffix(lang)}`,
    title: titled(lang, synced
      ? '连接方式 · 按下之后 · 这台电脑上有手机同步来的健康数据：多一条「会清空」，不说会再同步（要在 iPhone 上重新连接）'
      : '连接方式 · 按下之后：已上线的确认，第一句换成原因，把丢掉的逐条列全，最后才是不可撤回的那一下'),
    width: 1440, height: 900, status: 'shipped', themes: synced ? ['light'] : themes(lang), route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebindDialog={{ kind: 'asNewLocal', healthConnected: synced, damaged: true }}
      />
    )),
  })),
  {
    name: `connection-damaged-org${suffix(lang)}`,
    title: titled(lang, '连接方式 · 组织电脑绑定信息损坏（旧路径回退）：不承诺旧地址，只说工作区和对话都在'),
    width: 1440, height: 1300, status: 'shipped', themes: ['light'], route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView {...connection} rebind={{ state: 'damaged', organization: true }} />
    )),
  },
  {
    name: `connection-damaged-cleared-org${suffix(lang)}`,
    title: titled(lang, '连接方式 · 组织电脑清除完成弹窗：只有标题、第一句和「关闭」'),
    width: 1440, height: 900, status: 'shipped', themes: themes(lang), route: `${route}/connection`,
    fixtures: settingsFixtures(damagedHealth, { copy: shipped(lang) }),
    render: settingsPage('remote-access/connection', (
      <ConnectionPageView
        {...connection}
        rebind={{ state: 'unpaired' }}
        rebindDialog={{ kind: 'resetDone', oldHost: host, organization: true }}
      />
    )),
  },
]);

// ── What another device sees (HTTP 503 remote_access_credentials_corrupt) ────────────────────────

const blockedFixtures = (lang: DraftLang): WorkbenchFixtures => ({
  bots: [],
  api: {
    '/api/session': new Response(
      JSON.stringify({ ok: false, error: 'remote_access_credentials_corrupt' }),
      { status: 503, headers: { 'content-type': 'application/json' } },
    ),
  },
  copy: shipped(lang),
});

const blockedFrames = LANGS.flatMap((lang): FrameSpec[] => [
  {
    name: `blocked-damaged${suffix(lang)}`,
    title: titled(lang, '远程浏览器 · 绑定信息损坏（503 remote_access_credentials_corrupt）：页面直接说明原因，不显示原始错误码'),
    width: 1440, height: 800, status: 'shipped', themes: themes(lang),
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_credentials_corrupt" />,
  },
  {
    name: `blocked-damaged-phone${suffix(lang)}`,
    title: titled(lang, '手机上打开自己的地址 · 绑定信息损坏'),
    width: 390, height: 844, status: 'shipped', themes: themes(lang),
    fixtures: blockedFixtures(lang),
    render: () => <AccessBlocked code="remote_access_credentials_corrupt" />,
  },
]);

const designFrames = frames([...deviceFrames, ...connectionFrames, ...blockedFrames]);

export default designFrames;
