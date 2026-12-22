import { useEffect, useState } from 'react';

import { REVISING_CEILING_MS } from './messageRevision';

/**
 * Whether a message's `revising` operation key is currently active on the UI.
 * Drops locally after `REVISING_CEILING_MS` (30 s) if the server never cleared it.
 */
export function useRevisingActive(
  revising: string | null | undefined,
  withdrawn: boolean,
  enabled: boolean,
): boolean {
  const activeKey =
    enabled && !withdrawn && typeof revising === 'string' && revising.length > 0
      ? revising
      : null;
  const [expiredKey, setExpiredKey] = useState<string | null>(null);

  useEffect(() => {
    if (!activeKey) return undefined;
    const timer = window.setTimeout(() => {
      setExpiredKey(activeKey);
    }, REVISING_CEILING_MS);
    return () => {
      window.clearTimeout(timer);
    };
  }, [activeKey]);

  return Boolean(activeKey && activeKey !== expiredKey);
}
