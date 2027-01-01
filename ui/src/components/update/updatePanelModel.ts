// What the update panel shows, independent of where it came from. The desktop
// app's own updater state, the Runtime's relay of it (`/api/version` on a
// desktop-managed host), and a standalone Runtime's package check all map onto
// this one model, so the same computer reads the same on every surface.
import type { DesktopUpdateState } from '../../lib/desktopShell';
import type {
  AutoUpdateStatus,
  ProgramLayerReady,
  ProgramLayerStatus,
  ProgramLayerTouch,
  PythonRequirement,
  UpdateSnapshot as VersionInfo,
  UpgradeOutcome,
} from './types';
import {
  activeSelfUpdateBlock,
  appVersionOf,
  isPrereleaseVersion,
  normalizeVersion,
  releaseNotesUrl,
  releasePrecedes,
  releaseTag,
  remoteRequestSettled,
} from './versions';

export { remoteRequestSettled };

/** Who installs the update: this computer's desktop app, the desktop app on the host, or the Runtime itself. */
export type UpdateSubject = 'this-desktop' | 'host-desktop' | 'runtime';

export type UpdateFailure =
  | 'failed' | 'install' | 'requires-host' | 'declined' | 'expired' | 'timeout'
  | 'reconnecting' | 'unreachable' | 'busy' | 'gone' | 'not-managed' | 'rejected' | 'setting' | 'disk-full'
  | 'disk-space' | 'process-limit' | 'network';

export type UpdatePanelStatus =
  | { kind: 'checking' }
  | { kind: 'current'; awaitingStable?: boolean }
  | {
      kind: 'available';
      version: string;
      /** Present when the offered update is a pre-downloaded program layer. */
      layer?: { name: string; changes: number; touches: ProgramLayerTouch[] };
    }
  | { kind: 'auto-update-paused'; version: string }
  | { kind: 'not-checked' }
  /** A desktop-managed host whose desktop app has published no result: the only time the neutral line is true. */
  | { kind: 'unknown' }
  | { kind: 'disabled' }
  /** `unreachable`: the host's desktop app did not answer; `reconnecting`: detached and reconnecting. */
  | { kind: 'check-failed'; reason?: 'unreachable' | 'reconnecting' }
  | { kind: 'requesting' }
  /** An older desktop app that still asks someone at the host before installing. */
  | { kind: 'awaiting-host' }
  | { kind: 'downloading'; progress: number | null }
  | { kind: 'installing' }
  | { kind: 'restarting' }
  | { kind: 'database-migrating' }
  | { kind: 'restart-blocked' }
  | { kind: 'self-update-blocked'; code: string; message: string }
  | { kind: 'python-version-required'; requirement: PythonRequirement }
  | { kind: 'verifying' }
  | { kind: 'rolled-back'; version: string }
  | { kind: 'layer-failed'; version: string | null }
  | { kind: 'withdrawn'; version: string | null }
  | { kind: 'updated'; version: string | null; restarting?: boolean }
  /** `automatic`: nobody pressed Update here, so a viewer who may not install is offered no retry. */
  | { kind: 'update-failed'; reason?: UpdateFailure; retry?: boolean; automatic?: boolean };

export type UpdatePanelModel = {
  subject: UpdateSubject;
  current: string | null;
  /** The newer version this computer can install, or the latest stable while running a newer pre-release. */
  latest: string | null;
  /** Link for `latest` when it is not a GitHub release tag (e.g. a program layer compare view). */
  latestUrl?: string | null;
  latestIsStable?: boolean;
  /** The newer version cannot be installed in place (`status.kind === 'self-update-blocked'`). */
  latestIsBlocked?: boolean;
  /** The ready program layer offered by this model (absent when the desktop app's own update is offered). */
  programOffer?: ProgramLayerReady | null;
  prereleases: { enabled: boolean } | null;
  autoUpdate?: { enabled: boolean } | null;
  /** A desktop-managed host whose desktop app is too old to take a check or a setting from here. */
  legacyHost?: boolean;
  checkedAt: string | null;
  /** When an in-progress Runtime install started (server timestamp or local click time). */
  installStartedAt?: string | null;
  /** Suppresses the slow-network notice while the instance is not answering. */
  suppressSlowInstallNotice?: boolean;
  /** Version that failed to start and was rolled back from; kept visible even if a newer version is offered. */
  rolledBackFrom?: string | null;
  /** None for a source build, which has no release to check. */
  status: UpdatePanelStatus | null;
};


/** While running a pre-release with only an older stable on offer, that stable is "latest stable", not an update. */
function awaitingStable(current: string | null, latest: string | null, hasUpdate: boolean): boolean {
  if (hasUpdate || !current || !latest) return false;
  const [now, offered] = [normalizeVersion(current), normalizeVersion(latest)];
  return !isPrereleaseVersion(offered) && isPrereleaseVersion(now) && releasePrecedes(offered, now);
}

/** The desktop app's own updater, read over its IPC or the account client's projection. */
export function modelFromDesktopState(state: DesktopUpdateState, {
  subject = 'this-desktop',
  current,
  checkedAt = null,
  installFailed = false,
  hidden = false,
  rollbackCheckRequested = false,
}: {
  subject?: UpdateSubject;
  current: string;
  checkedAt?: string | null;
  /** The panel started an install that ended in `error`. */
  installFailed?: boolean;
  /** The offer is a skipped version the desktop app would not prompt for. */
  hidden?: boolean;
  /** The user explicitly clicked Check while the rollback notice was open, so the real check status shows below it. */
  rollbackCheckRequested?: boolean;
}): UpdatePanelModel {
  const latest = state.latest ? normalizeVersion(state.latest) : null;
  const rolledBackFrom = state.rolledBackFrom ? normalizeVersion(state.rolledBackFrom) : null;
  const foldIntoNotice = Boolean(rolledBackFrom) && !rollbackCheckRequested;
  // An install a browser asked for carries its progress and outcome on the request.
  const remote = state.remoteRequest ?? null;
  const remoteFailed = remote?.phase === 'failed' && remote.errorCode !== 'check_failed';
  const status: UpdatePanelStatus = (() => {
    switch (state.phase) {
      case 'checking':
        return foldIntoNotice && !state.interactive
          ? { kind: 'rolled-back', version: rolledBackFrom! }
          : { kind: 'checking' };
      case 'available': return hidden || !latest ? { kind: 'current' } : { kind: 'available', version: latest };
      case 'downloading':
        return { kind: 'downloading', progress: remote?.phase === 'downloading' ? remote.progress : null };
      case 'installing': return { kind: 'installing' };
      case 'installed': return { kind: 'updated', version: latest, restarting: true };
      case 'disabled': return foldIntoNotice ? { kind: 'rolled-back', version: rolledBackFrom! } : { kind: 'disabled' };
      case 'error':
        return installFailed || remoteFailed
          ? { kind: 'update-failed', reason: remote?.errorCode === 'requires_host' ? 'requires-host' : 'install' }
          : foldIntoNotice ? { kind: 'rolled-back', version: rolledBackFrom! } : { kind: 'check-failed' };
      case 'current': return foldIntoNotice ? { kind: 'rolled-back', version: rolledBackFrom! } : { kind: 'current' };
      case 'idle': return foldIntoNotice ? { kind: 'rolled-back', version: rolledBackFrom! } : { kind: 'not-checked' };
    }
  })();
  const offered = ['available', 'downloading', 'installing', 'installed'].includes(status.kind) ? latest : null;
  return {
    subject,
    current: normalizeVersion(current),
    latest: offered,
    prereleases: typeof state.prereleases === 'boolean' ? { enabled: state.prereleases } : null,
    autoUpdate: { enabled: state.autoUpdate === true },
    // The desktop app's own panel ships with its own updater, so it is never the old-host exception:
    // each control is offered as far as this shell's IPC takes it.
    legacyHost: false,
    checkedAt: state.checkedAt ?? checkedAt,
    rolledBackFrom: status.kind === 'rolled-back' ? null : rolledBackFrom,
    status,
  };
}

/** A browser's view of a remote update request, from the request it sent through the receipt the host relays. */
export type RemoteRequestView = {
  requesting: boolean;
  error: string | null;
  timedOut: boolean;
  disconnected: boolean;
  /** Following a host-reported `install` timed out after its bounded reconnect or follow window. */
  installTimedOut?: boolean;
  /** The host service is currently updating its database during startup. */
  migrating?: boolean;
};

const REQUEST_ERRORS: Record<string, UpdateFailure> = {
  desktop_shell_reconnecting: 'reconnecting',
  desktop_shell_unavailable: 'unreachable',
  no_update_available: 'gone',
  not_desktop_managed: 'not-managed',
  update_in_progress: 'busy',
};

function remoteStatus(info: VersionInfo, view: RemoteRequestView): UpdatePanelStatus | null {
  if (view.requesting) return { kind: 'requesting' };
    if (view.error) {
    const reason = REQUEST_ERRORS[view.error] ?? 'rejected';
    return { kind: 'update-failed', reason, retry: reason === 'reconnecting' || reason === 'unreachable' || reason === 'rejected' };
  }
  const request = info.remote_request;
  if (!request) return null;
  if (view.timedOut) return { kind: 'update-failed', reason: 'timeout' };
  if (view.disconnected || request.phase === 'restarting') return { kind: 'restarting' };
  switch (request.phase) {
    case 'requested':
    case 'acknowledged': return { kind: 'requesting' };
    case 'awaiting_host': return { kind: 'awaiting-host' };
    case 'checking': return { kind: 'checking' };
    case 'downloading': return { kind: 'downloading', progress: request.progress };
    case 'installing': return { kind: 'installing' };
    case 'completed':
      return remoteRequestSettled(request, appVersionOf(info))
        ? { kind: 'updated', version: normalizeVersion(request.target) }
        : { kind: 'verifying' };
    case 'failed':
      return { kind: 'update-failed', reason: request.error_code === 'requires_host' ? 'requires-host' : 'failed', retry: true };
    case 'declined': return { kind: 'update-failed', reason: 'declined', retry: true };
    case 'expired': return { kind: 'update-failed', reason: 'expired', retry: true };
  }
  return null;
}

/** A desktop-managed host as its Runtime relays it: the same result its desktop app shows.
 *  The parity table test in `updatePanelModel.test.ts` holds this mapping in lockstep with `relayAppOfferState` in `versions.ts`. */
export function modelFromDesktopRelay(
  info: VersionInfo,
  view: RemoteRequestView,
  subject: UpdateSubject = 'host-desktop',
): UpdatePanelModel {
  const latest = info.latest ? normalizeVersion(info.latest) : null;
  const current = info.desktop_version ?? info.current;
  const appCurrent = appVersionOf(info);
  const completedTarget = info.remote_request?.phase === 'completed'
    && remoteRequestSettled(info.remote_request, appCurrent)
    && latest === normalizeVersion(info.remote_request.target);
  const hasUpdate = info.has_update && Boolean(latest) && !completedTarget;
  // A settled request stops describing the host once a later check has spoken,
  // or once the host offers a different release than the one it installed.
  const request = info.remote_request;
  const superseded = Boolean(request && remoteRequestSettled(request, appCurrent) && (
    (info.checked_at && Date.parse(info.checked_at) > Date.parse(request.updated_at))
    || (request.phase === 'completed' && hasUpdate && latest !== normalizeVersion(request.target))
  ));
  // A check or a setting change asked of the host, until a later check speaks for it.
  const control = info.control_request;
  const controlSettled = control && control.phase !== 'checking'
    && !(info.checked_at && Date.parse(info.checked_at) > Date.parse(control.updated_at));
  // Turning automatic updates on or off checks nothing; a check, or a channel change, does.
  const controlChecks = control?.phase === 'checking' && control.action !== 'auto_update';
  // The relay reports any live request as `checking`; an automatic-updates change is not a check.
  const hostChecks = info.phase === 'checking' && !(control?.phase === 'checking' && control.action === 'auto_update');
  const controlStatus: UpdatePanelStatus | null = controlChecks || hostChecks
    ? { kind: 'checking' }
    : controlSettled && (control.phase === 'failed' || control.phase === 'expired')
      ? control.error_code === 'update_in_progress' ? { kind: 'update-failed', reason: 'busy' }
        : control.action === 'check'
          ? control.error_code === 'desktop_shell_reconnecting' ? { kind: 'check-failed', reason: 'reconnecting' }
            : control.error_code === 'desktop_shell_unavailable' ? { kind: 'check-failed', reason: 'unreachable' }
              : { kind: 'check-failed' }
          : {
            kind: 'update-failed',
            reason: control.error_code === 'desktop_shell_reconnecting' ? 'reconnecting'
              : control.error_code === 'desktop_shell_unavailable' ? 'unreachable' : 'setting',
          }
      : null;
  // A host-started install (`install`) beats an old offer, terminal receipt, control error, or prior remote timeout.
  const liveInstall = info.install ?? null;
  const installTarget = liveInstall?.target ? normalizeVersion(liveInstall.target) : null;
  const installStatus: UpdatePanelStatus | null = liveInstall
    ? view.installTimedOut
      ? { kind: 'update-failed', reason: 'timeout' }
      : liveInstall.phase === 'restarting' || view.disconnected
        ? { kind: 'restarting' }
        : { kind: 'installing' }
    : null;
  // The newer of an install request and a check or setting request speaks first.
  const controlFirst = Boolean(controlStatus && control
    && (!request || Date.parse(control.updated_at) >= Date.parse(request.updated_at)));
  const status: UpdatePanelStatus = view.migrating
    ? { kind: 'database-migrating' }
    : installStatus
    ?? (controlFirst ? controlStatus : null)
    ?? (superseded && !view.requesting && !view.error ? null : remoteStatus(info, view))
    ?? controlStatus
    ?? (hasUpdate && latest ? { kind: 'available', version: latest }
      : info.phase === 'error' ? { kind: 'check-failed' }
        : info.phase === 'disabled' ? { kind: 'disabled' }
          : info.phase === 'current' || info.phase === 'available' || info.phase === 'checking' ? { kind: 'current' }
            // A Runtime that predates the relayed phase still says "nothing to install" with a known latest.
            : !info.phase && latest ? { kind: 'current' }
              : { kind: 'unknown' });
  // A setting change on its way shows the value asked for until the host answers.
  const asked = (action: 'prereleases' | 'auto_update') => (control?.phase === 'checking' && control.action === action
    && typeof control.enabled === 'boolean' ? control.enabled : undefined);
  const prereleases = asked('prereleases') ?? info.prereleases;
  const autoUpdate = asked('auto_update') ?? info.auto_update;
  // Only a host known to have published a result and declared nothing is too old; before its
  // first result the status says so instead.
  const legacyHost = Boolean(info.phase)
    && !(['check', 'prereleases', 'auto_update'] as const).every((action) => info.host_actions?.includes(action));
  // The offered version, while it is still ahead: an installed update is named by its status.
  const shown = liveInstall
    ? installTarget ?? latest
    : ['current', 'unknown', 'check-failed', 'disabled', 'updated'].includes(status.kind) ? null : latest;
  return {
    subject,
    current: normalizeVersion(current),
    latest: shown,
    prereleases: typeof prereleases === 'boolean' ? { enabled: prereleases } : null,
    // An old desktop app has no automatic installs: it waits for someone to click Update.
    // Before a host's first result nothing is known, so the row waits too.
    autoUpdate: typeof autoUpdate === 'boolean' ? { enabled: autoUpdate } : legacyHost ? { enabled: false } : null,
    legacyHost,
    checkedAt: info.checked_at ?? null,
    status,
  };
}

/** Why a standalone install failed, where the Runtime knows a cause someone can act on: `install_failure` of
 *  `POST /api/upgrade`, and `reason` of `auto_update_status`. Any other code has no words of its own. */
function installFailureReason(code: string | null | undefined): UpdateFailure | null {
  switch (code) {
    case 'process_limit': return 'process-limit';
    case 'enospc':
    case 'insufficient_free_space': return 'disk-space';
    case 'permission_denied': return 'requires-host';
    case 'network_unreachable': return 'network';
    default: return null;
  }
}

/** Automatic installs that failed this often used to stop; now they go on once a day. */
const REPEATED_AUTO_FAILURES = 3;

/** What an unattended install of the offered version left behind, once there is something to say about it. */
function autoUpdateFailure(status: AutoUpdateStatus, version: string): UpdatePanelStatus | null {
  if (status.state === 'ok') return null;
  const reason = installFailureReason(status.reason);
  if (reason) return { kind: 'update-failed', reason, retry: true, automatic: true };
  if (status.state === 'paused') return { kind: 'auto-update-paused', version };
  // Still trying, so not "paused"; the first tries stay quiet.
  return (status.count ?? 0) >= REPEATED_AUTO_FAILURES
    ? { kind: 'update-failed', reason: 'install', retry: true, automatic: true }
    : null;
}

/** A standalone Runtime's own package check. */
export function modelFromRuntime(info: VersionInfo, {
  checking, installing, restarting, migrating = false, disconnected = false, installStartedAt = null, result, prereleases, autoUpdate = null, checkedAt,
}: {
  checking: boolean;
  installing: boolean;
  restarting: boolean;
  migrating?: boolean;
  disconnected?: boolean;
  installStartedAt?: string | null;
  result: {
    ok: boolean;
    target: string | null;
    outcome?: UpgradeOutcome | null;
    pythonRequirement?: PythonRequirement | null;
    installFailure?: string | null;
  } | null;
  prereleases: boolean | null;
  autoUpdate?: boolean | null;
  checkedAt: string | null;
}): UpdatePanelModel {
  const latest = info.latest ? normalizeVersion(info.latest) : null;
  const stable = awaitingStable(info.current, latest, info.has_update);
  // An install the Runtime reports is running wherever it was started: another page, the CLI, the automatic update.
  const reported = info.install ?? null;
  const reportedTarget = reported?.target ? normalizeVersion(reported.target) : latest;
  const serverOutcome = info.upgrade_result ?? null;
  const localOutcome = result?.outcome ?? null;
  const localPythonRequirement = result && !result.ok ? result.pythonRequirement ?? null : null;
  const localBlockedSuperseded = localOutcome?.state === 'installed_restart_blocked' && (
    serverOutcome?.state === 'installed_and_running'
    || (localOutcome.installed_version !== null
      && normalizeVersion(info.current) === normalizeVersion(localOutcome.installed_version))
  );
  const localPythonSuperseded = Boolean(localPythonRequirement) && (
    !info.has_update
    || !latest
    || (result?.target !== null && result?.target !== undefined && normalizeVersion(result.target) !== latest)
    || (localOutcome?.running_version !== null && localOutcome?.running_version !== undefined
      && normalizeVersion(info.current) !== normalizeVersion(localOutcome.running_version))
  );
  const localSuperseded = localBlockedSuperseded || localPythonSuperseded;
  const activeResult = localSuperseded ? null : result;
  const activePythonRequirement = localPythonSuperseded ? null : localPythonRequirement;
  const outcome = serverOutcome?.state === 'installed_and_running'
    ? serverOutcome
    : (localSuperseded ? null : localOutcome) ?? serverOutcome;
  const activeBlock = activeSelfUpdateBlock(info);
  // The self-update block replaces the Update button when an offer is on screen; up-to-date and
  // failed-check states keep their ordinary status instead of showing the block note.
  const blockStatus: UpdatePanelStatus | null = activeBlock && info.has_update && latest
    ? { kind: 'self-update-blocked', code: activeBlock.code, message: activeBlock.message }
    : null;
  const autoUpdateStatus = info.auto_update_status;
  const autoUpdateEnabled = autoUpdate ?? info.auto_update;
  const autoUpdateFailed = autoUpdateEnabled === true && info.has_update && latest && autoUpdateStatus
    && (!autoUpdateStatus.target_version?.trim() || normalizeVersion(autoUpdateStatus.target_version) === latest)
    ? autoUpdateFailure(autoUpdateStatus, latest)
    : null;
  const status: UpdatePanelStatus = migrating
    ? { kind: 'database-migrating' }
    : restarting
    ? outcome?.state === 'installed_restart_blocked'
      ? { kind: 'restarting' }
      : { kind: 'updated', version: latest, restarting: true }
    : installing ? { kind: 'installing' }
      : reported?.phase === 'restarting' ? { kind: 'updated', version: reportedTarget, restarting: true }
      : reported ? { kind: 'installing' }
      : blockStatus && !checking ? blockStatus
      : outcome?.state === 'installed_restart_blocked' ? { kind: 'restart-blocked' }
      : activePythonRequirement ? (checking ? { kind: 'checking' } : { kind: 'python-version-required', requirement: activePythonRequirement })
      : outcome?.state === 'install_failed' || (activeResult && !activeResult.ok) ? { kind: 'update-failed', reason: installFailureReason(activeResult?.installFailure) ?? 'install', retry: true }
        : activeResult?.ok ? { kind: 'updated', version: activeResult.target ? normalizeVersion(activeResult.target) : null }
          : checking ? { kind: 'checking' }
            : autoUpdateFailed ? autoUpdateFailed
              : info.has_update && latest ? { kind: 'available', version: latest }
                : info.error ? { kind: 'check-failed' }
                  : { kind: 'current', awaitingStable: stable };
  return {
    subject: 'runtime',
    current: info.current,
    latest: status.kind !== 'updated' && (info.has_update || stable) ? latest : null,
    latestIsStable: stable,
    latestIsBlocked: status.kind === 'self-update-blocked',
    prereleases: prereleases === null ? null : { enabled: prereleases },
    autoUpdate: activeBlock || autoUpdate === null ? null : { enabled: autoUpdate },
    checkedAt,
    installStartedAt: reported?.phase === 'installing'
      ? reported.started_at
      : installing ? installStartedAt : null,
    suppressSlowInstallNotice: disconnected,
    status,
  };
}

/** Container view state for a program layer switch started on this page. */
export type ProgramLayerView = {
  /** Single container decision on whether `program_layer.ready` is offered over the desktop app's state. */
  layerOffered: boolean;
  requesting: boolean;
  error: string | null;
  waiting: boolean;
  fromVersion?: string | null;
  timedOut?: boolean;
  /** Following a host-reported `program_layer.change === "changing"` timed out without an answer. */
  followTimedOut?: boolean;
};

const PROGRAM_ERRORS: Record<string, UpdateFailure> = {
  update_in_progress: 'busy',
  no_update_available: 'gone',
  not_desktop_managed: 'not-managed',
  disk_full: 'disk-full',
};

const APP_INSTALL_KINDS = new Set<UpdatePanelStatus['kind']>([
  'requesting',
  'awaiting-host',
  'downloading',
  'installing',
  'restarting',
  'verifying',
  'database-migrating',
]);

function layerRevision(name: string | null | undefined): string | null {
  if (!name) return null;
  const dash = name.indexOf('-');
  if (dash < 0 || dash === name.length - 1) return null;
  return name.slice(dash + 1);
}

/** GitHub compare URL from the currently running program (active layer or sealed release tag) to the ready layer. */
export function programLayerCompareUrl(
  programLayer: Pick<ProgramLayerStatus, 'active' | 'sealed_version'>,
  ready: Pick<ProgramLayerReady, 'name' | 'version'>,
): string {
  const to = layerRevision(ready.name);
  const from = layerRevision(programLayer.active) ?? releaseTag(programLayer.sealed_version);
  if (!to || !from) return releaseNotesUrl(normalizeVersion(ready.version));
  return `https://github.com/avibe-bot/avibe/compare/${encodeURIComponent(from)}...${encodeURIComponent(to)}`;
}

/** Layers program-layer state onto any base `UpdatePanelModel`.
 *  Returns `model` untouched when `programLayer` is absent or null. */
export function withProgramLayer(
  model: UpdatePanelModel,
  programLayer: ProgramLayerStatus | null | undefined,
  current: string | null | undefined,
  view: ProgramLayerView,
): UpdatePanelModel {
  if (!programLayer) return model;

  const normalizedCurrent = current ? normalizeVersion(current) : null;
  const shownCurrent = programLayer.active && normalizedCurrent ? normalizedCurrent : model.current;
  const appInFlight = Boolean(model.status && APP_INSTALL_KINDS.has(model.status.kind));

  const ready = programLayer.ready;
  const readyVersion = ready ? normalizeVersion(ready.version) : null;
  const offerLayer = Boolean(ready && readyVersion && view.layerOffered);
  const layerUrl = offerLayer && ready ? programLayerCompareUrl(programLayer, ready) : null;

  // Completed change initiated on this page: `/api/version` answered with another `current` than before.
  if (view.fromVersion && normalizedCurrent && normalizeVersion(view.fromVersion) !== normalizedCurrent) {
    return {
      ...model,
      current: shownCurrent,
      latest: null,
      latestUrl: null,
      programOffer: null,
      status: { kind: 'updated', version: normalizedCurrent },
    };
  }

  const changeActive = programLayer.change === 'changing' && !view.timedOut && !view.followTimedOut;

  // Active change: started on this page or reported by the host (`change === 'changing'`) while not timed out.
  if (view.requesting || view.waiting || changeActive) {
    return {
      ...model,
      current: shownCurrent,
      latest: null,
      latestUrl: null,
      programOffer: null,
      status: { kind: 'restarting' },
    };
  }

  // Refusal returned by `POST /api/update/program`.
  if (view.error) {
    const reason: UpdateFailure = PROGRAM_ERRORS[view.error] ?? 'failed';
    const retry = reason === 'failed' && offerLayer;
    return {
      ...model,
      current: shownCurrent,
      ...(offerLayer ? { latest: readyVersion, latestUrl: layerUrl, programOffer: ready } : {}),
      status: { kind: 'update-failed', reason, ...(retry ? { retry: true } : {}) },
    };
  }

  // Timed out without answer (pressing or observing), same version still running after restart,
  // or host reported `change === 'failed'` after a press here.
  if (
    view.timedOut
    || (Boolean(view.followTimedOut) && programLayer.change === 'changing')
    || (Boolean(view.fromVersion) && programLayer.change === 'failed')
  ) {
    const retry = Boolean(view.fromVersion) && offerLayer;
    return {
      ...model,
      current: shownCurrent,
      ...(offerLayer ? { latest: readyVersion, latestUrl: layerUrl, programOffer: ready } : {}),
      status: { kind: 'update-failed', reason: 'failed', ...(retry ? { retry: true } : {}) },
    };
  }

  // An in-flight desktop app install keeps control.
  if (appInFlight) {
    return {
      ...model,
      current: shownCurrent,
      programOffer: null,
    };
  }

  // Explicit check in progress: show the checking spinner while preserving current layer version.
  if (model.status?.kind === 'checking') {
    return {
      ...model,
      current: shownCurrent,
      programOffer: offerLayer ? ready : null,
    };
  }

  // Ready program layer wins when the container's single decision offered it.
  if (offerLayer && ready && readyVersion) {
    return {
      ...model,
      current: shownCurrent,
      latest: readyVersion,
      latestUrl: layerUrl,
      latestIsStable: false,
      latestIsBlocked: false,
      programOffer: ready,
      status: {
        kind: 'available',
        version: readyVersion,
        layer: { name: ready.name, changes: ready.changes, touches: ready.touches },
      },
    };
  }

  // Automatic return (`left`) when nothing newer is happening.
  const idleForLeft = !model.status
    || ['current', 'not-checked', 'unknown', 'disabled', 'check-failed'].includes(model.status.kind);
  if (programLayer.left && idleForLeft) {
    const leftVersion = programLayer.left.version ? normalizeVersion(programLayer.left.version) : null;
    const leftStatus: UpdatePanelStatus = programLayer.left.why === 'withdrawn'
      ? { kind: 'withdrawn', version: leftVersion }
      : { kind: 'layer-failed', version: leftVersion };
    return {
      ...model,
      current: shownCurrent,
      latest: null,
      latestUrl: null,
      programOffer: null,
      status: leftStatus,
    };
  }

  // Running a layer with nothing newer, or desktop app keeps its offer / failure / awaiting-host state.
  return {
    ...model,
    current: shownCurrent,
    programOffer: null,
  };
}
