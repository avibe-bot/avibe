import type { TFunction } from 'i18next';
import type { InsufficientDiskSpaceRefusal, RuntimeStatus } from '@/context/StatusContext';

const TENTH_GB_BYTES = 100_000_000;

/** Runtime type guard for the backend's `startup_refusal` contract when disk space is insufficient. */
export function isInsufficientDiskSpaceRefusal(
  value: unknown,
): value is InsufficientDiskSpaceRefusal {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Record<string, unknown>;
  return (
    candidate.kind === 'insufficient_disk_space' &&
    typeof candidate.need_bytes === 'number' &&
    Number.isFinite(candidate.need_bytes) &&
    candidate.need_bytes > 0 &&
    typeof candidate.path === 'string' &&
    candidate.path.length > 0
  );
}

/** Format required disk space in decimal GB, rounded up to one decimal place (ceil(need_bytes / 1e8) / 10). */
export function formatRequiredDiskSpaceGb(needBytes: number): string {
  const safeBytes = Number.isFinite(needBytes) && needBytes > 0 ? needBytes : 0;
  const tenths = Math.ceil(safeBytes / TENTH_GB_BYTES);
  return `${Math.floor(tenths / 10)}.${tenths % 10} GB`;
}

/** Format the localized startup-refusal sentence when the service is stopped due to insufficient disk space. */
export function formatStartupRefusalMessage(
  status: RuntimeStatus | null | undefined,
  t: TFunction,
): string | null {
  if (!status || status.state === 'running') return null;
  if (!isInsufficientDiskSpaceRefusal(status.startup_refusal)) return null;
  const refusal = status.startup_refusal;
  return t(
    refusal.nothing_changed === true
      ? 'common.startupRefusal.insufficientDiskSpace'
      : 'common.startupRefusal.insufficientDiskSpaceUnconfirmed',
    {
      need: formatRequiredDiskSpaceGb(refusal.need_bytes),
      path: refusal.path,
    },
  );
}
