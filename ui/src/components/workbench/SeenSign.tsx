// "Seen" (ui/design: point): the eyes on the last message of the reader's side that went out to the model. The one
// fact they tell; not that somebody works on it, nor that an answer comes. When a face appears below that message
// they slide there and become it; without one they stay.
import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';

import { canAnimate, prefersReducedMotion } from '../../lib/motion';
import { SEEN_EYES, SEEN_PILL } from './useSeenSign';

/** The drawing alone, so that another one can take its place. */
function SeenEyes() {
  return <span className="text-[13px] leading-none">{SEEN_EYES}</span>;
}

/** On the inner top corner of the reader's bubble, straddling its edge. `live`: it has just been put there. */
export function SeenSign({ live }: { live: boolean }) {
  const { t } = useTranslation();
  const ref = useRef<HTMLSpanElement>(null);
  useLayoutEffect(() => {
    if (!live || !canAnimate(ref.current) || prefersReducedMotion()) return;
    ref.current.animate(
      [
        { transform: 'scale(0.3) rotate(-14deg)', opacity: 0 },
        { transform: 'scale(1.15) rotate(6deg)', opacity: 1, offset: 0.55 },
        { transform: 'none', opacity: 1 },
      ],
      { duration: 340, easing: 'cubic-bezier(0.2, 0.8, 0.2, 1)', fill: 'backwards' },
    );
    // Only as it is put there: a row drawn again later brings it back still.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return (
    <span
      ref={ref}
      data-seen-sign=""
      role="img"
      aria-label={t('chat.seen')}
      className={`pointer-events-none absolute -top-3 right-[calc(100%-14px)] z-10 select-none ${SEEN_PILL}`}
    >
      <SeenEyes />
    </span>
  );
}
