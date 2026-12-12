/**
 * Local calendar-day key (`YYYY-M-D`): constant all day and flips once at
 * local midnight so "Today" / "Yesterday" labels never go stale.
 */
export function localDayKey(now: number): string {
  const d = new Date(now);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
}

/**
 * Bucket matching `formatRelativeTime` / `deviceTime(..., 'ago')` boundaries
 * (`<60s`, minutes, hours, days through 7d, then `>7d`) so memoized views
 * re-render only when a visible relative-time label changes.
 */
export function relativeTimeBucket(iso: string | null | undefined, now: number): string {
  if (!iso) return '';
  const then = Date.parse(iso);
  if (!Number.isFinite(then)) return '';
  const diffSec = Math.round((now - then) / 1000);
  if (diffSec < 60) return 'now';
  const mins = Math.round(diffSec / 60);
  if (mins < 60) return `m:${mins}`;
  const hours = Math.round(mins / 60);
  if (hours < 24) return `h:${hours}`;
  const days = Math.round(hours / 24);
  if (days <= 7) return `d:${days}`;
  return 'old';
}
