import React, { useEffect, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { FileText, Globe2, RotateCw, Server, Square, Tag } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { useStatus } from '@/context/StatusContext';
import { useApi } from '@/context/ApiContext';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { apiFetch } from '@/lib/apiFetch';
import { SettingsPageShell } from './SettingsPageShell';
import { BrowserExtensionSettingRow } from './BrowserExtensionSettingRow';
import { CompactField, SettingsPanel, SettingsRow } from './SettingsPrimitives';
import { ServiceStartButton } from '@/components/ServiceStartButton';
import { SERVICE_RUNTIME_ANCHOR } from '@/lib/restartAvibeSentence';
import { Button } from '@/components/ui/button';
import { Switch } from '@/components/ui/switch';
import { setConfigField } from '@/lib/configMutations';
import { consoleOriginAfterSave, formatListenAddress, isListenableHost } from '@/lib/consoleServerOrigin';
import { applyAppTitle } from '@/lib/documentTitle';
import { formatStartupRefusalMessage } from '@/lib/startupRefusal';
import { useServiceControlAction } from '@/lib/useServiceControlAction';
import { deriveReadinessFromStatus, resolveServiceDisplayState } from '@/lib/useServiceReadiness';

// ui/design: settings/service/default. Two cards:
// run control: header [16, 20] + value rows [12, 20] with bottom borders;
// log file: single row card with title + value pill (read-only mono).
export const SettingsServicePage: React.FC = () => {
  const { t } = useTranslation();
  const { status, readiness: contextReadiness } = useStatus();
  const readiness = contextReadiness ?? deriveReadinessFromStatus(status);
  const { runAction, isPending } = useServiceControlAction();
  const api = useApi();
  const navigate = useNavigate();
  const location = useLocation();
  const runtimeHeadingRef = useRef<HTMLHeadingElement>(null);
  // Back-compat: Remote Access moved to its own page. Old deep links to the
  // former in-page anchor (#remote-access) land here, so forward them.
  useEffect(() => {
    if (window.location.hash === '#remote-access' || location.hash === '#remote-access') {
      navigate('/settings/remote-access', { replace: true });
    }
  }, [location.hash, navigate]);
  // Land focus on the section heading (never the immediate Restart button) when linked here.
  // Defer by one animation frame so SettingsOverlayDialog's Radix onOpenAutoFocus runs first
  // and freezes the initiating link as its Escape return target.
  useEffect(() => {
    if (location.hash !== `#${SERVICE_RUNTIME_ANCHOR}`) return undefined;
    const frame = window.requestAnimationFrame(() => {
      const heading = runtimeHeadingRef.current;
      if (!heading) return;
      heading.scrollIntoView?.({ block: 'start' });
      heading.focus({ preventScroll: true });
    });
    return () => window.cancelAnimationFrame(frame);
  }, [location.hash, location.key]);
  const [config, setConfig] = useState<any>(null);
  const [uiSaving, setUiSaving] = useState(false);
  const [uiMessage, setUiMessage] = useState<string | null>(null);
  const [nameSaving, setNameSaving] = useState(false);
  const [nameMessage, setNameMessage] = useState<string | null>(null);
  const [controlMessage, setControlMessage] = useState<string | null>(null);
  const [browserLanSaving, setBrowserLanSaving] = useState(false);
  const [browserLanError, setBrowserLanError] = useState(false);
  const [browserAccessAvailable, setBrowserAccessAvailable] = useState(false);

  // The console server's host and port as the configuration has them, apart from what is typed.
  const [savedUi, setSavedUi] = useState({ setup_host: '127.0.0.1', setup_port: 5123 });

  useEffect(() => {
    api.getConfig().then((loaded) => {
      setConfig(loaded);
      setSavedUi({
        setup_host: loaded?.ui?.setup_host || '127.0.0.1',
        setup_port: loaded?.ui?.setup_port || 5123,
      });
    }).catch(() => {});
  }, [api]);

  const { isRunning, isMigrating, isStarting } = resolveServiceDisplayState(status, readiness);
  // Runtime changes trigger a read; only the setting endpoint can say the
  // saved browser decision has been loaded by both processes.
  const browserRuntimeRevision = [readiness.state, status.service_pid ?? status.pid, status.ui_pid].join(':');
  const startupRefusalMessage = !isMigrating ? formatStartupRefusalMessage(status, t) : null;
  // Where the server listens decides who can reach this computer: the Owner's to change.
  const { capabilities } = useInstanceAuthorization();
  const canChangeListener = capabilities.is_instance_owner;
  // Bound to an account: only this computer opens Avibe without signing in, whatever the host.
  const bound = Boolean(config?.remote_access?.vibe_cloud?.instance_id);

  const saveBrowserLan = async (enabled: boolean) => {
    setBrowserLanSaving(true);
    setBrowserLanError(false);
    try {
      await api.mutateConfig([setConfigField(['ui', 'browser_lan_enabled'], enabled)]);
      setConfig((current: { ui?: Record<string, unknown> } | null) => current && ({
        ...current, ui: { ...current.ui, browser_lan_enabled: enabled },
      }));
    } catch {
      setBrowserLanError(true);
    } finally {
      setBrowserLanSaving(false);
    }
  };

  const handleControlError = (e: unknown) => {
    // The server stopped and started nothing: the Avibe running here is not
    // this desktop Runtime's, and the person needs to know the action did not happen.
    const code = (e as { code?: unknown } | null)?.code;
    if (code === 'restart_refused') {
      setControlMessage(t('settings.restartRefused'));
    } else if (code === 'start_refused') {
      setControlMessage(t('settings.startRefused'));
    }
  };

  const handleAction = async (action: string) => {
    await runAction(action, {
      onBefore: () => setControlMessage(null),
      onError: handleControlError,
    });
  };

  const handleUiSaveRestart = async () => {
    if (!config) return;
    setUiSaving(true);
    setUiMessage(null);
    try {
      const uiPayload = {
        setup_host: (config.ui?.setup_host || '127.0.0.1').trim(),
        setup_port: config.ui?.setup_port || 5123,
      };
      // Checked before anything is written: a host the server cannot listen on must not reach the
      // configuration, where the next start would fail on it.
      if (!isListenableHost(uiPayload.setup_host)) {
        setUiMessage(t('settings.consoleServerInvalidHost'));
        return;
      }
      // Send ONLY host/port — not the whole config.ui. Spreading config.ui
      // would persist any unsaved instance_name draft the user typed but
      // didn't Save on that row. The backend deep-merges config saves, so
      // instance_name and chat_message_font_size are preserved regardless.
      await api.mutateConfig([
        setConfigField(['ui', 'setup_host'], uiPayload.setup_host),
        setConfigField(['ui', 'setup_port'], uiPayload.setup_port),
      ]);
      const reloaded = await apiFetch('/api/ui/reload', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ host: uiPayload.setup_host, port: uiPayload.setup_port }),
      });
      if (!reloaded.ok) {
        // The server refused to listen there and keeps its address: take the values back out of
        // the configuration, so that what is saved is what is running.
        await api.mutateConfig([
          setConfigField(['ui', 'setup_host'], savedUi.setup_host),
          setConfigField(['ui', 'setup_port'], savedUi.setup_port),
        ]);
        setUiMessage(t('common.saveFailed'));
        return;
      }
      setSavedUi(uiPayload);
      // The page may now be at an address the server no longer answers: move it, or say where
      // the console is. A page on the computer that runs Avibe stays on a loopback address.
      const { origin, action } = consoleOriginAfterSave(
        {
          hostname: window.location.hostname,
          port: window.location.port || (window.location.protocol === 'https:' ? '443' : '80'),
        },
        { host: uiPayload.setup_host, port: uiPayload.setup_port },
      );
      if (action === 'go') {
        setUiMessage(t('settings.consoleServerRedirecting', { origin }));
        // Give the UI server a moment to actually rebind before we navigate.
        window.setTimeout(() => {
          window.location.replace(origin);
        }, 1500);
        return;
      }
      if (action === 'tell') {
        setUiMessage(t('settings.consoleServerRelocated', { origin }));
        return;
      }
      setUiMessage(t('dashboard.uiRestartMessage'));
    } catch {
      setUiMessage(t('common.saveFailed'));
    } finally {
      setUiSaving(false);
    }
  };

  // The instance name only changes the browser tab title ("Avibe - <name>"),
  // so it saves config without restarting the UI server and applies the new
  // title immediately for live feedback.
  const handleSaveInstanceName = async () => {
    if (!config) return;
    setNameSaving(true);
    setNameMessage(null);
    try {
      const instanceName = (config.ui?.instance_name || '').trim();
      const defaultInstanceName = (config.ui?.default_instance_name || config.ui?.system_hostname || '').trim();
      // Persist ONLY the instance name. Spreading the shared (and possibly
      // dirty) config.ui would also save unsaved Console server host/port
      // edits — but without the /api/ui/reload + redirect that
      // handleUiSaveRestart performs — so the running UI keeps the old bind
      // while the next restart silently moves to the unsaved address. The
      // backend deep-merges config saves, so host/port are preserved.
      await api.mutateConfig([setConfigField(['ui', 'instance_name'], instanceName)]);
      // Reflect the new title immediately. default_instance_name is the
      // read-only, server-computed fallback (unaffected by host/port edits).
      applyAppTitle({
        ui: {
          instance_name: instanceName,
          default_instance_name: defaultInstanceName,
          system_hostname: config.ui?.system_hostname,
        },
      });
      setNameMessage(t('common.saved'));
    } catch {
      setNameMessage(t('common.saveFailed'));
    } finally {
      setNameSaving(false);
    }
  };

  const defaultInstanceName = (config?.ui?.default_instance_name || config?.ui?.system_hostname || '').trim();

  return (
    <SettingsPageShell
      activeTab="service"
      title={t('settings.serviceTitle')}
      subtitle={t('settings.serviceSubtitle')}
    >

      <SettingsPanel
        headingId={SERVICE_RUNTIME_ANCHOR}
        headingRef={runtimeHeadingRef}
        headingTabIndex={-1}
        title={
          <span className="inline-flex items-center gap-2">
            <Server className="size-3.5 text-mint-ink" />
            {t('settings.serviceRuntimeTitle')}
          </span>
        }
        description={t('settings.serviceRuntimeSubtitle')}
        actions={
          <span
            className={clsx(
              'inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-semibold uppercase tracking-[0.14em]',
              isRunning
                ? 'border-mint/30 bg-mint/[0.08] text-mint-ink'
                : isStarting
                  ? 'border-edge bg-field text-foreground'
                  : 'border-edge text-muted bg-field'
            )}
          >
            <span
              className={clsx(
                'size-1.5 rounded-full',
                isRunning
                  ? 'bg-mint shadow-glow-dot-mint'
                  : isStarting
                    ? 'bg-gold shadow-glow-dot-gold'
                    : 'bg-muted'
              )}
            />
            {isRunning ? t('common.running') : isStarting ? t('common.starting') : t('common.stopped')}
          </span>
        }
      >
        <SettingsRow
          title={t('settings.statusNow')}
          tone={!controlMessage && startupRefusalMessage ? 'warning' : 'default'}
          description={
            controlMessage ||
            (isMigrating ? (
              <span
                role="status"
                data-database-migrating
                className="block break-words [overflow-wrap:anywhere] text-foreground"
              >
                {t('common.databaseMigrating')}
              </span>
            ) : startupRefusalMessage ? (
              <span
                role="alert"
                data-startup-refusal
                className="block break-words [overflow-wrap:anywhere] text-foreground"
              >
                {startupRefusalMessage}
              </span>
            ) : (
              `PID ${status.service_pid || status.pid || '-'}`
            ))
          }
          control={
            <div className="flex flex-wrap gap-2">
              {!isRunning && !isStarting && (
                <ServiceStartButton
                  onBeforeStart={() => setControlMessage(null)}
                  onStartError={handleControlError}
                />
              )}
              {isRunning && (
                <Button
                  type="button"
                  variant="secondary"
                  size="xs"
                  onClick={() => void handleAction('stop')}
                  disabled={isPending}
                >
                  <Square className="size-3.5" strokeWidth={2.5} />
                  {t('common.stop')}
                </Button>
              )}
              <Button
                type="button"
                variant="secondary"
                size="xs"
                onClick={() => void handleAction('restart')}
                disabled={isPending || isMigrating}
              >
                <RotateCw className="size-3.5" strokeWidth={2.5} />
                {t('common.restart')}
              </Button>
            </div>
          }
        />
        <SettingsRow
          title={
            <span className="inline-flex items-center gap-2">
              <Globe2 className="size-3.5 text-cyan-ink" />
              {t('settings.consoleServerTitle')}
            </span>
          }
          description={!canChangeListener ? t('settings.consoleServerOwnerOnly') : (
            <>
              {uiMessage || t('settings.consoleServerHint')}
              {/* Also beside the result of a save: that is when a network address was just chosen. */}
              {bound && <span className="block">{t('settings.consoleServerBound')}</span>}
            </>
          )}
          control={!canChangeListener ? (
            // Shown, not offered: no field to edit and no save that would be refused.
            <div className="inline-flex items-center rounded-lg border border-edge bg-foreground/[0.04] px-3 py-2 shadow-elevation-0">
              <span className="font-mono text-[11px] text-foreground">
                {formatListenAddress(config?.ui?.setup_host || '127.0.0.1', config?.ui?.setup_port || 5123)}
              </span>
            </div>
          ) : (
            <div className="flex flex-wrap items-center gap-2 md:flex-nowrap">
              <CompactField
                className="w-[104px] sm:w-[120px]"
                aria-label={t('dashboard.host')}
                value={config?.ui?.setup_host || '127.0.0.1'}
                onChange={(event) => {
                  const host = event.target.value || '127.0.0.1';
                  setUiMessage(null);
                  setConfig((prev: any) => ({
                    ...(prev || {}),
                    ui: { ...((prev && prev.ui) || {}), setup_host: host },
                  }));
                }}
              />
              <CompactField
                className="w-20 sm:w-24"
                aria-label={t('dashboard.port')}
                type="number"
                min={1024}
                max={65535}
                value={config?.ui?.setup_port || 5123}
                onChange={(event) => {
                  const port = Number(event.target.value) || 5123;
                  setUiMessage(null);
                  setConfig((prev: any) => ({
                    ...(prev || {}),
                    ui: { ...((prev && prev.ui) || {}), setup_port: port },
                  }));
                }}
              />
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => void handleUiSaveRestart()}
                disabled={uiSaving}
                className="text-[12px]"
              >
                <RotateCw className={clsx('size-3.5', uiSaving && 'animate-spin')} strokeWidth={2.5} />
                {uiSaving ? t('common.saving') : t('common.saveAndRestart')}
              </Button>
            </div>
          )}
        />
        {/* ui/design: settings/service/browser-extension */}
        {config?.capabilities?.browser_channel_settings === true && (
          <BrowserExtensionSettingRow
            runtimeRevision={browserRuntimeRevision}
            onAvailability={setBrowserAccessAvailable}
          />
        )}
        {/* ui/design: settings/service/browser-lan */}
        {canChangeListener && config?.capabilities?.browser_lan === true
          && (config?.capabilities?.browser_channel_settings !== true || browserAccessAvailable) && (
          <SettingsRow
            title={t('settings.browserLanTitle')}
            description={
              <>
                <span id="browser-lan-disclosure">{t('settings.browserLanDisclosure')}</span>
                {browserLanError && <span className="block" role="alert">{t('common.saveFailed')}</span>}
              </>
            }
            control={
              <Switch
                size="md"
                label={t('settings.browserLanTitle')}
                aria-describedby="browser-lan-disclosure"
                checked={config.ui?.browser_lan_enabled === true}
                onCheckedChange={(enabled) => void saveBrowserLan(enabled)}
                disabled={browserLanSaving}
              />
            }
          />
        )}
        <SettingsRow
          title={
            <span className="inline-flex items-center gap-2">
              <Tag className="size-3.5 text-cyan-ink" />
              {t('settings.instanceNameTitle')}
            </span>
          }
          description={nameMessage || t('settings.instanceNameHint')}
          control={
            <div className="grid grid-cols-[minmax(160px,220px)_auto] items-center gap-2">
              <CompactField
                aria-label={t('settings.instanceNameTitle')}
                placeholder={defaultInstanceName}
                value={config?.ui?.instance_name || ''}
                onChange={(event) => {
                  const instanceName = event.target.value;
                  setNameMessage(null);
                  setConfig((prev: any) => ({
                    ...(prev || {}),
                    ui: { ...((prev && prev.ui) || {}), instance_name: instanceName },
                  }));
                }}
              />
              <Button
                type="button"
                variant="secondary"
                size="sm"
                onClick={() => void handleSaveInstanceName()}
                disabled={nameSaving}
                className="text-[12px]"
              >
                {nameSaving ? t('common.saving') : t('common.save')}
              </Button>
            </div>
          }
        />
      </SettingsPanel>

      {/* Log file: single-row read-only value pill */}
      <SettingsPanel>
        <div className="flex flex-col gap-3 px-5 py-4 md:flex-row md:items-center md:justify-between">
          <div className="text-[13px] font-medium text-foreground">{t('settings.logFileLabel')}</div>
          <div className="inline-flex items-center gap-2 rounded-lg border border-edge bg-foreground/[0.04] px-3 py-2 shadow-elevation-0">
            <FileText className="size-3.5 text-muted" />
            <span className="font-mono text-[11px] text-foreground">~/.avibe/logs/vibe_remote.log</span>
          </div>
        </div>
      </SettingsPanel>
    </SettingsPageShell>
  );
};
