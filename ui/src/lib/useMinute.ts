import { useEffect, useState } from 'react';
import { startVisibleTicker } from './useVisibleNow';

const minuteNow = () => Math.floor(Date.now() / 60_000);

/**
 * The minute it is now, moving on as minutes pass: what a list of memoized rows passes them so their
 * "3 minutes ago" moves on with the clock, rather than only when something else redraws the list.
 * Pauses while the document is hidden and catches up immediately when it becomes visible again.
 */
export function useMinute(): number {
  const [minute, setMinute] = useState(minuteNow);
  useEffect(() => startVisibleTicker(() => setMinute(minuteNow()), 15_000), []);
  return minute;
}
