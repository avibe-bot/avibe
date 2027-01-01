// One update panel, one set of states. Each desktop frame shows the same computer's
// update from the three places it is read: the desktop app's account footer (its own
// updater), the local Web UI and the remote Web UI through avibe.bot (both read the
// host's Runtime relay, `/api/version`). Each phone frame shows the remote Web UI, as
// a phone reaches the host. The panel is the shipped `UpdatePanel`; each column's
// model comes from that surface's own source through the shipped mapping.
import en from '@/i18n/en.json';
import zh from '@/i18n/zh.json';
import type { DesktopRemoteUpdateRequest, UpgradeResult, VersionInfo } from '@/context/ApiContext';
import type { DesktopUpdateState } from '@/lib/desktopShell';
// Copied from tests/fixtures/windows_pip_self_update.json on backend PR #4894.
import windowsPipFixture from '@/components/update/__fixtures__/windows_pip_self_update.json';

import { frames, type FrameSpec } from '../../frame';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { copyFor } from '../desktop/instances-fixtures';
import {
  AutoUpdatePausedFrame,
  DatabaseMigratingFrame,
  Phone,
  PythonVersionRequiredFrame,
  RestartBlockedFrame,
  SELF_UPDATE_BLOCK_COPY_KEY,
  SelfUpdateBlockedFrame,
  Surfaces,
  TrustedView,
  type SurfaceState,
} from './surfaces';

// The design clock reads 2026-11-01 08:00Z, so this check was eight minutes ago.
const CHECKED_AT = '2026-11-01T07:52:00Z';
const OFFERED = '3.2.7-rc.1';

const native = (state: Partial<DesktopUpdateState>): DesktopUpdateState => ({
  phase: 'current', latest: null, channel: 'test', prereleases: true, skippedVersion: null,
  interactive: true, remoteRequest: null, checkedAt: CHECKED_AT, autoUpdate: false,
  hostActions: ['check', 'prereleases', 'auto_update'], ...state,
});

const receipt = (phase: DesktopRemoteUpdateRequest['phase'], extra: Partial<DesktopRemoteUpdateRequest> = {}): DesktopRemoteUpdateRequest => ({
  request_id: 'request-1', target: OFFERED, phase, progress: null, error_code: null,
  updated_at: CHECKED_AT, ...extra,
});

const relay = (info: Partial<VersionInfo>): VersionInfo => ({
  current: '3.2.6', latest: null, has_update: false, error: null, managed_by: 'desktop',
  phase: 'current', desktop_version: '3.2.6', prereleases: true, auto_update: false, checked_at: CHECKED_AT,
  host_actions: ['check', 'prereleases', 'auto_update', 'install'], control_request: null,
  remote_install_allowed: false, remote_request: null, build: { kind: 'package' }, ...info,
});

type State = SurfaceState & { name: string; title: string };

const states: State[] = [
  {
    name: 'checking', title: '检查中',
    desktop: native({ phase: 'checking' }),
    web: relay({
      phase: 'checking',
      control_request: { request_id: 'check-1', action: 'check', enabled: null, phase: 'checking', error_code: null, updated_at: CHECKED_AT },
    }),
  },
  {
    name: 'current', title: '已是最新（自动更新开启）',
    desktop: native({ phase: 'current', autoUpdate: true }),
    web: relay({ phase: 'current', auto_update: true }),
  },
  {
    name: 'available', title: '有新版本（预览版开启）',
    desktop: native({ phase: 'available', latest: OFFERED }),
    web: relay({ phase: 'available', latest: OFFERED, has_update: true }),
  },
  {
    name: 'downloading', title: '下载中 42%',
    desktop: native({
      phase: 'downloading', latest: OFFERED,
      remoteRequest: { requestId: 'request-1', target: OFFERED, phase: 'downloading', progress: 42, errorCode: null, updatedAt: CHECKED_AT },
    }),
    web: relay({ phase: 'available', latest: OFFERED, has_update: true, remote_request: receipt('downloading', { progress: 42 }) }),
  },
  {
    name: 'installing', title: '安装中',
    desktop: native({ phase: 'installing', latest: OFFERED }),
    web: relay({ phase: 'available', latest: OFFERED, has_update: true, remote_request: receipt('installing') }),
  },
  {
    name: 'restarting', title: '安装完成，重新启动',
    desktop: native({ phase: 'installed', latest: OFFERED }),
    web: relay({ phase: 'available', latest: OFFERED, has_update: true, remote_request: receipt('restarting') }),
  },
  {
    name: 'updated', title: '已更新',
    desktop: native({ phase: 'current' }),
    desktopVersion: OFFERED,
    web: relay({ current: '3.2.7rc1', desktop_version: OFFERED, phase: 'current', remote_request: receipt('completed') }),
  },
  {
    name: 'check-failed', title: '检查失败',
    desktop: native({ phase: 'error' }),
    web: relay({ phase: 'error', error: "The desktop app's last update check failed." }),
  },
  {
    name: 'update-failed', title: '安装失败（旧版本保留）',
    desktop: native({
      phase: 'error',
      remoteRequest: { requestId: 'request-1', target: OFFERED, phase: 'failed', progress: null, errorCode: 'install_failed', updatedAt: CHECKED_AT },
    }),
    web: relay({ phase: 'available', latest: OFFERED, has_update: true, remote_request: receipt('failed', { error_code: 'install_failed' }) }),
  },
  {
    name: 'disabled', title: '此版本不能自动更新',
    desktop: native({ phase: 'disabled' }),
    web: relay({ phase: 'disabled' }),
  },
  {
    name: 'old-desktop', title: '例外：运行 Avibe 的电脑上的桌面应用太旧（3.2.6 及更早）',
    web: relay({ phase: 'available', latest: OFFERED, has_update: true, host_actions: undefined, auto_update: null }),
  },
  {
    name: 'no-result', title: '桌面应用刚启动、第一次检查还没完成（短暂状态）',
    desktop: native({ phase: 'idle', checkedAt: null }),
    web: relay({ phase: null, desktop_version: null, prereleases: null, auto_update: null, checked_at: null, host_actions: undefined }),
  },
];

// What the Update click gets back when the target release needs a newer Python than this pip install has
// (`python_version` in vibe/api.py). It names the installer; the command itself is the panel's own.
const pythonRefusal = (installer: 'posix' | 'powershell' | null): UpgradeResult => ({
  ok: false,
  message: 'This update requires Python 3.12 or later. Avibe is using Python 3.10.',
  output: null,
  activation_notice: null,
  restarting: false,
  upgrade_result: { state: 'install_failed', installed_version: null, running_version: '3.3.0' },
  install_failure: 'python_version',
  python_requirement: { current: '3.10', minimum: '3.12', installer },
});

const pythonVariants: { name: string; title: string; latest: string; installer: 'posix' | 'powershell' | null; copied?: boolean }[] = [
  { name: '', title: '正式版，给一条命令', latest: '3.3.1', installer: 'posix' },
  // The screenshot browser replaces the clipboard (scripts/safe-browser.mjs), so this click copies nothing real.
  { name: '-copied', title: '正式版，命令已复制', latest: '3.3.1', installer: 'posix', copied: true },
  // Rarely seen: a Windows pip install is normally refused before this (`windows-pip-self-update`).
  { name: '-powershell', title: '正式版，PowerShell 命令', latest: '3.3.1', installer: 'powershell' },
  { name: '-rc', title: '预览版，只说原因', latest: '3.3.1rc1', installer: null },
];

const pythonVersionFrames = pythonVariants.flatMap((variant) => (['zh', 'en'] as const).flatMap((lang) => (
  [false, true].map((phone): FrameSpec => ({
    name: `python-version-required${variant.name}${phone ? '-phone' : ''}${lang === 'zh' ? '' : '-en'}`,
    title: `更新面板 · 新版本需要更高版本的 Python · ${variant.title} · ${phone ? '手机' : '桌面'} · ${lang}`,
    width: phone ? IPHONE_17_PRO.width : 384,
    height: phone ? IPHONE_17_PRO.height : variant.installer ? 840 : 560,
    status: 'shipped',
    themes: ['light', 'dark'],
    fixtures: { copy: copyFor(lang === 'en' ? en : zh) },
    ...(variant.copied ? { click: ['role=button[name="{t:common.copy}"]'] } : {}),
    render: () => (
      <PythonVersionRequiredFrame
        checkedAt={CHECKED_AT}
        phone={phone}
        info={{
          current: '3.3.0',
          latest: variant.latest,
          has_update: true,
          error: null,
          prereleases: variant.installer === null,
          auto_update: true,
          build: { kind: 'package' },
          install: null,
        }}
        result={pythonRefusal(variant.installer)}
      />
    ),
  }))
)));

const designFrames = frames([...states.flatMap((state): FrameSpec[] => [
  {
    name: state.name,
    title: `更新面板 · ${state.title} · 桌面应用 / 本机 Web / 远程 Web`,
    width: 1136,
    height: 720,
    status: 'approved',
    render: () => <Surfaces state={state} />,
  },
  {
    name: `${state.name}-phone`,
    title: `更新面板 · ${state.title} · 手机（远程 Web）`,
    width: IPHONE_17_PRO.width,
    height: 800,
    status: 'approved',
    render: () => <Phone state={state} />,
  },
]), {
  name: 'trusted-view',
  title: '更新面板 · 桌面应用连接到另一台电脑时：本机更新在受信界面里打开，同一块面板',
  width: 1136,
  height: 720,
  status: 'approved',
  render: () => <TrustedView desktop={native({ phase: 'available', latest: OFFERED })} />,
}, ...([
  { name: 'restart-blocked-desktop-manager', title: '更新面板 · 已安装但没能自动重启 · 桌面（带重启按钮）', width: 384, height: 480, manager: true, phone: false },
  { name: 'restart-blocked-desktop-non-manager', title: '更新面板 · 已安装但没能自动重启 · 桌面（仅说明）', width: 384, height: 340, manager: false, phone: false },
  { name: 'restart-blocked-phone-manager', title: '更新面板 · 已安装但没能自动重启 · 手机（带重启按钮）', width: IPHONE_17_PRO.width, height: 800, manager: true, phone: true },
  { name: 'restart-blocked-phone-non-manager', title: '更新面板 · 已安装但没能自动重启 · 手机（仅说明）', width: IPHONE_17_PRO.width, height: 800, manager: false, phone: true },
] as const).map((variant): FrameSpec => ({
  name: variant.name,
  title: variant.title,
  width: variant.width,
  height: variant.height,
  status: 'approved',
  render: () => (
    <RestartBlockedFrame
      checkedAt={CHECKED_AT}
      manager={variant.manager}
      phone={variant.phone}
      info={{
        current: '3.2.10',
        latest: '3.2.11',
        has_update: true,
        error: null,
        install: null,
        upgrade_result: {
          state: 'installed_restart_blocked',
          installed_version: '3.2.11',
          running_version: '3.2.10',
        },
      }}
    />
  ),
})), ...(['zh', 'en'] as const).flatMap((lang): FrameSpec[] => {
  const suffix = lang === 'zh' ? '' : '-en';
  const blockText = lang === 'en'
    ? windowsPipFixture.snapshot.self_update_block.message
    : '这个 Avibe 是用 pip 安装的，在 Windows 上无法自己更新。在 Windows 上请使用 Avibe 桌面端：https://avibe.bot/?lang=zh#download';
  const fixtures = {
    copy: {
      ...copyFor(lang === 'en' ? en : zh),
      [SELF_UPDATE_BLOCK_COPY_KEY]: { zh: blockText, en: blockText },
    },
  };
  return [
    {
      name: `windows-pip-self-update${suffix}`,
      title: `更新面板 · Windows pip 安装无法自更新 · 桌面 · ${lang}`,
      width: 384,
      height: 440,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <SelfUpdateBlockedFrame
          checkedAt={CHECKED_AT}
          phone={false}
          info={windowsPipFixture.snapshot as VersionInfo}
        />
      ),
    },
    {
      name: `windows-pip-self-update-phone${suffix}`,
      title: `更新面板 · Windows pip 安装无法自更新 · 手机 · ${lang}`,
      width: IPHONE_17_PRO.width,
      height: 800,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <SelfUpdateBlockedFrame
          checkedAt={CHECKED_AT}
          phone
          info={windowsPipFixture.snapshot as VersionInfo}
        />
      ),
    },
  ];
}), ...(['zh', 'en'] as const).flatMap((lang): FrameSpec[] => {
  const suffix = lang === 'zh' ? '' : '-en';
  const fixtures = { copy: copyFor(lang === 'en' ? en : zh) };
  const pausedInfo: VersionInfo = {
    current: '3.2.12',
    latest: '3.2.13',
    has_update: true,
    error: null,
    prereleases: false,
    auto_update: true,
    host_actions: ['check', 'prereleases', 'auto_update', 'install'],
    build: { kind: 'package' },
    install: null,
    auto_update_status: {
      state: 'paused',
      target_version: '3.2.13',
      count: 3,
      reason: 'install_failed',
      next_attempt_at: null,
      required_bytes: null,
      available_bytes: null,
      path: null,
      cache_hint_eligible: false,
    },
  };
  const processLimitInfo: VersionInfo = {
    ...pausedInfo,
    auto_update_status: {
      state: 'retrying', target_version: '3.2.13', count: 3, reason: 'process_limit', next_attempt_at: 1793606400,
    },
  };
  return [
    {
      name: `auto-update-paused${suffix}`,
      title: `更新面板 · 自动更新已暂停 · 桌面 · ${lang}`,
      width: 384,
      height: 500,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <AutoUpdatePausedFrame
          checkedAt={CHECKED_AT}
          phone={false}
          info={pausedInfo}
        />
      ),
    },
    {
      name: `auto-update-paused-phone${suffix}`,
      title: `更新面板 · 自动更新已暂停 · 手机 · ${lang}`,
      width: IPHONE_17_PRO.width,
      height: 800,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <AutoUpdatePausedFrame
          checkedAt={CHECKED_AT}
          phone
          info={pausedInfo}
        />
      ),
    },
    {
      name: `process-limit${suffix}`,
      title: `更新面板 · 同时运行的程序太多 · 桌面 · ${lang}`,
      width: 384,
      height: 560,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <AutoUpdatePausedFrame
          checkedAt={CHECKED_AT}
          phone={false}
          info={processLimitInfo}
        />
      ),
    },
    {
      name: `process-limit-phone${suffix}`,
      title: `更新面板 · 同时运行的程序太多 · 手机 · ${lang}`,
      width: IPHONE_17_PRO.width,
      height: 800,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <AutoUpdatePausedFrame
          checkedAt={CHECKED_AT}
          phone
          info={processLimitInfo}
        />
      ),
    },
    {
      name: `database-migrating${suffix}`,
      title: `更新面板 · 正在更新数据库 · 桌面 · ${lang}`,
      width: 384,
      height: 440,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <DatabaseMigratingFrame
          checkedAt={CHECKED_AT}
          phone={false}
          info={{ current: '3.2.12', latest: null, has_update: false, error: null, prereleases: false, auto_update: true }}
        />
      ),
    },
    {
      name: `database-migrating-phone${suffix}`,
      title: `更新面板 · 正在更新数据库 · 手机 · ${lang}`,
      width: IPHONE_17_PRO.width,
      height: 800,
      status: 'shipped',
      themes: ['light', 'dark'],
      fixtures,
      render: () => (
        <DatabaseMigratingFrame
          checkedAt={CHECKED_AT}
          phone
          info={{ current: '3.2.12', latest: null, has_update: false, error: null, prereleases: false, auto_update: true }}
        />
      ),
    },
  ];
}), ...pythonVersionFrames]);

export default designFrames;