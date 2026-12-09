import { useCallback, useEffect, useState } from 'react';

import { useApi, type SystemCredentialsHealth } from '@/context/ApiContext';

import { useDocumentVisible } from './pageActivity';

const IDLE_POLL_MS = 15_000;
const APPROVAL_POLL_MS = 1500;

/**
 * Controller-owned 3-state platform credential health (`GET /api/health`).
 *
 * Reading never triggers custody I/O or macOS prompts. When a platform is paused
 * waiting for a one-time Mac permission, `approveMacPermission` runs the existing
 * explicit approval endpoint and polls briefly until recovery completes.
 */
export function useSystemCredentialsHealth() {
  const api = useApi();
  const visible = useDocumentVisible();
  const [health, setHealth] = useState<SystemCredentialsHealth | null>(null);
  const [approvalRunning, setApprovalRunning] = useState(false);

  const refresh = useCallback(async () => {
    if (typeof api.getSystemCredentialsHealth !== 'function') return;
    try {
      const next = await api.getSystemCredentialsHealth();
      if (next !== null) setHealth(next);
    } catch {
      // Keep the last known status on transient transport errors.
    }
  }, [api]);

  useEffect(() => {
    if (!visible || typeof api.getSystemCredentialsHealth !== 'function') return;
    let alive = true;
    const read = () => {
      Promise.resolve(api.getSystemCredentialsHealth())
        .then((next) => {
          if (alive && next) setHealth(next);
        })
        .catch(() => undefined);
    };
    read();
    const timer = window.setInterval(read, IDLE_POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [api, visible]);

  useEffect(() => {
    if (!approvalRunning) return;
    let alive = true;
    const poll = () => {
      if (typeof api.getAvaultAuthorization === 'function') {
        Promise.resolve(api.getAvaultAuthorization())
          .then((status) => {
            if (!alive || !status) return;
            if (status.attempt?.state !== 'running') {
              setApprovalRunning(false);
              void refresh();
            }
          })
          .catch(() => undefined);
      }
      if (typeof api.getSystemCredentialsHealth === 'function') {
        Promise.resolve(api.getSystemCredentialsHealth())
          .then((next) => {
            if (!alive || !next) return;
            setHealth(next);
            if (next.state !== 'needs_mac_approval') {
              setApprovalRunning(false);
            }
          })
          .catch(() => undefined);
      }
    };
    const timer = window.setInterval(poll, APPROVAL_POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [api, approvalRunning, refresh]);

  const approveMacPermission = useCallback(async () => {
    if (typeof api.authorizeAvault !== 'function') return;
    setApprovalRunning(true);
    try {
      const result = await api.authorizeAvault();
      if (result?.attempt?.state !== 'running') {
        setApprovalRunning(false);
        await refresh();
      }
    } catch {
      setApprovalRunning(false);
    }
  }, [api, refresh]);

  return { health, refresh, approvalRunning, approveMacPermission };
}
