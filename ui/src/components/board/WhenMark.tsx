import clsx from 'clsx';
import { useTranslation } from 'react-i18next';

import type { EnvelopeWhen } from '@/lib/board';

/**
 * 停着等: a small flat warm dot (`--color-warm`). No glow, no ring, no pulse.
 */
export function WarmDot({ className }: { className?: string }) {
  return <span aria-hidden="true" className={clsx('inline-block size-2 shrink-0 rounded-full bg-warm', className)} />;
}

/**
 * How pressing an ask is, as its author wrote it:
 * - `blocked`: flat warm dot (`--color-warm`)
 * - `today`: small ink dot (`bg-foreground`)
 * - `whenever`: plain (no mark, or an empty aligned slot when `slot` is true)
 */
export function WhenMark({
  when,
  slot = false,
  decorative = false,
  className,
}: {
  when: EnvelopeWhen;
  /** Keep the mark's width empty for `whenever` so stacked lines align. */
  slot?: boolean;
  /** True when the adjacent text already names the tier (avoid duplicate screen-reader labels). */
  decorative?: boolean;
  className?: string;
}) {
  const { t } = useTranslation();
  if (when === 'whenever') {
    return slot ? <span aria-hidden="true" className={clsx('inline-block size-2 shrink-0', className)} /> : null;
  }
  const label = when === 'blocked' ? t('live.when.blocked') : t('live.when.today');
  return (
    <span
      role={decorative ? undefined : 'img'}
      aria-label={decorative ? undefined : label}
      aria-hidden={decorative ? true : undefined}
      className={clsx(
        'inline-block shrink-0 rounded-full',
        when === 'blocked' ? 'size-2 bg-warm' : 'size-1.5 bg-foreground',
        className,
      )}
    />
  );
}
