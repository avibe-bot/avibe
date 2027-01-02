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
import {
  invalidateConfirmedHomeIdentity,
  LOCAL_HOME_MARK,
  ownerKeyOf,
  recordLiveAuthSession,
} from '../lib/homeIdentity';
import { setShownExperiments } from '../lib/experimentsChanged';
import { setVoiceReader } from '../lib/voiceConsent';

// Count of mounted providers in this document so React StrictMode's synchronous
// mount -> cleanup -> remount replay and AuthGuard's `key={shellEpoch}` remount
// never invalidate a live session right before it commits. Only a genuine
// unmount that leaves zero mounted providers invalidates confirmation.
let mountedProviders = 0;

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
      const localPrincipal = session.author_id ?? null;
      const canChat = (session.capabilities ?? OWNER_INSTANCE_CAPABILITIES).can_chat;
      return {
        remote: false,
        instanceKind: session.instance_kind,
        instanceRole: session.instance_role ?? 'owner',
        capabilities: session.capabilities ?? OWNER_INSTANCE_CAPABILITIES,
        ownsInstance: true,
        readerPrincipal: localPrincipal,
        homeMark: canChat ? (session.home_mark || LOCAL_HOME_MARK) : null,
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
        homeMark: null,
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
      homeMark: session.home_mark ?? null,
      provisional,
      reviseLatest: session.revise_latest === true,
      letters: session.letters === true,
    };
  }, [provisional, session]);

  // Local snapshots, local store, and voice takes are scoped by BOTH homeMark
  // and principal when homeMark is known (``hm1.<...>\0remote:<sub>``).
  const principal = value.readerPrincipal ?? null;
  const homeMark = value.homeMark ?? null;
  const storageOwner = principal && homeMark && homeMark !== LOCAL_HOME_MARK
    ? ownerKeyOf({ homeMark, principal })
    : principal;
  useEffect(() => {
    setLocalSnapshotPrincipal(storageOwner);
    return () => setLocalSnapshotPrincipal(null);
  }, [storageOwner]);

  // SENDING identity: confirmed ONLY when this session came from a live
  // current /api/session (provisional === false), NEVER from a boot record.
  useEffect(() => {
    if (provisional) {
      invalidateConfirmedHomeIdentity();
      return;
    }
    recordLiveAuthSession(session);
  }, [provisional, session]);
  useEffect(() => {
    mountedProviders += 1;
    return () => {
      mountedProviders = Math.max(0, mountedProviders - 1);
      queueMicrotask(() => {
        if (mountedProviders === 0) {
          invalidateConfirmedHomeIdentity();
        }
      });
    };
  }, []);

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
