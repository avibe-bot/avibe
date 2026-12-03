import type { ReactNode } from 'react';
import type { CliStatus } from '@/context/ApiContext';
import { Check, ChevronRight, Download, KeyRound, RefreshCw, Settings, SlidersHorizontal } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { BackendIcon } from '../visual';
import { Button } from '../ui/button';
import { Badge } from '../ui/badge';
import { getBackendUiMeta } from '@/lib/agentBackends';
import { InstallOutcome } from '../shared/InstallOutcome';
import type { AssistantId } from './collaborationTimeline';

/** One card's reading of its current Model Hub route. */
export type AssistantRouteView =
  | { kind: 'pending' | 'failed' | 'unavailable' | 'no-agent-model' }
  | { kind: 'route'; model: string | null; backups: number };

export interface AssistantRowProps {
  backend: AssistantId;
  status: CliStatus;
  installing: boolean;
  detecting: boolean;
  error?: { message: string; hint?: string | null; output?: string | null; exit_code?: number };
  lifecycle: ReactNode;
  /** The action the lifecycle pill offers — update, reinstall or upgrade-in-flight. */
  upgrade?: ReactNode;
  enabledControl: ReactNode;
  onInstall: () => void;
  onDetect: () => void;
  onConfigure: () => void;
  onAddKey?: () => void;
  onRefreshConnection?: () => void;
  onRetryRoute?: () => void;
  connectionPending?: boolean;
  connectionError?: string;
  routeError?: string;
  configuringDisabled?: boolean;
  /** Presentation only. The connection owner must supply confirmed state. */
  connection?: 'subscription' | 'api_key' | 'agent_platform' | 'external' | 'hub';
  /** Model Hub is where this setup's models come from, whatever this card's own
      state is — including one whose CLI is not on disk yet. */
  hubManaged?: boolean;
  /** Whether the assistant is switched on. */
  enabled?: boolean;
  /** The route read's evidence; pending and failed reads cannot assert absence. */
  route?: AssistantRouteView;
  /** A tool-call permission this assistant needs before it can work (OpenCode's
      opencode.json). The row says so and offers the write itself. */
  permission?: { required: boolean; pending: boolean; error?: string; onAllow: () => void };
}

/**
 * The model a row's route resolves to: full two-line button in Vibey's featured card,
 * or compact inline pill in a stacked CLI assistant row.
 */
export function RouteChoice({
  name, route, live, disabled = false, pending = false, compact = false, onOpen,
}: {
  name: string;
  route?: AssistantRouteView;
  live: boolean;
  disabled?: boolean;
  pending?: boolean;
  compact?: boolean;
  onOpen: () => void;
}) {
  const { t } = useTranslation();
  const model = route?.kind === 'route' ? route.model : null;
  const unknown = route?.kind === 'pending' || route?.kind === 'failed';
  const backups = route?.kind === 'route' ? route.backups : 0;
  const lead = backups
    ? t('onboarding.setup.defaultModelWithBackups', { count: backups })
    : t('onboarding.setup.defaultModel');

  if (compact) {
    return (
      <button
        type="button"
        className="onboarding-model-choice onboarding-model-choice--compact"
        onClick={live ? onOpen : undefined}
        aria-label={t('onboarding.setup.defaultModelNamed', { name })}
        aria-disabled={live ? undefined : true}
        disabled={!live || disabled}
      >
        {unknown ? (
          <strong className="onboarding-model-choice-pending" aria-hidden="true" />
        ) : (
          <span className="onboarding-model-choice-compact-text">
            <strong>{model}</strong>
            {backups > 0 && <small>{t('onboarding.setup.backupsShort', { count: backups })}</small>}
          </span>
        )}
        {live && !unknown && (pending
          ? <RefreshCw size={14} className="motion-safe:animate-spin" />
          : <ChevronRight size={14} />)}
      </button>
    );
  }

  return (
    <button
      type="button"
      className="onboarding-model-choice"
      onClick={live ? onOpen : undefined}
      aria-label={t('onboarding.setup.defaultModelNamed', { name })}
      aria-disabled={live ? undefined : true}
      disabled={!live || disabled}
    >
      <span>
        <small>{unknown ? t('onboarding.setup.defaultModel') : lead}</small>
        {unknown
          ? <strong className="onboarding-model-choice-pending" aria-hidden="true" />
          : <strong>{model}</strong>}
      </span>
      {live && !unknown && (pending
        ? <RefreshCw size={16} className="motion-safe:animate-spin" />
        : <ChevronRight size={16} />)}
    </button>
  );
}

/**
 * One CLI assistant rendered as a horizontal stacked row inside the grouped
 * "Other assistants" container (Proposal A). Off rows stay calm; turning the
 * switch on smoothly reveals contextual controls beside the switch on desktop
 * (with zero vertical shift) and in a collapsible action shelf on mobile.
 */
export function AssistantRow({
  backend, status, installing, detecting, error, lifecycle, upgrade, enabledControl,
  onInstall, onDetect, onConfigure, configuringDisabled = false, connection, onAddKey,
  onRefreshConnection, onRetryRoute, connectionPending, connectionError, routeError,
  hubManaged = false, enabled = false, route, permission,
}: AssistantRowProps) {
  const { t } = useTranslation();
  const label = getBackendUiMeta(backend).label;
  const hub = hubManaged || connection === 'hub';
  const native = connection === 'hub' ? undefined : connection;
  const hubState = !hub ? null
    : status === 'ok' ? (enabled ? 'enabled' : 'idle')
      : status === 'missing' ? 'missing'
        : 'checking';
  const routeModel = route?.kind === 'route' ? route.model : null;
  const routeUnknown = route?.kind === 'pending' || route?.kind === 'failed';
  const permissionNeeded = status === 'ok' && !!permission?.required;

  const routeChoice = (live: boolean) => (
    <RouteChoice
      name={label}
      route={route}
      live={live}
      compact
      onOpen={onConfigure}
      pending={!!connectionPending}
      disabled={configuringDisabled || installing || detecting || !!connectionPending}
    />
  );

  // Build the row's contextual controls once (CSS positions them inline on desktop
  // and neatly under the copy on mobile — never duplicated in the DOM).
  const controls: ReactNode[] = [];
  if (permissionNeeded && permission) {
    controls.push(
      <Button
        key="permission"
        type="button"
        variant="secondary"
        className="onboarding-row-action onboarding-method-row--attention"
        onClick={permission.onAllow}
        disabled={permission.pending || installing || detecting}
      >
        {permission.pending ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <Settings size={13} />}
        <span>{t('onboarding.setup.allowToolCalls')}</span>
      </Button>,
    );
  }
  if (upgrade) {
    controls.push(<span key="upgrade" className="onboarding-row-action-slot">{upgrade}</span>);
  }
  if (status === 'broken') {
    controls.push(
      <Button
        key="reinstall"
        type="button"
        variant="secondary"
        className="onboarding-row-action"
        onClick={onInstall}
        disabled={installing || detecting}
      >
        <Download size={13} />
        <span>{t('backendLifecycle.reinstall')}</span>
      </Button>,
    );
  } else if (status === 'unknown' && !detecting) {
    controls.push(
      <Button
        key="retry-detect"
        type="button"
        variant="secondary"
        className="onboarding-row-action"
        onClick={onDetect}
      >
        <RefreshCw size={13} />
        <span>{t('common.retry')}</span>
      </Button>,
    );
  } else if (hubState === 'missing') {
    controls.push(
      <Button
        key="install-hub"
        type="button"
        variant="secondary"
        className="onboarding-row-action"
        onClick={onInstall}
        disabled={installing || detecting}
      >
        {installing ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <Download size={13} />}
        <span>{t(installing ? 'agentDetection.installing' : error ? 'common.retry' : 'onboarding.setup.installAndEnable')}</span>
      </Button>,
    );
  } else if (status === 'missing' && !hub) {
    controls.push(
      <Button
        key="install-direct"
        type="button"
        variant="secondary"
        className="onboarding-row-action"
        onClick={onInstall}
        disabled={installing || detecting}
      >
        {installing ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <Download size={13} />}
        <span>{t(installing ? 'agentDetection.installing' : error ? 'common.retry' : 'onboarding.setup.install')}</span>
      </Button>,
    );
  } else if (hubState === 'enabled' && route?.kind !== 'no-agent-model') {
    controls.push(
      routeModel || routeUnknown ? (
        <span key="route" className="onboarding-row-action-slot">{routeChoice(!routeUnknown)}</span>
      ) : (
        <button
          key="configure-route"
          type="button"
          className="onboarding-row-connected"
          onClick={onConfigure}
          disabled={configuringDisabled || installing || detecting || !!connectionPending}
        >
          {connectionPending ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <SlidersHorizontal size={13} />}
          <span>{t('onboarding.setup.configureRoute')}</span>
        </button>
      ),
    );
  } else if (!hub && status === 'ok' && native) {
    controls.push(
      <button
        key="native-connected"
        type="button"
        className="onboarding-row-connected"
        onClick={onConfigure}
        disabled={configuringDisabled || installing || detecting || !!connectionPending}
      >
        {connectionPending ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <Check size={13} />}
        <span>{t(`onboarding.setup.${native}Connected`)}</span>
      </button>,
    );
  } else if (!hub && status === 'ok' && enabled) {
    controls.push(
      <Button
        key="add-subscription"
        type="button"
        variant="secondary"
        className="onboarding-row-action"
        onClick={onConfigure}
        disabled={configuringDisabled || installing || detecting || !!connectionPending}
      >
        {connectionPending ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <SlidersHorizontal size={13} />}
        <span>{t('onboarding.connection.addSubscription')}</span>
      </Button>,
    );
    if (onAddKey) {
      controls.push(
        <Button
          key="add-key"
          type="button"
          variant="secondary"
          className="onboarding-row-action"
          onClick={onAddKey}
          disabled={configuringDisabled || installing || detecting || !!connectionPending}
        >
          {connectionPending ? <RefreshCw size={13} className="motion-safe:animate-spin" /> : <KeyRound size={13} />}
          <span>{t('onboarding.connection.addKey')}</span>
        </Button>,
      );
    }
  }

  const hasControls = controls.length > 0;

  return (
    <div
      className="onboarding-assistant onboarding-assistant-row"
      data-backend={backend}
      data-enabled={enabled}
      data-has-controls={hasControls}
      aria-label={label}
    >
      <div className="onboarding-card-identity onboarding-row-main">
        <span className="onboarding-card-logo">
          <BackendIcon backend={backend} size={26} variant="brand" aria-hidden="true" />
        </span>

        <div className="onboarding-row-meta">
          <div className="onboarding-assistant-headline">
            <h3 className="onboarding-card-name">{label}</h3>
            <span className="onboarding-assistant-state">
              {installing || detecting || status === 'unknown' ? (
                <Badge variant="secondary">
                  <RefreshCw size={11} className={installing || detecting ? 'motion-safe:animate-spin' : ''} />
                  {t(installing ? 'agentDetection.installing' : detecting ? 'onboarding.welcome.detecting' : 'common.notChecked')}
                </Badge>
              ) : status === 'broken' ? (
                <Badge variant="destructive">
                  <span className="size-1.5 rounded-full bg-current" />
                  {t('backendLifecycle.statusBroken')}
                </Badge>
              ) : status === 'ok' ? lifecycle : (
                <Badge variant={error ? 'destructive' : 'secondary'}>
                  <span className="size-1.5 rounded-full bg-current" />
                  {t(error ? 'onboarding.setup.installFailed' : 'onboarding.setup.notInstalled')}
                </Badge>
              )}
            </span>
          </div>

          {permissionNeeded && permission?.error ? (
            <details className="onboarding-assistant-note" data-tone="error" role="alert">
              <summary>{t('onboarding.setup.permissionFailed')}</summary>
              {permission.error}
            </details>
          ) : (
            <p className="onboarding-assistant-note">
              {status === 'broken' ? t('backendLifecycle.brokenHint', { name: label })
                : permissionNeeded ? t('onboarding.setup.notePermission', { name: label })
                  : hubState
                    ? t(hubState === 'missing' ? 'onboarding.setup.noteNotInstalled'
                      : hubState === 'enabled' || hubState === 'idle'
                        ? (route?.kind === 'no-agent-model' ? 'onboarding.setup.noteModelUnset'
                          : route?.kind === 'route' && !routeModel ? 'onboarding.setup.noteNoModels'
                            : hubState === 'enabled' ? 'onboarding.setup.noteEnabled' : 'onboarding.setup.noteNotEnabled')
                        : 'onboarding.setup.noteNotEnabled', { name: label })
                    : status === 'missing'
                      ? t('onboarding.setup.installFirstNamed', { name: label })
                      : native
                        ? t(`onboarding.setup.${native}ConnectedHint`)
                        : t(`onboarding.setup.${backend}Guide`)}
            </p>
          )}
        </div>

        <div className="onboarding-row-actions-shell" data-open={hasControls}>
          <div className="onboarding-row-actions-inner">
            {hasControls && (
              <div className="onboarding-assistant-actions onboarding-row-actions">
                {controls}
              </div>
            )}
          </div>
        </div>

        <div className="onboarding-assistant-enable">{enabledControl}</div>
      </div>

      {(connectionError || routeError || error) && (
        <div className="onboarding-row-errors">
          {connectionError && (
            <div className="onboarding-assistant-error" role="alert">
              {connectionError}
              {onRefreshConnection && (
                <Button variant="link" size="xs" onClick={onRefreshConnection}>{t('common.retry')}</Button>
              )}
            </div>
          )}
          {routeError && (
            <div className="onboarding-assistant-error" role="alert">
              {routeError}
              {onRetryRoute && (
                <Button variant="link" size="xs" onClick={onRetryRoute}>{t('common.retry')}</Button>
              )}
            </div>
          )}
          {error && (
            <InstallOutcome
              className="onboarding-assistant-error"
              result={{ ...error, ok: false, output: error.output ?? null }}
            />
          )}
        </div>
      )}
    </div>
  );
}
