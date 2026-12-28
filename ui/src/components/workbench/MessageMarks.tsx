// What stands on a bubble's inner top corner, straddling its edge (ui/design: chat/seen, chat/reactions): the emojis put
// on the message, and the eyes on the last one of the reader's side that went out to the model. The eyes tell only
// that; when a face appears below they slide there (useSeenSign), an emoji of the partner takes their place, and when
// the Turn ends with neither they blink and are gone.
import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import type { MessageReaction } from '../../context/ApiContext';
import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { playDrawing } from '../../lib/drawings';
import { counted } from '../../lib/reactions';
import { cn } from '../../lib/utils';
import { Drawing } from './EmojiDrawing';
import { SEEN_EYES, SEEN_PILL } from './useSeenSign';

const COMES = [
  { transform: 'scale(0.3) rotate(-14deg)', opacity: 0 },
  { transform: 'scale(1.15) rotate(6deg)', opacity: 1, offset: 0.55 },
  { transform: 'none', opacity: 1 },
];
const JOINS = [{ transform: 'scale(0.3)', opacity: 0 }, { transform: 'scale(1.15)', opacity: 1, offset: 0.55 }, { transform: 'none', opacity: 1 }];
const TURNS = [{ transform: 'scaleX(0.1)' }, { transform: 'scaleX(1.15)', offset: 0.6 }, { transform: 'none' }];
const EASE = 'cubic-bezier(0.2, 0.8, 0.2, 1)';
/** Room kept to the edge of the row. */
const MARGIN = 4;

/** `seen`: the eyes, `live` when they have just been put there. `own`: the reader's side, whose inner corner is the left one. */
export function MessageMarks({ reactions, seen, own, onReact }: {
  reactions?: MessageReaction[];
  seen?: 'live' | 'still';
  own: boolean;
  onReact?: (emoji: string) => void;
}) {
  const { t } = useTranslation();
  const pill = useRef<HTMLSpanElement>(null);
  const items = counted(reactions);
  const eyes = Boolean(seen) && !reactions?.some((each) => each.by === 'agent');
  const keys = [...items.map((each) => `${each.emoji} ${each.count}`), ...(eyes ? [SEEN_EYES] : [])];
  // What stood there when the row was drawn is put back still; only what comes while it stands there moves.
  const before = useRef<string[] | null>(null);
  const now = keys.join('|');
  useLayoutEffect(() => {
    const el = pill.current;
    const had = before.current ?? (seen === 'live' ? [] : keys);
    before.current = keys;
    if (!el) return;
    // Never past the row's own edge: at a bubble of full width it moves in over the corner.
    el.style.translate = '';
    const box = el.getBoundingClientRect();
    const row = el.closest('[data-message-id]')?.getBoundingClientRect();
    const over = !row ? 0 : own ? Math.max(0, row.left + MARGIN - box.left) : Math.min(0, row.right - MARGIN - box.right);
    if (over) el.style.translate = `${over}px`;
    if (!canAnimate(el) || prefersReducedMotion()) return;
    const play = (emoji: string) => {
      const drawing = Array.from(el.querySelectorAll<HTMLElement>('[data-drawing]')).find((one) => one.dataset.drawing === emoji);
      if (drawing) void playDrawing(drawing, emoji, el);
    };
    const count = (emoji: string, all: string[]) => Number(all.find((key) => key.startsWith(`${emoji} `))?.split(' ')[1] ?? 0);
    const come = items.filter((each) => each.count > count(each.emoji, had));
    for (const each of come) play(each.emoji);
    if (eyes && !had.includes(SEEN_EYES)) play(SEEN_EYES);
    if (!had.length) {
      el.animate(COMES, { duration: 340, easing: EASE, fill: 'backwards' });
      return;
    }
    const turned = had.includes(SEEN_EYES) && !eyes;
    for (const each of come) {
      const item = Array.from(el.querySelectorAll('[data-reaction]')).find((one) => one.getAttribute('data-reaction') === each.emoji);
      item?.animate(turned ? TURNS : JOINS, { duration: turned ? 260 : 300, easing: EASE, fill: 'backwards' });
    }
    // Only what stands there counts, not each time the row is drawn.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [now, own]);
  if (!keys.length) return null;
  return (
    <span
      ref={pill}
      data-message-marks=""
      {...(eyes ? { 'data-seen-sign': '' } : {})}
      className={cn('absolute -top-3 z-10 flex select-none items-center gap-px', own ? 'right-[calc(100%-14px)]' : 'left-[calc(100%-14px)]', SEEN_PILL)}
    >
      {items.map(({ emoji, count, mine }) => (
        <button
          key={emoji}
          type="button"
          data-reaction={emoji}
          aria-pressed={mine}
          disabled={!onReact}
          onClick={() => onReact?.(emoji)}
          aria-label={count > 1 ? t('chat.reactionTimes', { emoji, times: count }) : emoji}
          className="flex h-5 items-center gap-0.5 rounded-full disabled:cursor-default"
        >
          <Drawing emoji={emoji} />
          {count > 1 && <span className="pr-0.5 text-[10px] tabular-nums leading-none text-muted">{count}</span>}
        </button>
      ))}
      {eyes && (
        <span data-eyes="" role="img" aria-label={t('chat.seen')} className="pointer-events-none">
          <Drawing emoji={SEEN_EYES} />
        </span>
      )}
    </span>
  );
}
