// Settings › Devices with a browser connected through the Avibe extension (#4862, second round). The
// page is the shipped DevicesPageView; only the data is proposed: the browser is one row per instance
// link, named after the browser and computer, online while the extension holds its connection.
// What the shipped detail cannot say yet (the "Browser tabs" capability with Take back, the "use
// without asking" switch, and Remove scoped to one instance) is drawn inside the shipped detail: the
// two rows through `proposal.detailFunctions`, Remove as proposed copy for the detail's way out. The
// "Browser" option of 「添加设备」 is drawn inside the shipped dialog through `proposal.addOption`.
import { DESIGN_NOW } from '../../shell/clock';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { frames, type FrameSpec } from '../../frame';
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { Device, DeviceActivity, Reach } from '@/components/devices/types';
import { settingsFixtures, settingsPage } from '../settings/fixtures';
import { AddBrowserBody, BrowserDetailFunctions, ComputerUseBrowserLink } from '../../kit/browser-extension';
import { workbenchFixtures } from '../workbench/fixtures';

const isEn = typeof window !== 'undefined' && new URLSearchParams(window.location.search).get('lang') === 'en';
const tx = (zh: string, en: string) => (isEn ? en : zh);
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const account = 'max@example.test';
const host = 'max-app.avibe.bot';

const macbook: Device = {
  id: 'host', group: 'mine', kind: 'host', name: tx('Max 的 Mac mini', 'Max’s Mac mini'), client: { kind: 'runtime', version: '3.2.8', platform: 'macOS' },
  functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: true }],
};
const iphone15: Device = {
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  online: { path: 'punched', family: 'ipv6', ms: 38 }, signedInAt: ago(10 * 24 * 60),
  functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'schedule', on: true, canChange: true }],
};
const extension: Device = {
  id: 'chrome-ext', group: 'mine', kind: 'browser', name: 'Chrome · MacBook Pro', account,
  client: { kind: 'browser', platform: tx('Avibe 扩展 v1.0.0', 'Avibe extension v1.0.0') },
  online: { path: 'tunnel', ms: 110 }, signedInAt: ago(2 * 24 * 60), functions: [],
};
const offline: Device = { ...extension, online: undefined, lastActiveAt: ago(3 * 60) };

const reach: Reach = { state: 'on', host, tunnel: 'up', ms: 120, direct: true };
const activity: DeviceActivity[] = [
  { id: 'a1', deviceId: 'chrome-ext', at: ago(2 * 24 * 60), device: 'Chrome · MacBook Pro', event: { kind: 'signedIn' } },
];

/** Proposed copy for the detail's way out: Remove disconnects this browser from this instance only. */
const removeCopy = (inUse: boolean): Record<string, { zh: string; en: string }> => {
  const note = {
    zh: `只断开这个浏览器和 Max 的连接${inUse ? '，正在进行的交出随即收回' : ''}。它和 CoinSummer 等其他实例的连接不受影响；要全部断开，在扩展里退出账号。`,
    en: `Disconnects this browser from Max only${inUse ? ' and takes back the hand-over in progress' : ''}. Its links to CoinSummer and other instances stay; to drop them all, sign out in the extension.`,
  };
  return { 'devices.detail.signOut': { zh: '移除', en: 'Remove' }, 'devices.detail.signOutPlain': note, 'devices.detail.signOutOwn': note };
};

const frame = (name: string, title: string, height: number, props: DevicesPageViewProps, copy?: Record<string, { zh: string; en: string }>): FrameSpec => ({
  name,
  title,
  width: 1440,
  height,
  status: 'proposed',
  route: '/settings/remote-access',
  fixtures: settingsFixtures({}, copy ? { copy } : {}),
  render: settingsPage('remote-access', <DevicesPageView {...props} />),
});

const iphone = (name: string, title: string, confirm: boolean): FrameSpec => ({
  name,
  title,
  ...IPHONE_17_PRO,
  height: confirm ? 1080 : 900,
  status: 'proposed',
  route: '/settings/remote-access',
  fixtures: settingsFixtures({}, { nativeShell: IOS_APP_CAPABILITIES, copy: removeCopy(false) }),
  render: settingsPage('remote-access', <DevicesPageView reach={reach} viewerAccount={account} devices={[macbook, { ...iphone15, self: true }, extension]} activity={activity}
    detail="chrome-ext" proposal={{ detailFunctions: <BrowserDetailFunctions inUse={false} confirm={confirm} /> }} />),
});

const designFrames = frames([
  frame('list', '设置 › 设备 · 浏览器一行：在线、扩展版本', 900, { reach, devices: [{ ...macbook, self: true }, iphone15, extension], activity }),
  frame('list-offline', '设置 › 设备 · 浏览器不在线：显示最后一次在线', 900, { reach, devices: [{ ...macbook, self: true }, iphone15, offline], activity }),
  frame('detail', '设置 › 设备 · 浏览器详情（已上线的详情页，只换数据）', 900, { reach, devices: [{ ...macbook, self: true }, iphone15, extension], activity, detail: 'chrome-ext' }),
  frame('detail-additions', '设置 › 设备 · 浏览器详情要补的（画在已上线的详情里）：「浏览器标签页」正在使用、可收回；「免确认使用这个浏览器」开着（和插件里是同一个）；「移除」只断开这个实例', 900,
    { reach, devices: [{ ...macbook, self: true }, iphone15, extension], activity, detail: 'chrome-ext', proposal: { detailFunctions: <BrowserDetailFunctions direct /> } },
    removeCopy(true)),
  frame('detail-additions-off', '设置 › 设备 · 同上，没在用、免确认关着', 900,
    { reach, devices: [{ ...macbook, self: true }, iphone15, extension], activity, detail: 'chrome-ext', proposal: { detailFunctions: <BrowserDetailFunctions inUse={false} /> } },
    removeCopy(false)),
  frame('add-browser', '设置 › 设备 ›「添加设备」多一项「浏览器」（画在已上线的对话框里；次入口，主入口是会话里的卡片）：去 Chrome 应用商店安装，登录，勾选这个实例连接', 900,
    { reach, devices: [{ ...macbook, self: true }, iphone15, extension], activity, add: 'iphone', proposal: { addOption: { id: 'browser', label: tx('浏览器', 'Browser'), body: <AddBrowserBody /> } } }),
  // The iPhone App shows the same Settings › Devices detail as a bottom sheet; the switch can be turned on
  // there too, after the same risk explanation (owner, 2026-12-11 17:15).
  iphone('iphone-detail', 'iPhone App · 设置 › 设备 › 浏览器详情：同一个「免确认使用这个浏览器」开关，关着', false),
  iphone('iphone-detail-confirm', 'iPhone App · 同上，打开前先看同一份风险说明', true),
  {
    name: 'computer-use-link',
    title: '设置 › 电脑操作 · 页面底部加一行（Chrome 和实例在同一台 Mac 上时）：只是跳到浏览器详情，开关不在这里',
    width: 808,
    height: 170,
    status: 'proposed',
    fixtures: workbenchFixtures(),
    render: () => (
      <div className="flex flex-col gap-3 p-6">
        <ComputerUseBrowserLink direct />
        <ComputerUseBrowserLink direct={false} />
      </div>
    ),
  },
]);

export default designFrames;
