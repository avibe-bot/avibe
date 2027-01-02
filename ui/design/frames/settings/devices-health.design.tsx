// Settings · Devices once every person of an Avibe may connect his own iPhone's Apple Health (owner,
// 2027-01-02). The row of a person's iPhone says that Health is connected and when it last came, for
// the owner on other people's iPhones too. No value, no count, and nothing to press on somebody else's.
// Both languages: `npm run design:shot -- settings/devices-health --lang en`.
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { Device } from '@/components/devices/types';
import { OWNER_INSTANCE_CAPABILITIES, type InstanceCapabilities } from '@/lib/sessionInfo';

import { frames } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { IOS_APP_CAPABILITIES, IPHONE_17_PRO } from '../../shell/fixtures';
import { settingsFixtures, settingsPage } from './fixtures';

const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;
/** One number on the whole page. */
const VERSION = '3.3.2';
// The same people as on mobile-app/members-health: the Avibe "Zhou Family" is Zhou Min's, and Max is a member of it.
const account = 'zhou.min@example.com';

const mac: Device = {
  id: 'host', group: 'mine', kind: 'host', name: 'MacBook Pro', client: { kind: 'runtime', version: VERSION, platform: 'macOS' },
  functions: [{ kind: 'notifications', on: true, canChange: true }],
};
const his: Device = {
  id: 'iphone', group: 'mine', kind: 'iphone', name: 'iPhone 17 Pro', account, self: true,
  client: { kind: 'app', version: VERSION, platform: 'iOS 26.1' }, signedInAt: ago(40 * DAY),
  functions: [
    { kind: 'notifications', on: true, canChange: true },
    { kind: 'health', on: true, canChange: true, data: ['steps', 'sleep', 'heart_rate'], syncedAt: ago(22) },
    { kind: 'schedule', on: true, canChange: true },
  ],
};
/** He connected once, hardly opens the App, and never allowed notifications. */
const max: Device = {
  id: 'max', group: 'others', kind: 'iphone', name: 'iPhone 13', account: 'max@example.com', person: 'max@example.com',
  client: { kind: 'app', version: VERSION, platform: 'iOS 26.1' }, signedInAt: ago(12 * DAY), lastActiveAt: ago(9 * DAY),
  functions: [
    { kind: 'notifications', on: false, canChange: false },
    { kind: 'health', on: true, canChange: false, data: ['steps', 'sleep', 'heart_rate'], syncedAt: ago(73) },
  ],
};
/** Nothing has come for days: the date simply grows old. */
const quiet: Device = {
  ...max, functions: max.functions.map((each) => (each.kind === 'health' ? { ...each, syncedAt: ago(6 * DAY + 95) } : each)),
};

/** What Max himself sees: only his own devices, his iPhone with the same line and, in its detail, his own two ways out. */
const maxsOwn: Device = {
  ...max, group: 'mine', person: undefined, self: true, lastActiveAt: undefined,
  functions: max.functions.map((each) => (each.kind === 'computerUse' ? each : { ...each, canChange: each.kind === 'health' || each.on })),
};

type Size = { width: number; height: number; safeArea?: { top: number; bottom: number } };
const MEMBER: InstanceCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: false, can_manage_access_members: false, can_use_model_hub_reset_cards: false,
};
const page = (name: string, title: string, size: Size, props: Partial<DevicesPageViewProps> & Pick<DevicesPageViewProps, 'devices'>, member = false) => ({
  name,
  title,
  ...size,
  status: 'approved' as const,
  themes: ['light' as const],
  route: '/settings/remote-access',
  fixtures: settingsFixtures(
    { '/api/version': { current: VERSION, latest: VERSION, has_update: false, error: null } },
    {
      ...(size.safeArea ? { nativeShell: IOS_APP_CAPABILITIES } : {}),
      ...(member ? { instanceRole: 'member' as const, capabilities: MEMBER } : {}),
    },
  ),
  render: settingsPage('remote-access', (
    <DevicesPageView
      reach={{ state: 'on', host: 'zhou-family-app.avibe.bot', tunnel: 'up', ms: 46, direct: !member, ...(member ? {} : { account }) }}
      viewerAccount={member ? 'max@example.com' : account}
      deviceClearAction="health"
      healthHistory
      {...(member ? { viewer: 'member' as const, operate: true } : {})}
      {...props}
    />
  )),
});

const designFrames = frames([
  page('owner-phone', '设备页 · 所有者：谁连了 Apple 健康、最后一次什么时候来的，写在那个人的 iPhone 那一行', IPHONE_17_PRO, { devices: [mac, his, max] }),
  page('owner-phone-quiet', '同上 · 好几天没有新的：日期自己变旧，不提醒', IPHONE_17_PRO, { devices: [mac, his, quiet] }),
  page('owner-desktop', '同上 · 桌面', { width: 1440, height: 900 }, { devices: [mac, his, max] }),
  page('owner-other-detail-phone', '设备详情 · 所有者点开别人的 iPhone：看得到连了，没有可按的', IPHONE_17_PRO, { devices: [mac, his, max], detail: 'max' }),
  page('member-phone', '设备页 · 成员：只有自己的 iPhone，同一行字', IPHONE_17_PRO, { devices: [maxsOwn] }, true),
  page('member-detail-phone', '设备详情 · 成员自己的 iPhone：停止同步的开关，和清空', IPHONE_17_PRO, { devices: [maxsOwn], detail: 'max' }, true),
  page('member-clear-phone', '清空之前问一句：只清自己的，iPhone 里的不动', IPHONE_17_PRO, { devices: [maxsOwn], detail: 'max', confirm: 'health-clear' }, true),
]);

export default designFrames;
