import { useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';

import { ApiContext } from './apiContextInstance';
import type { SessionInfo } from './ApiContext';
import {
  InstanceAuthorizationContext,
  type InstanceAuthorizationValue,
} from './InstanceAuthorizationContext';
import {
  DENIED_INSTANCE_CAPABILITIES,
  OWNER_INSTANCE_CAPABILITIES,
} from '../lib/sessionInfo';
import { setLocalSnapshotPrincipal } from '../lib/localSnapshots';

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

  // Refresh the session-derived mailbox gate whenever the owner switches mail on/off
  // (including in already-open windows where `mailbox` started as false).
  useEffect(() => {
    if (!isOwner || provisional || !api?.connectWorkbenchEvents || typeof api.getAuthSession !== 'function') {
      return undefined;
    }
    let alive = true;
    const refreshMailboxGate = () => {
      const mine = ++mailboxRefreshSeq.current;
      void api.getAuthSession().then(
        (next) => {
          if (!alive || mine !== mailboxRefreshSeq.current) return;
          const nextOwner = !next.remote
            ? (next.capabilities ?? OWNER_INSTANCE_CAPABILITIES).is_instance_owner === true
            : next.authenticated && next.authorization_state === 'current' && next.capabilities.is_instance_owner === true;
          const nextMailbox = 'mailbox' in next && next.mailbox === true;
          setMailboxOverride({ forSession: session, value: nextOwner && nextMailbox });
        },
        () => undefined,
      );
    };
    const unsubscribe = api.connectWorkbenchEvents({
      onMailStateUpdated: refreshMailboxGate,
    });
    return () => {
      alive = false;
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
