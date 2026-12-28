import clsx from 'clsx';

import { Presence } from '@/components/ui/presence';

const countLabel = (value: number) => (value > 99 ? '99+' : String(value));

/** Unread message count pill: shrinks away cleanly on reading via `Presence` (M7).
 *  Uses `clsx` (not `cn`) so `text-scope-badge` is never stripped by tailwind-merge. */
export function TopicCount({ count, quiet = false, className }: { count: number; quiet?: boolean; className?: string }) {
  return (
    <Presence show={count > 0} value={count}>
      {(value) => (
        <span
          data-unread-count=""
          className={clsx(
            'shrink-0 rounded-full px-1.5 py-0.5 font-mono text-scope-badge font-bold leading-none tracking-normal',
            quiet ? 'bg-foreground/[0.18] text-foreground' : 'bg-mint text-primary-foreground',
            className,
          )}
        >
          {countLabel(value)}
        </span>
      )}
    </Presence>
  );
}
