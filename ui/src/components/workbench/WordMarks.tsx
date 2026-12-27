// Emojis on some words of a partner's message (ui/design: chat/words): a pale line under the words, and the
// emoji, smaller than the letters, on the upper right corner of their last line. Both lie over the text, so nothing in it
// moves. Words and emoji are one thing to the finger (`passageAt`) and to the pointer.
import { Fragment, useContext, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';

import type { WorkbenchMessage } from '../../context/ApiContext';
import { ThemeContext } from '../../context/ThemeContext';
import { playDrawing } from '../../lib/drawings';
import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { keyOf } from '../../lib/reactions';
import { cn } from '../../lib/utils';
import { passageAt, placesIn, RING, SIZE, type Place } from '../../lib/wordPlaces';
import { Drawing } from './EmojiDrawing';

const POP = [{ transform: 'scale(0.3)', opacity: 0 }, { transform: 'scale(1.2)', opacity: 1, offset: 0.55 }, { transform: 'none', opacity: 1 }];
const DRAWN = [{ transform: 'scaleX(0)' }, { transform: 'none' }];
const EASE = 'cubic-bezier(0.2, 0.8, 0.2, 1)';

/** Stands in the bubble, after everything else in it. `canReact`: a tap on it brings the emojis (`MessageActions`). */
export function WordMarks({ message, canReact }: { message: WorkbenchMessage; canReact: boolean }) {
  const { marks } = message;
  const { t } = useTranslation();
  const theme = useContext(ThemeContext)?.resolvedTheme;
  const holder = useRef<HTMLSpanElement>(null);
  const [places, setPlaces] = useState<Place[]>([]);
  const [hot, setHot] = useState<string | null>(null);
  // What stood there when the row was drawn stands still; what comes while it is there lands.
  const known = useRef<Set<string> | null>(null);
  const landing = useRef(new Map<string, { words: boolean }>());
  useLayoutEffect(() => {
    const had = known.current;
    const now = (marks ?? []).map((mark) => ({ key: keyOf(mark), emoji: mark.emoji }));
    known.current = new Set(now.flatMap(({ key, emoji }) => [key, `${key} ${emoji}`]));
    for (const one of landing.current.keys()) if (!known.current.has(one)) landing.current.delete(one);
    for (const { key, emoji } of now) if (had && !had.has(`${key} ${emoji}`)) landing.current.set(`${key} ${emoji}`, { words: !had.has(key) });
    const bubble = holder.current?.parentElement;
    if (!marks?.length || !bubble) {
      setPlaces((held) => (held.length ? [] : held));
      return undefined;
    }
    const measure = () => {
      const next = placesIn(bubble, marks);
      setPlaces((held) => (JSON.stringify(held) === JSON.stringify(next) ? held : next));
    };
    measure();
    const size = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    size?.observe(bubble);
    // What moves letters and leaves the bubble as large as it is: a table pushed sideways, a picture, a font. Each of
    // these comes once in a frame at most.
    bubble.addEventListener('scroll', measure, true);
    bubble.addEventListener('load', measure, true);
    document.fonts?.addEventListener?.('loadingdone', measure);
    return () => {
      size?.disconnect();
      bubble.removeEventListener('scroll', measure, true);
      bubble.removeEventListener('load', measure, true);
      document.fonts?.removeEventListener?.('loadingdone', measure);
    };
    // The pill on the bubble's corner may have grown as well: anything about the message.
  }, [message, marks, theme]);
  useLayoutEffect(() => {
    const el = holder.current;
    if (!el || !landing.current.size) return;
    const still = !canAnimate(el) || prefersReducedMotion();
    for (const mark of Array.from(el.querySelectorAll<HTMLElement>('[data-word-mark]'))) {
      const [key, emoji] = [mark.dataset.wordMark!, mark.dataset.emoji!];
      const lands = landing.current.get(`${key} ${emoji}`);
      if (!lands || still) continue;
      landing.current.delete(`${key} ${emoji}`);
      const drawing = mark.querySelector<HTMLElement>('[data-drawing]');
      if (drawing) void playDrawing(drawing, emoji, mark);
      if (!lands.words) continue;
      mark.animate(POP, { duration: 300, easing: EASE, fill: 'backwards' });
      Array.from(el.querySelectorAll<HTMLElement>('[data-word-line]')).filter((line) => line.dataset.wordLine === key).forEach((line, row) => {
        line.firstElementChild?.animate(DRAWN, { duration: 200, delay: row * 120, easing: EASE, fill: 'backwards' });
      });
    }
    if (still) landing.current.clear();
  }, [places]);
  const any = places.length > 0;
  useEffect(() => {
    const bubble = holder.current?.parentElement;
    if (!any || !bubble || !window.matchMedia?.('(hover: hover) and (pointer: fine)').matches) return undefined;
    const point = (event: MouseEvent) => {
      const link = event.target instanceof Element && event.target.closest('a');
      const key = link ? null : passageAt(bubble, event.clientX, event.clientY);
      bubble.style.cursor = key && canReact ? 'pointer' : '';
      setHot(key);
    };
    const cool = () => {
      bubble.style.cursor = '';
      setHot(null);
    };
    bubble.addEventListener('mousemove', point);
    bubble.addEventListener('mouseleave', cool);
    return () => {
      cool();
      bubble.removeEventListener('mousemove', point);
      bubble.removeEventListener('mouseleave', cool);
    };
  }, [any, canReact]);
  return (
    <span ref={holder} data-word-marks="" className={cn('pointer-events-none absolute inset-0 select-none', !any && 'hidden')}>
      {places.map(({ key, words, lines, emojis }) => (
        <Fragment key={key}>
          {lines.map((line, row) => (
            <span
              key={row}
              data-word-line={key}
              className="absolute"
              style={{ left: line.left, top: line.top, width: line.right - line.left, height: line.bottom - line.top }}
            >
              <span className={cn('absolute inset-x-0 -bottom-px h-0.5 origin-left rounded-full transition-colors duration-150', hot === key ? 'bg-mint' : 'bg-mint/60')} />
            </span>
          ))}
          {emojis?.each.map(({ emoji, mine }, index) => (
            <button
              key={emoji}
              type="button"
              data-word-mark={key}
              data-emoji={emoji}
              aria-pressed={mine}
              aria-label={t('chat.react.onWords', { emoji, words })}
              disabled={!canReact}
              className={cn('pointer-events-auto absolute z-10 grid place-items-center transition-[scale] duration-150 disabled:cursor-default motion-reduce:transition-none', hot === key && 'scale-125')}
              style={{
                left: emojis.left + index * SIZE,
                top: emojis.top,
                width: SIZE,
                height: SIZE,
                filter: [[1, 0], [-1, 0], [0, 1], [0, -1]].map(([x, y]) => `drop-shadow(${x * RING}px ${y * RING}px 0 ${emojis.ground})`).join(' '),
              }}
            >
              <Drawing emoji={emoji} size={SIZE} />
            </button>
          ))}
        </Fragment>
      ))}
    </span>
  );
}
