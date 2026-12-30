// What stands on a bubble's inner top corner, straddling its edge (ui/design: chat/seen, chat/reactions): the emojis put
// on the message, and the eyes on the last one of the reader's side, as soon as the instance has it. They come at rest,
// and their pupils go once round when it is known that the message was read. When a face answers it they slide there
// (useSeenSign), an emoji of the partner takes their place, and when the Turn ends with neither they blink and are gone.
import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import type { MessageReaction } from '../../context/ApiContext';
import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { leaveEmoji, playEmoji } from '../../lib/emojiMotion';
import { counted } from '../../lib/reactions';
import { cn } from '../../lib/utils';
import { Drawing } from './EmojiDrawing';
import { SEEN_CAPSULE, SEEN_EYES, SEEN_PLACE } from './useSeenSign';

const SIZE = 18;
const MOVES_OVER = { duration: 260, easing: 'cubic-bezier(0.32, 0.72, 0, 1)' };
/** What has to be shut before another comes out of it. */
const LEAVES_MS = 90;
/** Room kept to the edge of the row. */
const MARGIN = 4;

/** Each emoji that stood there, by how far it was from the side the pill keeps, and its drawing. */
type Stood = { width: number; read: boolean; each: Map<string, { count: number; from: number; home: HTMLElement }> };

/** `seen`: the eyes, `live` when they have just been put there; `read`: a request to the model is known to have left with
 *  the message. `own`: the reader's side, whose inner corner is the left one. */
export function MessageMarks({ reactions, seen, read = false, own, onReact }: {
  reactions?: MessageReaction[];
  seen?: 'live' | 'still';
  read?: boolean;
  own: boolean;
  onReact?: (emoji: string) => void;
}) {
  const { t } = useTranslation();
  const pill = useRef<HTMLSpanElement>(null);
  const capsule = useRef<HTMLSpanElement>(null);
  const items = counted(reactions);
  const eyes = Boolean(seen) && !reactions?.some((each) => each.by === 'agent');
  // What stood there when the row was drawn is put back still; only what comes while it stands there moves.
  const before = useRef<Stood | null>(null);
  const now = [...items.map((each) => `${each.emoji} ${each.count}`), ...(eyes ? [`${SEEN_EYES}${read ? ' read' : ''}`] : [])].join('|');
  useLayoutEffect(() => {
    const el = pill.current;
    const had = before.current;
    const stands: Stood = { width: el?.offsetWidth ?? 0, read, each: new Map() };
    before.current = stands;
    if (!el) return;
    // Never past the row's own edge: at a bubble of full width it moves in over the corner.
    el.style.translate = '';
    const box = el.getBoundingClientRect();
    const row = el.closest('[data-message-id]')?.getBoundingClientRect();
    const over = !row ? 0 : own ? Math.max(0, row.left + MARGIN - box.left) : Math.min(0, row.right - MARGIN - box.right);
    if (over) el.style.translate = `${over}px`;
    for (const place of Array.from(el.querySelectorAll<HTMLElement>('[data-reaction], [data-eyes]'))) {
      const emoji = place.dataset.reaction ?? SEEN_EYES;
      const count = items.find((each) => each.emoji === emoji)?.count ?? 1;
      stands.each.set(emoji, { count, from: place.offsetLeft - (own ? stands.width : 0), home: place.querySelector<HTMLElement>('[data-drawing]')! });
    }
    const stood: Stood['each'] = had?.each ?? new Map(Array.from(stands.each).filter(([emoji]) => emoji !== SEEN_EYES || seen !== 'live'));
    // What is gone goes softly, and before what takes its place. Eyes that nothing here took the place of are on their
    // way elsewhere (useSeenSign).
    let left = false;
    for (const [emoji, { from, home }] of stood) {
      if (stands.each.has(emoji) || (emoji === SEEN_EYES && !seen)) continue;
      const glyph = home.querySelector<HTMLElement>('[data-glyph]');
      if (!glyph || !canAnimate(el)) continue;
      leaveEmoji(el, glyph, { x: (own ? box.right : box.left) + over + from + SIZE / 2, y: box.top + box.height / 2 }, SIZE, emoji === SEEN_EYES);
      left = true;
    }
    for (const [emoji, { count, home }] of stands.each) {
      if (count > (stood.get(emoji)?.count ?? 0)) {
        playEmoji(home, emoji, { on: capsule.current, fresh: !stood.size, wait: left ? LEAVES_MS : 0, only: emoji === SEEN_EYES && !read ? 'comes' : undefined });
      } else if (emoji === SEEN_EYES && read && had && !had.read) playEmoji(home, emoji, { only: 'moves' });
    }
    // What stays moves over, and what they stand on grows with it.
    if (!stood.size || !had?.width || had.width === stands.width || !canAnimate(el) || prefersReducedMotion()) return;
    capsule.current?.animate([{ transform: `scaleX(${had.width / stands.width})` }, { transform: 'none' }], MOVES_OVER);
    for (const [emoji, { from, home }] of stands.each) {
      const was = stood.get(emoji)?.from ?? from;
      if (was !== from) home.parentElement!.animate([{ transform: `translateX(${was - from}px)` }, { transform: 'none' }], MOVES_OVER);
    }
    // Only what stands there counts, not each time the row is drawn.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [now, own]);
  if (!now) return null;
  return (
    <span
      ref={pill}
      data-message-marks=""
      {...(eyes ? { 'data-seen-sign': '' } : {})}
      className={cn('absolute -top-3 z-10 select-none gap-px', own ? 'right-[calc(100%-14px)]' : 'left-[calc(100%-14px)]', SEEN_PLACE)}
    >
      {/* Apart from what stands on it: an emoji is on its way there before this has appeared. */}
      <span ref={capsule} className={cn('absolute -inset-px -z-10', own ? 'origin-right' : 'origin-left', SEEN_CAPSULE)} />
      {items.map(({ emoji, count, mine }) => (
        <button
          key={emoji}
          type="button"
          data-reaction={emoji}
          aria-pressed={mine}
          disabled={!onReact}
          onClick={() => onReact?.(emoji)}
          aria-label={count > 1 ? t('chat.reactionTimes', { emoji, times: count }) : emoji}
          className="relative flex h-5 items-center gap-0.5 rounded-full disabled:cursor-default"
        >
          <Drawing emoji={emoji} size={SIZE} />
          {count > 1 && <span className="pr-0.5 text-[10px] tabular-nums leading-none text-muted">{count}</span>}
        </button>
      ))}
      {eyes && (
        <span data-eyes="" role="img" aria-label={t('chat.seen')} className="pointer-events-none relative">
          <Drawing emoji={SEEN_EYES} size={SIZE} />
        </span>
      )}
    </span>
  );
}
