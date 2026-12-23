import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import { ApiContext } from './apiContextInstance';
import type { SessionInfo } from './ApiContext';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from './InstanceAuthorizationContext';
import { apiFetch } from '../lib/apiFetch';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
  normalizeSessionInfo,
} from '../lib/sessionInfo';
import { setLocalSnapshotPrincipal } from '../lib/localSnapshots';

const MAILBOX_GATE_RETRY_MS = 3000;

export const InstanceAuthorizationProvider = ({
  session,
  provisional = false,
  children,
}: {
  session: SessionInfo;
  provisional?: boolean;
  children: ReactNode;
}) => {
  const api = useContext(ApiContext);
  // Keyed to the current `session` object so any new session prop from AuthGuard
  // supersedes an earlier SSE-refreshed mailbox flag without synchronous setState-in-effect.
  const [mailboxOverride, setMailboxOverride] = useState<{ forSession: SessionInfo; value: boolean } | null>(null);
  const mailboxRefreshSeq = useRef(0);

  const isOwner = useMemo(() => {
    if (!session.remote) {
      const capabilities = session.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
      return capabilities.is_instance_owner === true;
    }
    if (!session.authenticated || session.authorization_state !== 'current') {
      return false;
    }
    return session.capabilities.is_instance_owner === true;
  }, [session]);

  // Refresh the session-derived mailbox gate quietly whenever the owner switches mail on/off
  // or the event stream reconnects (including in already-open windows where `mailbox` started false).
  // Aborts any in-flight read when a newer event arrives so quick off->on cannot settle on off;
  // on failure keeps what is known, shows no error, and retries once.
  useEffect(() => {
    if (!isOwner || provisional || !api?.connectWorkbenchEvents) {
      return undefined;
    }
    let alive = true;
    let activeController: AbortController | null = null;
    let retryTimer: number | null = null;

    const clearRetry = () => {
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
        retryTimer = null;
      }
    };

    const runRead = (canRetry: boolean) => {
      clearRetry();
      activeController?.abort();
      const controller = new AbortController();
      activeController = controller;
      const mine = ++mailboxRefreshSeq.current;
      void apiFetch('/api/session', {
        cache: 'no-store',
        signal: controller.signal,
        headers: { Accept: 'application/json' },
      })
        .then(async (res) => {
          if (!res.ok) throw new Error(`session_http_${res.status}`);
          const payload: unknown = await res.json();
          if (!payload || typeof payload !== 'object' || Array.isArray(payload)) {
            throw new Error('session_invalid_payload');
          }
          return normalizeSessionInfo(payload);
        })
        .then(
          (next) => {
            if (!alive || controller.signal.aborted || mine !== mailboxRefreshSeq.current) return;
            const nextOwner = !next.remote
              ? (next.capabilities ?? OWNER_INSTANCE_CAPABILITIES).is_instance_owner === true
              : next.authenticated && next.authorization_state === 'current' && next.capabilities.is_instance_owner === true;
            const nextMailbox = 'mailbox' in next && next.mailbox === true;
            setMailboxOverride({ forSession: session, value: nextOwner && nextMailbox });
          },
          () => {
            if (!alive || controller.signal.aborted || mine !== mailboxRefreshSeq.current) return;
            if (canRetry && retryTimer === null) {
              retryTimer = window.setTimeout(() => {
                retryTimer = null;
                runRead(false);
              }, MAILBOX_GATE_RETRY_MS);
            }
          },
        );
    };

    const unsubscribe = api.connectWorkbenchEvents({
      onMailStateUpdated: () => runRead(true),
      onConnected: () => runRead(true),
    });
    return () => {
      alive = false;
      clearRetry();
      activeController?.abort();
      unsubscribe();
    };
  }, [api, isOwner, provisional, session]);

  const sessionMailbox = 'mailbox' in session && session.mailbox === true;
  const effectiveMailbox = mailboxOverride?.forSession === session
    ? mailboxOverride.value
    : (sessionMailbox && isOwner);

  const value = useMemo<InstanceAuthorizationValue>(() => {
    if (!session.remote) {
      const capabilities = session.capabilities ?? OWNER_INSTANCE_CAPABILITIES;
      return {
        remote: false,
        instanceKind: session.instance_kind,
        instanceRole: session.instance_role ?? 'owner',
        capabilities,
        readerPrincipal: session.author_id ?? null,
        provisional,
        reviseLatest: session.revise_latest === true,
        mailboxEnabled: effectiveMailbox && capabilities.is_instance_owner === true,
      };
    }
    if (!session.authenticated || session.authorization_state !== 'current') {
      return {
        remote: true,
        instanceKind: null,
        instanceRole: null,
        capabilities: DENIED_INSTANCE_CAPABILITIES,
        reviseLatest: false,
        mailboxEnabled: false,
      };
    }
    return {
      remote: true,
      instanceKind: session.instance_kind,
      instanceRole: session.instance_role,
      capabilities: session.capabilities,
      readerPrincipal: session.author_id ?? null,
      provisional,
      reviseLatest: session.revise_latest === true,
      mailboxEnabled: effectiveMailbox && session.capabilities.is_instance_owner === true,
    };
  }, [effectiveMailbox, provisional, session]);

  // Local snapshots are stored per reader, so they follow the same answer: known
  // while this boundary is mounted with a principal, unknown otherwise.
  const principal = value.readerPrincipal ?? null;
  useEffect(() => {
    setLocalSnapshotPrincipal(principal);
    return () => setLocalSnapshotPrincipal(null);
  }, [principal]);

  return (
    <InstanceAuthorizationContext.Provider value={value}>
      {children}
    </InstanceAuthorizationContext.Provider>
  );
};
