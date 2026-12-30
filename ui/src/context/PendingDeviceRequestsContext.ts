import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, useSyncExternalStore } from 'react';

import { ApiError, useApi, type PendingDeviceRequest } from './ApiContext';
import { useInstanceAuthorization } from './InstanceAuthorizationContext';
import { getLinkedDeviceId, subscribeLinkedDeviceId } from '../lib/deviceLinkState';

/**
 * Pending alarm / reminder creation requests for the current viewer's own linked devices, shown
 * alongside Vault requests in the Inbox's 「待处理请求」 section (ui/design: inbox/device-requests/mobile).
 */
export interface PendingDeviceRequests {
  requests: PendingDeviceRequest[];
  /** The instance-assigned device_id for this iPhone once linked; null on desktop/web or before link settles. */
  currentDeviceId: string | null;
  refresh: () => void;
  forget: (requestId: string) => void;
}

const sameRequests = (a: PendingDeviceRequest[], b: PendingDeviceRequest[]) => JSON.stringify(a) === JSON.stringify(b);

const NONE: PendingDeviceRequests = { requests: [], currentDeviceId: null, refresh: () => {}, forget: () => {} };

export const PendingDeviceRequestsContext = createContext<PendingDeviceRequests>(NONE);

export const usePendingDeviceRequestsList = (): PendingDeviceRequests => useContext(PendingDeviceRequestsContext);

export function livePendingDeviceRequests(requests: PendingDeviceRequest[], now: number): PendingDeviceRequest[] {
  return requests.filter((request) => {
    const end = Date.parse(request.expires_at);
    const fire = Date.parse(request.fire_at);
    if (!Number.isNaN(end) && end <= now) return false;
    if (!Number.isNaN(fire) && fire <= now) return false;
    return true;
  });
}

export function usePendingDeviceRequestsSource(): PendingDeviceRequests {
  const api = useApi();
  const { capabilities } = useInstanceAuthorization();
  const enabled = capabilities.can_read_instance;
  const currentDeviceId = useSyncExternalStore(subscribeLinkedDeviceId, getLinkedDeviceId, () => null);
  const [requests, setRequests] = useState<PendingDeviceRequest[]>([]);
  const seq = useRef(0);

  const read = useCallback(() => {
    if (typeof api.getPendingDeviceRequests !== 'function') return Promise.resolve(null);
    const mine = (seq.current += 1);
    return api.getPendingDeviceRequests({ quiet: true }).then(
      (res) => (mine === seq.current && Array.isArray(res?.requests) ? res.requests : null),
      (err) => {
        if (mine !== seq.current) return null;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return [];
        return null;
      },
    );
  }, [api]);

  const load = useCallback(() => {
    if (!enabled) return;
    void read().then((next) => {
      if (next) setRequests((prev) => (sameRequests(prev, next) ? prev : next));
    });
  }, [enabled, read]);

  useEffect(() => {
    if (!enabled) return undefined;
    load();
    if (typeof api.connectWorkbenchEvents !== 'function') return undefined;
    return api.connectWorkbenchEvents({
      onConnected: load,
      onDeviceRequestsUpdated: load,
      onAuthorizationChanged: () => {
        seq.current += 1;
        setRequests([]);
        load();
      },
    });
  }, [api, enabled, load]);

  const forget = useCallback((requestId: string) => {
    setRequests((prev) => prev.filter((request) => request.id !== requestId));
  }, []);

  const visible = enabled ? requests : NONE.requests;
  return useMemo(
    () => ({ requests: visible, currentDeviceId, refresh: load, forget }),
    [visible, currentDeviceId, load, forget],
  );
}
