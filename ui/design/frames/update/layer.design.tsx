// Program layer states inside the existing UpdatePanel (docs/plans/program-layer.md).
// Every frame renders the shipped `UpdatePanel` through `modelFromDesktopRelay` + `withProgramLayer`.
import type { VersionInfo } from '@/context/ApiContext';
import type { ProgramLayerStatus } from '@/components/update/types';
import type { DesktopUpdateState } from '@/lib/desktopShell';

import { frames, type FrameSpec } from '../../frame';
import { IPHONE_17_PRO } from '../../shell/fixtures';
import { ProgramLayerFrame } from './surfaces';

const CHECKED_AT = '2026-11-01T07:52:00Z';
const SEALED = '3.3.0rc11';
const ACTIVE_LAYER = '7301-ecea7b1e0362';
const ACTIVE_VERSION = '3.3.0rc11.post7301';
const READY_LAYER = '7305-4f9b2c1a8d70';
const READY_VERSION = '3.3.0rc11.post7305';
const BACK_LAYER = '7298-1c3e5a7b9d02';
const BACK_VERSION = '3.3.0rc11.post7298';
const LEFT_VERSION = '3.3.0rc11.post7303';

const relay = (programLayer: ProgramLayerStatus, current = SEALED): VersionInfo => ({
  current,
  latest: null,
  has_update: false,
  error: null,
  managed_by: 'desktop',
  phase: 'current',
  desktop_version: SEALED,
  prereleases: true,
  auto_update: false,
  checked_at: CHECKED_AT,
  host_actions: ['check', 'prereleases', 'auto_update', 'install'],
  control_request: null,
  remote_install_allowed: false,
  remote_request: null,
  program_layer: programLayer,
  build: { kind: 'package' },
});

const readyLayer: ProgramLayerStatus = {
  active: null,
  sealed_version: SEALED,
  ready: { name: READY_LAYER, version: READY_VERSION, touches: [], changes: 4 },
  back: null,
  left: null,
  change: null,
};

const readyTouchesLayer: ProgramLayerStatus = {
  active: null,
  sealed_version: SEALED,
  ready: { name: READY_LAYER, version: READY_VERSION, touches: ['database', 'sign-in'], changes: 4 },
  back: null,
  left: null,
  change: null,
};

const runningLayer: ProgramLayerStatus = {
  active: ACTIVE_LAYER,
  sealed_version: SEALED,
  ready: null,
  back: { name: 'sealed', version: SEALED },
  left: null,
  change: null,
};

const runningWithNewerReady: ProgramLayerStatus = {
  active: ACTIVE_LAYER,
  sealed_version: SEALED,
  ready: { name: READY_LAYER, version: READY_VERSION, touches: [], changes: 4 },
  back: { name: BACK_LAYER, version: BACK_VERSION },
  left: null,
  change: null,
};

const restartingLayer: ProgramLayerStatus = {
  active: ACTIVE_LAYER,
  sealed_version: SEALED,
  ready: { name: READY_LAYER, version: READY_VERSION, touches: [], changes: 4 },
  back: { name: 'sealed', version: SEALED },
  left: null,
  change: 'changing',
};

const failedLayer: ProgramLayerStatus = {
  active: null,
  sealed_version: SEALED,
  ready: null,
  back: null,
  left: { version: LEFT_VERSION, why: 'failed' },
  change: null,
};

const withdrawnLayer: ProgramLayerStatus = {
  active: null,
  sealed_version: SEALED,
  ready: null,
  back: null,
  left: { version: LEFT_VERSION, why: 'withdrawn' },
  change: null,
};

const runningWithNewerAppDesktop: DesktopUpdateState = {
  phase: 'available',
  latest: '3.3.0-rc.12',
  channel: 'test',
  prereleases: true,
  skippedVersion: null,
  interactive: true,
  remoteRequest: null,
  checkedAt: CHECKED_AT,
  autoUpdate: false,
  hostActions: ['check', 'prereleases', 'auto_update', 'install'],
};

const designFrames = frames([
  {
    name: 'ready',
    title: '更新面板 · 程序层就绪',
    width: 384,
    height: 560,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(readyLayer)} programLayer={readyLayer} />,
  },
  {
    name: 'ready-touches',
    title: '更新面板 · 程序层就绪（涉及数据库与登录）',
    width: 384,
    height: 600,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(readyTouchesLayer)} programLayer={readyTouchesLayer} />,
  },
  {
    name: 'running',
    title: '更新面板 · 正在运行程序层（暂无更新）',
    width: 384,
    height: 480,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(runningLayer, ACTIVE_VERSION)} programLayer={runningLayer} />,
  },
  {
    name: 'running-ready',
    title: '更新面板 · 正在运行程序层且有更新就绪',
    width: 384,
    height: 580,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(runningWithNewerReady, ACTIVE_VERSION)} programLayer={runningWithNewerReady} />,
  },
  {
    name: 'restarting',
    title: '更新面板 · 正在切换程序层',
    width: 384,
    height: 440,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(restartingLayer, ACTIVE_VERSION)} programLayer={restartingLayer} />,
  },
  {
    name: 'failed',
    title: '更新面板 · 程序层启动失败已自动换回',
    width: 384,
    height: 480,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(failedLayer)} programLayer={failedLayer} />,
  },
  {
    name: 'withdrawn',
    title: '更新面板 · 程序层被撤回已自动换回',
    width: 384,
    height: 480,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(withdrawnLayer)} programLayer={withdrawnLayer} />,
  },
  {
    name: 'running-app-newer',
    title: '更新面板 · 正在运行程序层且有更新的桌面应用（三按钮底栏）',
    width: 384,
    height: 580,
    status: 'proposed',
    render: () => (
      <ProgramLayerFrame
        info={relay(runningWithNewerReady, ACTIVE_VERSION)}
        programLayer={runningWithNewerReady}
        layerOffered={false}
        desktop={runningWithNewerAppDesktop}
      />
    ),
  },
  {
    name: 'running-ready-phone',
    title: '更新面板 · 正在运行程序层且有更新就绪 · 手机',
    width: IPHONE_17_PRO.width,
    height: 800,
    status: 'approved',
    render: () => <ProgramLayerFrame info={relay(runningWithNewerReady, ACTIVE_VERSION)} programLayer={runningWithNewerReady} phone />,
  },
] satisfies FrameSpec[]);

export default designFrames;
