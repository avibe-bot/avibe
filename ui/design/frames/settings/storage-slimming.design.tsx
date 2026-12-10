// Shipped Settings · Diagnostics: Local Database Storage Maintenance & One-Click Slimming
// (ui/design: settings/storage-slimming/*). Renders the shipped StorageSlimmingCardView inside
// SettingsLayout and SettingsPageShell alongside DiagnosticsSectionTabs and
// LocalStoreDiagnosticsView in both Light and Dark themes.
import { Translation } from 'react-i18next';

import type { StorageSlimStatusResponse } from '@/context/ApiContext';
import { LocalStoreDiagnosticsView } from '@/components/settings/LocalStoreDiagnostics';
import { DiagnosticsSectionTabs } from '@/components/settings/SettingsDiagnosticsPage';
import { SettingsPageShell } from '@/components/settings/SettingsPageShell';
import {
  StorageSlimmingCardView,
  type StorageSlimmingCardViewProps,
} from '@/components/settings/StorageSlimmingCard';

import { frames } from '../../frame';
import { DESIGN_NOW } from '../../shell/clock';
import { settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/diagnostics';
const GIB = 1024 ** 3;
const MIB = 1024 ** 2;
const FRAME_NOW = new Date(DESIGN_NOW);

const idleOnlineJob: StorageSlimStatusResponse['online_job'] = {
  status: 'idle',
  job_id: null,
  stage: null,
  batches_done: 0,
  batches_total: 0,
  percent: 0,
  freed_bytes: 0,
  started_at: null,
  finished_at: null,
  error: null,
};

const idleCompactJob: StorageSlimStatusResponse['compact_job'] = {
  status: 'idle',
  job_id: null,
  stage: null,
  before_bytes: null,
  after_bytes: null,
  freed_bytes: null,
  auto_vacuum_after: null,
  duration_seconds: null,
  finished_at: null,
  error: null,
};

const reclaimableStatus: StorageSlimStatusResponse = {
  ok: true,
  state: 'reclaimable',
  db_bytes: Math.round(14.3 * GIB),
  wal_bytes: 12 * MIB,
  freelist_bytes: 0,
  auto_vacuum: 'NONE',
  reclaimable_bytes: Math.round(5.8 * GIB),
  estimated_after_bytes: Math.round(8.5 * GIB),
  active_percent: 59,
  disk_free_bytes: Math.round(39.0 * GIB),
  disk_required_bytes: Math.round(27.0 * GIB),
  disk_sufficient: true,
  disk_shortfall_bytes: 0,
  running_agents_count: 2,
  breakdown: [
    { id: 'thinking_signatures', bytes: Math.round(3.4 * GIB), count: 4820 },
    { id: 'compact_backfill', bytes: Math.round(1.8 * GIB), count: 1940 },
    { id: 'legacy_indexes', bytes: Math.round(0.6 * GIB), count: 3 },
  ],
  online_job: idleOnlineJob,
  compact_job: idleCompactJob,
  auto_slim: {
    enabled: false,
    last_run_at: null,
    last_freed_bytes: null,
    last_status: null,
  },
  scanned_at: new Date(DESIGN_NOW - 60_000).toISOString(),
};

const lowDiskStatus: StorageSlimStatusResponse = {
  ...reclaimableStatus,
  state: 'low-disk-blocked',
  disk_free_bytes: Math.round(12.4 * GIB),
  disk_sufficient: false,
  disk_shortfall_bytes: Math.round(14.6 * GIB),
};

const runningOnlineStatus: StorageSlimStatusResponse = {
  ...reclaimableStatus,
  state: 'running-online',
  online_job: {
    status: 'running',
    job_id: 'slim_online_demo',
    stage: 'cache_baselines',
    batches_done: 18,
    batches_total: 28,
    percent: 64,
    freed_bytes: Math.round(2.4 * GIB),
    started_at: new Date(DESIGN_NOW - 2 * 60_000).toISOString(),
    finished_at: null,
    error: null,
  },
};

const healthyStatus: StorageSlimStatusResponse = {
  ok: true,
  state: 'healthy',
  db_bytes: Math.round(8.1 * GIB),
  wal_bytes: 4 * MIB,
  freelist_bytes: 0,
  auto_vacuum: 'INCREMENTAL',
  reclaimable_bytes: 0,
  estimated_after_bytes: Math.round(8.1 * GIB),
  active_percent: 100,
  disk_free_bytes: Math.round(44.8 * GIB),
  disk_required_bytes: Math.round(16.2 * GIB),
  disk_sufficient: true,
  disk_shortfall_bytes: 0,
  running_agents_count: 0,
  breakdown: [],
  online_job: idleOnlineJob,
  compact_job: idleCompactJob,
  auto_slim: {
    enabled: true,
    last_run_at: new Date(DESIGN_NOW - 4 * 60 * 60_000).toISOString(),
    last_freed_bytes: 42 * MIB,
    last_status: 'ok',
  },
  scanned_at: new Date(DESIGN_NOW - 60_000).toISOString(),
};

const renderDiagnosticsStorage = (props: StorageSlimmingCardViewProps) =>
  settingsPage(
    'diagnostics',
    <Translation>
      {(t) => (
        <SettingsPageShell
          activeTab="diagnostics"
          title={t('settings.diagnosticsTitle')}
          subtitle={t('settings.diagnosticsSubtitle')}
        >
          <DiagnosticsSectionTabs />
          <StorageSlimmingCardView now={FRAME_NOW} {...props} />
          <LocalStoreDiagnosticsView persistence="granted" bytes={48_300_000} />
        </SettingsPageShell>
      )}
    </Translation>,
  );

const designFrames = frames([
  {
    name: 'reclaimable',
    title: '设置 · 诊断 · 存储维护 · 旧库可回收（14.3 GB）',
    width: 1440,
    height: 1080,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: reclaimableStatus }),
  },
  {
    name: 'confirm-compact',
    title: '设置 · 诊断 · 存储维护 · 离线压缩确认弹窗',
    width: 1440,
    height: 980,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: reclaimableStatus, confirmOpen: true }),
  },
  {
    name: 'low-disk-blocked',
    title: '设置 · 诊断 · 存储维护 · 磁盘空间不足阻止离线压缩',
    width: 1440,
    height: 1120,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: lowDiskStatus }),
  },
  {
    name: 'running-online',
    title: '设置 · 诊断 · 存储维护 · 在线清理进行中（不重启）',
    width: 1440,
    height: 860,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: runningOnlineStatus }),
  },
  {
    name: 'healthy',
    title: '设置 · 诊断 · 存储维护 · 自动在线回收已开启（健康状态）',
    width: 1440,
    height: 880,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: healthyStatus }),
  },
  {
    name: 'phone-reclaimable',
    title: '设置 · 诊断 · 存储维护 · 手机视图（390 宽）',
    width: 390,
    height: 1420,
    status: 'shipped',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ status: reclaimableStatus }),
  },
]);

export default designFrames;
