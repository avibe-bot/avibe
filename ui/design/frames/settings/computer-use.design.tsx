// Settings · Computer Use: let an Agent see and operate this Mac, with the macOS permissions it needs,
// or a Windows PC, with its Computer Use and full-desktop switches. The host comes from the server's `host_platform`.
import { SettingsComputerUsePage } from '@/components/settings/SettingsComputerUsePage';

import { frames } from '../../frame';
import { settingsFixtures, settingsPage } from './fixtures';

const page = settingsPage('computer-use', <SettingsComputerUsePage />);
const route = '/settings/computer-use';
const noFullDesktop = { supported: false, available: false, enabled: false, reason: null };
const status = (value: Record<string, unknown>) => settingsFixtures({
  '/api/desktop/computer-use/status': value,
  '/api/settings/computer-use/full-desktop': noFullDesktop,
  '/api/settings/computer-use/file-folders': { supported: true, folders: ['Downloads', 'Movies'] },
});
/** A Windows host seen from its own desktop app, whose shell turns Computer Use on (and off). */
const windowsShell = (value: Record<string, unknown>, actions: 'on' | 'on-off' = 'on-off') => settingsFixtures(
  {
    '/api/desktop/computer-use/status': { supported: true, host_platform: 'windows', ...value },
    '/api/settings/computer-use/full-desktop': noFullDesktop,
  },
  { desktopShell: true, desktopComputerUse: actions },
);

/** A Windows host with the Owner's full-desktop setting (`GET /api/settings/computer-use/full-desktop`),
 *  seen from its own desktop app (`shell`) or from a browser. */
const windowsDesktop = (
  value: Record<string, unknown>,
  setting: { available: boolean; enabled: boolean; reason?: string },
  shell: boolean,
) => settingsFixtures(
  {
    '/api/desktop/computer-use/status': { supported: true, host_platform: 'windows', ...value },
    '/api/settings/computer-use/full-desktop': { supported: true, reason: null, ...setting },
  },
  shell ? { desktopShell: true, desktopComputerUse: 'on-off' } : undefined,
);
const ready = { enabled: true, status: 'ready', reason: null };

const designFrames = frames([
  {
    name: 'file-folders',
    title: '设置 · 电脑操作 · 允许选择文件的文件夹',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: true, host_platform: 'macos', status: 'ready', reason: null }),
    render: page,
  },
  {
    name: 'ready',
    title: '设置 · 电脑操作 · 已就绪',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: true, status: 'ready', reason: null }),
    render: page,
  },
  {
    name: 'needs-permission',
    title: '设置 · 电脑操作 · 需要辅助功能权限',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: true, status: 'needs_permission', reason: 'accessibility' }),
    render: page,
  },
  {
    name: 'browser',
    title: '设置 · 电脑操作 · 在浏览器里打开',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: false }),
    render: page,
  },
  {
    name: 'windows-off',
    title: '设置 · 电脑操作 · Windows 预览 · 已关闭',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsShell({ enabled: false, status: 'off', reason: 'never_enabled' }),
    render: page,
  },
  {
    name: 'windows-on',
    title: '设置 · 电脑操作 · Windows 预览 · 已开启（就绪）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsShell({ enabled: true, status: 'ready', reason: null }),
    render: page,
  },
  {
    name: 'windows-turning-on',
    title: '设置 · 电脑操作 · Windows 预览 · 正在开启',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsShell({ enabled: false, status: 'off', reason: 'never_enabled' }),
    click: ['role=switch[name="{t:settings.computerUse.title}"]'],
    render: page,
  },
  {
    name: 'windows-tray-only',
    title: '设置 · 电脑操作 · Windows 预览 · 旧版桌面应用只能从托盘关闭',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsShell({ enabled: true, status: 'ready', reason: null }, 'on'),
    render: page,
  },
  {
    name: 'windows-unknown',
    title: '设置 · 电脑操作 · Windows 预览 · 无法读取开关状态',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsShell({ enabled: null, status: 'unavailable', reason: 'invalid_state_file' }),
    render: page,
  },
  {
    name: 'windows-browser',
    title: '设置 · 电脑操作 · Windows 预览 · 在浏览器里查看（会话已锁定）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: true, host_platform: 'windows', enabled: true, status: 'unavailable', reason: 'session_locked' }),
    render: page,
  },
  {
    name: 'windows-unsupported',
    title: '设置 · 电脑操作 · Windows 预览 · 桌面应用未运行',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: status({ supported: false, host_platform: 'windows', status: 'unavailable', reason: 'unsupported_host' }),
    render: page,
  },
  {
    name: 'phone',
    title: '设置 · 电脑操作 · 手机',
    width: 390,
    height: 844,
    status: 'shipped',
    route,
    fixtures: status({ supported: true, status: 'needs_permission', reason: 'accessibility' }),
    render: page,
  },
  {
    name: 'windows-desktop-control-off',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 关闭（默认）',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(ready, { available: true, enabled: false }, true),
    render: page,
  },
  {
    name: 'windows-desktop-control-on',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 已开启',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(ready, { available: true, enabled: true }, true),
    render: page,
  },
  {
    name: 'windows-desktop-control-cu-off',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 电脑操作未开启',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(
      { enabled: false, status: 'off', reason: 'never_enabled' },
      { available: false, enabled: false, reason: 'computer_use_off' },
      true,
    ),
    render: page,
  },
  {
    name: 'windows-desktop-control-remote-owner',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 所有者在浏览器里',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(ready, { available: true, enabled: false }, false),
    render: page,
  },
  {
    name: 'windows-desktop-control-unavailable',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 会话已锁定',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(
      { enabled: true, status: 'unavailable', reason: 'session_locked' },
      { available: false, enabled: false, reason: 'session_locked' },
      false,
    ),
    render: page,
  },
  {
    name: 'windows-desktop-control-unverified',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 无法验证电脑操作状态',
    width: 1440,
    height: 900,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(
      { enabled: null, status: 'unavailable', reason: 'invalid_state_file' },
      { available: false, enabled: false, reason: 'computer_use_state_unverified' },
      true,
    ),
    render: page,
  },
  {
    name: 'windows-desktop-control-phone',
    title: '设置 · 电脑操作 · Windows · 整个桌面 · 手机（整页）',
    width: 390,
    height: 980,
    status: 'shipped',
    route,
    fixtures: windowsDesktop(ready, { available: true, enabled: false }, false),
    render: page,
  },
]);

export default designFrames;
