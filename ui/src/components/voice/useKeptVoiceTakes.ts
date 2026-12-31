import { useEffect, useReducer, useState } from 'react';

import {
  heldVoiceTakes,
  isVoiceTakeDeleted,
  isVoiceTakeLanding,
  isVoiceTakeLive,
  readVoiceTakes,
  subscribeVoiceTakes,
  voiceTakeFreed,
  type VoiceTake,
} from '@/lib/voiceTakeStore';

type UseKeptVoiceTakesOptions = {
  includeRetrying?: (id: string) => boolean;
  subscribeRetries?: (listener: () => void) => () => void;
};

/** The kept takes for `target` that no live surface of this page holds, kept current. */
export function useKeptVoiceTakes(
  target: string | null,
  options?: UseKeptVoiceTakesOptions,
): VoiceTake[] {
  const includeRetrying = options?.includeRetrying;
  const subscribeRetries = options?.subscribeRetries;
  const [read, setRead] = useState<{ target: string; takes: VoiceTake[] } | null>(null);
  const [, refresh] = useReducer((count: number) => count + 1, 0);
  useEffect(() => {
    if (!target) return;
    let alive = true;
    const stop = new AbortController();
    const waiting = new Set<string>();
    const readTakes = () => {
      // A take another document holds (still recording or finalizing it, or recovering it) is
      // that document's; one this document is recovering stays, with its progress.
      void Promise.all([readVoiceTakes(target), heldVoiceTakes()]).then(([found, held]) => {
        if (!alive) return;
        setRead({
          target,
          takes: found.filter((take) => !held.has(take.id) || Boolean(includeRetrying?.(take.id))),
        });
        // It comes back here once that document lets go of it, or goes away without a word
        // (closed, crashed): wait on its lock rather than on a message it may never send.
        for (const take of found) {
          if (
            !held.has(take.id)
            || waiting.has(take.id)
            || isVoiceTakeLive(take.id)
            || Boolean(includeRetrying?.(take.id))
          ) {
            continue;
          }
          waiting.add(take.id);
          void voiceTakeFreed(take.id, stop.signal).then(() => {
            waiting.delete(take.id);
            if (alive) readTakes();
          });
        }
      });
    };
    const onTakeChange = () => {
      refresh();
      readTakes();
    };
    readTakes();
    const offTakes = subscribeVoiceTakes(onTakeChange);
    const offRetries = subscribeRetries?.(refresh);
    // Back to the page: another document (the pet, another tab) may have kept a take meanwhile.
    const onVisible = () => {
      if (document.visibilityState === 'visible') readTakes();
    };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('online', readTakes);
    return () => {
      alive = false;
      stop.abort();
      offTakes();
      offRetries?.();
      document.removeEventListener('visibilitychange', onVisible);
      window.removeEventListener('online', readTakes);
    };
  }, [target, includeRetrying, subscribeRetries]);
  const takes = read && read.target === target ? read.takes : [];
  return takes.filter((take) => !isVoiceTakeLive(take.id) && !isVoiceTakeLanding(take.id) && !isVoiceTakeDeleted(take.id));
}
