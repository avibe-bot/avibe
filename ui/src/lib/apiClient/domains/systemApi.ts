import type { UpdateControlRequest } from '../../../components/update/types';
import { apiFetch, withApiDeadline } from '../../apiFetch';
import { blockBootSessionRecording, settleSignOutBootSession } from '../../bootSession';
import { forgetLocalSnapshots } from '../../localSnapshots';
import type { SessionInfo } from '../../sessionInfo';
import { getExistingWebPushSubscription, getWebPushDeviceId } from '../../webPush';
import { ApiError, type ApiTransport } from '../transport';
import type {
  DesktopRemoteUpdateResult,
  LogEntry,
  LogSource,
  RemoteAccessStatus,
  StorageSlimCompactActionResult,
  StorageSlimOnlineActionResult,
  StorageSlimOnlineJob,
  StorageSlimStatusResponse,
  UpdateControlResult,
  UpgradeResult,
  VersionInfo,
} from '../types';

export type SystemApiDeps = {
  transport: ApiTransport;
  readAuthSession: (opts?: { quiet?: boolean }) => Promise<SessionInfo>;
};

export function createSystemApi({ transport, readAuthSession }: SystemApiDeps) {
  const {
    getJson,
    getCachedJson,
    requestJson,
    postJson,
  } = transport;

  return {
    doctor: (options: { deep?: boolean } = {}) =>
      postJson('/api/doctor', options.deep ? { deep: true } : {}),
    getStorageSlimStatus: async (
      options: { refresh?: boolean; signal?: AbortSignal } = {},
    ): Promise<StorageSlimStatusResponse> => {
      const path = options.refresh ? '/api/storage/slim?refresh=1' : '/api/storage/slim';
      const res = await apiFetch(path, options.signal ? { signal: options.signal } : undefined);
      const payload = await res.json().catch(() => null);
      if (!res.ok) {
        const message = typeof payload?.error === 'string' ? payload.error : `HTTP ${res.status}`;
        const code = typeof payload?.code === 'string' ? payload.code : null;
        throw new ApiError(message, res.status, code);
      }
      if (!payload || typeof payload !== 'object' || typeof payload.state !== 'string') {
        throw new ApiError('Invalid storage slim status response', res.status, null);
      }
      return payload as StorageSlimStatusResponse;
    },
    startStorageSlimOnline: async (): Promise<StorageSlimOnlineActionResult> => {
      const { res, payloadJson } = await requestJson(
        '/api/storage/slim/online',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        },
        '/api/storage/slim/online',
        { handleError: false },
      );
      if (res.ok) return payloadJson as StorageSlimOnlineActionResult;
      if (res.status === 409) {
        return {
          ok: false,
          code: typeof payloadJson?.code === 'string' ? payloadJson.code : undefined,
          error: typeof payloadJson?.error === 'string' ? payloadJson.error : undefined,
          online_job: payloadJson?.online_job as StorageSlimOnlineJob | undefined,
        };
      }
      throw new ApiError(
        typeof payloadJson?.error === 'string' ? payloadJson.error : `HTTP ${res.status}`,
        res.status,
        typeof payloadJson?.code === 'string' ? payloadJson.code : null,
      );
    },
    cancelStorageSlimOnline: async (): Promise<StorageSlimOnlineActionResult> => {
      const { res, payloadJson } = await requestJson(
        '/api/storage/slim/cancel',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        },
        '/api/storage/slim/cancel',
        { handleError: false },
      );
      if (res.ok) return payloadJson as StorageSlimOnlineActionResult;
      if (res.status === 409) {
        return {
          ok: false,
          code: typeof payloadJson?.code === 'string' ? payloadJson.code : undefined,
          error: typeof payloadJson?.error === 'string' ? payloadJson.error : undefined,
          online_job: payloadJson?.online_job as StorageSlimOnlineJob | undefined,
        };
      }
      throw new ApiError(
        typeof payloadJson?.error === 'string' ? payloadJson.error : `HTTP ${res.status}`,
        res.status,
        typeof payloadJson?.code === 'string' ? payloadJson.code : null,
      );
    },
    startStorageSlimCompact: async (): Promise<StorageSlimCompactActionResult> => {
      const { res, payloadJson } = await requestJson(
        '/api/storage/slim/compact',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}',
        },
        '/api/storage/slim/compact',
        { handleError: false },
      );
      if (res.ok) return payloadJson as StorageSlimCompactActionResult;
      if (res.status === 409) {
        return {
          ok: false,
          code: typeof payloadJson?.code === 'string' ? payloadJson.code : undefined,
          error: typeof payloadJson?.error === 'string' ? payloadJson.error : undefined,
          disk_free_bytes:
            typeof payloadJson?.disk_free_bytes === 'number' || payloadJson?.disk_free_bytes === null
              ? payloadJson.disk_free_bytes
              : undefined,
          disk_required_bytes: typeof payloadJson?.disk_required_bytes === 'number' ? payloadJson.disk_required_bytes : undefined,
          disk_shortfall_bytes: typeof payloadJson?.disk_shortfall_bytes === 'number' ? payloadJson.disk_shortfall_bytes : undefined,
        };
      }
      throw new ApiError(
        typeof payloadJson?.error === 'string' ? payloadJson.error : `HTTP ${res.status}`,
        res.status,
        typeof payloadJson?.code === 'string' ? payloadJson.code : null,
      );
    },
    getLogs: (
      lines = 500,
      source?: string,
    ): Promise<{ logs: LogEntry[]; total: number; source: string; sources: LogSource[] }> =>
      postJson<{ logs: LogEntry[]; total: number; source: string; sources: LogSource[] }>(
        '/api/logs',
        source ? { lines, source } : { lines },
      ),
    getVersion: (
      options?: { cache?: boolean; background?: boolean; signal?: AbortSignal },
    ): Promise<VersionInfo> => (options?.background
      ? withApiDeadline(10_000, options.signal, async (signal) => {
        const response = await apiFetch('/api/version', { signal });
        // Reconnect failures belong to the update status, not repeated toasts.
        if (!response.ok) throw new ApiError('Version read unavailable', response.status, null);
        const payload = await response.json();
        if (typeof payload?.current !== 'string') throw new Error('Invalid version response');
        return payload as VersionInfo;
      })
      : getCachedJson<VersionInfo>('/api/version', 10_000, options)),
    requestDesktopUpdate: async (
      targetVersion: string,
      options?: { confirmInterrupt?: boolean },
    ): Promise<DesktopRemoteUpdateResult> => {
      const { res, payloadJson } = await requestJson(
        '/api/desktop/update/request',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            target_version: targetVersion,
            confirm_interrupt: options?.confirmInterrupt ?? false,
          }),
        },
        '/api/desktop/update/request',
        { handleError: false },
      );
      if (!res.ok && !['not_desktop_managed', 'no_update_available', 'update_in_progress',
        'desktop_shell_unavailable', 'confirmation_required'].includes(payloadJson?.error)) {
        throw new ApiError('Desktop update request failed', res.status, payloadJson?.error ?? null);
      }
      return payloadJson as DesktopRemoteUpdateResult;
    },
    doUpgrade: async (
      options?: { confirmInterrupt: boolean; targetVersion?: string },
    ): Promise<UpgradeResult> => {
      if (!options) return postJson<UpgradeResult>('/api/upgrade', {});
      const { res, payloadJson } = await requestJson(
        '/api/upgrade',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            confirm_interrupt: options.confirmInterrupt,
            ...(options.targetVersion ? { target_version: options.targetVersion } : {}),
          }),
        },
        '/api/upgrade',
        { handleError: false },
      );
      if (!res.ok && payloadJson?.error !== 'confirmation_required') {
        throw new ApiError('Upgrade request failed', res.status, payloadJson?.error ?? null);
      }
      return payloadJson as UpgradeResult;
    },
    requestUpdateControl: async (
      action: UpdateControlRequest['action'],
      enabled?: boolean,
    ): Promise<UpdateControlResult> => {
      const path = action === 'check' ? '/api/update/check'
        : action === 'prereleases' ? '/api/update/prereleases' : '/api/update/auto-update';
      const { res, payloadJson } = await requestJson(
        path,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(action === 'check' ? {} : { enabled }),
        },
        path,
        { handleError: false },
      );
      if (!res.ok && typeof payloadJson?.error !== 'string') {
        throw new ApiError('Update request failed', res.status, null);
      }
      return payloadJson as UpdateControlResult;
    },
    browseDirectory: (
      path: string,
      showHidden?: boolean,
    ): Promise<{ ok: boolean; path?: string; parent?: string | null; dirs?: { name: string; path: string }[]; error?: string }> =>
      postJson('/api/browse', { path, show_hidden: showHidden || false }),
    browseFavorites: (): Promise<{ ok: boolean; system?: string; favorites?: { key: string; path: string }[]; error?: string }> =>
      getJson('/api/browse/favorites'),
    browseMkdir: (path: string): Promise<{ path: string }> =>
      postJson<{ path: string }>('/api/browse/mkdir', { path }),
    remoteAccessStatus: (): Promise<RemoteAccessStatus> =>
      getJson<RemoteAccessStatus>('/api/remote-access/status'),
    getAuthSession: (): Promise<SessionInfo> => readAuthSession(),
    signOut: async (): Promise<{ ok: boolean }> => {
      // Before the request, so a failed logout leaves nothing of this reader on
      // the device: no boot session for the next cold start (and no guard check
      // still in flight may record one again), and no local snapshots (a write
      // the Inbox still has scheduled must not put them back).
      blockBootSessionRecording();
      try {
        await forgetLocalSnapshots();
        let endpoint: string | undefined;
        try {
          endpoint = (await getExistingWebPushSubscription())?.endpoint;
        } catch {
          // Logout remains authoritative when Push APIs are unavailable.
        }
        return await postJson<{ ok: boolean }>('/auth/logout', {
          device_id: await getWebPushDeviceId(),
          ...(endpoint ? { endpoint } : {}),
        });
      } finally {
        // Again once the request settles: anything another tab started while it
        // was out may have answered meanwhile (see settleSignOutBootSession).
        settleSignOutBootSession();
        await forgetLocalSnapshots();
      }
    },
  };
}

export type SystemApi = ReturnType<typeof createSystemApi>;
