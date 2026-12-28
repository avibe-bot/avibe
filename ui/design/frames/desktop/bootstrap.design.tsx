// Desktop App bootstrap window (`desktop/index.html`, `desktop/src/main.ts`, `desktop/src/styles.css`).
// Starting/probing states hide the local loopback address; failure states that carry a validated
// loopback origin keep it below the message for diagnosis (and to anchor copy such as
// `runtime_ownership_lost`).
import { BootstrapCardView } from '@/desktop/BootstrapCardView';
import type { BootstrapStatus } from '@/desktop/bootstrapView';

import { frames, type FrameSpec } from '../../frame';

const LOOPBACK_ORIGIN = 'http://127.0.0.1:5123';
const SAMPLE_DB_PATH = '/Users/alex/.avibe/state/vibe.sqlite';
const SAMPLE_SPACE_PATH = '/Volumes/Data/Avibe/state';
const SAMPLE_LONG_SPACE_PATH = '/Volumes/External Backup Drive/Users/alex/Library/Application Support/Avibe/state';

const frame = (
  name: string,
  title: string,
  status: BootstrapStatus | null,
  slow = false,
  dimensions: { width: number; height: number } = { width: 880, height: 600 },
): FrameSpec => ({
  name,
  title,
  width: dimensions.width,
  height: dimensions.height,
  status: 'shipped',
  render: () => <BootstrapCardView status={status} slow={slow} />,
});

const designFrames = frames([
  frame('starting', '启动卡片 · 正在启动（不显示本地地址）', {
    phase: 'starting',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'starting' },
    retryable: false,
  }),
  frame(
    'starting-slow',
    '启动卡片 · 启动超过 15 秒（提示行出现，仍不显示本地地址）',
    {
      phase: 'starting',
      origin: LOOPBACK_ORIGIN,
      attempt: 8,
      notice: { code: 'starting' },
      retryable: false,
    },
    true,
  ),
  frame(
    'starting-migrating',
    '启动卡片 · 正在更新数据库（超过 15 秒后第二行说明，不显示本地地址）',
    {
      phase: 'starting',
      origin: LOOPBACK_ORIGIN,
      attempt: 1,
      notice: { code: 'database_migrating' },
      retryable: false,
    },
    true,
  ),
  frame('failed-migration-ceiling', '失败卡片 · 数据库更新超过 30 分钟上限（说明原因，重试继续等）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'database_migration_timeout' },
    retryable: true,
  }),
  frame('failed-timeout', '失败卡片 · 启动超时（保留已校验的本地地址用于排查）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 60,
    notice: { code: 'ready_timeout', seconds: 120 },
    retryable: true,
  }),
  frame('failed-external-service-unavailable', '失败卡片 · 命令行安装的 Avibe 未运行（引导终端启动并自动重连）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 60,
    notice: { code: 'external_service_unavailable' },
    retryable: true,
  }),
  frame('failed-ownership-lost', '失败卡片 · 此地址上的运行时已更换（保留本地地址与文案对应）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'runtime_ownership_lost' },
    retryable: true,
  }),
  frame('failed-not-found', '失败卡片 · 未安装 Runtime（无地址时不留空行，显示重试与安装帮助）', {
    phase: 'failed',
    origin: '',
    attempt: 0,
    notice: { code: 'runtime_not_found' },
    retryable: true,
  }),
  frame('failed-device-partial-cut', '失败卡片 · A1 更新中断（无明确进程）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'partial_cut_waiting_for_recovery' },
    retryable: true,
  }),
  frame('failed-device-partial-cut-process', '失败卡片 · A1 更新中断（等待明确进程退出）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'partial_cut_waiting_for_process', pid: 4821, label: 'python main.py' },
    retryable: true,
  }),
  frame('failed-device-link-target-missing', '失败卡片 · A2 数据库链接指向的文件不见了', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'registry_link_target_missing', path: SAMPLE_DB_PATH },
    retryable: true,
  }),
  frame('failed-device-db-unreadable', '失败卡片 · A3 数据库无法读取', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'registry_unreadable', path: SAMPLE_DB_PATH },
    retryable: true,
  }),
  frame('failed-device-recovery-files', '失败卡片 · A4 数据库缺失但配套文件仍在', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'registry_recovery_files_present', path: SAMPLE_DB_PATH },
    retryable: true,
  }),
  frame('failed-device-db-busy', '失败卡片 · A5 数据库正被其他程序占用', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'registry_busy' },
    retryable: true,
  }),
  frame('failed-device-phase-unknown', '失败卡片 · A6 无法确定数据库状态', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'registry_phase_unknown' },
    retryable: true,
  }),
  frame('failed-device-record-conflict', '失败卡片 · A7 更新中断且进程记录冲突', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'partial_cut_record_conflict' },
    retryable: true,
  }),
  frame('failed-device-recovery-failed', '失败卡片 · 设备功能更新未能完成', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'device_recovery_failed' },
    retryable: true,
  }),
  frame('failed-device-recovery-busy', '失败卡片 · 设备功能更新时数据正被占用', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'device_recovery_busy' },
    retryable: true,
  }),
  frame('failed-interrupted-first-start', '失败卡片 · 首次启动中途中断（空数据库，提示移走文件后重启）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: { code: 'interrupted_first_start', path: SAMPLE_DB_PATH },
    retryable: true,
  }),
  frame('failed-insufficient-disk-space', '失败卡片 · 磁盘空间不足（未改动数据）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: {
      code: 'insufficient_disk_space',
      need_bytes: 2_100_000_001,
      path: SAMPLE_SPACE_PATH,
      nothing_changed: true,
    },
    retryable: true,
  }),
  frame('failed-insufficient-disk-space-unconfirmed', '失败卡片 · 磁盘空间不足（崩溃恢复后）', {
    phase: 'failed',
    origin: LOOPBACK_ORIGIN,
    attempt: 1,
    notice: {
      code: 'insufficient_disk_space',
      need_bytes: 2_100_000_001,
      path: SAMPLE_SPACE_PATH,
      nothing_changed: false,
    },
    retryable: true,
  }),
  frame(
    'failed-insufficient-disk-space-narrow',
    '失败卡片 · 磁盘空间不足（窄屏长路径换行）',
    {
      phase: 'failed',
      origin: LOOPBACK_ORIGIN,
      attempt: 1,
      notice: {
        code: 'insufficient_disk_space',
        need_bytes: 2_100_000_001,
        path: SAMPLE_LONG_SPACE_PATH,
        nothing_changed: true,
      },
      retryable: true,
    },
    false,
    { width: 390, height: 600 },
  ),
]);

export default designFrames;
