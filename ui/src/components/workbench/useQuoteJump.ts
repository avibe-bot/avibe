// A tap on a quote goes to the quoted message, and one button brings the reader back to where he was.
import { useCallback, useEffect, useState, type RefObject } from 'react';

import { isElementPartlyInScrollViewport } from '../../lib/messageRevision';

export function useQuoteJump({ sessionId, goTo, scrollRef }: {
  sessionId: string;
  goTo?: (messageId: string) => void;
  scrollRef: RefObject<HTMLElement | null>;
}) {
  const [from, setFrom] = useState<{ session: string; id: string } | null>(null);
  const origin = from?.session === sessionId ? from.id : null;
  const open = useCallback((at: string, quoted: string) => {
    setFrom({ session: sessionId, id: at });
    goTo?.(quoted);
  }, [goTo, sessionId]);
  const forget = useCallback(() => setFrom(null), []);
  const back = useCallback(() => {
    setFrom(null);
    if (origin) goTo?.(origin);
  }, [goTo, origin]);
  // He scrolled back by himself: the button has nothing left to do.
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!origin || !scroller) return undefined;
    let left = false;
    const look = () => {
      const row = scroller.querySelector(`[data-message-id="${CSS.escape(origin)}"]`);
      if (!isElementPartlyInScrollViewport(row, scroller)) left = true;
      else if (left) setFrom(null);
    };
    scroller.addEventListener('scroll', look, { passive: true });
    return () => scroller.removeEventListener('scroll', look);
  }, [origin, scrollRef]);
  return { open: goTo ? open : undefined, back: origin ? back : null, forget };
}
