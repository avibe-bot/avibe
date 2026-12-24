// Settings · Service: run control, the console server, the instance name, and the log file.
import { SettingsServicePage } from '@/components/settings/SettingsServicePage';
import { OWNER_INSTANCE_CAPABILITIES } from '@/lib/sessionInfo';
import { MIGRATING_SERVICE_READINESS } from '@/lib/useServiceReadiness';

import { frames } from '../../frame';
import { settingsConfig, settingsFixtures, settingsPage } from './fixtures';

const page = settingsPage('service', <SettingsServicePage />);
const route = '/settings/service';

// Bound to an account, with a network address as the console server's host.
const boundConfig = {
  ...settingsConfig,
  ui: { ...settingsConfig.ui, setup_host: '192.168.1.20' },
  remote_access: {
    ...settingsConfig.remote_access,
    vibe_cloud: { ...settingsConfig.remote_access.vibe_cloud, instance_id: 'inst_demo' },
  },
};
const browserLanConfig = {
  ...boundConfig,
  ui: { ...boundConfig.ui, browser_lan_enabled: false },
  capabilities: { ...boundConfig.capabilities, browser_lan: true },
};

const browserExtensionSetting = (setting: {
  enabled: boolean;
  activation: 'applied' | 'restart_required' | 'unknown';
  can_enable?: boolean;
  closure?: 'closed';
} | Response) => settingsFixtures({
  '/api/config': {
    ...boundConfig,
    capabilities: { ...boundConfig.capabilities, browser_channel_settings: true, browser_lan: false },
  },
  '/api/settings/browser-extension': setting instanceof Response ? setting : { can_enable: true, ...setting },
});
const browserLanSettings = settingsFixtures({
  '/api/config': {
    ...browserLanConfig,
    capabilities: { ...browserLanConfig.capabilities, browser_channel_settings: true },
  },
  '/api/settings/browser-extension': { enabled: true, activation: 'applied' },
});

const diskSpaceRefusal = {
  kind: 'insufficient_disk_space' as const,
  need_bytes: 2_100_000_001,
  path: '/Volumes/Data/Avibe/state',
  nothing_changed: true,
};

const designFrames = frames([
  {
    name: 'default',
    title: '设置 · 服务 · 运行中',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page,
  },
  {
    name: 'stopped',
    title: '设置 · 服务 · 已停止',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { status: { state: 'stopped' } }),
    render: page,
  },
  {
    name: 'database-migrating',
    title: '设置 · 服务 · 正在更新数据库',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { status: { state: 'starting' }, readiness: MIGRATING_SERVICE_READINESS }),
    render: page,
  },
  {
    name: 'database-migrating-phone',
    title: '设置 · 服务 · 正在更新数据库 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { status: { state: 'starting' }, readiness: MIGRATING_SERVICE_READINESS }),
    render: page,
  },
  {
    name: 'bound',
    title: '设置 · 服务 · 已绑定账号',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({ '/api/config': boundConfig }),
    render: page,
  },
  {
    name: 'browser-extension',
    title: 'Settings · Service · Browser extension access',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: false, activation: 'applied' }),
    render: page,
  },
  {
    name: 'browser-extension-phone',
    title: 'Settings · Service · Browser extension access · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: false, activation: 'applied' }),
    render: page,
  },
  {
    name: 'browser-extension-pending',
    title: 'Settings · Service · Browser extension change awaiting restart',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: true, activation: 'restart_required' }),
    render: page,
  },
  {
    name: 'browser-extension-pending-phone',
    title: 'Settings · Service · Browser extension change awaiting restart · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: true, activation: 'restart_required' }),
    render: page,
  },
  {
    name: 'browser-extension-closed',
    title: 'Settings · Service · Browser access closed',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: false, activation: 'applied', closure: 'closed' }),
    render: page,
  },
  {
    name: 'browser-extension-release-hidden',
    title: 'Settings · Service · First enable hidden until release readiness',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: false, activation: 'applied', can_enable: false }),
    render: page,
  },
  {
    name: 'browser-extension-closed-phone',
    title: 'Settings · Service · Browser access closed · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: false, activation: 'applied', closure: 'closed', can_enable: false }),
    render: page,
  },
  {
    name: 'browser-extension-unknown-phone',
    title: 'Settings · Service · Browser extension status unknown · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting({ enabled: true, activation: 'unknown' }),
    render: page,
  },
  {
    name: 'browser-extension-repair-phone',
    title: 'Settings · Service · Browser extension setting needs configuration repair · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserExtensionSetting(new Response(JSON.stringify({ ok: false, code: 'browser_channel_config_recovery_required' }), {
      status: 409,
      headers: { 'Content-Type': 'application/json' },
    })),
    render: page,
  },
  {
    name: 'browser-lan',
    title: 'Settings · Service · Browser LAN consent',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: browserLanSettings,
    render: page,
  },
  {
    name: 'browser-lan-phone',
    title: 'Settings · Service · Browser LAN consent · Phone',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: browserLanSettings,
    render: page,
  },
  {
    name: 'member',
    title: '设置 · 服务 · 不是所有者',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { capabilities: { ...OWNER_INSTANCE_CAPABILITIES, is_instance_owner: false } }),
    render: page,
  },
  {
    name: 'phone',
    title: '设置 · 服务 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: page,
  },
  {
    name: 'disk-space-refusal',
    title: '设置 · 服务 · 磁盘空间不足未启动',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { status: { state: 'stopped', startup_refusal: diskSpaceRefusal } }),
    render: page,
  },
  {
    name: 'disk-space-refusal-phone',
    title: '设置 · 服务 · 磁盘空间不足未启动 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: settingsFixtures({}, { status: { state: 'stopped', startup_refusal: diskSpaceRefusal } }),
    render: page,
  },
  {
    name: 'disk-space-refusal-unconfirmed',
    title: '设置 · 服务 · 磁盘空间不足未启动（崩溃恢复后）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(
      {},
      { status: { state: 'stopped', startup_refusal: { ...diskSpaceRefusal, nothing_changed: false } } },
    ),
    render: page,
  },
]);

export default designFrames;
