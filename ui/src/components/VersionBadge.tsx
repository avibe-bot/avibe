import React, { Suspense } from 'react';
import { useTranslation } from 'react-i18next';
import {
  useApi,
  type VersionInfo,
  type UpgradeResult,
} from '../context/ApiContext';
import { ApiError } from '../lib/apiClient/transport';
import { StatusContext } from '../context/StatusContext';
import { AlertCircle, GitCommitHorizontal, RefreshCw } from 'lucide-react';
import { mobileHeaderPopoverClassName } from './ui/badge-variants';
import { VersionChip } from './VersionChip';
import { cn } from '@/lib/utils';
import { setConfigField } from '@/lib/configMutations';
import { scheduleUpgradeReload } from '../lib/upgradeReload';
import { isServiceMigratingNow, useServiceReadiness } from '../lib/useServiceReadiness';
import { reportNativePageReloadReason } from '../lib/native';
import {
  DESKTOP_OPEN_UPDATES_EVENT,
  desktopUpdateShellActions,
  isDesktopShell,
  isDesktopShellReconnectingError,
  listenDesktopUpdateState,
  type DesktopUpdateShellActions,
  type DesktopUpdateState,
} from '../lib/desktopShell';
import { useIsDesktop } from '../lib/useIsDesktop';
import { DESKTOP_CLIENT_STATE_EVENT, hasDesktopClient, isClientProjection, isNewerClientState, type DesktopClientProjection } from '../desktop/bridge';
import { Popover, PopoverContent, PopoverTrigger } from './ui/popover';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import type { PanelModels, UpdatePanelActions } from './update/UpdatePanel';
import { lazyPage } from '../lib/lazyPage';
import { withCopy } from '../i18n/surfaceCopy';
import type { ProgramLayerView, UpdatePanelModel } from './update/updatePanelModel';
import type { ProgramLayerLeft } from './update/types';
import {
  activeSelfUpdateBlock,
  appVersionOf,
  formatVersion,
  installRunning,
  isLayerVersion,
  isProgramLayerOffered,
  keepCheckedOffer,
  keepFailedCheck,
  normalizeVersion,
  pythonRequirementFromUpgradeResult,
  relayAppOfferState,
  remoteRequestSettled,
  selfUpdateBlockFromUpgradeResult,
} from './update/versions';
import { useAcceptedInstall } from './update/useAcceptedInstall';
import {
  FOLLOW_LIMIT_MS,
  REFRESH_MIN_INTERVAL_MS,
  SILENCE_LIMIT_MS,
  useCoalescedVersionRead,
  useFollowInstall,
  useManagedIdlePoll,
  useReadOnReturn,
} from './update/useFollowInstall';
import { useDesktopClientProjection, usePresentDesktopClient } from '../desktop/useDesktopClient';
import { InstanceVersionChip } from '../desktop/InstanceVersionChip';
import { useDeviceChannelRestartHint } from '../lib/useDeviceChannelVersion';


// Its own chunk: the first screen draws only the badge (scripts/check-first-load-budget.mjs).
const UpdatePanel = lazyPage(() => withCopy('update', () => import('./update/UpdatePanel')).then((module) => module.UpdatePanelFor));

/** Only a visible badge instance may auto-open the one-time rollback popover,
 *  so a responsive-hidden badge (such as the Settings mobile header at desktop
 *  width) cannot open an unanchored popover or prematurely dismiss the visible one. */
function isBadgeVisible(node: HTMLElement | null): boolean {
  if (!node) return false;
  if (typeof node.checkVisibility === 'function' && !node.checkVisibility()) return false;
  for (let cur: HTMLElement | null = node; cur; cur = cur.parentElement) {
    if (cur.hidden) return false;
    if (window.getComputedStyle(cur).display === 'none') return false;
  }
  return true;
}

// Dev / regression builds carry long versions like
// `3.0.1.dev33+g1df6865a1.d20260608`. Collapse to the release core
// (major.minor.patch) + a short tail, dropping the build metadata in between,
// so the badge stays tiny — e.g. `3.0.1…0608`. The full string is still
// available via the trigger's title tooltip and the popup's current-version row.
function shortenVersion(value: string, tail = 4): string {
  const core = value.match(/^\d+\.\d+\.\d+/)?.[0] ?? value;
  if (value.length <= core.length + 1 + tail) return value;
  return `${core}…${value.slice(-tail)}`;
}

const REMOTE_RECONNECT_POLL_MS = 2000;
const REMOTE_RECONNECT_TIMEOUT_MS = 120_000;
const REMOTE_REQUEST_TIMEOUT_MS = 35 * 60_000;
// How long a cut `/api/upgrade` keeps retrying `/api/version` before any install has been seen.
const CUT_RECONNECT_MS = 60_000;
const TERMINAL_REMOTE_PHASES = ['completed', 'failed', 'declined', 'expired'];
// A check or setting change the host has not answered by then is reported from its receipt as it stands.
const CONTROL_REQUEST_TIMEOUT_MS = 2 * 60_000;
const INITIAL_VERSION_RETRY_DELAYS_MS = [5_000, 15_000, 60_000];
type LocalProgramView = Omit<ProgramLayerView, 'layerOffered' | 'followTimedOut'>;

const IDLE_PROGRAM_VIEW: LocalProgramView = {
  requesting: false,
  error: null,
  waiting: false,
  fromVersion: null,
  timedOut: false,
};

function sameProgramLeft(a: ProgramLayerLeft | null | undefined, b: ProgramLayerLeft | null | undefined): boolean {
  if (!a && !b) return true;
  if (!a || !b) return false;
  return a.why === b.why
    && (a.version ? normalizeVersion(a.version) : null) === (b.version ? normalizeVersion(b.version) : null);
}

function ShownInstanceVersion({ name, appUpdate, size }: { name: string; appUpdate: boolean; size: 'chip' | 'row' }) {
  const present = usePresentDesktopClient();
  return <InstanceVersionChip name={name} appUpdate={appUpdate} size={size} onPresent={() => present('updates')} />;
}

/** The version of the Avibe this page belongs to, and its update panel. Inside the desktop app on another
 *  computer's instance the page shows that instance's version and leaves the panel to the shell, which draws
 *  it for the instance and for this computer's app together (ui/design: update/instance-and-app). */
export const VersionBadge: React.FC<{
  openUpward?: boolean;
  /** `row`: in the desktop app's bottom row (`VersionChip`'s `row`). */
  size?: 'chip' | 'row';
}> = ({ openUpward = false, size = 'chip' }) => {
  const client = useDesktopClientProjection();
  const { t } = useTranslation();
  const api = useApi();
  const statusContext = React.useContext(StatusContext);
  const { state: serviceReadinessState, migrating: serviceMigrating } = useServiceReadiness();
  const prevReadinessStateRef = React.useRef(serviceReadinessState);
  const serviceMigratingRef = React.useRef(serviceMigrating);
  const remoteReconnectControllerRef = React.useRef<{ pause: () => void; resume: () => void } | null>(null);
  const programReconnectControllerRef = React.useRef<{ pause: () => void; resume: () => void } | null>(null);
  React.useEffect(() => {
    serviceMigratingRef.current = serviceMigrating;
    if (serviceMigrating) {
      remoteReconnectControllerRef.current?.pause();
      programReconnectControllerRef.current?.pause();
    } else {
      remoteReconnectControllerRef.current?.resume();
      programReconnectControllerRef.current?.resume();
    }
  }, [serviceMigrating]);
  const { capabilities } = useInstanceAuthorization();
  const inDesktopShell = isDesktopShell();
  const isDesktop = useIsDesktop();
  const shellActions = React.useMemo(() => desktopUpdateShellActions(), []);
  const [desktopActions, setDesktopActions] = React.useState<DesktopUpdateShellActions | null>(null);
  const [desktopUpdaterStatus, setDesktopUpdaterStatus] = React.useState<'pending' | 'available' | 'unavailable'>(
    shellActions ? 'pending' : 'unavailable',
  );
  const [versionRead, setVersionInfo] = React.useState<VersionInfo | null>(null);
  // A standalone Runtime's offer from the user's own check, which may be a silent release unprompted reads leave out.
  const [checkedOffer, setCheckedOffer] = React.useState<VersionInfo | null>(null);
  const checkedOfferRef = React.useRef<VersionInfo | null>(null);
  React.useEffect(() => {
    checkedOfferRef.current = checkedOffer;
  }, [checkedOffer]);
  // What was known when the user's own check failed; null once one succeeds.
  const [failedCheck, setFailedCheck] = React.useState<VersionInfo | null>(null);
  const versionInfo = React.useMemo(
    () => versionRead && keepFailedCheck(keepCheckedOffer(versionRead, checkedOffer), failedCheck),
    [versionRead, checkedOffer, failedCheck],
  );
  const isRemoteInDesktopClient = client?.connection.committed.kind === 'remote';
  // Before `/api/version` answers inside the desktop shell, keep ownership
  // fail-closed as desktop-managed without exposing native updater actions until
  // `managed_by === 'desktop'` is confirmed; once loaded, a script-adopted
  // Runtime (`managed_by !== 'desktop'`) owns its own updates just like a tab.
  const desktopShellOwnsUpdater = inDesktopShell && !isRemoteInDesktopClient && versionInfo?.managed_by === 'desktop';
  const isDesktopManaged = versionInfo ? versionInfo.managed_by === 'desktop' : inDesktopShell;
  const standalone = Boolean(versionInfo) && !isDesktopManaged && !isRemoteInDesktopClient;
  const standaloneManager = standalone && capabilities.can_manage_instance;
  const [desktopUpdateState, setDesktopUpdateState] = React.useState<DesktopUpdateState | null>(null);
  const [desktopShellReconnecting, setDesktopShellReconnecting] = React.useState(false);
  const [isPopupOpen, setIsPopupOpen] = React.useState(false);
  const [checkedDuringRollbackNotice, setCheckedDuringRollbackNotice] = React.useState(false);
  const autoOpenedRollbackRef = React.useRef<string | null>(null);
  const closePopup = React.useCallback(() => {
    setIsPopupOpen(false);
    setCheckedDuringRollbackNotice(false);
    if (desktopUpdateState?.rolledBackFrom) {
      setDesktopUpdateState((prev) => (prev?.rolledBackFrom ? { ...prev, rolledBackFrom: undefined } : prev));
      void desktopActions?.dismissRollbackNotice().catch(() => undefined);
    }
  }, [desktopActions, desktopUpdateState?.rolledBackFrom]);
  const [checking, setChecking] = React.useState(false);
  const [upgrading, setUpgrading] = React.useState(false);
  const [installClickedAt, setInstallClickedAt] = React.useState<string | null>(null);
  const [cutStoppedId, setCutStoppedId] = React.useState<string | null>(null);
  const [restarting, setRestarting] = React.useState(false);
  const [restartRefused, setRestartRefused] = React.useState(false);
  const [upgradeResult, setUpgradeResult] = React.useState<UpgradeResult | null>(null);
  // The version an install was asked for, so its result never names a later offer.
  const [upgradeTarget, setUpgradeTarget] = React.useState<string | null>(null);
  const upgradeTargetRef = React.useRef<string | null>(null);
  const [versionLoadFailed, setVersionLoadFailed] = React.useState(false);
  const [remoteRequesting, setRemoteRequesting] = React.useState(false);
  const [remoteRequestError, setRemoteRequestError] = React.useState<string | null>(null);
  const [remoteUpdateTimedOut, setRemoteUpdateTimedOut] = React.useState(false);
  const [remoteDisconnected, setRemoteDisconnected] = React.useState(false);
  const [programView, setProgramView] = React.useState<LocalProgramView>(IDLE_PROGRAM_VIEW);
  const programInitialLeftRef = React.useRef<ProgramLayerLeft | null>(null);
  // When a standalone Runtime last answered a check: its `/api/version` checks live.
  const [checkedAt, setCheckedAt] = React.useState<string | null>(null);
  const nativeInstall = useAcceptedInstall(desktopUpdateState?.phase);
  const [autoUpdate, setAutoUpdate] = React.useState<boolean | null>(null);
  const [savingAutoUpdate, setSavingAutoUpdate] = React.useState(false);
  const [prereleases, setPrereleases] = React.useState<boolean | null>(null);
  const [savingPrereleases, setSavingPrereleases] = React.useState(false);
  const popupRef = React.useRef<HTMLDivElement>(null);
  const popupId = React.useId();

  // The panel's chunk is not on the first screen; fetch it once the badge is up.
  React.useEffect(() => {
    void UpdatePanel.preload();
  }, []);

  React.useEffect(() => {
    const handleClickOutside = (event: MouseEvent) => {
      if (popupRef.current && !popupRef.current.contains(event.target as Node)) {
        closePopup();
      }
    };
    if (isPopupOpen && !isDesktop) {
      document.addEventListener('mousedown', handleClickOutside);
    }
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [isPopupOpen, isDesktop, closePopup]);

  const loadAutoUpdateSetting = React.useCallback(async () => {
    try {
      const config = await api.getConfig();
      setAutoUpdate(config.update?.auto_update ?? true);
      setPrereleases(config.update?.prereleases === true);
    } catch (e) {
      console.error('Failed to load config:', e);
    }
  }, [api]);

  const handleAutoUpdateToggle = async (enabled: boolean) => {
    setSavingAutoUpdate(true);
    try {
      if (desktopShellOwnsUpdater && desktopActions) {
        await desktopActions.setAutoUpdate(enabled);
        setDesktopShellReconnecting(false);
        setDesktopUpdateState((previous) => previous && { ...previous, autoUpdate: enabled });
        return;
      }
      if (!standaloneManager) return;
      await api.mutateConfig([setConfigField(['update', 'auto_update'], enabled)]);
      setAutoUpdate(enabled);
      setVersionInfo((previous) => previous && {
        ...previous,
        auto_update: enabled,
        ...(enabled ? {} : { auto_update_status: { state: 'ok' } }),
      });
      setCheckedOffer((previous) => previous && {
        ...previous,
        auto_update: enabled,
        ...(enabled ? {} : { auto_update_status: { state: 'ok' } }),
      });
    } catch (e) {
      if (isDesktopShellReconnectingError(e)) {
        setDesktopShellReconnecting(true);
      }
      console.error('Failed to save auto-update setting:', e);
    } finally {
      setSavingAutoUpdate(false);
    }
  };

  // One switch per instance: the Runtime's `update.prereleases`, or the desktop
  // app's own update channel when the desktop app owns updates.
  const handlePrereleasesToggle = async (enabled: boolean) => {
    setSavingPrereleases(true);
    try {
      if (desktopShellOwnsUpdater && desktopActions) {
        // The shell rechecks on its new channel and publishes the result.
        await desktopActions.setPrereleases(enabled);
        setDesktopShellReconnecting(false);
        setDesktopUpdateState((previous) => previous && { ...previous, prereleases: enabled });
      } else if (standaloneManager) {
        await api.mutateConfig([setConfigField(['update', 'prereleases'], enabled)]);
        setPrereleases(enabled);
        setVersionInfo((previous) => previous && { ...previous, prereleases: enabled });
        setUpgradeResult(null);
        void checkVersion(true, enabled);
      }
    } catch (e) {
      if (isDesktopShellReconnectingError(e)) {
        setDesktopShellReconnecting(true);
      }
      console.error('Failed to save the pre-release update setting:', e);
    } finally {
      setSavingPrereleases(false);
    }
  };

  const lastReadAtRef = React.useRef(0);
  const resetOutageRef = React.useRef(() => {});
  const unmountedRef = React.useRef(false);
  React.useEffect(() => {
    unmountedRef.current = false;
    return () => { unmountedRef.current = true; };
  }, []);
  const probeOwner = React.useRef<{
    active: boolean; local: boolean; admitted: boolean; desktopManaged: boolean | null;
    sequence: number; pending: Promise<DesktopUpdateState | null> | null; followup: boolean;
    projection: DesktopClientProjection | null;
  }>({
    active: false, local: true, admitted: false, desktopManaged: null,
    sequence: 0, pending: null, followup: false, projection: null,
  });
  // A check or setting change asked of a desktop-managed host: its receipt arrives in the version snapshot.
  const [controlRequestId, setControlRequestId] = React.useState<string | null>(null);
  // A settled install receipt ends any wait for the host, however the snapshot was read.
  const reconcileInstall = React.useCallback((info: VersionInfo) => {
    if (remoteRequestSettled(info.remote_request, appVersionOf(info))) {
      setRemoteUpdateTimedOut(false);
      setRemoteDisconnected(false);
    }
  }, []);
  const applyVersionRead = React.useCallback((info: VersionInfo) => {
    lastReadAtRef.current = Date.now();
    resetOutageRef.current();
    const managed = info.managed_by === 'desktop';
    const owner = probeOwner.current;
    owner.desktopManaged = managed;
    if (!managed) {
      owner.admitted = false;
      owner.sequence += 1;
      owner.pending = null;
      owner.followup = false;
      setDesktopActions(null);
      setDesktopUpdateState(null);
      setDesktopShellReconnecting(false);
      setDesktopUpdaterStatus('unavailable');
      setRemoteDisconnected(false);
      setCutStoppedId((prev) => (prev === 'outage' || !installRunning(info)
        || (prev && prev !== (info.install?.started_at ?? 'install')) ? null : prev));
    }
    setVersionInfo((previous) => {
      const keepReconnectingNotice = Boolean(
        previous?.control_request?.request_id.startsWith('local-')
        && previous.control_request.error_code === 'desktop_shell_reconnecting'
        && !info.control_request
        && !info.install
        && info.checked_at === previous.checked_at,
      );
      return keepReconnectingNotice && previous ? { ...info, control_request: previous.control_request } : info;
    });
    setVersionLoadFailed(false);
    reconcileInstall(info);
    if (info.install) {
      setRemoteRequestError(null);
      setRemoteUpdateTimedOut(false);
      setRemoteDisconnected(false);
    }
    setProgramView((previous) => {
      if (previous.error === 'update_in_progress' && info.program_layer?.change !== 'changing') {
        return IDLE_PROGRAM_VIEW;
      }
      if (previous.timedOut) return IDLE_PROGRAM_VIEW;
      return previous;
    });
    setUpgradeResult((previous) => {
      if (activeSelfUpdateBlock(info)) return null;
      if (!previous) return previous;
      if (pythonRequirementFromUpgradeResult(previous)) {
        const effective = keepCheckedOffer(info, checkedOfferRef.current);
        const nextLatest = effective.latest ? normalizeVersion(effective.latest) : null;
        const prevTarget = upgradeTargetRef.current ? normalizeVersion(upgradeTargetRef.current) : null;
        const prevRunning = 'upgrade_result' in previous && previous.upgrade_result?.running_version
          ? normalizeVersion(previous.upgrade_result.running_version)
          : null;
        if (
          !effective.has_update
          || !nextLatest
          || (prevTarget !== null && nextLatest !== prevTarget)
          || (prevRunning !== null && normalizeVersion(effective.current) !== prevRunning)
        ) {
          return null;
        }
        return previous;
      }
      if (!('upgrade_result' in previous)) return previous;
      const local = previous.upgrade_result;
      if (local?.state !== 'installed_restart_blocked') return previous;
      if (info.upgrade_result?.state === 'installed_and_running') return null;
      if (local.installed_version && normalizeVersion(info.current) === normalizeVersion(local.installed_version)) {
        return null;
      }
      return previous;
    });
  }, [reconcileInstall]);
  const failControl = (
    action: 'check' | 'prereleases' | 'auto_update',
    enabled: boolean | undefined,
    code: string,
    restore?: Pick<VersionInfo, 'prereleases' | 'auto_update' | 'phase'>,
  ) => {
    setVersionInfo((previous) => previous && {
      ...previous,
      ...restore,
      control_request: {
        request_id: `local-${Date.now()}`, action, enabled: enabled ?? null, phase: 'failed',
        error_code: code, updated_at: new Date().toISOString(),
      },
    });
  };
  const sendControl = async (action: 'check' | 'prereleases' | 'auto_update', enabled?: boolean) => {
    setRemoteRequestError(null);
    setUpgradeResult(null);
    if (!programView.requesting && !programView.waiting) setProgramView(IDLE_PROGRAM_VIEW);
    // The host acknowledges within seconds; show the request at once, and put a setting back if it fails.
    const restore = versionInfo
      ? { prereleases: versionInfo.prereleases, auto_update: versionInfo.auto_update, phase: versionInfo.phase }
      : undefined;
    const pending = (id: string) => setVersionInfo((previous) => previous && {
      ...previous,
      ...(action === 'prereleases' ? { prereleases: enabled ?? null } : {}),
      ...(action === 'auto_update' ? { auto_update: enabled ?? null } : {}),
      control_request: {
        request_id: id, action, enabled: enabled ?? null, phase: 'checking',
        error_code: null, updated_at: new Date().toISOString(),
      },
    });
    pending('pending');
    try {
      const result = await api.requestUpdateControl(action, enabled);
      if (!result.ok) {
        failControl(action, enabled, result.error, restore);
        if (result.error === 'update_in_progress') void checkVersion(true);
        return;
      }
      if (result.snapshot) {
        applyVersionRead(result.snapshot);
        return;
      }
      if (result.request_id) {
        pending(result.request_id);
        setControlRequestId(result.request_id);
      }
    } catch (e) {
      // A check or a setting that never reached the host fails as itself: retrying it must
      // never become an install request.
      console.error('Failed to send the update request:', e);
      failControl(action, enabled, 'request_failed', restore);
    }
  };
  // A request another page sent is followed here too, until the host answers it.
  const liveControlId = versionInfo?.control_request?.phase === 'checking'
    && versionInfo.control_request.request_id !== 'pending' ? versionInfo.control_request.request_id : null;
  const followedControlId = controlRequestId ?? liveControlId;
  React.useEffect(() => {
    if (!followedControlId) return;
    let stopped = false;
    let timer: number | undefined;
    const deadline = Date.now() + CONTROL_REQUEST_TIMEOUT_MS;
    const poll = async () => {
      try {
        const fresh = await api.getVersion({ cache: false, background: true });
        if (stopped) return;
        applyVersionRead(fresh);
        const receipt = fresh.control_request;
        if (receipt?.request_id !== followedControlId || receipt.phase !== 'checking') {
          setControlRequestId(null);
          return;
        }
      } catch {
        // The next poll retries until the deadline.
      }
      if (stopped) return;
      if (Date.now() >= deadline) {
        // Unanswered in time: say so, and leave the action free to retry.
        setVersionInfo((previous) => previous && previous.control_request?.request_id === followedControlId
          && previous.control_request.phase === 'checking'
          ? {
            ...previous,
            phase: previous.phase === 'checking' ? null : previous.phase,
            control_request: { ...previous.control_request, phase: 'expired', error_code: 'timeout', updated_at: new Date().toISOString() },
          }
          : previous);
        setControlRequestId(null);
        return;
      }
      timer = window.setTimeout(() => void poll(), REMOTE_RECONNECT_POLL_MS);
    };
    timer = window.setTimeout(() => void poll(), REMOTE_RECONNECT_POLL_MS);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [api, followedControlId]);

  // Keep the stable IPC facade after a candidate/old-shell refusal. Only a new
  // successful native read restores actions; client projections are wakeups.
  const readDesktopUpdateState = React.useCallback(function probe(): Promise<DesktopUpdateState | null> {
    const owner = probeOwner.current;
    if (!shellActions || !owner.active || !owner.local || owner.desktopManaged !== true) return Promise.resolve(null);
    if (owner.pending) return owner.pending;
    const sequence = ++owner.sequence;
    const current = () => owner.active && owner.local && owner.desktopManaged === true && owner.sequence === sequence;
    const request = (async () => {
      try {
        const state = await shellActions.getState();
        if (!current()) return null;
        owner.admitted = true;
        setDesktopActions(shellActions);
        setDesktopUpdateState(state);
        setDesktopShellReconnecting(false);
        if (state.remoteRequest?.phase === 'awaiting_host') setIsPopupOpen(true);
        if (state.rolledBackFrom && autoOpenedRollbackRef.current !== state.rolledBackFrom && isBadgeVisible(popupRef.current)) {
          autoOpenedRollbackRef.current = state.rolledBackFrom;
          setIsPopupOpen(true);
        }
        setDesktopUpdaterStatus('available');
        return state;
      } catch (error) {
        if (!current()) return null;
        // Unknown commands retain the legacy fallback. Admission refusal can
        // recover on a later local completion without remounting or polling.
        owner.admitted = false;
        setDesktopActions(null);
        setDesktopShellReconnecting(isDesktopShellReconnectingError(error));
        setDesktopUpdaterStatus('unavailable');
        setDesktopUpdateState(null);
        throw error;
      } finally {
        if (owner.sequence === sequence) {
          owner.pending = null;
          if (owner.followup && owner.active && owner.local && owner.desktopManaged === true) {
            owner.followup = false;
            void probe().catch(() => undefined);
          }
        }
      }
    })();
    owner.pending = request;
    return request;
  }, [shellActions]);

  // Register before the initial timed probe: publication can follow React mount
  // while the first request is still waiting for native admission.
  React.useEffect(() => {
    const owner = probeOwner.current;
    owner.active = true;
    const initial = hasDesktopClient() ? window.__AVIBE_DESKTOP_CLIENT_STATE__ : null;
    owner.projection = isClientProjection(initial) ? initial : null;
    owner.local = !owner.projection || owner.projection.connection.committed.kind === 'local';
    const update = (event: Event) => {
      const next: unknown = (event as CustomEvent).detail;
      if (!hasDesktopClient() || !isClientProjection(next) || !isNewerClientState(next, owner.projection)) return;
      const retired = owner.projection !== null && next.generation !== owner.projection.generation;
      owner.projection = next;
      owner.local = next.connection.committed.kind === 'local';
      if (!owner.local || retired) {
        owner.admitted = false;
        owner.sequence += 1;
        owner.pending = null;
        owner.followup = false;
        setDesktopActions(null);
        setDesktopUpdateState(null);
        setDesktopUpdaterStatus(owner.local && owner.desktopManaged !== false ? 'pending' : 'unavailable');
        setIsPopupOpen(false);
        if (!owner.local) return;
      }
      if (owner.desktopManaged !== true) return;
      if (owner.pending) owner.followup = true;
      else void readDesktopUpdateState().catch(() => undefined);
    };
    window.addEventListener(DESKTOP_CLIENT_STATE_EVENT, update);
    return () => {
      window.removeEventListener(DESKTOP_CLIENT_STATE_EVENT, update);
      owner.active = false;
      owner.admitted = false;
      owner.desktopManaged = null;
      owner.sequence += 1;
      owner.pending = null;
      owner.followup = false;
    };
  }, [readDesktopUpdateState]);

  const waitForDesktopUpdate = async (): Promise<DesktopUpdateState | null> => {
    if (!shellActions) return null;
    while (true) {
      const state = await readDesktopUpdateState();
      if (!state || !['checking', 'downloading', 'installing'].includes(state.phase)) {
        return state;
      }
      await new Promise((resolve) => setTimeout(resolve, 100));
    }
    return readDesktopUpdateState();
  };

  // An explicit refresh skips the shared read cache, so a check the desktop app
  // just finished shows at once.
  const checkingRef = React.useRef(false);
  const checkVersion = async (fresh = false, channel = versionInfo?.prereleases): Promise<boolean> => {
    checkingRef.current = true;
    setChecking(true);
    const nativeActions = fresh && desktopShellOwnsUpdater ? desktopActions : null;
    try {
      if (nativeActions) {
        try {
          await nativeActions.check();
          setDesktopShellReconnecting(false);
          await waitForDesktopUpdate();
        } catch (e) {
          if (isDesktopShellReconnectingError(e)) {
            setDesktopShellReconnecting(true);
          }
          console.error('Failed to check desktop update state:', e);
        }
      }
      // A manager's check on a standalone Runtime is the user's own: it also finds a silent release.
      let checked: VersionInfo | undefined;
      if (fresh && !nativeActions && standaloneManager) {
        const asked = versionInfo && { ...versionInfo, prereleases: channel };
        try {
          const result = await api.requestUpdateControl('check');
          checked = result.ok ? result.snapshot : undefined;
          setFailedCheck(result.ok ? null : asked);
        } catch (e) {
          // It did not get there, or its answer was lost on the way through the tunnel.
          setFailedCheck(asked);
          throw e;
        }
      }
      if (checked) {
        checkedOfferRef.current = checked;
        setCheckedOffer(checked);
      }
      const rereadVersion = fresh || Boolean(shellActions);
      const info = checked ?? await api.getVersion(rereadVersion ? { cache: false } : undefined);
      applyVersionRead(info);
      setCheckedAt(new Date().toISOString());
      if (info.managed_by === 'desktop' && shellActions && !nativeActions) {
        try {
          const state = await readDesktopUpdateState();
          if (fresh && state) {
            await shellActions.check();
            await waitForDesktopUpdate();
          } else if (state && ['checking', 'downloading', 'installing'].includes(state.phase)) {
            await waitForDesktopUpdate();
          }
        } catch (e) {
          if (isDesktopShellReconnectingError(e)) {
            setDesktopShellReconnecting(true);
          }
          console.error('Failed to check desktop update state:', e);
        }
      }
      return true;
    } catch (e) {
      console.error('Failed to check version:', e);
      setVersionLoadFailed(true);
      return false;
    } finally {
      checkingRef.current = false;
      setChecking(false);
    }
  };
  const checkVersionRef = React.useRef(checkVersion);
  React.useEffect(() => {
    checkVersionRef.current = checkVersion;
  });
  React.useEffect(() => {
    if (!versionLoadFailed || versionInfo || isRemoteInDesktopClient) return;
    let cancelled = false;
    let timer: number | undefined;
    let step = 0;
    const schedule = () => {
      const delay = INITIAL_VERSION_RETRY_DELAYS_MS[step++];
      if (delay === undefined || cancelled) return;
      timer = window.setTimeout(() => {
        timer = undefined;
        if (cancelled) return;
        if (checkingRef.current) { schedule(); return; }
        void checkVersionRef.current(true).then((ok) => { if (!ok && !cancelled) schedule(); });
      }, delay);
    };
    schedule();
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [isRemoteInDesktopClient, versionInfo, versionLoadFailed]);

  React.useEffect(() => {
    if (!desktopShellOwnsUpdater) return;
    const handleOpenUpdates = (event: Event) => {
      if (!probeOwner.current.active || !probeOwner.current.local || !probeOwner.current.admitted || probeOwner.current.desktopManaged !== true || !desktopActions || desktopUpdaterStatus !== 'available') return;
      window.__AVIBE_DESKTOP_UPDATES_HANDLED__ = true;
      event.preventDefault();
      setIsPopupOpen(true);
      void readDesktopUpdateState().then((state) => {
        if (!state || !probeOwner.current.admitted || !probeOwner.current.local || probeOwner.current.desktopManaged !== true) return;
        if (!state.rolledBackFrom && (!state.remoteRequest || TERMINAL_REMOTE_PHASES.includes(state.remoteRequest.phase))) {
          void checkVersion(true);
        }
      }).catch(() => undefined);
    };
    window.addEventListener(DESKTOP_OPEN_UPDATES_EVENT, handleOpenUpdates);
    if (probeOwner.current.admitted && probeOwner.current.desktopManaged === true && desktopActions && desktopUpdaterStatus === 'available') {
      // Page load is earlier than listener readiness. This notification cannot
      // create an open request; it only lets the shell deliver one it retained.
      // Older shells lack the command and keep the existing event-only path.
      void desktopActions.panelReady().catch(() => undefined);
    }
    return () => window.removeEventListener(DESKTOP_OPEN_UPDATES_EVENT, handleOpenUpdates);
    // The updater actions and API are stable for the lifetime of the Workbench.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, [desktopShellOwnsUpdater, desktopUpdaterStatus]);

  React.useEffect(() => {
    if (!desktopShellOwnsUpdater || desktopUpdaterStatus !== 'available') return;
    let active = true;
    let unlisten: (() => Promise<void>) | null = null;
    void listenDesktopUpdateState((state) => {
      if (!active || !probeOwner.current.active || !probeOwner.current.local || !probeOwner.current.admitted || probeOwner.current.desktopManaged !== true) return;
      setDesktopUpdateState(state);
      if (state.remoteRequest?.phase === 'awaiting_host') setIsPopupOpen(true);
      if (state.rolledBackFrom && autoOpenedRollbackRef.current !== state.rolledBackFrom && isBadgeVisible(popupRef.current)) {
        autoOpenedRollbackRef.current = state.rolledBackFrom;
        setIsPopupOpen(true);
      }
      setChecking(state.phase === 'checking');
      setUpgrading(['downloading', 'installing'].includes(state.phase));
    }).then((cleanup) => {
      if (!active) {
        void cleanup?.();
      } else {
        unlisten = cleanup;
      }
    }).catch((error) => {
      // State snapshots remain the compatibility fallback when the shell has
      // updater IPC but lacks the event plugin permission.
      console.error('Failed to subscribe to desktop update state:', error);
    });
    return () => {
      active = false;
      void unlisten?.();
    };
  }, [desktopShellOwnsUpdater, desktopUpdaterStatus]);

  React.useEffect(() => {
    const timer = window.setTimeout(() => {
      void checkVersion();
    }, 0);
    return () => window.clearTimeout(timer);
    // This runs once per mounted badge. The desktop path waits one task so the
    // shell's startup updater can publish its result.
    // The API and updater actions are stable for the lifetime of the Workbench.
    // eslint-disable-next-line react-hooks-js/exhaustive-deps
  }, []);

  React.useEffect(() => {
    // Desktop-managed Runtimes and remote instances in the desktop client never read Runtime update config here.
    if (isDesktopManaged || isRemoteInDesktopClient || !capabilities.can_manage_instance) return;
    const timer = window.setTimeout(() => {
      void loadAutoUpdateSetting();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [capabilities.can_manage_instance, isDesktopManaged, isRemoteInDesktopClient, loadAutoUpdateSetting]);

  const answeringVersion = async () => {
    try {
      return normalizeVersion((await api.getVersion({ cache: false, background: true })).current);
    } catch (error) {
      // A refusal is an answer too: this page may have been signed out by the restart.
      if (error instanceof ApiError && error.status >= 400 && error.status < 500) return null;
      throw error;
    }
  };

  const handleUpgrade = async () => {
    if (desktopShellOwnsUpdater && desktopActions) {
      setUpgrading(true);
      try {
        const target = desktopUpdateState?.latest;
        if (!target) return;
        await desktopActions.install(target);
        setDesktopShellReconnecting(false);
        nativeInstall.accept();
        await waitForDesktopUpdate();
      } catch (error) {
        if (isDesktopShellReconnectingError(error)) {
          setDesktopShellReconnecting(true);
        }
        // A rejected request installed nothing; the shell still reports what is offered.
        console.error('The desktop app did not accept the install:', error);
      } finally {
        setUpgrading(false);
      }
      return;
    }
    if (!capabilities.can_manage_instance || !versionInfo) return;
    // Clicking Update is the decision to update, interruption included: the
    // request carries that consent, so the server's active-work check never
    // asks a second time.
    const options = { confirmInterrupt: true };
    if (!isDesktopManaged) {
      if (upgrading) return;
      setUpgrading(true);
      setInstallClickedAt(new Date().toISOString());
      setCutStoppedId(null);
      setRemoteDisconnected(false);
      setUpgradeResult(null);
      const startedFrom = versionInfo.current;
      const target = versionInfo?.latest ?? undefined;
      upgradeTargetRef.current = target ?? null;
      setUpgradeTarget(target ?? null);
      let onItsWay = false;
      try {
        // Exactly the version on screen: the Runtime refuses one that is not a newer published release.
        const result = await api.doUpgrade({ ...options, targetVersion: target });
        const refusalBlock = !('error' in result)
          ? selfUpdateBlockFromUpgradeResult(result, activeSelfUpdateBlock(versionInfo)?.code)
          : null;
        if (refusalBlock) {
          setUpgradeResult(null);
          setVersionInfo((previous) => previous && ({
            ...previous,
            self_update_block: refusalBlock,
            ...(Array.isArray(previous.host_actions)
              ? { host_actions: previous.host_actions.filter((action) => action !== 'install') }
              : {}),
          }));
          return;
        }
        // A repeated request finds the first one's install or restart: an update is on its way.
        if (!result.ok && 'code' in result
          && (result.code === 'install_locked' || result.code === 'restart_pending' || result.code === 'activation_superseded')) {
          onItsWay = true;
          throw new TypeError(result.message);
        }
        setUpgradeResult(result);
        if (result.ok && result.restarting) {
          setRestarting(true);
          statusContext?.notifyRestarting?.();
          scheduleUpgradeReload(
            () => {
              reportNativePageReloadReason('upgrade_reload');
              window.location.reload();
            },
            undefined,
            { isMigrating: isServiceMigratingNow, answering: answeringVersion, from: normalizeVersion(startedFrom) },
          );
        } else if (result.ok) {
          void checkVersion(true);
        }
      } catch (error) {
        // A cut connection or proxy timeout (e.g. 524/504 HTML) ends the request
        // without an answer from Avibe while the install may still be running.
        const withoutAnswer = !(error instanceof ApiError)
          || (error.code === null && error.status >= 500);
        if (withoutAnswer) {
          const deadline = Date.now() + FOLLOW_LIMIT_MS;
          let lastAnswerAt = Date.now();
          let lastInstallId = 'install';
          let sawInstall = onItsWay;
          let clearReads = 0;
          while (!unmountedRef.current) {
            try {
              const fresh = await api.getVersion({ cache: false, background: true });
              if (unmountedRef.current) return;
              lastAnswerAt = Date.now();
              applyVersionRead(fresh);
              if (normalizeVersion(fresh.current) !== normalizeVersion(startedFrom)) {
                upgradeTargetRef.current = fresh.current;
                setUpgradeTarget(fresh.current);
                setUpgradeResult({ ok: true, message: '', output: null, restarting: false });
                reportNativePageReloadReason('upgrade_reload');
                window.location.reload();
                return;
              }
              if (fresh.install?.phase === 'restarting'
                || fresh.upgrade_result?.state === 'installed_restart_blocked') return;
              if (installRunning(fresh)) {
                sawInstall = true;
                lastInstallId = fresh.install?.started_at ?? 'install';
                clearReads = 0;
              } else {
                clearReads += 1;
                if (!sawInstall || clearReads >= 2) break;
              }
            } catch {
              if (unmountedRef.current) return;
              // The cut can outlast the first read: wait up to 60 s for a tunnel or network to return.
              if (!sawInstall && Date.now() - lastAnswerAt >= CUT_RECONNECT_MS) break;
              setRemoteDisconnected(true);
              clearReads = 0;
              if (Date.now() - lastAnswerAt >= SILENCE_LIMIT_MS) { setCutStoppedId('outage'); return; }
            }
            if (Date.now() >= deadline) { setCutStoppedId(lastInstallId); return; }
            await new Promise((resolve) => window.setTimeout(resolve, 3000));
          }
          if (unmountedRef.current) return;
        }
        setUpgradeResult({ ok: false, message: String(error), output: null, restarting: false });
      } finally {
        setUpgrading(false);
        setInstallClickedAt(null);
      }
      return;
    }
    if (!canRequestRemoteUpdate || remoteRequesting) return;
    // Preserve the exact manifest target on the wire; normalization is display-only.
    const target = versionInfo?.latest;
    if (!target) return;
    setRemoteRequesting(true);
    setRemoteRequestError(null);
    try {
      const result = await api.requestDesktopUpdate(target, options);
      if (!result.ok) {
        setRemoteRequestError(result.error);
        if (result.error === 'update_in_progress') void checkVersion(true);
      } else {
        setRemoteUpdateTimedOut(false);
        // Keep tracking this receipt even if the host disconnects before its
        // next version response. An acknowledgement is not installation success.
        setVersionInfo((previous) => previous && ({
          ...previous,
          remote_request: {
            request_id: result.request_id, target,
            phase: 'acknowledged', progress: null, error_code: null,
            updated_at: new Date().toISOString(),
          },
        }));
      }
    } catch {
      setRemoteRequestError('request_failed');
    } finally {
      setRemoteRequesting(false);
    }
  };

  const handleProgramChange = async (program: string) => {
    if (!versionInfo || programView.requesting || programView.waiting) return;
    const fromVersion = versionInfo.current;
    programInitialLeftRef.current = versionInfo.program_layer?.left ?? null;
    setRemoteRequestError(null);
    setProgramView({ requesting: true, error: null, waiting: false, fromVersion, timedOut: false });
    try {
      const result = await api.requestProgramUpdate(program);
      if (unmountedRef.current) return;
      if (!result.ok) {
        setProgramView({
          requesting: false,
          error: result.error || 'failed',
          waiting: false,
          fromVersion,
          timedOut: false,
        });
        if (result.error === 'update_in_progress') void checkVersion(true);
        return;
      }
      statusContext?.notifyRestarting?.();
      setProgramView({ requesting: false, error: null, waiting: true, fromVersion, timedOut: false });
    } catch (error) {
      if (unmountedRef.current) return;
      // A lost answer (cut connection, 502/504, or a body that is not Avibe's) may still have started
      // the switch; poll `/api/version` as waiting, which ends on "didn't finish" if nothing began.
      const withoutAnswer = !(error instanceof ApiError) || error.code === null;
      if (withoutAnswer) {
        statusContext?.notifyRestarting?.();
        setProgramView({ requesting: false, error: null, waiting: true, fromVersion, timedOut: false });
      } else {
        setProgramView({ requesting: false, error: 'failed', waiting: false, fromVersion, timedOut: false });
      }
    }
  };

  const handleRestart = async () => {
    if (!statusContext || restarting || upgrading) return;
    setRestarting(true);
    setRestartRefused(false);
    try {
      await statusContext.control('restart');
      scheduleUpgradeReload(
        () => {
          reportNativePageReloadReason('upgrade_reload');
          window.location.reload();
        },
        undefined,
        { isMigrating: isServiceMigratingNow, answering: answeringVersion, from: versionInfo && normalizeVersion(versionInfo.current) },
      );
    } catch (error) {
      console.error('Failed to restart Avibe:', error);
      if ((error as { code?: unknown } | null)?.code === 'restart_refused') {
        setRestartRefused(true);
      }
      setRestarting(false);
    }
  };

  const remoteDesktopWeb = isDesktopManaged && !inDesktopShell && !isRemoteInDesktopClient && desktopUpdaterStatus === 'unavailable';
  const canRequestRemoteUpdate = remoteDesktopWeb && capabilities.can_manage_instance;
  const hostInstall = versionInfo?.install ?? null;
  const remoteRequest = versionInfo?.remote_request ?? null;
  const remoteRequestActive = Boolean(remoteRequest && !TERMINAL_REMOTE_PHASES.includes(remoteRequest.phase));
  const remoteCompleted = remoteRequest?.phase === 'completed' && remoteRequestSettled(remoteRequest, appVersionOf(versionInfo));
  const completedTargetStillReportedAvailable = remoteCompleted
    && normalizeVersion(versionInfo?.latest ?? '') === normalizeVersion(remoteRequest?.target ?? '');
  const nativeState = desktopShellOwnsUpdater && desktopActions ? desktopUpdateState : null;
  const programLayer = versionInfo?.program_layer ?? null;
  const readyLayer = programLayer?.ready ?? null;
  const localRemoteRequest = nativeState?.remoteRequest?.phase === 'awaiting_host'
    ? nativeState.remoteRequest : null;
  const refreshBlockedByRemoteRequest = nativeState
    ? Boolean(nativeState.remoteRequest
      && !TERMINAL_REMOTE_PHASES.includes(nativeState.remoteRequest.phase))
    : !hostInstall && remoteRequestActive && !remoteUpdateTimedOut;
  // A desktop-managed Runtime relays the desktop app's own conclusion. The
  // shell also exposes its in-memory state so a fresh native check lights the
  // badge before the Runtime's status file has been reread.
  // A discovered offer is always visible in the unified panel. The saved
  // skip is still consumed by the unattended installer, but it no longer
  // hides the signed offer from the user-facing availability badge.
  const activeBlock = activeSelfUpdateBlock(versionInfo);
  const shellVersion = inDesktopShell ? window.__AVIBE_DESKTOP_VERSION__ : undefined;
  const runtimeVersion = versionInfo?.current;
  const sealedVersion = programLayer?.active ? programLayer.sealed_version : undefined;
  // A shell can serve a Runtime it did not start, such as one it adopted.
  // When a program layer runs over the sealed app, compare the shell against `sealed_version`.
  const hasVersionSkew = Boolean(
    shellVersion && (sealedVersion ?? runtimeVersion)
    && normalizeVersion(shellVersion) !== normalizeVersion((sealedVersion ?? runtimeVersion)!),
  );
  // A browser on a desktop-managed host names the desktop app's version, as the panel does,
  // unless a program layer is running, where `current` is the running layer's version.
  const relayedAppVersion = !inDesktopShell && versionInfo?.desktop_version
    ? normalizeVersion(versionInfo.desktop_version) : undefined;
  const currentVersion = (
    programLayer?.active && runtimeVersion
      ? normalizeVersion(runtimeVersion)
      : hasVersionSkew ? runtimeVersion : shellVersion ?? relayedAppVersion ?? runtimeVersion
  ) || '...';
  const isSourceBuild = !isDesktopManaged && versionInfo?.build?.kind === 'source';
  const sourceRevision = versionInfo?.build?.revision;
  const shortSourceRevision = sourceRevision?.slice(0, 12) || t('dashboard.unknownRevision');
  const displayVersion = isSourceBuild
    ? shortSourceRevision
    : isLayerVersion(currentVersion)
      ? formatVersion(currentVersion)
      : shortenVersion(currentVersion);
  const badgeTitle = hasVersionSkew
    ? t('dashboard.runtimeVersionSkew', { app: shellVersion, runtime: formatVersion(runtimeVersion ?? '') })
    : isSourceBuild
      ? t(versionInfo?.build?.dirty ? 'dashboard.sourceRevisionTitleDirty' : 'dashboard.sourceRevisionTitle', {
        revision: sourceRevision || t('dashboard.unknownRevision'),
      })
      : t('dashboard.versionTitle', { version: formatVersion(currentVersion) });
  // Desktop details belong in the shared floating layer, outside the sidebar.
  // Phones retain their fixed panel below the header.
  const Popup = isDesktop ? PopoverContent : 'div';

  const handleSkipDesktopUpdate = async () => {
    if (!desktopShellOwnsUpdater || !desktopActions) return;
    try {
      if (desktopUpdateState?.remoteRequest?.phase === 'awaiting_host') {
        await desktopActions.declineRemoteRequest();
      } else {
        await desktopActions.skip();
      }
      await readDesktopUpdateState();
      closePopup();
    } catch (e) {
      console.error('Failed to skip desktop update:', e);
    }
  };

  const handleBadgeClick = () => {
    if (desktopShellOwnsUpdater && desktopUpdaterStatus === 'unavailable' && !desktopShellReconnecting) {
      window.location.href = 'avibe://updates';
    }
  };

  const requestSettled = remoteRequestSettled(remoteRequest, appVersionOf(versionInfo));
  const remoteRequestId = remoteDesktopWeb && !hostInstall && !requestSettled ? remoteRequest?.request_id : undefined;
  const trackingRemoteRequest = Boolean(remoteRequestId) && !remoteUpdateTimedOut;
  const managedObserver = Boolean(versionInfo) && remoteDesktopWeb && !upgrading && !restarting;

  // An install this page did not start (standalone CLI/web/auto-update, a desktop-managed host's
  // own local/auto install, or a program layer change started elsewhere): shown as running and followed to its end.
  const followEnabled = (standalone && !upgrading && !restarting && !cutStoppedId)
    || (managedObserver && !remoteRequestId && Boolean(hostInstall))
    || (Boolean(programLayer?.change === 'changing') && !programView.waiting && !programView.requesting && !programView.timedOut);
  const {
    running: followingInstall,
    timedOut: followTimedOut,
    disconnected: followDisconnected,
    receive: receiveVersion,
    resetOutage,
  } = useFollowInstall(versionInfo, applyVersionRead, followEnabled);
  const externalProgramChanging = Boolean(programLayer?.change === 'changing') && !followTimedOut && !programView.timedOut;
  const programChanging = programView.requesting || programView.waiting || externalProgramChanging;
  const relayView = {
    requesting: remoteRequesting,
    error: remoteRequestError,
    timedOut: remoteUpdateTimedOut,
    disconnected: remoteDisconnected || (Boolean(hostInstall) && followDisconnected),
    installTimedOut: followTimedOut,
    migrating: serviceMigrating,
  };
  const relayOffer = !nativeState && isDesktopManaged && versionInfo
    ? relayAppOfferState(versionInfo, relayView)
    : null;
  const nativeUpdateFailed = Boolean(
    nativeState && nativeState.phase === 'error'
    && (nativeInstall.failed
      || (nativeState.remoteRequest?.phase === 'failed' && nativeState.remoteRequest.errorCode !== 'check_failed')),
  );
  const layerOffered = isProgramLayerOffered({
    readyVersion: readyLayer?.version,
    appInstallActive: nativeState
      ? ['downloading', 'installing', 'installed'].includes(nativeState.phase)
      : relayOffer?.appInstallActive ?? false,
    appUpdateFailed: nativeState ? nativeUpdateFailed : relayOffer?.appUpdateFailed ?? false,
    localRemoteRequest: Boolean(localRemoteRequest),
    appAvailableVersion: nativeState
      ? (nativeState.phase === 'available' ? nativeState.latest : null)
      : relayOffer?.appAvailableVersion ?? null,
  });
  const hasUpdate = layerOffered || (nativeState
    ? nativeState.phase === 'available'
    : versionInfo?.has_update === true && !completedTargetStillReportedAvailable && !activeBlock);
  React.useEffect(() => {
    resetOutageRef.current = resetOutage;
  }, [resetOutage]);
  const readCoalescedVersion = useCoalescedVersionRead();
  const readBackgroundVersion = React.useCallback(() => (
    readCoalescedVersion().then((fresh) => {
      lastReadAtRef.current = Date.now();
      receiveVersion(fresh);
    }).catch(() => undefined)
  ), [readCoalescedVersion, receiveVersion]);
  const restartHint = useDeviceChannelRestartHint();
  // An install may have started since this page last read the version: read again quietly on focus/return.
  // Inside the Desktop app on the local instance, re-read on return only while a restart notice is lit
  // or program layers are active on this host.
  useReadOnReturn(
    (standalone || managedObserver || Boolean(programLayer) || Boolean(inDesktopShell && restartHint))
      && !upgrading && !restarting && !programView.waiting && !programView.requesting && !trackingRemoteRequest && !followedControlId && !checking,
    readBackgroundVersion,
  );
  const retryInitialVersion = React.useCallback(() => {
    if (!checkingRef.current) void checkVersionRef.current(true);
  }, []);
  useReadOnReturn(versionLoadFailed && !versionInfo && !isRemoteInDesktopClient, retryInitialVersion);
  // Opening the popover on a desktop-managed host rereads `/api/version` (never POST check) unless fresh.
  const prevPopupOpenRef = React.useRef(false);
  React.useEffect(() => {
    const opened = isPopupOpen && !prevPopupOpenRef.current;
    prevPopupOpenRef.current = isPopupOpen;
    if (!opened || (!managedObserver && !programLayer) || checking || remoteRequesting || programChanging || trackingRemoteRequest || followedControlId) return;
    if (document.visibilityState !== 'visible' || Date.now() - lastReadAtRef.current < REFRESH_MIN_INTERVAL_MS) return;
    void readBackgroundVersion();
  }, [isPopupOpen, managedObserver, programLayer, checking, remoteRequesting, programChanging, trackingRemoteRequest, followedControlId, readBackgroundVersion]);
  const activePythonRequirement = standalone && !isSourceBuild ? pythonRequirementFromUpgradeResult(upgradeResult) : null;
  const pythonGuidanceShown = Boolean(
    isPopupOpen
    && activePythonRequirement
    && versionInfo?.has_update
    && versionInfo.latest
    && !activeBlock
    && !versionInfo.install
    && versionInfo.upgrade_result?.state !== 'installed_restart_blocked'
    && (upgradeTarget === null || normalizeVersion(upgradeTarget) === normalizeVersion(versionInfo.latest))
    && !upgrading
    && !restarting
    && !checking,
  );
  // Recover from an external restart (such as running the official installer with `--restart`
  // in a terminal) only while the Python-requirement notice is actually displayed in the open
  // panel, leaving every other page and closed panels untouched.
  React.useEffect(() => {
    const prev = prevReadinessStateRef.current;
    prevReadinessStateRef.current = serviceReadinessState;
    if (!pythonGuidanceShown) return;
    if (prev !== 'ready' && serviceReadinessState === 'ready') {
      if (prev === 'restarting' || prev === 'migrating' || prev === 'stopped') {
        setUpgradeResult((previous) => (
          pythonRequirementFromUpgradeResult(previous) ? null : previous
        ));
      }
      void readBackgroundVersion();
    }
  }, [pythonGuidanceShown, serviceReadinessState, readBackgroundVersion]);
  // Modest foreground poll for a desktop-managed host (discovers host installs and ready
  // layers without a click, and keeps a recovery read going after a follow timeout), and
  // for a standalone Runtime only while the Python-requirement notice is displayed in the
  // open panel so a fast side-by-side external restart reconnects and reloads without
  // manual refresh or focus change.
  useManagedIdlePoll(
    (((managedObserver || Boolean(programLayer)) && !followingInstall && !programChanging && !trackingRemoteRequest && !remoteRequesting && !followedControlId)
      || (pythonGuidanceShown && !serviceMigrating))
      && !checking,
    readBackgroundVersion,
  );

  // Follow a program layer switch started on this page until `/api/version` reports another `current`,
  // settles back on the same version (`change: "failed"` or new `left`), or stops answering for two minutes.
  const programWaiting = programView.waiting;
  const programFromVersion = programView.fromVersion ?? null;
  React.useEffect(() => {
    if (!programWaiting || !programFromVersion) return;
    let stopped = false;
    let pollTimer: number | undefined;
    let outageDeadline: number | undefined;
    let outageRemainingMs: number | undefined;
    let outageTimer: number | undefined;
    const controller = new AbortController();
    const clearOutageTimer = () => {
      if (outageTimer !== undefined) {
        window.clearTimeout(outageTimer);
        outageTimer = undefined;
      }
      outageDeadline = undefined;
    };
    const clearOutage = () => {
      clearOutageTimer();
      outageRemainingMs = undefined;
    };
    const stop = () => {
      stopped = true;
      programReconnectControllerRef.current = null;
      window.clearTimeout(pollTimer);
      clearOutage();
      controller.abort();
    };
    const timeOut = () => {
      if (stopped) return;
      stop();
      setProgramView((previous) => ({ ...previous, requesting: false, waiting: false, timedOut: true }));
    };
    const armOutage = (delayMs: number) => {
      if (stopped || outageTimer !== undefined) return;
      outageDeadline = Date.now() + delayMs;
      outageTimer = window.setTimeout(timeOut, Math.max(0, delayMs));
    };
    const startOutage = () => {
      if (outageTimer !== undefined) return;
      if (serviceMigratingRef.current) {
        if (outageRemainingMs === undefined) outageRemainingMs = REMOTE_RECONNECT_TIMEOUT_MS;
        return;
      }
      const budget = outageRemainingMs ?? REMOTE_RECONNECT_TIMEOUT_MS;
      outageRemainingMs = budget;
      armOutage(budget);
    };
    programReconnectControllerRef.current = {
      pause: () => {
        if (outageTimer !== undefined && outageDeadline !== undefined) {
          outageRemainingMs = Math.max(0, outageDeadline - Date.now());
          clearOutageTimer();
        }
      },
      resume: () => {
        if (!stopped && outageRemainingMs !== undefined && outageTimer === undefined) {
          armOutage(outageRemainingMs);
        }
      },
    };
    const poll = async () => {
      try {
        const fresh = await api.getVersion({ cache: false, background: true, signal: controller.signal });
        if (stopped) return;
        clearOutage();
        applyVersionRead(fresh);
        if (normalizeVersion(fresh.current) !== normalizeVersion(programFromVersion)) {
          stop();
          setProgramView((previous) => ({ ...previous, requesting: false, waiting: false, error: null, timedOut: false }));
          reportNativePageReloadReason('upgrade_reload');
          window.location.reload();
          return;
        }
        const change = fresh.program_layer?.change;
        if (change === 'changing') {
          // Fetching what the new program needs can take minutes while the old one answers.
        } else if (change === 'failed') {
          stop();
          setProgramView((previous) => ({ ...previous, requesting: false, waiting: false, error: null, timedOut: false }));
          return;
        } else {
          const nextLeft = fresh.program_layer?.left ?? null;
          stop();
          if (nextLeft && !sameProgramLeft(nextLeft, programInitialLeftRef.current)) {
            setProgramView(IDLE_PROGRAM_VIEW);
          } else {
            setProgramView((previous) => ({ ...previous, requesting: false, waiting: false, timedOut: true }));
          }
          return;
        }
      } catch {
        if (stopped) return;
        startOutage();
      }
      if (!stopped) pollTimer = window.setTimeout(() => void poll(), REMOTE_RECONNECT_POLL_MS);
    };
    pollTimer = window.setTimeout(() => void poll(), REMOTE_RECONNECT_POLL_MS);
    return stop;
  }, [api, applyVersionRead, programFromVersion, programWaiting]);

  React.useEffect(() => {
    if (!remoteRequestId) return;
    let stopped = false;
    let pollTimer: number | undefined;
    let reconnectDeadline: number | undefined;
    let reconnectRemainingMs: number | undefined;
    let deadlineTimer: number | undefined;
    const requestDeadline = Date.now() + REMOTE_REQUEST_TIMEOUT_MS;
    const controller = new AbortController();
    const stop = () => {
      stopped = true;
      remoteReconnectControllerRef.current = null;
      window.clearTimeout(pollTimer);
      window.clearTimeout(deadlineTimer);
      controller.abort();
    };
    const timeOut = () => {
      stop();
      setRemoteUpdateTimedOut(true);
    };
    const armRequestDeadline = () => {
      window.clearTimeout(deadlineTimer);
      deadlineTimer = window.setTimeout(timeOut, Math.max(0, requestDeadline - Date.now()));
    };
    const armReconnectDeadline = (budgetMs: number) => {
      reconnectDeadline = Math.min(requestDeadline, Date.now() + budgetMs);
      window.clearTimeout(deadlineTimer);
      deadlineTimer = window.setTimeout(timeOut, Math.max(0, reconnectDeadline - Date.now()));
    };
    // Also bound a host that remains reachable but never advances its receipt.
    armRequestDeadline();
    const startReconnectDeadline = () => {
      if (reconnectDeadline !== undefined) return;
      if (serviceMigratingRef.current) {
        if (reconnectRemainingMs === undefined) reconnectRemainingMs = REMOTE_RECONNECT_TIMEOUT_MS;
        return;
      }
      const budget = reconnectRemainingMs ?? REMOTE_RECONNECT_TIMEOUT_MS;
      reconnectRemainingMs = budget;
      armReconnectDeadline(budget);
    };
    remoteReconnectControllerRef.current = {
      pause: () => {
        if (reconnectDeadline !== undefined) {
          reconnectRemainingMs = Math.max(0, reconnectDeadline - Date.now());
          reconnectDeadline = undefined;
          if (!stopped) armRequestDeadline();
        }
      },
      resume: () => {
        if (!stopped && reconnectRemainingMs !== undefined && reconnectDeadline === undefined) {
          armReconnectDeadline(reconnectRemainingMs);
        }
      },
    };
    const poll = async () => {
      try {
        const fresh = await api.getVersion({ cache: false, background: true, signal: controller.signal });
        if (stopped) return;
        lastReadAtRef.current = Date.now();
        if (fresh.install) {
          applyVersionRead(fresh);
          stop();
          return;
        }
        const receipt = fresh.remote_request;
        // A missing/replaced receipt cannot prove this request completed.
        if (receipt?.request_id === remoteRequestId) {
          setVersionInfo(fresh);
          setRemoteUpdateTimedOut(false);
          setRemoteDisconnected(false);
          if (receipt.phase === 'restarting') {
            startReconnectDeadline();
          } else if (TERMINAL_REMOTE_PHASES.includes(receipt.phase)) {
            if (remoteRequestSettled(receipt, appVersionOf(fresh))) {
              setRemoteUpdateTimedOut(false);
              stop();
              return;
            }
            startReconnectDeadline();
          } else if (reconnectDeadline !== undefined || reconnectRemainingMs !== undefined) {
            // A matching active receipt ends the outage, but does not grant a
            // fresh request budget on recovery or subsequent healthy reads.
            reconnectDeadline = undefined;
            reconnectRemainingMs = undefined;
            armRequestDeadline();
          }
        } else {
          startReconnectDeadline();
        }
      } catch {
        if (stopped) return;
        setRemoteDisconnected(true);
        startReconnectDeadline();
      }
      if (!stopped) pollTimer = window.setTimeout(() => void poll(), REMOTE_RECONNECT_POLL_MS);
    };
    void poll();
    return stop;
  }, [api, applyVersionRead, remoteRequestId]);

  // One panel for every owner (ui/design: update/panel): the desktop app's own
  // updater, a desktop-managed host as its Runtime relays it, or a standalone Runtime.
  const buildPanelModel = ({
    modelFromDesktopRelay,
    modelFromDesktopState,
    modelFromRuntime,
    withProgramLayer,
  }: PanelModels): UpdatePanelModel => {
  const model: UpdatePanelModel = !versionInfo && !nativeState
    ? {
      subject: isDesktopManaged ? 'host-desktop' : 'runtime', current: null, latest: null, prereleases: null, checkedAt: null,
      // A first read that failed is a failed check the user can retry, not a check still running.
      status: serviceMigrating
        ? { kind: 'database-migrating' }
        : { kind: versionLoadFailed && !checking ? 'check-failed' : 'checking' },
    }
    : nativeState
      ? modelFromDesktopState(nativeState, {
        current: currentVersion,
        checkedAt: versionInfo?.checked_at ?? null,
        installFailed: nativeInstall.failed,
        hidden: false,
        rollbackCheckRequested: checkedDuringRollbackNotice,
      })
      : isDesktopManaged && versionInfo
        ? modelFromDesktopRelay(versionInfo, relayView, inDesktopShell ? 'this-desktop' : 'host-desktop')
        : modelFromRuntime(versionInfo!, {
          checking,
          installing: upgrading,
          restarting,
          migrating: serviceMigrating,
          disconnected: remoteDisconnected || followDisconnected || followTimedOut || Boolean(cutStoppedId),
          installStartedAt: installClickedAt,
          result: upgradeResult && {
            ok: upgradeResult.ok,
            target: upgradeTarget,
            outcome: 'upgrade_result' in upgradeResult ? upgradeResult.upgrade_result ?? null : null,
            pythonRequirement: activePythonRequirement,
            installFailure: 'install_failure' in upgradeResult ? upgradeResult.install_failure ?? null : null,
          },
          prereleases: versionInfo && capabilities.can_manage_instance && !isSourceBuild ? prereleases : null,
          autoUpdate: versionInfo && capabilities.can_manage_instance && !isSourceBuild ? autoUpdate : null,
          checkedAt,
        });
  if (isSourceBuild) {
    model.status = null;
    model.latest = null;
    return model;
  }
  if (desktopShellOwnsUpdater && desktopShellReconnecting) {
    model.status = { kind: 'check-failed', reason: 'reconnecting' };
    return model;
  }
  return versionInfo?.program_layer
    ? withProgramLayer(model, versionInfo.program_layer, versionInfo.current, {
      ...programView,
      layerOffered,
      followTimedOut,
    })
    : model;
  };
  // Whether the host's desktop app predates checks and settings from here (as modelFromDesktopRelay decides).
  const legacyHost = !nativeState && isDesktopManaged && Boolean(versionInfo?.phase)
    && !(['check', 'prereleases', 'auto_update'] as const).every((action) => versionInfo?.host_actions?.includes(action));
  const refresh = () => {
    // A new check supersedes the last install's result, and reveals the real
    // check outcome below the rollback warning if one is open.
    if (desktopUpdateState?.rolledBackFrom) setCheckedDuringRollbackNotice(true);
    setUpgradeResult(null);
    setRestartRefused(false);
    setRemoteRequestError(null);
    if (!programView.requesting && !programView.waiting) setProgramView(IDLE_PROGRAM_VIEW);
    nativeInstall.reset();
    resetOutage();
    void checkVersion(true);
  };
  const manager = capabilities.can_manage_instance;
  const canManageProgram = Boolean(programLayer) && isDesktopManaged && (Boolean(nativeState) || manager);
  const hostInstallActive = Boolean(hostInstall) && !followTimedOut && !cutStoppedId;
  const settingsBusy = savingPrereleases || savingAutoUpdate || checking || upgrading || restarting
    || followingInstall || hostInstallActive || Boolean(followedControlId) || serviceMigrating || programChanging;
  const panelActions: UpdatePanelActions = { close: closePopup, settingsBusy };
  const checkDisabled = checking || upgrading || restarting || followingInstall || hostInstallActive
    || refreshBlockedByRemoteRequest || Boolean(followedControlId) || serviceMigrating || programChanging;
  const programBusy = programChanging || upgrading || restarting || followingInstall || hostInstallActive
    || Boolean(followedControlId) || serviceMigrating;
  if (nativeState) {
    // The desktop app's own updater, over its IPC.
    const actions = nativeState.hostActions;
    panelActions.check = { run: refresh, disabled: checkDisabled };
    if (layerOffered && readyLayer) {
      panelActions.update = { run: () => void handleProgramChange(readyLayer.name), disabled: programBusy };
    } else if (nativeState.phase === 'available') {
      panelActions.update = { run: () => void handleUpgrade(), disabled: upgrading || programChanging };
      panelActions.skip = { run: () => void handleSkipDesktopUpdate(), ignoreRequest: Boolean(localRemoteRequest), disabled: upgrading || programChanging };
    }
    if (typeof nativeState.prereleases === 'boolean') panelActions.setPrereleases = (enabled) => void handlePrereleasesToggle(enabled);
    if (actions?.includes('auto_update')) panelActions.setAutoUpdate = (enabled) => void handleAutoUpdateToggle(enabled);
  } else if (desktopShellOwnsUpdater && !desktopActions) {
    // A detached shell reconnecting retries IPC directly; an older shell without
    // updater IPC checks through its own deep link.
    if (desktopShellReconnecting) {
      panelActions.check = { run: refresh, disabled: checkDisabled };
    } else if (desktopUpdaterStatus === 'unavailable') {
      panelActions.check = { run: () => { window.location.href = 'avibe://updates'; } };
    }
    if (layerOffered && readyLayer && canManageProgram) {
      panelActions.update = { run: () => void handleProgramChange(readyLayer.name), disabled: programBusy };
    }
  } else if (!versionInfo) {
    // Ownership is unknown until `/api/version` answers: allow retrying the read, never mutating actions.
    panelActions.check = { run: refresh, disabled: checkDisabled };
  } else if (remoteDesktopWeb) {
    // The host's desktop app, through its Runtime.
    const actions = versionInfo?.host_actions ?? [];
    // Only a host that takes a check gets the button, except before its first result, when reading again is the check,
    // and after an install lost track of the host, when reading again is how it is found.
    if ((manager && actions.includes('check')) || !legacyHost || remoteUpdateTimedOut || remoteDisconnected || followTimedOut || programView.timedOut) {
      panelActions.check = {
        run: () => (manager && actions.includes('check') ? void sendControl('check') : refresh()),
        disabled: checkDisabled,
      };
    }
    if (manager && actions.includes('prereleases')) panelActions.setPrereleases = (enabled) => void sendControl('prereleases', enabled);
    if (manager && actions.includes('auto_update')) panelActions.setAutoUpdate = (enabled) => void sendControl('auto_update', enabled);
    if (layerOffered && readyLayer && canManageProgram) {
      panelActions.update = { run: () => void handleProgramChange(readyLayer.name), disabled: programBusy };
    } else if (canRequestRemoteUpdate) {
      panelActions.update = {
        run: () => void handleUpgrade(),
        disabled: remoteRequesting || Boolean(remoteRequest && !requestSettled) || remoteUpdateTimedOut || followingInstall || hostInstallActive || followTimedOut || serviceMigrating || programChanging,
      };
    }
  } else {
    // A standalone Runtime checks live and keeps both settings in its own config.
    panelActions.check = { run: refresh, disabled: checkDisabled };
    if (manager && !isSourceBuild) {
      if (!activeBlock) {
        panelActions.update = { run: () => void handleUpgrade(), disabled: upgrading || followingInstall || serviceMigrating };
      }
      if (statusContext) {
        panelActions.restart = { run: () => void handleRestart(), disabled: restarting || upgrading || followingInstall || serviceMigrating };
      }
      if (prereleases !== null) panelActions.setPrereleases = (enabled) => void handlePrereleasesToggle(enabled);
      if (autoUpdate !== null && !activeBlock) panelActions.setAutoUpdate = (enabled) => void handleAutoUpdateToggle(enabled);
    }
  }

  // On another computer's instance the shell owns the panel; this page keeps no popover and no updater IPC.
  if (isRemoteInDesktopClient) {
    // At desktop width the bottom row carries that chip; a badge kept mounted but hidden there (the Settings
    // header's) would only read the version a second time.
    if (isDesktop) return null;
    return <ShownInstanceVersion name={client.connection.committed.name} appUpdate={client.desktop.update.phase === 'available'} size={size} />;
  }

  const badgeUpdating = programChanging || (nativeState
    ? ['downloading', 'installing', 'installed'].includes(nativeState.phase)
    : upgrading || restarting || followingInstall || hostInstallActive || remoteRequesting || (!hostInstall && remoteRequestActive && !remoteUpdateTimedOut) || serviceMigrating);

  return (
    <Popover open={isPopupOpen} onOpenChange={(open) => { if (open) setIsPopupOpen(true); else closePopup(); }}>
      <div className={cn('relative flex', size === 'row' && 'min-w-0 max-w-full')} ref={popupRef}>
        {/* Version Badge trigger */}
        <PopoverTrigger asChild>
          <VersionChip
            size={size}
            className={size === 'row' ? 'min-w-0 max-w-full' : undefined}
            onClick={handleBadgeClick}
            // Fetch the panel's chunk as the pointer or focus arrives, before the click opens it.
            onPointerEnter={() => void UpdatePanel.preload()}
            onFocus={() => void UpdatePanel.preload()}
            attention={(hasUpdate && !badgeUpdating) || hasVersionSkew}
            updateDot={hasUpdate && !badgeUpdating}
            title={badgeTitle}
            aria-controls={popupId}
          >
            {badgeUpdating && <RefreshCw size={12} aria-hidden="true" className="shrink-0 animate-spin" />}
            {hasVersionSkew && !badgeUpdating && <AlertCircle size={12} aria-hidden="true" className="shrink-0" />}
            {isSourceBuild && <GitCommitHorizontal size={12} className="shrink-0" />}
            <span className="min-w-0 truncate">{isSourceBuild ? '' : t('dashboard.versionPrefix')}{displayVersion}</span>
          </VersionChip>
        </PopoverTrigger>

        {/* Popup */}
        {isPopupOpen && (
          <Popup
            id={popupId}
            role="dialog"
            aria-label={t(isSourceBuild ? 'dashboard.buildAndVersion' : 'dashboard.versionAndUpdate')}
            {...(isDesktop ? {
              align: 'start' as const,
              side: openUpward ? 'top' as const : 'bottom' as const,
              sideOffset: 8,
              collisionPadding: 12,
            } : {})}
            className={cn(
              'z-50 rounded-xl border border-edge bg-popover p-0 text-popover-foreground shadow-elevation-2',
              isDesktop
                ? 'max-h-[var(--radix-popover-content-available-height)] w-80 overflow-y-auto'
                : mobileHeaderPopoverClassName,
            )}
          >
            <Suspense fallback={null}><UpdatePanel
              build={buildPanelModel}
              actions={panelActions}
              title={t(isSourceBuild ? 'dashboard.buildAndVersion' : 'dashboard.versionAndUpdate')}
              extra={<>
                {isSourceBuild && (
                  <div className="flex items-start justify-between gap-3 text-sm">
                    <span className="shrink-0 text-muted">{t('dashboard.sourceRevision')}</span>
                    <span className="max-w-[10rem] break-all text-right font-mono font-medium text-foreground">
                      {versionInfo?.build?.dirty
                        ? t('dashboard.sourceRevisionDirty', {
                          revision: sourceRevision || t('dashboard.unknownRevision'),
                        })
                        : sourceRevision || t('dashboard.unknownRevision')}
                    </span>
                  </div>
                )}
                {localRemoteRequest && (
                  <p className="rounded-md border border-cyan/30 bg-cyan/10 px-3 py-2 text-sm text-cyan-ink">
                    {t('dashboard.desktopRemoteUpdateLocalRequest', { target: localRemoteRequest.target })}
                  </p>
                )}
                {remoteDesktopWeb && !capabilities.can_manage_instance
                  && (versionInfo?.has_update === true || Boolean(readyLayer))
                  && !installRunning(versionInfo) && !completedTargetStillReportedAvailable && (
                  <p className="text-xs text-muted">{t('dashboard.desktopManagedUpdateMemberHint')}</p>
                )}
                {upgradeResult?.ok && upgradeResult.activation_notice && (
                  <p className="whitespace-pre-wrap break-words text-xs text-muted">{upgradeResult.activation_notice}</p>
                )}
                {restartRefused && (
                  <p role="alert" className="text-xs text-destructive-ink">{t('settings.restartRefused')}</p>
                )}
              </>}
            /></Suspense>
          </Popup>
        )}
      </div>
    </Popover>
  );
};
