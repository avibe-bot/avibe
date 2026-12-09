// Pure formatting helpers for Settings · Diagnostics · Local database storage
// (ui/design: settings/storage-slimming/*).

const KIB = 1024;
const MIB = KIB * 1024;
const GIB = MIB * 1024;
const TIB = GIB * 1024;

export type FormattedAutoSlimTime =
  | { kind: 'today'; time: string }
  | { kind: 'formatted'; value: string };

/** Format byte counts cleanly for storage maintenance cards (e.g. "14.3 GB", "42 MB", "0 MB"). */
export function formatStorageBytes(bytes?: number | null): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes <= 0) return '0 MB';
  if (bytes < KIB) return `${Math.round(bytes)} B`;
  if (bytes < MIB) {
    const kb = bytes / KIB;
    return `${kb >= 10 ? Math.round(kb) : kb.toFixed(1)} KB`;
  }
  if (bytes < GIB) {
    const mb = bytes / MIB;
    return `${mb >= 10 ? Math.round(mb) : mb.toFixed(1)} MB`;
  }
  if (bytes < TIB) {
    return `${(bytes / GIB).toFixed(1)} GB`;
  }
  return `${(bytes / TIB).toFixed(1)} TB`;
}

/**
 * Parse an ISO-8601 timestamp for the daily automatic slimming metadata line.
 * Same-day timestamps return `{ kind: 'today', time: 'HH:mm' }` so the caller
 * localizes the same-day label through the i18n catalogs.
 */
export function formatAutoSlimTime(
  iso: string | null | undefined,
  language: string,
  now: Date = new Date(),
): FormattedAutoSlimTime | null {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;

  const isZh = language.toLowerCase().startsWith('zh');
  const hh = String(date.getHours()).padStart(2, '0');
  const mm = String(date.getMinutes()).padStart(2, '0');
  const sameLocalDay =
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate();

  if (sameLocalDay) {
    return { kind: 'today', time: `${hh}:${mm}` };
  }

  try {
    return {
      kind: 'formatted',
      value: new Intl.DateTimeFormat(isZh ? 'zh-CN' : 'en-US', {
        month: 'short',
        day: 'numeric',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      }).format(date),
    };
  } catch {
    return {
      kind: 'formatted',
      value: `${date.getMonth() + 1}/${date.getDate()} ${hh}:${mm}`,
    };
  }
}
