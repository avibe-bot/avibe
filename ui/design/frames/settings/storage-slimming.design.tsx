// Approved Settings · Diagnostics: Local Database Storage Maintenance & One-Click Slimming
// (ui/design: settings/storage-slimming/*). Renders inside the shipped SettingsLayout and
// SettingsPageShell alongside DiagnosticsSectionTabs and LocalStoreDiagnosticsView so reviewers
// see exact alignment with the existing Diagnostics surface in both Light and Dark themes.
import { frames } from '../../frame';
import {
  DiagnosticsStoragePreview,
  type ReclaimableItem,
  type StorageSlimmingCardProps,
} from '../../kit/StorageSlimmingCard';
import { settingsFixtures, settingsPage } from './fixtures';

const route = '/settings/diagnostics';

const legacyBreakdown: ReclaimableItem[] = [
  {
    id: 'compacted-signatures',
    zhLabel: '旧压缩上下文签名',
    enLabel: 'Old compacted context signatures',
    zhDetail: '已完成压缩的历史回合残留签名，不影响聊天记录与回溯',
    enDetail: 'Residual signatures from already-compacted turns; chats remain intact',
    sizeLabel: '~3.4 GB',
  },
  {
    id: 'dedup-cache-history',
    zhLabel: '重复缓存、技能与审计历史副本',
    enLabel: 'Deduplicated cache, skill & audit history',
    zhDetail: '历史重复写入的缓存快照与归档中间副本',
    enDetail: 'Duplicate cache snapshots and archived intermediate copies',
    sizeLabel: '~1.8 GB',
  },
  {
    id: 'legacy-indexes',
    zhLabel: '3 个旧版冗余索引',
    enLabel: '3 legacy indexes',
    zhDetail: '早期版本遗留的冗余索引，移除后搜索与查询不受影响',
    enDetail: 'Superseded indexes from earlier versions; search remains unaffected',
    sizeLabel: '~0.6 GB',
  },
];

const renderDiagnosticsStorage = (props: StorageSlimmingCardProps) =>
  settingsPage('diagnostics', <DiagnosticsStoragePreview {...props} />);

const reclaimableProps: StorageSlimmingCardProps = {
  state: 'reclaimable',
  dbSizeLabel: '14.3 GB',
  reclaimableLabel: '5.8 GB',
  estimatedAfterLabel: '8.5 GB',
  activePercent: 59,
  autoVacuumMode: 'NONE',
  diskFreeLabel: '39.0 GB',
  diskRequiredLabel: '27.0 GB',
  reclaimableItems: legacyBreakdown,
  runningAgentsCount: 2,
};

const designFrames = frames([
  {
    name: 'reclaimable',
    title: '设置 · 诊断 · 存储维护 · 旧库可回收（14.3 GB）',
    width: 1440,
    height: 1080,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage(reclaimableProps),
  },
  {
    name: 'confirm-compact',
    title: '设置 · 诊断 · 存储维护 · 离线压缩确认弹窗',
    width: 1440,
    height: 980,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({ ...reclaimableProps, confirmOpen: true }),
  },
  {
    name: 'low-disk-blocked',
    title: '设置 · 诊断 · 存储维护 · 磁盘空间不足阻止离线压缩',
    width: 1440,
    height: 1120,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({
      ...reclaimableProps,
      state: 'low-disk-blocked',
      diskFreeLabel: '12.4 GB',
      diskRequiredLabel: '27.0 GB',
      diskShortfallLabel: '14.6 GB',
    }),
  },
  {
    name: 'running-online',
    title: '设置 · 诊断 · 存储维护 · 在线清理进行中（不重启）',
    width: 1440,
    height: 860,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({
      state: 'running-online',
      dbSizeLabel: '14.3 GB',
      autoVacuumMode: 'NONE',
      diskFreeLabel: '39.0 GB',
      diskRequiredLabel: '27.0 GB',
      onlineProgress: {
        percent: 64,
        batchesDone: 18,
        batchesTotal: 28,
        freedLabel: '2.4 GB',
        zhStage: '正在分批释放重复缓存与旧压缩上下文签名…',
        enStage: 'Releasing deduplicated cache & old context signatures in batches…',
      },
    }),
  },
  {
    name: 'healthy',
    title: '设置 · 诊断 · 存储维护 · 自动在线回收已开启（健康状态）',
    width: 1440,
    height: 880,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage({
      state: 'healthy',
      dbSizeLabel: '8.1 GB',
      autoVacuumMode: 'INCREMENTAL',
      diskFreeLabel: '44.8 GB',
      lastAutoSlim: {
        zh: '上次自动维护：今天 03:15 · 释放 42 MB 内部空闲页',
        en: 'Last auto-run: Today 03:15 · Freed 42 MB internal pages',
      },
    }),
  },
  {
    name: 'phone-reclaimable',
    title: '设置 · 诊断 · 存储维护 · 手机视图（390 宽）',
    width: 390,
    height: 1420,
    status: 'approved',
    route,
    fixtures: settingsFixtures(),
    render: renderDiagnosticsStorage(reclaimableProps),
  },
]);

export default designFrames;
