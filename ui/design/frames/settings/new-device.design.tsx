// A device never seen before: the page the link in the mail about it opens, and 「新设备需要我确认」 (the switch, the card
// that asks, the page of the device that waits). Every name and address is made up; 203.0.113.0/24 is a range kept for examples.
import { DevicesPageView } from '@/components/devices/DevicesPageView';
import { KnockCard, KnockPlace, StrikePage, WaitingPage, type KnockAnswer, type NewDevice, type StrikeState, type WaitState } from '@/components/devices/NewDevice';
import type { Device, GuardState } from '@/components/devices/types';

import { frames, type FrameSpec } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { settingsFixtures, settingsPage } from './fixtures';

const device: NewDevice = {
  name: 'Safari · iPhone', kind: 'browser', account: 'max@example.test',
  record: { at: new Date(DESIGN_NOW).toISOString(), country: 'CN', ip: '203.0.113.24', seen: 'tunnel' },
};
const page = (name: string, title: string, state: StrikeState, size = { width: 390, height: 844 }): FrameSpec => ({
  name, title, ...size, status: 'shipped',
  render: () => <StrikePage device={device} host="max-app.avibe.bot" state={state} />,
});

const PHONE = { width: 390, height: 844 };
const DESKTOP = { width: 1280, height: 800 };
const until = new Date(DESIGN_NOW + 86_400_000).toISOString();
const waits = (name: string, title: string, state: WaitState, more: { known?: boolean; invited?: boolean; offline?: boolean; failed?: boolean } = {}, size = PHONE): FrameSpec => ({
  name, title, ...size, status: 'shipped',
  render: () => <WaitingPage device={state === 'full' ? null : device} state={state} until={until} {...more} />,
});
const card = (name: string, title: string, more: { other?: boolean; answer?: KnockAnswer; more?: number } = {}): FrameSpec => ({
  name, title, width: 420, height: 300, status: 'shipped',
  render: () => <KnockPlace><KnockCard device={more.other ? { ...device, account: 'sara@example.test' } : device} {...more} /></KnockPlace>,
});

const listed = (extra: Partial<Device>): Device => ({
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 15 Pro', account: device.account, client: { kind: 'app', version: '3.3.1', platform: 'iOS 26.1' }, functions: [], ...extra,
});
const mine: Device[] = [
  listed({ id: 'host', kind: 'host', name: 'Max 的 MacBook Pro', account: undefined, client: { kind: 'runtime', version: '3.3.1', platform: 'macOS' } }),
  listed({ self: true, record: { at: device.record.at, country: 'CN', ip: '203.0.113.9', seen: 'direct', yes: { by: 'guardOn' } } }),
];
const knocking = listed({ id: 'new', kind: 'browser', name: device.name, client: { kind: 'browser' }, record: device.record, waiting: { until } });
const devicesPage = (name: string, title: string, guard: GuardState, devices: Device[], detail?: string): FrameSpec => ({
  name, title, width: 1280, height: 900, status: 'shipped', route: '/settings/remote-access', fixtures: settingsFixtures(),
  render: settingsPage('remote-access',
    <DevicesPageView
      reach={{ state: 'on', host: 'max-app.avibe.bot', account: device.account, tunnel: 'up', ms: 120 }}
      viewerAccount={device.account} bulk="other_sessions" devices={devices} guard={guard} guardOn={guard.on} detail={detail}
    />,
  ),
});

const designFrames = frames([
  page('link-phone', '手机 · 邮件里的按钮打开的一页：打开它什么都不会发生', 'ask'),
  page('link-done-phone', '手机 · 点了「让它退出」', 'done'),
  page('link-used-phone', '手机 · 这个链接用过了', 'used'),
  page('link-expired-phone', '手机 · 过了 7 天', 'expired'),
  page('link-gone-phone', '手机 · 这台设备已经不在了', 'gone'),
  page('link-desktop', '桌面 · 同一页', 'ask', DESKTOP),
  devicesPage('switch-off', '「设备」页 · 开关默认关着', { on: false }, mine),
  devicesPage('switch-desktop-first', '「设备」页 · 名单里有一台旧版桌面应用', { on: false }, [...mine, listed({ id: 'mini', kind: 'desktop', name: 'Mac mini（办公室）', client: { kind: 'desktop', version: '3.3.0', platform: 'macOS 26.1' } })]),
  devicesPage('switch-just-on', '「设备」页 · 刚打开：现在登录着的都算已确认，请他看一眼', { on: true, justOn: { known: 2 } }, mine),
  devicesPage('waiting-row', '「设备」页 · 一台新设备在等', { on: true }, [knocking, ...mine]),
  devicesPage('waiting-detail', '「设备」页 · 点开等着的那一台：两个回答都在这里', { on: true }, [knocking, ...mine], 'new'),
  devicesPage('confirmed-detail', '「设备」页 · 开关开着时，退出一台的那句话', { on: true }, mine, 'iphone'),
  card('card', '卡片 · 他自己的账号'),
  card('card-other', '卡片 · 别人的账号，由主人回答', { other: true, more: 1 }),
  card('card-yes', '卡片 · 点了「是我」', { answer: 'yes' }),
  card('card-no-other', '卡片 · 别人的账号，点了「不允许」', { other: true, answer: 'no' }),
  card('card-no', '卡片 · 点了「不是我」', { answer: 'no' }),
  waits('wait-phone', '手机 · 新设备登录后停在这一页', 'waiting'),
  waits('wait-in-phone', '手机 · 刚被确认，正在打开', 'in'),
  waits('wait-alone-phone', '手机 · 还没有别的设备能确认', 'waiting', { known: false }),
  waits('wait-offline-phone', '手机 · 断网了', 'waiting', { offline: true }),
  waits('wait-invited-phone', '手机 · 别人的账号，第一台设备：由所有者允许', 'waiting', { known: false, invited: true }),
  waits('wait-full-phone', '手机 · 等着的已经太多', 'full'),
  waits('wait-refused-phone', '手机 · 被拒绝了', 'refused'),
  waits('wait-expired-phone', '手机 · 过了 24 小时没人确认', 'expired'),
  waits('wait-desktop', '桌面 · 同一页', 'waiting', {}, DESKTOP),
]);

export default designFrames;
