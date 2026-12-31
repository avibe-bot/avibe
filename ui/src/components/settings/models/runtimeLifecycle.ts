// Starting and observing the model runtime. Both helpers read supervisor health
// back from the server rather than trusting the local optimistic guess, so the
// persistent Models page never keeps presenting lazy-start idleness after a
// failed start. Pure of React so the contract is unit-testable
// (see RuntimeNotStartedAction.test.tsx).
import type { ModelsApi } from './modelsApi';
import { foldRegionRead, type RegionRead } from './regionRead';
import type { AgentSupply, RuntimeDependency, RuntimeDownloadFailureCause } from './types';

const FRESH_RUNTIME: unique symbol = Symbol('model-hub-fresh-runtime');

export type FreshRuntimeProjection = {
  readonly [FRESH_RUNTIME]: RuntimeDependency;
};

export const freshRuntimeProjection = (
  read: RegionRead<RuntimeDependency>,
): FreshRuntimeProjection | null => foldRegionRead(read, {
  loading: () => null,
  ready: (runtime) => ({ [FRESH_RUNTIME]: runtime }),
  unread: () => null,
  degraded: () => null,
});

export const ENGINE_ARCHIVE_DOWNLOAD_FAILED_REASON = 'model_hub_engine_archive_download_failed' as const;
export const ENGINE_INSTALL_ALREADY_RUNNING_REASON = 'model_hub_engine_install_already_running' as const;

const errorReasonOf = (error: unknown): string | null => {
  if (!error || typeof error !== 'object') return null;
  const reason = (error as { reason?: unknown }).reason;
  return typeof reason === 'string' && reason ? reason : null;
};

const runtimeIsInstalled = (runtime: RuntimeDependency): boolean =>
  runtime.status.health !== 'not_installed'
  && runtime.status.health !== 'installing'
  && runtime.status.verified;

export const runtimeIsRunning = (runtime: RuntimeDependency): boolean =>
  runtime.status.health === 'ok' || runtime.status.health === 'degraded';

export const runtimeIsDownloading = (runtime: RuntimeDependency): boolean =>
  runtime.status.health === 'installing' || runtime.status.download_progress != null;

const isDownloadFailureCause = (value: unknown): value is RuntimeDownloadFailureCause =>
  value === 'offline' || value === 'disk_full' || value === 'other';

const errorDownloadFailureCauseOf = (error: unknown): RuntimeDownloadFailureCause | null => {
  if (!error || typeof error !== 'object') return null;
  const cause = (error as { downloadFailureCause?: unknown; download_failure_cause?: unknown }).downloadFailureCause
    ?? (error as { download_failure_cause?: unknown }).download_failure_cause;
  return isDownloadFailureCause(cause) ? cause : null;
};

export const runtimeDownloadFailureCause = (
  runtime: RuntimeDependency | null | undefined,
  error?: unknown,
): RuntimeDownloadFailureCause | null => {
  if (runtime && (runtimeIsRunning(runtime) || runtimeIsDownloading(runtime) || runtime.status.verified)) {
    return null;
  }
  const fromError = errorDownloadFailureCauseOf(error);
  if (fromError !== null) return fromError;
  if (isDownloadFailureCause(runtime?.status.download_failure_cause)) {
    return runtime.status.download_failure_cause;
  }
  if (
    runtime?.status.error_reason === ENGINE_ARCHIVE_DOWNLOAD_FAILED_REASON
    || errorReasonOf(error) === ENGINE_ARCHIVE_DOWNLOAD_FAILED_REASON
  ) {
    return 'offline';
  }
  return null;
};

export const runtimeDownloadStopped = (
  runtime: RuntimeDependency | null | undefined,
  error?: unknown,
): boolean => runtimeDownloadFailureCause(runtime, error) !== null;

export const runtimeNeedsDownload = (runtime: RuntimeDependency | null | undefined): boolean =>
  runtime != null && !runtime.status.verified && (
    runtime.status.health === 'not_installed'
    || runtime.status.health === 'installing'
    || runtime.status.download_progress != null
    || runtime.status.error_reason === ENGINE_ARCHIVE_DOWNLOAD_FAILED_REASON
    || isDownloadFailureCause(runtime.status.download_failure_cause)
  );

const runtimeIsWithdrawn = (runtime: RuntimeDependency): boolean => {
  const lifecycle = runtime.engine_lifecycle;
  if (!lifecycle || typeof lifecycle !== 'object') return false;
  return lifecycle.reason === 'engine_withdrawn'
    || lifecycle.blocked === 'engine_withdrawn'
    || lifecycle.journal_block_reason === 'engine_withdrawn';
};

/** True when the engine is not installed yet on a supported, enabled, non-withdrawn
 *  host and is either being fetched, fresh not-yet-failed, or waiting to retry a
 *  stopped download. Non-download failures (disk full, damaged archive, checksum or
 *  verification error), withdrawn/unsupported/disabled hosts, and verified crashed
 *  engines all return false and remain stops. */
export const runtimePendingFirstInstall = (runtime: RuntimeDependency | null | undefined): boolean => {
  if (!runtime || runtime.enabled === false || !runtimeCanAttemptInstall(runtime) || runtimeIsWithdrawn(runtime)) {
    return false;
  }
  if (runtime.status.verified) return false;
  if (runtime.status.health === 'installing' || runtime.status.download_progress != null) {
    return true;
  }
  if (runtime.status.download_failure_cause === 'disk_full') return false;
  if (runtime.status.error_reason) {
    return runtime.status.error_reason === ENGINE_ARCHIVE_DOWNLOAD_FAILED_REASON;
  }
  if (runtime.status.health === 'not_installed') {
    return runtime.status.error_key == null;
  }
  return false;
};

/** True when adding or editing an API key is admitted while the first engine is not
 *  running yet. Includes a disk-full download failure so `+`, `Add more`, and the
 *  primary Add button still open the dialog (and show the disk-full sentence on the
 *  Subscription tab), while `runtimePendingFirstInstall` keeps Continue and entry
 *  stopped until room is freed and the download resumes. */
export const runtimeAdmitsApiKeyDuringFirstInstall = (runtime: RuntimeDependency | null | undefined): boolean => {
  if (runtimePendingFirstInstall(runtime)) return true;
  if (!runtime || runtime.enabled === false || !runtimeCanAttemptInstall(runtime) || runtimeIsWithdrawn(runtime)) {
    return false;
  }
  return !runtime.status.verified && runtime.status.download_failure_cause === 'disk_full';
};

const BYTES_PER_MB = 1_000_000;

export const formatDownloadProgressMb = (
  progress: RuntimeDependency['status']['download_progress'] | undefined,
): { downloaded: number; total: number } | null => {
  if (!progress) return null;
  const { downloaded_bytes: downloadedBytes, total_bytes: totalBytes } = progress;
  if (
    typeof totalBytes !== 'number'
    || !Number.isFinite(totalBytes)
    || totalBytes <= 0
    || typeof downloadedBytes !== 'number'
    || !Number.isFinite(downloadedBytes)
    || downloadedBytes < 0
  ) {
    return null;
  }
  const total = Math.max(1, Math.round(totalBytes / BYTES_PER_MB));
  const downloaded = Math.min(total, Math.max(0, Math.round(downloadedBytes / BYTES_PER_MB)));
  return { downloaded, total };
};

export type InstallAndStartStep = 'install' | 'start' | 'complete';

export const INSTALL_AND_START_STEP = {
  not_installed: 'install',
  installing: 'install',
  not_started: 'start',
  down: 'start',
  ok: 'complete',
  degraded: 'complete',
} as const satisfies Record<RuntimeDependency['status']['health'], InstallAndStartStep>;

export const installAndStartStep = (runtime: RuntimeDependency): InstallAndStartStep =>
  runtime.status.download_progress != null
    ? 'install'
    : INSTALL_AND_START_STEP[runtime.status.health];

export const agentHasLiveChainProjection = (
  runtime: FreshRuntimeProjection | null,
  agent: AgentSupply,
): boolean => runtime !== null && runtimeIsRunning(runtime[FRESH_RUNTIME]) && agent.mode === 'hub';

export const runtimeCanAttemptInstall = (runtime: RuntimeDependency): boolean => {
  return runtime.manifest.resolution !== 'unsupported';
};

const waitForPoll = (intervalMs: number, pauseWhenHidden = false): Promise<void> => new Promise((resolve) => {
  const isHidden = (): boolean =>
    pauseWhenHidden && typeof document !== 'undefined' && document.visibilityState === 'hidden';
  const settleWhenVisible = () => {
    if (!isHidden()) {
      resolve();
      return;
    }
    const onVisibilityChange = () => {
      if (!isHidden()) {
        document.removeEventListener('visibilitychange', onVisibilityChange);
        resolve();
      }
    };
    document.addEventListener('visibilitychange', onVisibilityChange);
  };
  globalThis.setTimeout(settleWhenVisible, intervalMs);
});

export async function installRuntimeUntilSettled(
  api: Pick<ModelsApi, 'installRuntime' | 'getRuntimeStatus'>,
  onRuntime: (runtime: RuntimeDependency) => void = () => {},
  intervalMs = 2_000,
  initialRuntime?: RuntimeDependency,
): Promise<{ runtime: RuntimeDependency | null; failed: boolean; error?: unknown }> {
  let runtime: RuntimeDependency | null = initialRuntime ?? null;
  let installError: unknown;
  if (!runtime) {
    const stopPoll = intervalMs > 0
      ? pollRuntimeStatus(api, onRuntime, intervalMs, { pauseWhenHidden: true })
      : null;
    try {
      runtime = await api.installRuntime();
    } catch (error) {
      installError = error;
      // The install request is not safe to repeat until supervisor state proves
      // it did not start. Reconcile the authoritative state first.
      runtime = await api.getRuntimeStatus().catch(() => null);
      if (
        runtime
        && !runtimeIsDownloading(runtime)
        && !runtimeIsInstalled(runtime)
        && errorReasonOf(error) === ENGINE_INSTALL_ALREADY_RUNNING_REASON
        && intervalMs > 0
      ) {
        await waitForPoll(intervalMs, true);
        runtime = await api.getRuntimeStatus().catch(() => null);
      }
    } finally {
      stopPoll?.();
    }
  }

  if (!runtime) return { runtime: null, failed: true, error: installError };
  onRuntime(runtime);
  while (runtimeIsDownloading(runtime)) {
    // Keep polling an explicit `/install` job (`health === 'installing'`) while
    // hidden so the caller (including Settings) still starts the engine once
    // installation settles; pause only passive watches of a server-owned fetch.
    await waitForPoll(intervalMs, intervalMs > 0 && runtime.status.health !== 'installing');
    runtime = await api.getRuntimeStatus().catch(() => null);
    if (!runtime) return { runtime: null, failed: true };
    onRuntime(runtime);
  }
  return { runtime, failed: !runtimeIsInstalled(runtime), error: installError };
}

export async function startRuntimeWithStatusRefresh(
  api: Pick<ModelsApi, 'startRuntime' | 'getRuntimeStatus'>,
  onRuntime?: (runtime: RuntimeDependency) => void,
  pollIntervalMs = 0,
): Promise<{ runtime: RuntimeDependency | null; failed: boolean; error?: unknown }> {
  const stopPoll = onRuntime && pollIntervalMs > 0
    ? pollRuntimeStatus(api, onRuntime, pollIntervalMs, { pauseWhenHidden: true })
    : null;
  try {
    const runtime = await api.startRuntime();
    return {
      runtime,
      failed: runtime.status.health !== 'ok' && runtime.status.health !== 'degraded',
    };
  } catch (error) {
    // A failed start changes supervisor health. Read that authoritative state
    // back so the persistent page does not keep presenting lazy-start idleness.
    let runtime = await api.getRuntimeStatus().catch(() => null);
    if (
      runtime
      && !runtimeIsDownloading(runtime)
      && !runtimeIsRunning(runtime)
      && errorReasonOf(error) === ENGINE_INSTALL_ALREADY_RUNNING_REASON
      && pollIntervalMs > 0
    ) {
      await waitForPoll(pollIntervalMs, true);
      runtime = await api.getRuntimeStatus().catch(() => null);
    }
    return {
      runtime,
      failed: runtime?.status.health !== 'ok' && runtime?.status.health !== 'degraded',
      error,
    };
  } finally {
    stopPoll?.();
  }
}

export type InstallAndStartResult = {
  runtime: RuntimeDependency | null;
  failedStep: 'install' | 'start' | null;
  error?: unknown;
};

/** Resume the held install-and-start promise at its first unproven step. */
export async function resumeInstallAndStartRuntime(
  api: Pick<ModelsApi, 'installRuntime' | 'startRuntime' | 'getRuntimeStatus'>,
  initialRuntime: RuntimeDependency,
  onRuntime: (runtime: RuntimeDependency) => void = () => {},
  installPollIntervalMs = 2_000,
): Promise<InstallAndStartResult> {
  let runtime = initialRuntime;
  if (installAndStartStep(runtime) === 'install') {
    const installed = await installRuntimeUntilSettled(
      api,
      onRuntime,
      installPollIntervalMs,
      runtimeIsDownloading(runtime) ? runtime : undefined,
    );
    if (!installed.runtime || installed.failed) {
      return { runtime: installed.runtime, failedStep: 'install', error: installed.error };
    }
    runtime = installed.runtime;
  }

  if (installAndStartStep(runtime) === 'start') {
    let started = await startRuntimeWithStatusRefresh(api, onRuntime, installPollIntervalMs);
    if (started.runtime && runtimeIsDownloading(started.runtime)) {
      const waited = await installRuntimeUntilSettled(
        api,
        onRuntime,
        installPollIntervalMs,
        started.runtime,
      );
      if (!waited.runtime || waited.failed) {
        return { runtime: waited.runtime, failedStep: 'install', error: waited.error };
      }
      runtime = waited.runtime;
      if (runtimeIsRunning(runtime)) {
        return { runtime, failedStep: null };
      }
      started = await startRuntimeWithStatusRefresh(api, onRuntime, installPollIntervalMs);
    }
    if (started.runtime) onRuntime(started.runtime);
    if (!started.runtime || started.failed) {
      return { runtime: started.runtime, failedStep: 'start', error: started.error };
    }
    runtime = started.runtime;
  }

  return { runtime, failedStep: null };
}

export function pollRuntimeStatus(
  api: Pick<ModelsApi, 'getRuntimeStatus'>,
  onRuntime: (runtime: RuntimeDependency) => void,
  intervalMs = 5_000,
  options?: { pauseWhenHidden?: boolean },
): () => void {
  const pauseWhenHidden = options?.pauseWhenHidden === true;
  let active = true;
  let inFlight = false;
  let timeout: ReturnType<typeof globalThis.setTimeout> | undefined;
  const isHidden = (): boolean =>
    pauseWhenHidden && typeof document !== 'undefined' && document.visibilityState === 'hidden';
  const clearTimer = () => {
    if (timeout !== undefined) {
      globalThis.clearTimeout(timeout);
      timeout = undefined;
    }
  };
  const schedule = () => {
    if (!active || isHidden() || inFlight || timeout !== undefined) return;
    timeout = globalThis.setTimeout(() => {
      timeout = undefined;
      void refresh();
    }, intervalMs);
  };
  const refresh = async () => {
    if (!active || isHidden() || inFlight) return;
    inFlight = true;
    try {
      const runtime = await api.getRuntimeStatus();
      if (active) onRuntime(runtime);
    } catch {
      // Keep the last authoritative snapshot and try again on the next tick.
    } finally {
      inFlight = false;
      if (active) schedule();
    }
  };
  const onVisibilityChange = () => {
    if (!active) return;
    if (isHidden()) {
      clearTimer();
    } else {
      clearTimer();
      void refresh();
    }
  };
  if (pauseWhenHidden && typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onVisibilityChange);
  }
  schedule();
  return () => {
    active = false;
    clearTimer();
    if (pauseWhenHidden && typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange);
    }
  };
}
