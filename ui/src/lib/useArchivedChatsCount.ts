import { useCallback, useContext, useEffect, useRef, useState } from 'react';

import { ApiContext } from '../context/apiContextInstance';

/**
 * Live count of archived chats for the quiet "Archived · N" footer row.
 * Reads only ``GET /api/archived-chats?limit=0`` (never the full list).
 * Returns ``null`` before the first valid answer so the row stays hidden while
 * unknown; once a valid count is known, a transient failed re-read keeps the
 * last known number instead of making the entry vanish (authorization changes
 * still clear it immediately).
 */
export function useArchivedChatsCount(): number | null {
  const api = useContext(ApiContext);
  const [count, setCount] = useState<number | null>(null);
  const generationRef = useRef(0);

  const readCount = useCallback(() => {
    if (!api || typeof api.listArchivedChats !== 'function') return;
    const generation = ++generationRef.current;
    void api
      .listArchivedChats({ limit: 0, cache: false, handleError: false })
      .then((res) => {
        if (generation !== generationRef.current) return;
        if (typeof res?.total === 'number' && Number.isFinite(res.total)) {
          setCount(Math.max(0, res.total));
        }
      })
      .catch(() => {
        // Keep the last confirmed count on a transient failure (remains null
        // if no valid answer has landed yet).
      });
  }, [api]);

  useEffect(() => {
    readCount();
    if (!api || typeof api.connectWorkbenchEvents !== 'function') return;
    const disconnect = api.connectWorkbenchEvents({
      onAuthorizationChanged: () => {
        generationRef.current += 1;
        setCount(null);
        readCount();
      },
      onProjectsChanged: () => {
        readCount();
      },
      onSessionActivity: (data) => {
        if (data.event === 'archived' || data.event === 'restored') {
          readCount();
        }
      },
      onConnected: () => {
        readCount();
      },
    });
    return () => {
      generationRef.current += 1;
      disconnect();
    };
  }, [api, readCount]);

  return count;
}
