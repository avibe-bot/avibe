import { useCallback, useContext, useEffect, useRef, useState } from 'react';

import { ApiContext } from '../context/apiContextInstance';

/**
 * Live count of archived chats for the quiet "Archived · N" footer row.
 * Reads only ``GET /api/archived-chats?limit=0`` (never the full list) and
 * returns ``null`` while unknown, unavailable, or on error so the row stays
 * hidden until a real positive count is confirmed.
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
        const total = typeof res?.total === 'number' && Number.isFinite(res.total) ? Math.max(0, res.total) : null;
        setCount(total);
      })
      .catch(() => {
        if (generation !== generationRef.current) return;
        setCount(null);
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
