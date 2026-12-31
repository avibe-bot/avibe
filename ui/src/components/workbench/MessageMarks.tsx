// What stands on a bubble's inner top corner, straddling its edge (ui/design: chat/seen, chat/reactions): the emojis put
// on the message, and the eyes on the last one of the reader's side, as soon as the instance has it. They come at rest,
// and their pupils go round when the message was taken in, and again after a while for as long as the partner is at it.
// When a face answers it they slide there (useSeenSign), an emoji of the partner takes their place, and when the Turn ends
// with neither they blink and are gone.
import { useEffect, useLayoutEffect, useRef, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';

import type { MessageReaction } from '../../context/ApiContext';
import { canAnimate, prefersReducedMotion, useReducedMotion } from '../../lib/motion';
import { leaveEmoji, playEmoji, TURNS_MS } from '../../lib/emojiMotion';
import { counted } from '../../lib/reactions';
import { useAloud } from '../../lib/readAloud';
import { cn } from '../../lib/utils';
import { AloudSign } from './AloudSign';
import { Drawing } from './EmojiDrawing';
import { SEEN_CAPSULE, SEEN_EYES, SEEN_PLACE } from './useSeenSign';

const SIZE = 18;
const MOVES_OVER = { duration: 260, easing: 'cubic-bezier(0.32, 0.72, 0, 1)' };
/** What has to be shut before another comes out of it. */
const LEAVES_MS = 90;
/** Room kept to the edge of the row. */
const MARGIN = 4;

/** How long the pupils rest before they go round again, drawn anew each time (owner, 2026-12-30). */
const RESTS_MS = [3000, 10_000] as const;

/** The pupils go round again and again while `turning`, and only where he can see them. */
function useTurning(pill: RefObject<HTMLElement | null>, turning: boolean) {
  const reduced = useReducedMotion();
  useEffect(() => {
    const home = turning && !reduced ? pill.current?.querySelector<HTMLElement>('[data-eyes] [data-drawing]') : null;
    if (!home) return undefined;
    let timer: number | undefined;
    let inView = typeof IntersectionObserver === 'undefined';
    const rest = () => {
      window.clearTimeout(timer);
      if (!inView || document.hidden) return;
      const [least, most] = RESTS_MS;
      const turn = home.dataset.playing === undefined ? 0 : TURNS_MS;
      timer = window.setTimeout(() => {
        playEmoji(home, SEEN_EYES, { only: 'moves' });
        rest();
      }, turn + least + Math.random() * (most - least));
    };
    const observer = inView ? null : new IntersectionObserver((entries) => {
      inView = entries[entries.length - 1].isIntersecting;
      rest();
    });
    observer?.observe(home);
    document.addEventListener('visibilitychange', rest);
    rest();
    return () => {
      window.clearTimeout(timer);
      observer?.disconnect();
      document.removeEventListener('visibilitychange', rest);
    };
  }, [pill, turning, reduced]);
}

/** Each emoji that stood there, by how far it was from the side the pill keeps, and its drawing. */
type Stood = { width: number; taken: boolean; each: Map<string, { count: number; from: number; home: HTMLElement }> };

/** `seen`: the eyes, `live` when they have just been put there; `taken`: the message was taken in; `atWork`: and the
 *  partner is at it now. `own`: the reader's side, whose inner corner is the left one. */
export function MessageMarks({ reactions, seen, taken = false, atWork = false, own, onReact, messageId }: {
  reactions?: MessageReaction[];
  seen?: 'live' | 'still';
  taken?: boolean;
  atWork?: boolean;
  own: boolean;
  onReact?: (emoji: string) => void;
  /** The message, on whose corner it also stands that it is being read aloud. */
  messageId?: string;
}) {
  const { t } = useTranslation();
  const aloud = useAloud(messageId);
  const pill = useRef<HTMLSpanElement>(null);
  const capsule = useRef<HTMLSpanElement>(null);
  const items = counted(reactions);
  const eyes = Boolean(seen) && !reactions?.some((each) => each.by === 'agent');
  // What stood there when the row was drawn is put back still; only what comes while it stands there moves.
  const before = useRef<Stood | null>(null);
  const now = [...items.map((each) => `${each.emoji} ${each.count}`), ...(eyes ? [`${SEEN_EYES}${taken ? ' taken' : ''}`] : []),
    ...(aloud.phase ? ['aloud'] : []), ...(aloud.trouble ? [`aloud ${aloud.trouble.why}`] : [])].join('|');
  useLayoutEffect(() => {
    const el = pill.current;
    const had = before.current;
    const stands: Stood = { width: el?.offsetWidth ?? 0, taken, each: new Map() };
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
        playEmoji(home, emoji, { on: capsule.current, fresh: !stood.size, wait: left ? LEAVES_MS : 0, only: emoji === SEEN_EYES && !taken ? 'comes' : undefined });
      } else if (emoji === SEEN_EYES && taken && had && !had.taken) playEmoji(home, emoji, { only: 'moves' });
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
  useTurning(pill, eyes && taken && atWork);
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
      <AloudSign {...aloud} />
    </span>
  );
}
