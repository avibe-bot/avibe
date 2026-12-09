import { useCallback, useEffect, useState } from 'react';

import {
  useApi,
  type AvaultAuthorizationStatus,
  type SystemCredentialsHealth,
} from '@/context/ApiContext';

import { useDocumentVisible } from './pageActivity';

const IDLE_POLL_MS = 15_000;
const APPROVAL_POLL_MS = 1500;

export interface CredentialApprovalFailure {
  reason: string;
}

/**
 * Controller-owned 3-state platform credential health (`GET /api/health`).
 *
 * Reading never triggers custody I/O or macOS prompts. When a platform is paused
 * waiting for a one-time Mac permission, `approveMacPermission` runs the existing
 * explicit approval endpoint and polls briefly until recovery completes,
 * preserving failed attempt reasons so the card can show recovery guidance.
 */
export function useSystemCredentialsHealth() {
  const api = useApi();
  const visible = useDocumentVisible();
  const [health, setHealth] = useState<SystemCredentialsHealth | null>(null);
  const [approvalRunning, setApprovalRunning] = useState(false);
  const [approvalFailure, setApprovalFailure] = useState<CredentialApprovalFailure | null>(null);

  const applyHealth = useCallback((next: SystemCredentialsHealth | null | undefined) => {
    if (!next) return;
    setHealth(next);
    if (next.state !== 'needs_mac_approval') {
      setApprovalRunning(false);
      setApprovalFailure(null);
    }
  }, []);

  const refresh = useCallback(async () => {
    if (typeof api.getSystemCredentialsHealth !== 'function') return;
    try {
      applyHealth(await api.getSystemCredentialsHealth());
    } catch {
      // Keep the last known status on transient transport errors.
    }
  }, [api, applyHealth]);

  const applyAuthorizationStatus = useCallback(
    (status: AvaultAuthorizationStatus | null | undefined): boolean => {
      if (!status) {
        setApprovalRunning(false);
        return false;
      }
      if (status.attempt?.state === 'running') {
        return true;
      }
      if (status.attempt?.state === 'failed') {
        setApprovalFailure({ reason: status.attempt.reason || 'failed' });
      } else if (status.login_session_state === 'stale_login_session') {
        setApprovalFailure({ reason: 'stale_login_session' });
      } else {
        setApprovalFailure(null);
      }
      setApprovalRunning(false);
      return false;
    },
    [],
  );

  useEffect(() => {
    if (!visible || typeof api.getSystemCredentialsHealth !== 'function') return;
    let alive = true;
    const read = () => {
      Promise.resolve(api.getSystemCredentialsHealth())
        .then((next) => {
          if (alive) applyHealth(next);
        })
        .catch(() => undefined);
    };
    read();
    const timer = window.setInterval(read, IDLE_POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [api, applyHealth, visible]);

  useEffect(() => {
    if (!approvalRunning) return;
    let alive = true;
    const poll = () => {
      if (typeof api.getAvaultAuthorization === 'function') {
        Promise.resolve(api.getAvaultAuthorization())
          .then((status) => {
            if (!alive || !status) return;
            if (!applyAuthorizationStatus(status)) {
              void refresh();
            }
          })
          .catch(() => undefined);
      }
      if (typeof api.getSystemCredentialsHealth === 'function') {
        Promise.resolve(api.getSystemCredentialsHealth())
          .then((next) => {
            if (alive) applyHealth(next);
          })
          .catch(() => undefined);
      }
    };
    const timer = window.setInterval(poll, APPROVAL_POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [api, applyAuthorizationStatus, applyHealth, approvalRunning, refresh]);

  const approveMacPermission = useCallback(async () => {
    if (typeof api.authorizeAvault !== 'function') return;
    setApprovalFailure(null);
    setApprovalRunning(true);
    try {
      const result = await api.authorizeAvault();
      if (!applyAuthorizationStatus(result)) {
        await refresh();
      }
    } catch {
      setApprovalFailure({ reason: 'failed' });
      setApprovalRunning(false);
    }
  }, [api, applyAuthorizationStatus, refresh]);

  return { health, refresh, approvalRunning, approvalFailure, approveMacPermission };
}
