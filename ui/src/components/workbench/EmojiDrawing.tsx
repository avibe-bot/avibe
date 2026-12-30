import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';

import { EYES, stopEmoji } from '../../lib/emojiMotion';
import { DRAWN, EMOJI_FONT, glyphFit, systemDraws } from '../../lib/systemEmoji';
import { SEEN_EYES } from './useSeenSign';

/** An emoji on a message, in its menu and in the full set, standing still (`lib/emojiMotion` plays it): as this device
 *  draws it, or a picture where it cannot. The eyes are our own. Drawn large and scaled down, so it is sharp while it grows. */
export function Drawing({ emoji, size = 18 }: { emoji: string; size?: number }) {
  const home = useRef<HTMLSpanElement>(null);
  // Gone from the page, with its row or its chat: what flies for it goes too.
  useLayoutEffect(() => {
    const el = home.current;
    return () => { if (el) stopEmoji(el); };
  }, []);
  return (
    <span ref={home} data-drawing={emoji} className="relative block shrink-0 leading-none" style={{ width: size, height: size }}>
      <span
        data-glyph=""
        className="absolute left-1/2 top-1/2"
        style={{ width: DRAWN, height: DRAWN, margin: -DRAWN / 2, transform: `scale(${size / DRAWN})` }}
      >
        {emoji === SEEN_EYES ? <Eyes /> : <Glyph emoji={emoji} />}
      </span>
    </span>
  );
}

type Stills = typeof import('../../lib/emojiStills');
let stills: Stills | null = null;
function Glyph({ emoji }: { emoji: string }) {
  const [pictures, setPictures] = useState(stills);
  const draws = systemDraws(emoji);
  useEffect(() => {
    if (draws || pictures) return undefined;
    let here = true;
    void import('../../lib/emojiStills').then((module) => {
      stills = module;
      if (here) setPictures(module);
    }, () => undefined);
    return () => { here = false; };
  }, [draws, pictures]);
  const still = draws ? undefined : pictures?.stillOf(emoji);
  if (still) return <img src={still} alt="" draggable={false} className="size-full" />;
  const { size, shift } = glyphFit();
  return (
    // In the middle also where the font makes it wider than it is high.
    <span className="flex size-full items-center justify-center whitespace-nowrap" style={{ font: `${size}px/${DRAWN}px ${EMOJI_FONT}`, transform: `translateY(${shift}px)` }}>
      {emoji}
    </span>
  );
}

/** The eyes look at the words they belong to, down to the right. Their pupils are one layer, for they turn together. */
function Eyes() {
  const id = useId();
  const [white, iris] = [`${id}w`, `${id}i`];
  const [x, y] = EYES.rest;
  const layer = 'absolute inset-0 size-full overflow-visible';
  return (
    <>
      <svg viewBox="0 0 36 36" aria-hidden="true" className={layer}>
        <radialGradient id={white} cx="0.47" cy="0.5" r="0.54">
          <stop offset="0.72" stopColor="var(--emoji-eye)" />
          <stop offset="1" stopColor="var(--emoji-eye-edge)" />
        </radialGradient>
        {[8.6, 27.4].map((cx) => <ellipse key={cx} cx={cx} cy={18} rx={7.7} ry={13.4} fill={`url(#${white})`} stroke="var(--emoji-eye-line)" strokeWidth={0.7} />)}
      </svg>
      <svg viewBox="0 0 36 36" aria-hidden="true" data-pupils="" className={layer}>
        <radialGradient id={iris}>
          <stop offset="0.5" stopColor="var(--emoji-iris)" />
          <stop offset="1" stopColor="var(--emoji-iris-edge)" />
        </radialGradient>
        {[8.6, 27.4].map((cx) => (
          <g key={cx} transform={`translate(${cx + x * DRAWN} ${18 + y * DRAWN})`}>
            <circle r={5} fill={`url(#${iris})`} />
            <circle r={3.1} fill="var(--emoji-pupil)" />
            <circle cx={-1.6} cy={-1.8} r={1.35} fill="var(--emoji-eye)" />
          </g>
        ))}
      </svg>
    </>
  );
}
