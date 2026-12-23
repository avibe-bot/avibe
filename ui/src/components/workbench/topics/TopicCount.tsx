import { Presence } from '@/components/ui/presence';
import { cn } from '@/lib/utils';

const countLabel = (value: number) => (value > 99 ? '99+' : String(value));

/** Unread message count pill: shrinks away cleanly on reading via `Presence` (M7). */
export function TopicCount({ count, className }: { count: number; className?: string }) {
  return (
    <Presence show={count > 0} value={count}>
      {(value) => (
        <span
          data-unread-count=""
          className={cn(
            'shrink-0 rounded-full bg-mint px-1.5 py-0.5 font-mono text-[10px] font-bold leading-none tracking-normal text-primary-foreground',
            className,
          )}
        >
          {countLabel(value)}
        </span>
      )}
    </Presence>
  );
}
