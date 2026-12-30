// Plays one sample at a time. A tap on the one that speaks stops it; any other tap speaks that one.
import { useCallback, useEffect, useRef, useState } from 'react';

import { leaveSound, takeSound } from '../../../lib/oneSound';

export function useVoicePlayer() {
  const [playing, setPlaying] = useState<string | null>(null);
  const [failed, setFailed] = useState<string | null>(null);
  const audio = useRef<HTMLAudioElement | null>(null);
  // Which tap a sound belongs to: what an earlier one reports later (it was cut off) is not this one's failure.
  const turn = useRef(0);

  const stop = useCallback(() => {
    turn.current += 1;
    audio.current?.pause();
    setPlaying(null);
    setFailed(null);
  }, []);
  useEffect(() => () => {
    stop();
    leaveSound(stop);
  }, [stop]);

  /** Must run in the tap itself: WebKit lets a sound out only there. */
  const play = (id: string, src: string) => {
    stop();
    takeSound(stop);
    const mine = turn.current;
    const settle = (broke: boolean) => () => {
      if (turn.current !== mine) return;
      setPlaying(null);
      if (broke) setFailed(id);
    };
    // The bars begin with the finger, the sound a moment later.
    setPlaying(id);
    const sound = (audio.current ??= new Audio());
    sound.onended = settle(false);
    sound.onerror = settle(true);
    sound.src = src;
    void sound.play().catch(settle(true));
  };

  return { playing, failed, play, stop };
}
