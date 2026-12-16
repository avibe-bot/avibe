import React from 'react';
import { useTranslation } from 'react-i18next';
import { AlertCircle, Check, Download, RefreshCw, RotateCw, X } from 'lucide-react';
import clsx from 'clsx';
import { useApi, type BackendRuntimeInfo, type CliStatus } from '../../context/ApiContext';
import { useToast } from '../../context/ToastContext';
import { InstallOutcome, type InstallOutcomeResult } from '../shared/InstallOutcome';
import { Button } from '../ui/button';
import { ToggleSwitch } from './SettingsPrimitives';
import {
  badgeVariants,
  interactiveBadgeTriggerClassName,
  mobileHeaderPopoverClassName,
} from '../ui/badge-variants';
import { defaultCliForBackend, getBackendUiMeta } from '@/lib/agentBackends';
import { setConfigField } from '@/lib/configMutations';
import { cn } from '@/lib/utils';

type Operation = 'idle' | 'upgrading' | 'restarting';
type Visual = 'disabled' | 'ready' | 'updating' | 'update' | 'error' | 'loading';

export type BackendLifecycleVisual = Visual;
type BadgeVariant = 'secondary' | 'success' | 'info' | 'warning' | 'destructive';

export type BackendChipChange = {
  // Path returned by ``install_agent`` when the chip just (re)installed the
  // backend. Parents should treat this as the new source of truth and update
  // their saved ``cli_path`` before re-running detection — otherwise a stale
  // path from the React closure keeps the row in a false ``missing`` state
  // even though the install succeeded.
  installedPath?: string | null;
  /** Fresh owner observation from a manual lifecycle refresh; not a config write. */
  observation?: BackendRuntimeInfo;
};

interface BackendLifecycleChipProps {
  name: string;
  enabled: boolean;
  cliStatus: CliStatus;
  /** The executable ``cliStatus`` was detected at. A failed upgrade describes
      the executable it ran against, so its explanation retires once the host
      detects a different one. */
  cliPath: string;
  detectedRuntime?: BackendRuntimeInfo;
  /** Installation/restart acts on persisted config, never an unsaved draft. */
  selectionUnsaved?: boolean;
  /** Setup describes executable availability separately from connection readiness. */
  readyLabel?: string;
  /** Setup reads an off switch as a step the person has not taken yet, not as a
      backend that was turned off, so it names that state itself. */
  disabledLabel?: string;
  onChanged?: (info?: BackendChipChange) => void | Promise<void>;
  onOperationChange?: (pending: boolean) => void;
  /** The setup card draws the action its lifecycle offers — update or install —
      beside the pill, on the card's state row, so a host that owns those actions
      needs to know which one the chip currently derives. Settings renders no
      such row and passes nothing. */
  onVisual?: (visual: Visual, upgrade?: { from: string; to: string }) => void;
  /** Bumped by a host that applied an upgrade through its own affordance — the
      setup card's state-row button — so the chip's projection, and with it the
      pill, follows a change the chip did not make itself. The pill reads as
      updating until that probe settles, so the host's affordance cannot re-arm
      on the verdict from before the change. */
  refreshKey?: number;
  /** A host-owned lifecycle operation in flight — the setup card draws its own
      upgrade affordance on the state row — so the chip's popover cannot launch a
      second one against the same backend. */
  externallyBusy?: boolean;
  /** Horizontal alignment of the desktop details popover relative to the badge. */
  popoverAlign?: 'right' | 'left';
}

// Map lifecycle visual states to canonical Badge variants from the design
// system. The chip is a clickable status pill so it shares Badge's shape;
// we apply badgeVariants() to a <button> rather than re-roll the styling.
const BADGE_VARIANT: Record<Visual, BadgeVariant> = {
  disabled: 'secondary',
  loading: 'secondary',
  ready: 'success',
  updating: 'info',
  update: 'warning',
  error: 'destructive',
};

const DOT_STYLES: Record<Visual, string> = {
  disabled: 'bg-muted/60',
  ready: 'bg-mint',
  updating: 'bg-cyan animate-pulse',
  update: 'bg-gold animate-pulse',
  error: 'bg-destructive',
  loading: 'bg-muted/60',
};

const deriveVisual = (
  enabled: boolean,
  cliStatus: CliStatus,
  runtime: BackendRuntimeInfo | null,
  operation: Operation,
  confirming: boolean,
): Visual => {
  // An in-flight upgrade outranks a stale "disabled" — if the user toggles a
  // backend off mid-install we still want the progress affordance visible.
  if (operation === 'upgrading') return 'updating';
  if (!enabled) return 'disabled';
  if (cliStatus === 'missing' || cliStatus === 'broken') return 'error';
  if (cliStatus === 'ok' && runtime?.status === 'broken') return 'error';
  if (cliStatus === 'ok' && runtime?.status === 'missing') return 'error';
  // A change the host applied is not done until the probe it asked for has read
  // it back, just as the chip's own upgrade stays in progress through its probe;
  // until then the runtime still describes the CLI from before the change.
  if (confirming) return 'updating';
  // ``opencode serve`` and ``codex app-server`` are lazy-spawn daemons: they
  // stay stopped until a session needs them, so ``process_status === 'stopped'``
  // is the normal idle state, not an error. Restart still works on demand
  // from the popover.
  if (cliStatus !== 'ok' || runtime?.status === 'unknown') return 'loading';
  if (runtime?.has_update) return 'update';
  // Presence is not health. An in-flight/failed detection cannot be made
  // ready by an older saved-path lifecycle response.
  if (cliStatus === 'ok') return 'ready';
  return 'loading';
};

export const BackendLifecycleChip: React.FC<BackendLifecycleChipProps> = ({
  name,
  enabled,
  cliStatus,
  cliPath,
  detectedRuntime,
  selectionUnsaved = false,
  onChanged,
  onOperationChange,
  readyLabel,
  disabledLabel,
  onVisual,
  refreshKey,
  externallyBusy = false,
  popoverAlign = 'right',
}) => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const [isOpen, setIsOpen] = React.useState(false);
  const [runtime, setRuntime] = React.useState<BackendRuntimeInfo | null>(detectedRuntime ?? null);
  const onChangedRef = React.useRef(onChanged);
  onChangedRef.current = onChanged;
  const previousEnabled = React.useRef(enabled);
  const [runtimeLoading, setRuntimeLoading] = React.useState(false);
  const [operation, setOperation] = React.useState<Operation>('idle');
  const [savingAutoUpdate, setSavingAutoUpdate] = React.useState(false);
  // The last upgrade's failure stays in the popover until the next attempt, so
  // the reason outlives the toast that announced it. It is tied to what it
  // describes: the executable it ran against, and the host's refresh generation,
  // so a different CLI or an upgrade the host applied itself supersedes it.
  const [failure, setFailure] = React.useState<{
    result: InstallOutcomeResult;
    cliPath: string;
    refreshKey?: number;
  } | null>(null);
  const popupRef = React.useRef<HTMLDivElement>(null);
  const isMountedRef = React.useRef(true);
  // Monotonic token guards against stale async writes when toggle/detect
  // changes fire faster than the runtime probe completes.
  const loadTokenRef = React.useRef(0);
  // The host refresh generation the current ``runtime`` was probed under.
  const refreshKeyRef = React.useRef(refreshKey);
  refreshKeyRef.current = refreshKey;
  const [probedKey, setProbedKey] = React.useState(refreshKey);

  React.useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  // Close on outside click — same pattern as VersionBadge.
  React.useEffect(() => {
    if (!isOpen) return;
    const handleClickOutside = (event: MouseEvent) => {
      if (popupRef.current && !popupRef.current.contains(event.target as Node)) {
        setIsOpen(false);
      }
    };
    document.addEventListener('mousedown', handleClickOutside);
    return () => document.removeEventListener('mousedown', handleClickOutside);
  }, [isOpen]);

  const expectedCliPath = cliPath || defaultCliForBackend(name);

  const loadRuntime = React.useCallback(async (notifyHost = true) => {
    const myToken = ++loadTokenRef.current;
    const key = refreshKeyRef.current;
    setRuntimeLoading(true);
    let info: BackendRuntimeInfo | null = null;
    try {
      info = await api.getBackendRuntime(name, expectedCliPath);
    } catch (e) {
      console.error(`Failed to load runtime for ${name}:`, e);
      info = { ok: false, cli_path: expectedCliPath, status: 'unknown' };
    } finally {
      // Drop the result if a newer request superseded us, or the component
      // unmounted while we were in flight.
      if (isMountedRef.current && loadTokenRef.current === myToken && refreshKeyRef.current === key) {
        setRuntime(info);
        setProbedKey(key);
        setRuntimeLoading(false);
        if (notifyHost && info) await onChangedRef.current?.({ observation: info });
      }
    }
  }, [api, name, expectedCliPath]);

  // Refresh when the user toggles enabled or when the CLI path is freshly
  // detected. Runtime loading is independent from a long-running operation so
  // a probe can never replace an active upgrade with stale version data.
  React.useEffect(() => {
    const reenabled = enabled && !previousEnabled.current;
    previousEnabled.current = enabled;
    loadTokenRef.current += 1;
    if (!enabled || cliStatus === 'unknown') {
      setRuntime(null);
      setRuntimeLoading(false);
      return;
    }
    if (detectedRuntime && !reenabled) {
      setRuntime(detectedRuntime);
      setProbedKey(refreshKey);
      setRuntimeLoading(false);
    } else {
      void loadRuntime();
    }
  }, [enabled, cliStatus, cliPath, detectedRuntime, loadRuntime, refreshKey]);

  // Opening asks for a fresh projection; closing is presentation-only and
  // must not mutate lifecycle state.
  React.useEffect(() => {
    if (enabled && isOpen) void loadRuntime();
  }, [enabled, isOpen, loadRuntime]);

  // The effect above probes whenever the host refreshes an enabled, detected CLI.
  const confirming = enabled && cliStatus === 'ok' && probedKey !== refreshKey;
  const boundRuntime = runtime && (runtime.cli_path === expectedCliPath || runtime.resolved_path === cliPath) ? runtime : null;
  const visual = deriveVisual(enabled, runtimeLoading ? 'unknown' : cliStatus, boundRuntime,
    externallyBusy && operation === 'idle' ? 'upgrading' : operation, confirming);
  const reportedStatus: CliStatus = cliStatus === 'broken' || boundRuntime?.status === 'broken' ? 'broken' : cliStatus;
  const presentationRuntime: BackendRuntimeInfo = { ...boundRuntime, ok: boundRuntime?.ok ?? false, status: reportedStatus,
    current_version: reportedStatus === 'ok' ? boundRuntime?.current_version : null };
  const busy = runtimeLoading || operation !== 'idle' || externallyBusy;
  const shownFailure =
    failure && failure.cliPath === cliPath && failure.refreshKey === refreshKey && visual !== 'disabled'
      ? failure.result
      : null;

  const upgrade = React.useMemo(() => (
    name === 'opencode' && visual === 'update' && boundRuntime?.current_version && boundRuntime.latest_version
      ? { from: boundRuntime.current_version, to: boundRuntime.latest_version } : undefined
  ), [name, visual, boundRuntime?.current_version, boundRuntime?.latest_version]);
  React.useEffect(() => {
    onVisual?.(visual, upgrade);
  }, [visual, upgrade, onVisual]);

  const handleUpgrade = async () => {
    if (selectionUnsaved) return;
    setOperation('upgrading');
    setFailure(null);
    onOperationChange?.(true);
    try {
      let installedPath: string | null = null;
      try {
        const result = upgrade ? await api.installAgent(name, upgrade) : await api.installAgent(name);
        if (result.ok) {
          showToast(t('backendLifecycle.upgradeSuccess'), 'success');
          installedPath = typeof result.path === 'string' && result.path ? result.path : null;
        } else {
          const message = result.message || t('backendLifecycle.upgradeFailed');
          if (isMountedRef.current) setFailure({ result: { ...result, message }, cliPath, refreshKey });
          showToast(message, 'error');
        }
      } catch (e) {
        if (isMountedRef.current) {
          setFailure({ result: { ok: false, message: String(e), output: null }, cliPath, refreshKey });
        }
        showToast(String(e), 'error');
      }
      // Failed or not, the attempt may have replaced or removed the CLI.
      // The probe reads what it left, and the host re-detects the file its
      // status describes, or a CLI the attempt removed goes on reading as ready.
      if (onChanged) await onChanged({ installedPath });
      else await loadRuntime(false);
    } finally {
      onOperationChange?.(false);
      if (isMountedRef.current) setOperation('idle');
    }
  };

  const handleAutoUpdateToggle = async (autoUpdate: boolean) => {
    setSavingAutoUpdate(true);
    try {
      await api.mutateConfig([setConfigField(['agents', name, 'auto_update'], autoUpdate)]);
      if (isMountedRef.current) setRuntime((prev) => (prev ? { ...prev, auto_update: autoUpdate } : prev));
    } catch (e) {
      showToast(String(e), 'error');
    } finally {
      if (isMountedRef.current) setSavingAutoUpdate(false);
    }
  };

  const handleRestart = async () => {
    if (selectionUnsaved) return;
    setOperation('restarting');
    onOperationChange?.(true);
    try {
      const result = await api.restartBackend(name);
      showToast(
        result.message || (result.ok ? t('backendLifecycle.restartSuccess') : t('backendLifecycle.restartFailed')),
        result.ok ? 'success' : 'error',
      );
      if (result.ok) await loadRuntime();
    } catch (e) {
      showToast(String(e), 'error');
    } finally {
      onOperationChange?.(false);
      if (isMountedRef.current) setOperation('idle');
    }
  };

  const chipLabel = (() => {
    switch (visual) {
      case 'disabled':
        return disabledLabel || t('backendLifecycle.statusDisabled');
      case 'ready':
        return readyLabel || t('backendLifecycle.statusReady');
      case 'updating':
        return t('backendLifecycle.statusUpdating');
      case 'update':
        return t('backendLifecycle.statusUpdateAvailable');
      case 'error':
        return t(cliStatus === 'broken' || boundRuntime?.status === 'broken' ? 'backendLifecycle.statusBroken' : 'backendLifecycle.statusError');
      case 'loading':
      default:
        return t('common.notChecked');
    }
  })();

  return (
    <div className="relative" ref={popupRef}>
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        className={cn(
          badgeVariants({ variant: BADGE_VARIANT[visual] }),
          interactiveBadgeTriggerClassName,
          'font-medium tracking-normal hover:brightness-110 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background',
        )}
        aria-label={chipLabel}
      >
        <span className={clsx('size-2 rounded-full', DOT_STYLES[visual])} />
        {chipLabel}
      </button>

      {isOpen && (
        <div
          className={clsx(
            'z-50 rounded-lg border border-edge bg-popover text-popover-foreground shadow-elevation-2',
            mobileHeaderPopoverClassName,
            popoverAlign === 'left'
              ? 'md:absolute md:inset-x-auto md:left-0 md:top-full md:mt-2 md:w-72 md:max-h-none md:overflow-visible'
              : 'md:absolute md:inset-x-auto md:right-0 md:top-full md:mt-2 md:w-72 md:max-h-none md:overflow-visible',
          )}
        >
          <div className="flex items-center justify-between border-b border-border px-4 py-3">
            <span className="text-sm font-medium text-foreground">{t('backendLifecycle.title')}</span>
            <div className="flex items-center gap-1">
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7 text-muted hover:text-foreground"
                onClick={() => void loadRuntime()}
                disabled={busy}
                aria-label={t('common.refresh')}
                title={t('common.refresh')}
              >
                <RefreshCw size={14} className={runtimeLoading ? 'animate-spin' : ''} />
              </Button>
              <Button
                variant="ghost"
                size="icon"
                className="h-7 w-7 text-muted hover:text-foreground"
                onClick={() => setIsOpen(false)}
                aria-label={t('common.close')}
              >
                <X size={14} />
              </Button>
            </div>
          </div>

          <div className="space-y-3 p-4">
            <ChipPopoverBody
              visual={visual}
              runtime={presentationRuntime}
              operation={operation}
              name={name}
              failed={!!shownFailure}
            />
            {shownFailure && <InstallOutcome result={shownFailure} className="text-xs" />}
            {selectionUnsaved && <p className="text-xs text-muted">{t('backendLifecycle.savePathFirst')}</p>}
            {visual !== 'disabled' && typeof runtime?.auto_update === 'boolean' && (
              <div className="flex items-center justify-between gap-3 border-t border-border pt-3">
                <div className="min-w-0">
                  <div className="text-sm text-foreground">{t('backendLifecycle.autoUpdate')}</div>
                  <div className="text-xs text-muted">{t('backendLifecycle.autoUpdateHint')}</div>
                </div>
                <ToggleSwitch
                  enabled={runtime.auto_update}
                  onClick={() => void handleAutoUpdateToggle(!runtime.auto_update)}
                  disabled={savingAutoUpdate || selectionUnsaved}
                  label={t('backendLifecycle.autoUpdate')}
                />
              </div>
            )}
          </div>

          {visual !== 'disabled' && visual !== 'updating' && (
            <div className="flex flex-wrap justify-end gap-2 border-t border-border px-4 py-3">
              {visual === 'update' && (
                <Button variant="brand" size="xs" onClick={() => void handleUpgrade()} disabled={busy || selectionUnsaved}>
                  <Download size={14} />
                  {t('backendLifecycle.upgradeNow')}
                </Button>
              )}
              {visual === 'error' && (
                <Button variant="brand" size="xs" onClick={() => void handleUpgrade()} disabled={busy || selectionUnsaved}>
                  <Download size={14} />
                  {t('backendLifecycle.reinstall')}
                </Button>
              )}
              {visual !== 'update' && cliStatus === 'ok' && runtime?.supports_restart && (
                <Button
                  variant="secondary"
                  size="xs"
                  onClick={() => void handleRestart()}
                  disabled={busy || selectionUnsaved}
                >
                  <RotateCw size={14} className={operation === 'restarting' ? 'animate-spin' : ''} />
                  {t('backendLifecycle.restart')}
                </Button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
};

const ChipPopoverBody: React.FC<{
  visual: Visual;
  runtime: BackendRuntimeInfo | null;
  operation: Operation;
  name: string;
  failed: boolean;
}> = ({ visual, runtime, operation, name, failed }) => {
  const { t } = useTranslation();

  if (visual === 'disabled') {
    return (
      <p className="rounded-md border border-edge bg-surface-2/40 px-3 py-2 text-xs text-muted shadow-elevation-0">
        {t('backendLifecycle.disabledHint')}
      </p>
    );
  }

  return (
    <>
      <div className="flex items-center justify-between text-sm">
        <span className="text-muted">{t('backendLifecycle.currentVersion')}</span>
        <span className="font-mono font-medium text-foreground">{runtime?.current_version || '—'}</span>
      </div>
      {runtime?.latest_version && (
        <div className="flex items-center justify-between text-sm">
          <span className="text-muted">{t('backendLifecycle.latestVersion')}</span>
          <span className="font-mono font-medium text-foreground">{runtime.latest_version}</span>
        </div>
      )}
      <StateBlock visual={visual} operation={operation} runtime={runtime} name={name} failed={failed} />
    </>
  );
};

/**
 * The popover's one notice, chosen by urgency: an operation in flight, then what
 * is wrong and how to fix it, then what can be done, and reassurance last. Who
 * installed the CLI is reassurance, so it never stands in for a problem, and
 * nothing reassuring sits beside the last attempt's failure, which the popover
 * shows under this notice.
 */
const StateBlock: React.FC<{
  visual: Visual;
  operation: Operation;
  runtime: BackendRuntimeInfo | null;
  name: string;
  failed: boolean;
}> = ({ visual, operation, runtime, name, failed }) => {
  const { t } = useTranslation();
  const label = getBackendUiMeta(name).label;

  if (operation === 'upgrading') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-cyan/25 bg-cyan/10 px-3 py-2 text-sm text-cyan-ink">
        <RefreshCw size={16} className="shrink-0 animate-spin" />
        <span>{t('backendLifecycle.upgrading')}</span>
      </div>
    );
  }
  if (visual === 'error') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive-ink">
        <AlertCircle size={16} className="shrink-0" />
        <span>{t(runtime?.status === 'broken' ? 'backendLifecycle.brokenHint' : 'backendLifecycle.errorHint', { name: label })}</span>
      </div>
    );
  }
  if (visual === 'update') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-gold/30 bg-gold/10 px-3 py-2 text-sm text-gold-ink">
        <AlertCircle size={16} className="shrink-0" />
        <span>
          {t('backendLifecycle.updateHint', {
            from: runtime?.current_version || '—',
            to: runtime?.latest_version || '—',
          })}
        </span>
      </div>
    );
  }
  if (failed) return null;
  if (runtime?.managed_by === 'desktop') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-cyan/25 bg-cyan/10 px-3 py-2 text-sm text-cyan">
        <Check size={16} className="shrink-0" />
        <span>{t('backendLifecycle.desktopManagedHint')}</span>
      </div>
    );
  }
  if (visual === 'ready') {
    return (
      <div className="flex items-center gap-2 rounded-md border border-mint/25 bg-mint/10 px-3 py-2 text-sm text-mint-ink">
        <Check size={16} className="shrink-0" />
        <span>{t('backendLifecycle.readyHint')}</span>
      </div>
    );
  }
  return null;
};
