import { useEffect, useLayoutEffect, useMemo, type ReactNode } from 'react';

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
import { setShownExperiments } from '../lib/experimentsChanged';
import { setVoiceReader } from '../lib/voiceConsent';

export const InstanceAuthorizationProvider = ({
  session,
  provisional = false,
  children,
}: {
  session: SessionInfo;
  provisional?: boolean;
  children: ReactNode;
}) => {
  const value = useMemo<InstanceAuthorizationValue>(() => {
    if (!session.remote) {
      return {
        remote: false,
        instanceKind: session.instance_kind,
        instanceRole: session.instance_role ?? 'owner',
        capabilities: session.capabilities ?? OWNER_INSTANCE_CAPABILITIES,
        ownsInstance: true,
        readerPrincipal: session.author_id ?? null,
        provisional,
        reviseLatest: session.revise_latest === true,
        letters: session.letters === true,
      };
    }
    if (!session.authenticated || session.authorization_state !== 'current') {
      return {
        remote: true,
        instanceKind: null,
        instanceRole: null,
        capabilities: DENIED_INSTANCE_CAPABILITIES,
        reviseLatest: false,
        letters: false,
      };
    }
    return {
      remote: true,
      instanceKind: session.instance_kind,
      instanceRole: session.instance_role,
      capabilities: session.capabilities,
      ownsInstance: session.owns_instance,
      readerPrincipal: session.author_id ?? null,
      provisional,
      reviseLatest: session.revise_latest === true,
      letters: session.letters === true,
    };
  }, [provisional, session]);

  // Local snapshots are stored per reader, so they follow the same answer: known
  // while this boundary is mounted with a principal, unknown otherwise.
  const principal = value.readerPrincipal ?? null;
  useEffect(() => {
    setLocalSnapshotPrincipal(principal);
    return () => setLocalSnapshotPrincipal(null);
  }, [principal]);

  // After the reader is known: a new one has the answer about voice of its own.
  const mayChat = value.capabilities.can_chat;
  useEffect(() => {
    setVoiceReader(mayChat);
    return () => setVoiceReader(undefined);
  }, [mayChat, principal]);

  const reviseLatest = value.reviseLatest === true;
  useLayoutEffect(() => {
    setShownExperiments({ revise_latest: reviseLatest });
    return () => setShownExperiments(null);
  }, [reviseLatest]);

  return (
    <InstanceAuthorizationContext.Provider value={value}>
      {children}
    </InstanceAuthorizationContext.Provider>
  );
};
