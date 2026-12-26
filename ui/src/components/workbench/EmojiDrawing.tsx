import { stillOf } from '../../lib/drawings';
import { cn } from '../../lib/utils';
import { SEEN_EYES } from './useSeenSign';

/** An emoji as the set draws it, standing still. The eyes look at the words they belong to, down to the right. */
export function Drawing({ emoji, size = 18 }: { emoji: string; size?: number }) {
  const still = stillOf(emoji);
  return (
    <span
      data-drawing={emoji}
      className={cn('relative grid shrink-0 place-items-center leading-none', emoji === SEEN_EYES && '-scale-x-100')}
      style={{ width: size, height: size, fontSize: Math.round(size * 0.78) }}
    >
      {still ? <img src={still} alt="" draggable={false} className="size-full" /> : emoji}
    </span>
  );
}
