// Shipped (owner approved 2026-12-14: desktop variant C, phone flat band): Settings · Devices,
// the top card says which route THIS device is on, how fast it is, and how that compares with the
// Cloudflare tunnel via the shipped DevicesPageView + ThisDeviceRouteBand. Synthetic data.
import type { ReactNode } from 'react';

import { DevicesPageView } from '@/components/devices/DevicesPageView';
import type { Device, DeviceActivity, Reach, ThisDeviceMeasure, ThisDeviceRoute } from '@/components/devices/types';
import type { DirectMeasurement, MeasureLeg } from '@/lib/nativeDirectMeasure';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/remote-access';
const account = 'max@example.test';
const host = 'max-app.avibe.bot';
const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;

const macbook: Device = {
  id: 'host', group: 'mine', kind: 'host', name: 'Max 的 MacBook Pro', client: { kind: 'runtime', version: '3.2.8', platform: 'macOS' },
  functions: [{ kind: 'computerUse', status: 'ready' }, { kind: 'notifications', on: true, canChange: true }],
};
const iphone = (online: Device['online']): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account, client: { kind: 'app', version: '3.2.8', platform: 'iOS 26.1' },
  online, signedInAt: ago(10 * DAY), functions: [{ kind: 'notifications', on: true, canChange: true }, { kind: 'schedule', on: true, canChange: true }],
});
const mini = (online: Device['online']): Device => ({
  id: 'mini', group: 'mine', kind: 'desktop', name: 'Mac mini（办公室）', account, client: { kind: 'desktop', version: '3.2.9-rc.1', platform: 'macOS 26.1' },
  online, signedInAt: ago(379), functions: [],
});
const safari: Device = {
  id: 'safari', group: 'mine', kind: 'browser', name: 'Safari · iPad', account, client: { kind: 'homeScreen' },
  lastActiveAt: ago(1125), signedInAt: ago(30 * DAY), functions: [{ kind: 'notifications', on: true, canChange: true }],
};
const activity: DeviceActivity[] = [
  { id: 'a1', deviceId: 'mini', at: ago(379), device: 'Mac mini（办公室）', event: { kind: 'signedIn' } },
  { id: 'a3', deviceId: 'iphone', at: ago(1040), device: 'iPhone 15 Pro', event: { kind: 'alarmCreated', label: '06:30 起床', confirmed: true } },
];

const reach: Extract<Reach, { state: 'on' }> = { state: 'on', host, account, tunnel: 'up', ms: 258, direct: true };

const tunnelLeg: MeasureLeg = {
  kind: 'tunnel', scope: null, relayRegion: null, ok: 5, medianMs: 214, maxMs: 268, error: null,
};
const measured = (current: MeasureLeg | null): ThisDeviceMeasure => ({
  available: true,
  result: { measuredAt: DESIGN_NOW - 2 * 60_000, samples: 5, current, tunnel: tunnelLeg } satisfies DirectMeasurement,
});

type State = {
  name: string;
  title: string;
  thisDeviceRoute?: ThisDeviceRoute;
  thisDeviceMeasure?: ThisDeviceMeasure;
};

const STATES: State[] = [
  {
    name: 'lan',
    title: '局域网直连 · 已测速：本设备与 Cloudflare 隧道并排比较',
    thisDeviceRoute: { using: { kind: 'lan', family: 'ipv4', rttMs: 6 } },
    thisDeviceMeasure: measured({ kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null }),
  },
  {
    name: 'lan-unmeasured',
    title: '局域网直连 · 打开页面时自动测速，结果出来前：App 报的往返时间，隧道一栏显示「正在测速…」',
    thisDeviceRoute: { using: { kind: 'lan', family: 'ipv4', rttMs: 6 } },
    thisDeviceMeasure: { available: true, running: true },
  },
  {
    name: 'punched',
    title: '打洞直连 · IPv6 · 已测速',
    thisDeviceRoute: { using: { kind: 'punched', family: 'ipv6', rttMs: 38 } },
    thisDeviceMeasure: measured({ kind: 'ipv6', scope: 'global', relayRegion: null, ok: 5, medianMs: 41, maxMs: 57, error: null }),
  },
  {
    name: 'relay',
    title: '中继 · 已测速',
    thisDeviceRoute: { using: { kind: 'relay', rttMs: 85 } },
    thisDeviceMeasure: measured({ kind: 'relay', scope: null, relayRegion: 'hkg1', ok: 5, medianMs: 92, maxMs: 131, error: null }),
  },
  {
    name: 'tunnel',
    title: '只走 Cloudflare 隧道 · 已测速：一行，不和自己比',
    thisDeviceRoute: { using: { kind: 'tunnel', relayUp: false } },
    thisDeviceMeasure: measured(null),
  },
  {
    name: 'app-direct-page-tunnel',
    title: 'App 已直连，本页的请求仍走 Cloudflare 隧道：照实说',
    thisDeviceRoute: {
      using: { kind: 'tunnel', relayUp: false },
      appDirect: { kind: 'lan', family: 'ipv4', rttMs: 6 },
    },
    thisDeviceMeasure: measured(null),
  },
  {
    name: 'failed',
    title: '一条线路没能测：失败线路显示「没能测」与空条，另一条保留数字和自己的进度条',
    thisDeviceRoute: { using: { kind: 'lan', family: 'ipv4', rttMs: 6 } },
    thisDeviceMeasure: {
      available: true,
      result: {
        measuredAt: DESIGN_NOW - 2 * 60_000,
        samples: 5,
        current: { kind: 'ipv4', scope: 'local', relayRegion: null, ok: 5, medianMs: 7, maxMs: 12, error: null },
        tunnel: { kind: 'tunnel', scope: null, relayRegion: null, ok: 0, medianMs: null, maxMs: null, error: 'timeout' },
      } satisfies DirectMeasurement,
    },
  },
  {
    name: 'browser',
    title: '普通浏览器（没有 App）：没有本设备线路，卡片保持现在的样子',
  },
];

const page = (state: State, self: 'iphone' | 'mini'): (() => ReactNode) => {
  const browser = state.name === 'browser';
  const devices: Device[] = [
    macbook,
    { ...iphone({ path: 'punched', family: 'ipv6', ms: 38 }), self: self === 'iphone' && !browser },
    { ...mini({ path: 'tunnel', ms: 120 }), self: self === 'mini' && !browser },
    safari,
  ];
  if (browser) {
    devices.push({
      id: 'chrome', group: 'mine', kind: 'browser', name: 'Chrome · macOS', account,
      client: { kind: 'browser' }, online: { path: 'tunnel', ms: 120 }, self: true, functions: [],
    });
  }
  return settingsPage(
    'remote-access',
    <DevicesPageView
      reach={reach}
      thisDeviceRoute={state.thisDeviceRoute}
      thisDeviceMeasure={state.thisDeviceMeasure}
      viewerAccount={account}
      devices={devices}
      activity={activity}
      bulk="other_sessions"
    />,
  );
};

const phone = { ...IPHONE_17_PRO, height: 1040 };
const BUILT_COMPARE_STATES = new Set(['lan', 'tunnel', 'app-direct-page-tunnel', 'browser']);
const DESKTOP_STATES = ['lan', 'lan-unmeasured', 'tunnel', 'app-direct-page-tunnel'];

const designFrames: FrameSpec[] = frames([
  ...STATES.map((state): FrameSpec => ({
    themes: BUILT_COMPARE_STATES.has(state.name) ? ['light', 'dark'] : ['light'],
    name: `phone-${state.name}`,
    title: `手机 · 设备 · ${state.title}`,
    ...phone,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, state.name === 'browser' ? {} : { nativeShell: IOS_APP_CAPABILITIES }),
    render: page(state, 'iphone'),
  })),
  ...STATES.filter((s) => DESKTOP_STATES.includes(s.name)).map((state): FrameSpec => ({
    name: `desktop-${state.name}`,
    title: `桌面 · 设备 · 每条线路一行，和「我的设备」同一网格 · ${state.title}`,
    width: 1440,
    height: 900,
    themes: state.name === 'lan' ? ['light', 'dark'] : ['light'],
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page(state, 'mini'),
  })),
  {
    name: 'desktop-browser',
    title: '桌面 · 设备 · 普通浏览器（没有 App）：卡片保持现在的样子',
    width: 1440,
    height: 900,
    themes: ['light'],
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page(STATES.find((s) => s.name === 'browser')!, 'mini'),
  },
]);

export default designFrames;
