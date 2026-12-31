import { ADDRESS_RETIRED_EVENT, handleAddressRetiredFrame } from '../addressRetired';
import { announceExperimentsChanged } from '../experimentsChanged';
import { setLiveSessionTitle } from '../liveSessionTitles';
import { applyLocalStoreBotsChanged, applyLocalStoreSessionActivity, recordLocalStoreStreamRow } from '../localStore';
import { isLocalStoreSyncActive, runLocalStoreVisibilityCheck, syncLocalStoreRoom } from '../localStore/sync';
import { reportRemoteAuthorizationState, type RemoteAuthorizationState } from '../remoteAuth';
import { rereadVoiceConsent } from '../voiceConsent';
import type { ApiTransport } from './transport';
import type {
  HarnessRunStatus,
  InboxSession,
  TunnelQualitySnapshot,
  WorkbenchEventEnvelope,
  WorkbenchEventHandlers,
  WorkbenchMessage,
} from './types';

export type SessionActivityPayload = Parameters<NonNullable<WorkbenchEventHandlers['onSessionActivity']>>[0];
export type InboxUnreadChangedPayload = Parameters<NonNullable<WorkbenchEventHandlers['onInboxUnreadChanged']>>[0];
export type AuthorizationChangedPayload = Parameters<NonNullable<WorkbenchEventHandlers['onAuthorizationChanged']>>[0];

export type WorkbenchEventListenersDeps = {
  source: EventSource;
  isActiveSource: () => boolean;
  transport: ApiTransport;
  clearSessionDraftCaches: (sessionId: string) => void;
  noteStreamFrame: (kind: 'heartbeat' | 'other') => void;
  parseEnvelope: <T>(raw: string) => WorkbenchEventEnvelope<T> | null;
  dispatch: (fn: (handlers: WorkbenchEventHandlers) => void) => void;
  applyAuthorizationChange: (data: AuthorizationChangedPayload, envelope?: WorkbenchEventEnvelope) => Promise<void>;
  onBridgeStatus: (connected: boolean, envelope: WorkbenchEventEnvelope<{ connected: boolean }>) => void;
};

export function attachWorkbenchDomainEventListeners(deps: WorkbenchEventListenersDeps): void {
  const {
    source,
    isActiveSource,
    transport,
    clearSessionDraftCaches,
    noteStreamFrame,
    parseEnvelope,
    dispatch,
    applyAuthorizationChange,
    onBridgeStatus,
  } = deps;

  source.addEventListener('authorization.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<AuthorizationChangedPayload>(e.data);
    if (!envelope) return;
    void applyAuthorizationChange(envelope.data, envelope);
  });

  source.addEventListener('projects.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<Record<string, never>>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/projects') || path.startsWith('/api/workbench/projects-bootstrap'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onProjectsChanged?.();
    });
  });

  source.addEventListener('bots.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ handle?: string; order_only?: boolean }>(e.data);
    if (!envelope) return;
    const orderOnly = envelope.data?.order_only === true;
    // A Bot is Agent metadata (D1), so the Agents reads carry it too.
    // Recency-only reorders (`order_only: true`, from user messages) do not change
    // routes, so keep cached session routes warm instead of flashing a skeleton.
    transport.clearReadCacheMatching((path) =>
      path.startsWith('/api/bots')
      || (!orderOnly && (path.startsWith('/api/agents') || path.startsWith('/api/sessions'))),
    );
    if (!orderOnly) applyLocalStoreBotsChanged(envelope.data?.handle);
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onBotsChanged?.(envelope.data ?? {});
    });
  });

  source.addEventListener('notifications.preferences.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<unknown>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/notifications') || path.startsWith('/api/inbox'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onNotificationPreferencesChanged?.();
    });
  });

  source.addEventListener('todos.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ session_id?: string }>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/todos'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onTodosChanged?.(envelope.data ?? {});
    });
  });

  source.addEventListener('keeps.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<Record<string, never>>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/keeps'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onKeepsChanged?.();
    });
  });

  source.addEventListener('experiments.changed', () => {
    if (isActiveSource()) noteStreamFrame('other');
    announceExperimentsChanged();
  });

  source.addEventListener('voice.consent.updated', () => {
    if (isActiveSource()) noteStreamFrame('other');
    rereadVoiceConsent();
  });

  source.addEventListener(ADDRESS_RETIRED_EVENT, (e: MessageEvent) => {
    handleAddressRetiredFrame(e.data);
  });

  source.addEventListener('remote.authorization', (e: MessageEvent) => {
    if (isActiveSource()) noteStreamFrame('other');
    try {
      const payload = JSON.parse(e.data) as { state?: RemoteAuthorizationState };
      if (payload.state) reportRemoteAuthorizationState(payload.state);
    } catch (err) {
      console.error('[workbench-events] remote authorization parse failed', err, e.data);
    }
  });

  source.addEventListener('message.new', (e: MessageEvent) => {
    const envelope = parseEnvelope<WorkbenchMessage>(e.data);
    if (!envelope) return;
    if (envelope.data.session_id) {
      transport.clearSessionReadCache(envelope.data.session_id);
    } else {
      transport.clearReadCacheMatching((path) => path.startsWith('/api/inbox') || path.startsWith('/api/sessions'));
    }
    void recordLocalStoreStreamRow(envelope.data);
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onMessageNew?.(envelope.data);
    });
  });

  source.addEventListener('message.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<WorkbenchMessage>(e.data);
    if (!envelope?.data.session_id) return;
    transport.clearSessionReadCache(envelope.data.session_id, 'session');
    void recordLocalStoreStreamRow(envelope.data);
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onMessageUpdated?.(envelope.data);
    });
  });

  source.addEventListener('session.activity', (e: MessageEvent) => {
    const envelope = parseEnvelope<SessionActivityPayload>(e.data);
    if (!envelope) return;
    if (envelope.data.session_id) {
      transport.clearSessionReadCache(envelope.data.session_id);
      if (envelope.data.event === 'updated' && 'title' in envelope.data) {
        setLiveSessionTitle(envelope.data.session_id, envelope.data.title);
      }
      if (envelope.data.event === 'archived') {
        clearSessionDraftCaches(envelope.data.session_id);
      }
      if (envelope.data.event === 'archived' || envelope.data.event === 'restored') {
        transport.clearReadCacheMatching((path) => path.startsWith('/api/archived-chats'));
      }
      applyLocalStoreSessionActivity(envelope.data);
      if (envelope.data.event === 'moved' && isLocalStoreSyncActive()) {
        void runLocalStoreVisibilityCheck({ sessionIds: [envelope.data.session_id] });
      }
    } else {
      transport.clearReadCacheMatching((path) => path.startsWith('/api/inbox') || path.startsWith('/api/sessions'));
    }
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onSessionActivity?.(envelope.data);
    });
  });

  source.addEventListener('inbox.unread.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<InboxUnreadChangedPayload>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/inbox') || path.startsWith('/api/sessions'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onInboxUnreadChanged?.(envelope.data);
    });
  });

  source.addEventListener('inbox.session.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<InboxSession>(e.data);
    if (!envelope) return;
    transport.clearSessionReadCache(envelope.data.session_id);
    if (envelope.data.session_id && 'title' in envelope.data) {
      setLiveSessionTitle(envelope.data.session_id, envelope.data.title);
    }
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onInboxSessionUpdated?.(envelope.data);
    });
  });

  source.addEventListener('turn.start', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ session_id: string }>(e.data);
    if (!envelope) return;
    transport.clearSessionReadCache(envelope.data.session_id, 'session-and-projects');
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onTurnStart?.(envelope.data);
    });
  });

  source.addEventListener('turn.end', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ session_id: string }>(e.data);
    if (!envelope) return;
    transport.clearSessionReadCache(envelope.data.session_id, 'session-and-projects');
    if (envelope.data.session_id && isLocalStoreSyncActive()) {
      void syncLocalStoreRoom(envelope.data.session_id);
    }
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onTurnEnd?.(envelope.data);
    });
  });

  source.addEventListener('session.status', (e: MessageEvent) => {
    const envelope = parseEnvelope<{
      session_id: string;
      agent_status: 'idle' | 'running' | 'failed';
    }>(e.data);
    if (!envelope) return;
    transport.clearSessionReadCache(envelope.data.session_id, 'session-and-projects');
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onSessionStatus?.(envelope.data);
    });
  });

  source.addEventListener('queue.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ session_id: string }>(e.data);
    if (!envelope) return;
    transport.clearSessionReadCache(envelope.data.session_id, 'session');
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onQueueUpdated?.(envelope.data);
    });
  });

  source.addEventListener('definitions.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<{ definition_type?: string }>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/harness'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onDefinitionsUpdated?.(envelope.data);
    });
  });

  source.addEventListener('runs.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<{
      run_id: string;
      status: HarnessRunStatus;
      run_type?: string;
      session_id?: string;
      definition_id?: string;
      updated_at?: string;
      cancel_requested?: boolean;
    }>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/harness'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onRunsUpdated?.(envelope.data);
    });
  });

  source.addEventListener('vaults.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<{
      scope: string;
      request_id?: string;
      request_status?: string;
      grant_id?: string;
      grant_status?: string;
      secret_name?: string;
    }>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/vault/'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onVaultsUpdated?.(envelope.data);
    });
  });

  source.addEventListener('device_requests.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<Record<string, unknown>>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path === '/api/devices/requests/pending');
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onDeviceRequestsUpdated?.(envelope.data);
    });
  });

  source.addEventListener('mail.mailboxes.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<Record<string, unknown>>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/mail/mailboxes'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onMailboxesUpdated?.();
    });
  });

  source.addEventListener('mail.friends.updated', (e: MessageEvent) => {
    const envelope = parseEnvelope<Record<string, unknown>>(e.data);
    if (!envelope) return;
    transport.clearReadCacheMatching((path) => path.startsWith('/api/mail/friends') || path.startsWith('/api/inbox'));
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onFriendsUpdated?.();
    });
  });

  source.addEventListener('remote_access.quality.changed', (e: MessageEvent) => {
    const envelope = parseEnvelope<TunnelQualitySnapshot>(e.data);
    if (!envelope) return;
    dispatch((handlers) => {
      handlers.onAny?.(envelope);
      handlers.onRemoteAccessQuality?.(envelope.data);
    });
  });

  source.addEventListener('workbench.events.bridge.status', (e: MessageEvent) => {
    if (!isActiveSource()) return;
    const envelope = parseEnvelope<{ connected: boolean }>(e.data);
    if (!envelope) return;
    onBridgeStatus(envelope.data.connected, envelope);
  });
}
