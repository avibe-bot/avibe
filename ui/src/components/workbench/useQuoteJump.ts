// A tap on a quote goes to the quoted message, and one button brings the reader back to where he was.
import { useCallback, useEffect, useRef, useState, type RefObject } from 'react';

import { isElementPartlyInScrollViewport } from '../../lib/messageRevision';

/** `away`: the jump has landed, and where he came from is out of sight. Only then is there a way back to offer. */
type Way = { session: string; from: string; to: string; away: boolean };

export function useQuoteJump({ sessionId, goTo, jumpTarget, scrollRef }: {
  sessionId: string;
  goTo?: (messageId: string) => void;
  /** The message a jump is on its way to; null once it has landed. */
  jumpTarget: string | null;
  scrollRef: RefObject<HTMLElement | null>;
}) {
  const [way, setWay] = useState<Way | null>(null);
  const mine = way?.session === sessionId ? way : null;
  const { from = null, to = null, away = false } = mine ?? {};
  const open = useCallback((at: string, quoted: string) => {
    setWay({ session: sessionId, from: at, to: quoted, away: false });
    goTo?.(quoted);
  }, [goTo, sessionId]);
  /** He went somewhere else by another road. */
  const forget = useCallback(() => setWay(null), []);
  const back = useCallback(() => {
    setWay(null);
    if (from) goTo?.(from);
  }, [goTo, from]);

  const inSight = useCallback(() => {
    const scroller = scrollRef.current;
    const row = from ? scroller?.querySelector(`[data-message-id="${CSS.escape(from)}"]`) ?? null : null;
    return isElementPartlyInScrollViewport(row, scroller);
  }, [from, scrollRef]);
  const travelling = useRef<string | null>(null);
  useEffect(() => {
    const landed = jumpTarget === null ? travelling.current : null;
    travelling.current = jumpTarget;
    if (!landed || !to || away) return;
    // A short way, with the answer still in sight, needs none back. Nor does a jump that went elsewhere.
    setWay((held) => (held && landed === held.to && !inSight() ? { ...held, away: true } : null));
  }, [jumpTarget, to, away, inSight]);
  // He scrolled back by himself: the button has nothing left to do.
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!away || !scroller) return undefined;
    const look = () => {
      if (inSight()) setWay(null);
    };
    scroller.addEventListener('scroll', look, { passive: true });
    return () => scroller.removeEventListener('scroll', look);
  }, [away, inSight, scrollRef]);
  return { open: goTo ? open : undefined, back: away ? back : null, forget };
}
