import { useCallback, useEffect, useRef, useState } from 'react';

import {
  useApi,
  type AvaultAuthorizationStatus,
  type SystemCredentialsHealth,
} from '@/context/ApiContext';

import { useDocumentVisible } from './pageActivity';

const IDLE_POLL_MS = 15_000;
const APPROVAL_POLL_MS = 1500;
const HEALTH_SETTLE_MAX_MS = 10_000;

export interface CredentialApprovalFailure {
  reason: string;
}

export interface UseSystemCredentialsHealthOptions {
  enabled?: boolean;
}

/**
 * Controller- and UI-server-owned system credential health (`GET /api/health`).
 *
 * Reading never triggers custody I/O or macOS prompts. When a platform or remote
 * access is paused waiting for a one-time Mac permission, `approveMacPermission`
 * runs the existing explicit approval endpoint and polls briefly until recovery
 * completes (including a bounded post-success settle window so a 1–2 s health
 * refresh lag never snaps the UI back to "Paused"), preserving failed attempt
 * reasons so the surface can show recovery guidance.
 */
export function useSystemCredentialsHealth(options?: UseSystemCredentialsHealthOptions) {
  const enabled = options?.enabled ?? true;
  const api = useApi();
  const visible = useDocumentVisible();
  const [health, setHealth] = useState<SystemCredentialsHealth | null>(null);
  const [approvalRunning, setApprovalRunning] = useState(false);
  const [approvalFailure, setApprovalFailure] = useState<CredentialApprovalFailure | null>(null);
  const settleUntilRef = useRef<number | null>(null);

  const applyHealth = useCallback((next: SystemCredentialsHealth | null | undefined) => {
    if (!next) return;
    setHealth(next);
    if (next.state !== 'needs_mac_approval') {
      settleUntilRef.current = null;
      setApprovalRunning(false);
      setApprovalFailure(null);
    } else if (settleUntilRef.current !== null && Date.now() >= settleUntilRef.current) {
      settleUntilRef.current = null;
      setApprovalRunning(false);
    }
  }, []);

  const refresh = useCallback(async () => {
    if (!enabled || typeof api.getSystemCredentialsHealth !== 'function') return;
    try {
      applyHealth(await api.getSystemCredentialsHealth());
    } catch {
      // Keep the last known status on transient transport errors.
    }
  }, [api, applyHealth, enabled]);

  const applyAuthorizationStatus = useCallback(
    (status: AvaultAuthorizationStatus | null | undefined): boolean => {
      if (!status) {
        settleUntilRef.current = null;
        setApprovalRunning(false);
        return false;
      }
      if (status.attempt?.state === 'running') {
        return true;
      }
      if (status.attempt?.state === 'succeeded') {
        setApprovalFailure(null);
        // Hold the running state briefly while waiting for `/api/health` to leave
        // `needs_mac_approval`, preventing a 1–2 s controller lag from snapping back.
        settleUntilRef.current = Date.now() + HEALTH_SETTLE_MAX_MS;
        return false;
      }
      settleUntilRef.current = null;
      if (status.attempt?.state === 'failed') {
        setApprovalFailure({ reason: status.attempt.reason || 'failed' });
      } else if (status.login_session_state === 'stale_login_session') {
        setApprovalFailure({ reason: 'stale_login_session' });
      } else if (status.login_session_state === 'no_gui_session' || status.login_session_state === 'outside_gui_session') {
        setApprovalFailure({ reason: 'no_gui_session' });
      } else {
        setApprovalFailure(null);
      }
      setApprovalRunning(false);
      return false;
    },
    [],
  );

  useEffect(() => {
    if (!enabled || !visible || typeof api.getSystemCredentialsHealth !== 'function') return;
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
  }, [api, applyHealth, enabled, visible]);

  useEffect(() => {
    if (!enabled || !approvalRunning) return;
    let alive = true;
    const poll = () => {
      if (settleUntilRef.current !== null && Date.now() >= settleUntilRef.current) {
        settleUntilRef.current = null;
        setApprovalRunning(false);
        void refresh();
        return;
      }
      // Once the attempt succeeded, only poll `/api/health` until it clears.
      if (settleUntilRef.current === null && typeof api.getAvaultAuthorization === 'function') {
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
  }, [api, applyAuthorizationStatus, applyHealth, approvalRunning, enabled, refresh]);

  const approveMacPermission = useCallback(async () => {
    if (typeof api.authorizeAvault !== 'function') return;
    settleUntilRef.current = null;
    setApprovalFailure(null);
    setApprovalRunning(true);
    try {
      const result = await api.authorizeAvault();
      if (!applyAuthorizationStatus(result)) {
        await refresh();
      }
    } catch {
      settleUntilRef.current = null;
      setApprovalFailure({ reason: 'failed' });
      setApprovalRunning(false);
    }
  }, [api, applyAuthorizationStatus, refresh]);

  return { health, refresh, approvalRunning, approvalFailure, approveMacPermission };
}
