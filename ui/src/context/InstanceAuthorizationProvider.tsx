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
import { tellTopicListSwitch } from '../lib/topicList/switchStore';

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
        readerPrincipal: session.author_id ?? null,
        provisional,
        reviseLatest: session.revise_latest === true,
        topicList: session.topic_list === true,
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
        topicList: false,
        letters: false,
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
      topicList: session.topic_list === true,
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

  // For the list's provider, which stands above this boundary. A layout effect: the
  // list's readers ask for it in theirs after paint, and it turns over in this frame.
  const topicList = value.topicList === true;
  const reviseLatest = value.reviseLatest === true;
  useLayoutEffect(() => tellTopicListSwitch(topicList), [topicList]);
  useLayoutEffect(() => {
    setShownExperiments({ revise_latest: reviseLatest, topic_list: topicList });
    return () => setShownExperiments(null);
  }, [reviseLatest, topicList]);

  return (
    <InstanceAuthorizationContext.Provider value={value}>
      {children}
    </InstanceAuthorizationContext.Provider>
  );
};
