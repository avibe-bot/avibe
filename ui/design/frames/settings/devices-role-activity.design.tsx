// Item 4: Settings › Devices own-device Activity for a read-only Viewer and a Member (desktop and phone, Chinese).
// Non-owners may read their own devices' activity (`GET /api/devices/activity`) and open the full
// activity list (`/settings/remote-access/activity`) directly without being redirected away.
import { DevicesPageView, type DevicesPageViewProps } from '@/components/devices/DevicesPageView';
import type { Device, DeviceActivity, Reach } from '@/components/devices/types';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  type InstanceCapabilities,
} from '@/lib/sessionInfo';

import { DESIGN_NOW } from '../../shell/clock';
import { frames, type FrameSpec } from '../../frame';
import { settingsFixtures, settingsPage } from './fixtures';

const ago = (minutes: number) => new Date(DESIGN_NOW - minutes * 60_000).toISOString();
const DAY = 24 * 60;

const VIEWER_CAPS: InstanceCapabilities = {
  ...DENIED_INSTANCE_CAPABILITIES,
  can_read_instance: true,
  can_use_show_pages: true,
};

const MEMBER_CAPS: InstanceCapabilities = {
  ...OWNER_INSTANCE_CAPABILITIES,
  is_instance_owner: false,
  can_manage_access_members: false,
  can_use_model_hub_reset_cards: false,
};

const viewerAccount = 'lin@example.test';
const memberAccount = 'sara@example.test';
const host = 'team-app.avibe.bot';

const viewerDevices: Device[] = [
  {
    id: 'lin-browser',
    group: 'mine',
    kind: 'browser',
    name: 'Chrome · macOS',
    account: viewerAccount,
    client: { kind: 'browser' },
    self: true,
    online: { path: 'tunnel', ms: 96 },
    signedInAt: ago(180),
    functions: [{ kind: 'notifications', on: true, canChange: true }],
  },
  {
    id: 'lin-iphone',
    group: 'mine',
    kind: 'iphone',
    name: 'Lin 的 iPhone',
    account: viewerAccount,
    client: { kind: 'app', version: '3.2.12', platform: 'iOS 26.1' },
    lastActiveAt: ago(95),
    signedInAt: ago(3 * DAY),
    functions: [{ kind: 'notifications', on: true, canChange: true }],
  },
];

const memberDevices: Device[] = [
  {
    id: 'sara-browser',
    group: 'mine',
    kind: 'browser',
    name: 'Chrome · macOS',
    account: memberAccount,
    client: { kind: 'browser' },
    self: true,
    online: { path: 'tunnel', ms: 112 },
    signedInAt: ago(240),
    functions: [{ kind: 'notifications', on: true, canChange: true }],
  },
  {
    id: 'sara-iphone',
    group: 'mine',
    kind: 'iphone',
    name: 'Sara 的 iPhone',
    account: memberAccount,
    client: { kind: 'app', version: '3.2.12', platform: 'iOS 26.1' },
    lastActiveAt: ago(45),
    signedInAt: ago(5 * DAY),
    functions: [
      { kind: 'notifications', on: true, canChange: true },
      { kind: 'schedule', on: true, canChange: true },
    ],
  },
];

const ownViewerActivity: DeviceActivity[] = [
  { id: 'v1', deviceId: 'lin-browser', at: ago(180), device: 'Chrome · macOS', event: { kind: 'signedIn' } },
  { id: 'v2', deviceId: 'lin-iphone', at: ago(3 * DAY), device: 'Lin 的 iPhone', event: { kind: 'signedIn' } },
  { id: 'v3', at: ago(6 * DAY), device: 'Safari · iPad', event: { kind: 'signedOut', actor: 'Chrome · macOS' } },
];

const ownMemberActivity: DeviceActivity[] = [
  { id: 'm1', deviceId: 'sara-browser', at: ago(240), device: 'Chrome · macOS', event: { kind: 'signedIn' } },
  { id: 'm2', deviceId: 'sara-iphone', at: ago(510), device: 'Sara 的 iPhone', event: { kind: 'alarmCreated', label: '09:30 例会', confirmed: true } },
  { id: 'm3', deviceId: 'sara-iphone', at: ago(5 * DAY), device: 'Sara 的 iPhone', event: { kind: 'signedIn' } },
  { id: 'm4', at: ago(9 * DAY), device: 'Chrome · Windows', event: { kind: 'signedOut', actor: 'Chrome · macOS' } },
];

const memberReach: Reach = { state: 'on', host, tunnel: 'up', ms: 112, direct: false };
const viewerReach: Reach = { state: 'unknown' };

const deviceFrame = (
  name: string,
  title: string,
  size: { width: number; height: number },
  routePath: 'remote-access' | 'remote-access/activity',
  role: 'viewer' | 'member',
  props: DevicesPageViewProps,
): FrameSpec => ({
  name,
  title,
  ...size,
  status: 'shipped',
  themes: ['light'],
  route: `/settings/${routePath}`,
  fixtures: settingsFixtures(
    {
      '/api/session': {
        remote: true,
        authenticated: true,
        email: role === 'viewer' ? viewerAccount : memberAccount,
        instance_kind: 'organization',
        instance_role: role,
        capabilities: role === 'viewer' ? VIEWER_CAPS : MEMBER_CAPS,
        authorization_state: 'current',
      },
    },
    {
      instanceKind: 'organization',
      instanceRole: role,
      capabilities: role === 'viewer' ? VIEWER_CAPS : MEMBER_CAPS,
    },
  ),
  render: settingsPage(routePath, <DevicesPageView {...props} />),
});

const designFrames = frames([
  deviceFrame(
    'viewer-desktop',
    '查看者 · 桌面 · 设备页与本人设备最近活动',
    { width: 1440, height: 900 },
    'remote-access',
    'viewer',
    {
      reach: viewerReach,
      devices: viewerDevices,
      activity: ownViewerActivity,
      viewer: 'member',
      operate: false,
      viewerAccount,
      bulk: 'other_sessions',
    },
  ),
  deviceFrame(
    'viewer-phone',
    '查看者 · 手机 · 设备页与本人设备最近活动',
    { width: 390, height: 844 },
    'remote-access',
    'viewer',
    {
      reach: viewerReach,
      devices: viewerDevices,
      activity: ownViewerActivity,
      viewer: 'member',
      operate: false,
      viewerAccount,
      bulk: 'other_sessions',
    },
  ),
  deviceFrame(
    'viewer-activity-desktop',
    '查看者 · 桌面 · 本人设备全部活动直链页',
    { width: 1440, height: 760 },
    'remote-access/activity',
    'viewer',
    {
      reach: viewerReach,
      devices: viewerDevices,
      activity: ownViewerActivity,
      viewer: 'member',
      operate: false,
      viewerAccount,
      view: 'activity',
    },
  ),
  deviceFrame(
    'viewer-activity-phone',
    '查看者 · 手机 · 本人设备全部活动直链页',
    { width: 390, height: 844 },
    'remote-access/activity',
    'viewer',
    {
      reach: viewerReach,
      devices: viewerDevices,
      activity: ownViewerActivity,
      viewer: 'member',
      operate: false,
      viewerAccount,
      view: 'activity',
    },
  ),
  deviceFrame(
    'member-desktop',
    '管理者 · 桌面 · 设备页与本人设备最近活动',
    { width: 1440, height: 960 },
    'remote-access',
    'member',
    {
      reach: memberReach,
      devices: memberDevices,
      activity: ownMemberActivity,
      viewer: 'member',
      operate: true,
      viewerAccount: memberAccount,
      bulk: 'other_sessions',
    },
  ),
  deviceFrame(
    'member-phone',
    '管理者 · 手机 · 设备页与本人设备最近活动',
    { width: 390, height: 960 },
    'remote-access',
    'member',
    {
      reach: memberReach,
      devices: memberDevices,
      activity: ownMemberActivity,
      viewer: 'member',
      operate: true,
      viewerAccount: memberAccount,
      bulk: 'other_sessions',
    },
  ),
]);

export default designFrames;
