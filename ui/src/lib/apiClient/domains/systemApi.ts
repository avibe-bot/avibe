import type { UpdateControlRequest } from '../../../components/update/types';
import { apiFetch } from '../../apiFetch';
import type { SessionInfo } from '../../sessionInfo';
import { ApiError, type ApiTransport } from '../transport';
import type {
  DesktopRemoteUpdateResult,
  LogEntry,
  LogSource,
  ProgramUpdateResult,
  StorageSlimCompactActionResult,
  StorageSlimOnlineActionResult,
  StorageSlimOnlineJob,
  StorageSlimStatusResponse,
  UpdateControlResult,
  UpgradeResult,
} from '../types';
import { createInitialSystemApi } from './initialCoreApi';

export type SystemApiDeps = {
  transport: ApiTransport;
  readAuthSession: (opts?: { quiet?: boolean }) => Promise<SessionInfo>;
};

export function createSystemApi({ transport, readAuthSession }: SystemApiDeps) {
  const {
    getJson,
    requestJson,
    postJson,
  } = transport;

  return {
    ...createInitialSystemApi({ transport, readAuthSession }),
    doctor: (options: { deep?: boolean; quiet?: boolean } = {}) =>
      postJson(
        '/api/doctor',
        options.deep ? { deep: true } : {},
        options.quiet ? { quiet: true } : undefined,
      ),
    getStorageSlimStatus: async (
      options: { refresh?: boolean; signal?: AbortSignal; unanswered?: 'fail' } = {},
    ): Promise<StorageSlimStatusResponse> => {
      const path = options.refresh ? '/api/storage/slim?refresh=1' : '/api/storage/slim';
      const res = await apiFetch(path, options.signal || options.unanswered
        ? { ...(options.signal ? { signal: options.signal } : {}), ...(options.unanswered ? { unanswered: options.unanswered } : {}) }
        : undefined);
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
        { quiet: true },
      ),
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
        'desktop_shell_reconnecting', 'desktop_shell_unavailable', 'confirmation_required'].includes(payloadJson?.error)) {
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
        const code = typeof payloadJson?.error === 'string'
          ? payloadJson.error
          : typeof payloadJson?.code === 'string'
            ? payloadJson.code
            : payloadJson?.ok === false
              ? 'upgrade_failed'
              : null;
        throw new ApiError('Upgrade request failed', res.status, code);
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
    requestProgramUpdate: async (program: string): Promise<ProgramUpdateResult> => {
      const { res, payloadJson } = await requestJson(
        '/api/update/program',
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ program }),
        },
        '/api/update/program',
        { handleError: false },
      );
      if (res.ok && payloadJson?.ok === true) {
        return payloadJson as ProgramUpdateResult;
      }
      if (!res.ok && payloadJson?.ok === false && typeof payloadJson.error === 'string') {
        return payloadJson as ProgramUpdateResult;
      }
      throw new ApiError('Program update request failed', res.status, null);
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
  };
}

export type SystemApi = ReturnType<typeof createSystemApi>;
