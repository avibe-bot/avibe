import React, { useEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { Trans, useTranslation } from 'react-i18next';
import {
  ArrowUpRight,
  Cpu,
  AlertTriangle,
  Download,
  Hexagon,
  KeyRound,
  LayoutDashboard,
  Loader2,
  Network,
  RefreshCw,
  ShieldCheck,
  SquareTerminal,
  Terminal,
  WandSparkles,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

import { Button } from '../ui/button';
import { Badge } from '../ui/badge';
import { InfoHint } from '../ui/info-hint';
import { EngineUpdateStrip } from './EngineUpdateStrip';
import { runEngineOperation } from './engineOperations';
import { engineBuildVersion, engineUpdateRereadMs, engineUpdateView } from './engineUpdateView';
import { SettingsPageShell } from './SettingsPageShell';
import { SettingsResourceRow } from './SettingsPrimitives';
import { useApi } from '@/context/ApiContext';
import type { DependencyItem, InstallResult } from '@/context/ApiContext';
import { useToast } from '@/context/ToastContext';
import {
  dependencyIsStartupRepairing,
  dependencyHasInstallAction,
  dependencyNeedsStartupRepair,
  dependencyNeedsUpgrade,
} from './SettingsDependenciesPage.logic';
import { errorMessage } from '@/lib/errorMessage';
import { useDependencyChecks } from './useDependencyChecks';
import { AvaultAuthorizationNotice } from '../ui/avault-authorization-notice';
import { ConfirmDialog } from '../ui/confirm-dialog';
import { voiceboxApi, type VoiceboxStatus } from './experimental/voiceboxApi';

// ui/design: settings/dependencies/default. One card per
// required local runtime (icon tile + name/REQUIRED + detail + status pill +
// action), reusing the Backends-page card shape. askill + the Show Page
// runtime and CPA auto-install during `vibe runtime prepare`; this page surfaces
// their status and offers manual re-check / install / repair. Backend CLIs are
// managed on the Backends tab — linked, not duplicated.
// The Model Hub engine also updates by itself between Avibe releases: its row
// carries one strip for that (ui/design: settings/engine-updates/*).

/** The open-source project the Model Hub engine is built on, named beside the row's title. */
const ENGINE_UPSTREAM_URL = 'https://github.com/router-for-me/CLIProxyAPI';

type DepMeta = { icon: LucideIcon; tileCls: string; iconCls: string };

const DEP_META: Record<string, DepMeta> = {
  askill: { icon: WandSparkles, tileCls: 'bg-mint-soft', iconCls: 'text-mint-ink' },
  avault: { icon: KeyRound, tileCls: 'bg-gold-soft', iconCls: 'text-gold-ink' },
  'show-runtime': { icon: LayoutDashboard, tileCls: 'bg-cyan-soft', iconCls: 'text-cyan-ink' },
  'model-hub-engine': { icon: Network, tileCls: 'bg-mint-soft', iconCls: 'text-mint-ink' },
  tmux: { icon: SquareTerminal, tileCls: 'bg-surface-3', iconCls: 'text-foreground' },
  node: { icon: Hexagon, tileCls: 'bg-violet-soft', iconCls: 'text-violet-ink' },
};

/** Voice hardware's plugin, listed once it is installed (it is installed on the voice hardware page):
 *  its version, a reinstall and an uninstall. Uninstalling stops the connection point first and keeps
 *  pairings. Hidden from anyone the voice hardware API refuses (it is Owner-only). */
function VoiceHardwareDependencyRow() {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const [status, setStatus] = useState<VoiceboxStatus | null>(null);
  const [working, setWorking] = useState<'reinstall' | 'uninstall' | null>(null);
  const [confirming, setConfirming] = useState(false);
  const live = useRef(true);
  useEffect(() => {
    live.current = true;
    voiceboxApi.get().then((next) => { if (live.current) setStatus(next); }, () => undefined);
    return () => { live.current = false; };
  }, []);
  if (!status || status.plugin.state !== 'installed') return null;
  const name = t('settings.dependencies.items.voice-hardware.label');

  const reinstall = async () => {
    setWorking('reinstall');
    try {
      let job = await voiceboxApi.installPlugin(status.model);
      while (live.current && job.status === 'running') {
        await new Promise((resolve) => window.setTimeout(resolve, 400));
        job = await voiceboxApi.pluginJob(job.job_id);
      }
      showToast(job.status === 'succeeded' ? t('settings.dependencies.installed', { name }) : t('settings.dependencies.installFailed'),
        job.status === 'succeeded' ? 'success' : 'error');
      if (live.current) setStatus(await voiceboxApi.get(status.model));
    } catch {
      showToast(t('settings.dependencies.installFailed'), 'error');
    } finally {
      if (live.current) setWorking(null);
    }
  };

  const uninstall = async () => {
    setConfirming(false);
    setWorking('uninstall');
    try {
      const next = await voiceboxApi.uninstallPlugin(status.model);
      if (live.current) setStatus(next);
    } catch {
      showToast(t('settings.dependencies.items.voice-hardware.uninstallFailed'), 'error');
    } finally {
      if (live.current) setWorking(null);
    }
  };

  return (
    <>
      <SettingsResourceRow
        icon={Cpu}
        tileClassName="bg-mint-soft"
        iconClassName="text-mint-ink"
        title={name}
        detail={t('settings.dependencies.items.voice-hardware.detail')}
        actions={
          <>
            <Badge variant="success" className="font-mono">
              {status.plugin.version
                ? t('settings.dependencies.items.voice-hardware.readyVersion', { version: status.plugin.version })
                : t('settings.dependencies.statusReady')}
            </Badge>
            <Button variant="secondary" size="xs" disabled={working !== null} onClick={() => { void reinstall(); }}>
              {working === 'reinstall' ? <Loader2 className="size-3.5 animate-spin" /> : <RefreshCw className="size-3.5" />}
              {t(working === 'reinstall' ? 'settings.dependencies.installing' : 'settings.dependencies.reinstall')}
            </Button>
            <Button variant="destructive-soft" size="xs" disabled={working !== null} onClick={() => setConfirming(true)} data-voicebox="uninstall">
              {t('settings.dependencies.items.voice-hardware.uninstall')}
            </Button>
          </>
        }
      />
      <ConfirmDialog
        open={confirming}
        onOpenChange={setConfirming}
        title={t('settings.dependencies.items.voice-hardware.uninstallTitle')}
        description={t('settings.dependencies.items.voice-hardware.uninstallBody')}
        confirmLabel={t('settings.dependencies.items.voice-hardware.uninstall')}
        cancelLabel={t('settings.dependencies.items.voice-hardware.keep')}
        destructive
        onConfirm={uninstall}
      />
    </>
  );
}

export const SettingsDependenciesPage: React.FC = () => {
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();

  const { checks, refresh: refreshDependencies, retryFailed, checking, loginSessionState } = useDependencyChecks(api.listDependencies);
  const [busy, setBusy] = useState<string | null>(null);
  // The engine check or update this page started; which of its own operations ended as failed,
  // which a fresh read cannot tell apart; and the switch's change on its way.
  const [engineWorking, setEngineWorking] = useState<'check' | 'update' | null>(null);
  const [engineFailed, setEngineFailed] = useState<'check' | 'update' | null>(null);
  const [engineSettingBusy, setEngineSettingBusy] = useState(false);
  useEffect(() => { void refreshDependencies(); }, [refreshDependencies]);
  useEffect(() => api.connectWorkbenchEvents({ onConnected: retryFailed }), [api, retryFailed]);

  // What the engine's owner does by itself (a routine update, a retry once Model Hub is idle, a
  // withdrawal) is read again until it settles, so an open page does not go on saying "Updating…"
  // or "waiting" after the engine has changed.
  const engineCheck = checks['model-hub-engine'];
  const engineRereadMs = engineWorking === null && !engineCheck.checking && engineCheck.error === null && engineCheck.data !== null
    ? engineUpdateRereadMs(engineCheck.data)
    : null;
  useEffect(() => {
    if (engineRereadMs === null) return undefined;
    const timer = window.setTimeout(() => void refreshDependencies('model-hub-engine'), engineRereadMs);
    return () => window.clearTimeout(timer);
  }, [engineRereadMs, engineCheck.data, refreshDependencies]);
  // A closed backend reason/message is often a snake_case token rather than human copy. Localize any
  // token-shaped string through the shared errors namespace so the user never
  // sees a raw identifier; fall back to a human message or the generic failure.
  const localizedReason = (token: string | null | undefined, fallback: string): string => {
    if (typeof token === 'string' && /^[a-z][a-z0-9_]*$/.test(token)) {
      return t(`errors.${token}`, { defaultValue: t('settings.dependencies.installFailed') });
    }
    return fallback;
  };

  const localizedFailure = (res: InstallResult): string => {
    return localizedReason(
      res.reason || res.message,
      res.message || t('settings.dependencies.installFailed')
    );
  };

  const install = async (dep: DependencyItem, displayId: string) => {
    if (busy !== null) return;
    setBusy(dep.id);
    try {
      const res = await api.installDependency(dep.id);
      showToast(
        res.ok
          ? t('settings.dependencies.installed', { name: t(`settings.dependencies.items.${displayId}.label`, { defaultValue: `settings.dependencies.items.${displayId}.label` }) })
          : localizedFailure(res),
        res.ok ? 'success' : 'error'
      );
    } catch (e) {
      showToast(errorMessage(e) || t('settings.dependencies.installFailed'), 'error');
    } finally {
      await refreshDependencies(dep.id);
      setBusy(null);
    }
  };

  const runEngine = async (kind: 'check' | 'update') => {
    if (busy !== null || engineWorking !== null) return;
    setEngineWorking(kind);
    setEngineFailed(null);
    try {
      const result = await runEngineOperation(api.engineOperationRequest, kind);
      // Every settled outcome (applied, waiting for idle, undone, nothing newer) is the row's own
      // sentence once it is read again, and an unconfirmed one is whatever the row then says. Only a
      // refusal may leave the row as it was, so that is said here.
      if (result.outcome === 'refused') {
        showToast(kind === 'check' ? t('settings.dependencies.engineUpdates.cannotCheck') : t('settings.dependencies.engineUpdates.cannotUpdate'), 'error');
      }
      // A request can be answered with the receipt of the other operation already running, so the
      // receipt's own kind says what failed.
      if (result.outcome === 'settled' && result.status === 'failed' && result.update_state === 'failed'
        && (result.kind === 'check' || result.kind === 'update')) {
        setEngineFailed(result.kind);
      }
    } catch {
      // The server did not answer: the read below fails too, and the row says so.
    } finally {
      await refreshDependencies('model-hub-engine');
      setEngineWorking(null);
    }
  };

  const setEngineAutoUpdate = async (enabled: boolean) => {
    if (engineSettingBusy) return;
    setEngineSettingBusy(true);
    try {
      const result = await api.setEngineAutoUpdate(enabled);
      if (!result?.ok) showToast(t('settings.dependencies.engineUpdates.settingFailed'), 'error');
    } catch {
      showToast(t('settings.dependencies.engineUpdates.settingFailed'), 'error');
    } finally {
      await refreshDependencies('model-hub-engine');
      setEngineSettingBusy(false);
    }
  };

  const statusText = (d: DependencyItem) => {
    if (checks[d.id]?.reconciling && dependencyIsStartupRepairing(d, checks[d.id].reconcilingDependencies)) return t('settings.dependencies.installing');
        // Closed non-installed failure states render distinctly, ahead
    // of the generic "not installed" fallback.
    if (d.status === 'unsupported') return t('settings.dependencies.statusUnsupported');
    if (d.status === 'error') return t('settings.dependencies.statusError');
    if (d.status === 'unknown') return t('settings.dependencies.statusUnknown');
    if (d.status === 'not_required') return t('settings.dependencies.statusNotRequired');
    if (!d.installed) return t('settings.dependencies.statusMissing');
    if (dependencyNeedsUpgrade(d)) {
      const word = t('settings.dependencies.statusUpgradeRequired');
      return d.version ? `${word} · v${String(d.version).replace(/^v/i, '')}` : word;
    }
    const word = d.kind === 'node' ? t('settings.dependencies.statusDetected') : t('settings.dependencies.statusReady');
    // The engine's channel builds differ by build revision, so its row names the running build.
    const version = (engineUpdateView(d) && engineBuildVersion(d.active_release)) || d.version;
    return version ? `${word} · v${String(version).replace(/^v/i, '')}` : word;
  };

  const statusVariant = (d: DependencyItem): 'secondary' | 'success' | 'warning' | 'destructive' => {
    if (checks[d.id]?.reconciling && dependencyIsStartupRepairing(d, checks[d.id].reconcilingDependencies)) return 'warning';
    if (d.status === 'not_required') return 'secondary';
    if (d.status === 'error') return 'destructive';
    if (d.status === 'unknown') return 'warning';
    if (d.status === 'unsupported' || dependencyNeedsUpgrade(d)) return 'warning';
    return d.installed ? 'success' : 'destructive';
  };

  const actionText = (d: DependencyItem, installing: boolean): string => {
    if (installing) return t('settings.dependencies.installing');
    if (dependencyNeedsUpgrade(d)) return t('settings.dependencies.update');
    if (d.id === 'model-hub-engine' && d.status === 'error') {
      return t('settings.dependencies.repair');
    }
    if (!d.installed) return t('settings.dependencies.install');
    if (d.id === 'show-runtime') {
      return t('settings.dependencies.repair');
    }
    return t('settings.dependencies.reinstall');
  };

  return (
    <SettingsPageShell
      activeTab="dependencies"
      title={t('settings.dependenciesTitle')}
      subtitle={t('settings.dependenciesSubtitle')}
      actions={
        <Button variant="secondary" size="sm" disabled={checking || busy !== null} onClick={() => void refreshDependencies()}>
          <RefreshCw className="size-3.5" />
          {t('settings.dependencies.recheckAll')}
        </Button>
      }
    >
        <div className="flex flex-col gap-3.5">
          <div className="flex items-center gap-3 rounded-xl border border-mint/30 bg-mint/[0.08] px-5 py-3.5">
            <ShieldCheck className="size-4 shrink-0 text-mint-ink" />
            <span className="text-[13px] leading-snug text-foreground">{t('settings.dependencies.autoBanner')}</span>
          </div>

          {loginSessionState === 'stale_login_session' && (
            <div role="alert" className="flex items-start gap-3 rounded-xl border border-destructive/35 bg-destructive/8 px-5 py-3.5 text-[13px] leading-snug text-destructive-ink">
              <AlertTriangle className="mt-0.5 size-4 shrink-0" />
              <span>{t('errors.stale_login_session')}</span>
            </div>
          )}

          {Object.entries(DEP_META).map(([id, meta]) => {
            const check = checks[id];
            const d = check.data;
            const checkFailure = check.error
              ? t(check.error === 'timeout' ? 'settings.dependencies.checkTimeout' : 'settings.dependencies.checkFailed')
              : null;
            const retryCheck = check.error && !check.checking ? (
              <Button
                variant="secondary"
                size="icon"
                className="size-8"
                title={t('settings.dependencies.recheck')}
                aria-label={t('settings.dependencies.recheck')}
                disabled={busy !== null}
                onClick={() => void refreshDependencies(id)}
              >
                <RefreshCw className="size-3.5" />
              </Button>
            ) : null;
            const checkProgress = check.checking ? (
              <Loader2
                className="size-3.5 shrink-0 animate-spin text-muted"
                aria-label={t('settings.dependencies.checking')}
              />
            ) : null;
            // Attribution, so it shows in every build and every state of the row.
            const attribution = id === 'model-hub-engine' ? (
              <InfoHint
                hover
                interactive
                align="center"
                collisionPadding={16}
                label={t('settings.dependencies.items.model-hub-engine.attributionLabel')}
                contentClassName="w-auto max-w-[calc(100vw-2rem)]"
                content={
                  <Trans
                    i18nKey="settings.dependencies.items.model-hub-engine.attribution"
                    components={{
                      project: <a href={ENGINE_UPSTREAM_URL} target="_blank" rel="noreferrer" className="font-medium text-foreground underline underline-offset-2" />,
                    }}
                  />
                }
              />
            ) : null;
            if (!d) {
              return (
                <SettingsResourceRow
                  key={id}
                  icon={meta.icon}
                  tileClassName={meta.tileCls}
                  iconClassName={meta.iconCls}
                  title={t(`settings.dependencies.items.${id}.label`, { defaultValue: `settings.dependencies.items.${id}.label` })}
                  badges={attribution}
                  detail={t(`settings.dependencies.items.${id}.detail`, { defaultValue: `settings.dependencies.items.${id}.detail` })}
                  actions={
                    <>
                      {checkProgress}
                      <Badge variant={check.error ? 'destructive' : 'secondary'} className="font-mono">
                        {checkFailure || t('settings.dependencies.checking')}
                      </Badge>
                      {retryCheck}
                    </>
                  }
                />
              );
            }
            const installing = busy === d.id;
            const startupInstalling = Boolean(check.reconciling) && dependencyIsStartupRepairing(d, check.reconcilingDependencies);
            const startupRepairPending = Boolean(check.reconciling) && dependencyNeedsStartupRepair(d);
            const showAction = dependencyHasInstallAction(d);
            const repairBlockedBySidecar = false;
            const dependencyOperationBusy = busy !== null || check.checking || check.error !== null
              || (id === 'model-hub-engine' && engineWorking !== null);
            const notice = null;
            const persistedFailure = d.status === 'error' && d.reason
              ? localizedReason(d.reason, t('settings.dependencies.installFailed'))
              : null;
            const engineView = engineUpdateView(d, { working: engineWorking, failed: engineFailed });
            // A stopped engine (`blocked`) reads as an error with nothing to repair: the strip says why.
            const engineStopped = engineView !== null && d.update_state === 'blocked';
            // The strip is drawn for a ready or a stopped engine; a row that needs repair, or whose
            // inspection failed, stays as it was, repair target line included.
            const engineStripShown = engineView !== null && !checkFailure && !notice && (engineStopped || d.status === 'ready');
            const engineStrip = engineView && (
              <EngineUpdateStrip
                dep={d}
                view={engineView}
                disabled={busy !== null || engineWorking !== null || check.checking}
                autoUpdateBusy={engineSettingBusy}
                onCheck={() => void runEngine('check')}
                onUpdate={() => void runEngine('update')}
                onAutoUpdateChange={(enabled) => void setEngineAutoUpdate(enabled)}
              />
            );
            return (
              <SettingsResourceRow
                key={id}
                icon={meta.icon}
                tileClassName={meta.tileCls}
                iconClassName={meta.iconCls}
                title={t(`settings.dependencies.items.${id}.label`, { defaultValue: `settings.dependencies.items.${id}.label` })}
                badges={
                  <>
                    {attribution}
                    {d.required && (
                      <Badge variant="secondary" className="font-mono uppercase tracking-[0.08em]">
                        {t('settings.dependencies.required')}
                      </Badge>
                    )}
                  </>
                }
                detail={
                  <>
                    {t(`settings.dependencies.items.${id}.detail`, { defaultValue: `settings.dependencies.items.${id}.detail` })}
                    {d.id === 'model-hub-engine' && d.latest_version && !engineStripShown && (
                      <span className="mt-1 block font-mono text-[11px]">
                        {t('settings.dependencies.targetVersion', {
                          version: String(d.latest_version).replace(/^v/i, ''),
                        })}
                      </span>
                    )}
                  </>
                }
                actions={
                  <>
                    {checkProgress}
                    <Badge variant={check.error ? 'destructive' : statusVariant(d)} className="font-mono">
                      {checkFailure || statusText(d)}
                    </Badge>
                    {retryCheck}
                    {showAction && (
                      <Button
                        variant={d.installed ? 'secondary' : 'brand'}
                        size="xs"
                        disabled={dependencyOperationBusy || repairBlockedBySidecar || startupInstalling || startupRepairPending}
                        onClick={() => void install(d, id)}
                      >
                        {installing || startupInstalling ? (
                          <Loader2 className="size-3.5 animate-spin" />
                        ) : d.installed || d.status === 'error' ? (
                          <RefreshCw className="size-3.5" />
                        ) : (
                          <Download className="size-3.5" />
                        )}
                        {actionText(d, installing || startupInstalling)}
                      </Button>
                    )}
                  </>
                }
                footer={checkFailure ? (
                  <div role="alert" className="border-t border-destructive/30 pt-3 text-[11px] leading-snug text-destructive-ink">
                    {checkFailure}
                    {persistedFailure && <div className="mt-1">{persistedFailure}</div>}
                    {notice && <div className="mt-1 text-muted">{notice}</div>}
                  </div>
                ) : notice ? (
                  <div className="border-t border-border pt-3 text-[11px] leading-snug text-muted">
                    {notice}
                    {persistedFailure && <div role="alert" className="mt-1 text-destructive-ink">{persistedFailure}</div>}
                  </div>
                ) : engineStripShown && engineStopped ? (
                  <div className="border-t border-destructive/30 pt-4">{engineStrip}</div>
                ) : persistedFailure ? (
                  <div
                    role="alert"
                    className="border-t border-destructive/30 pt-3 text-[11px] leading-snug text-destructive-ink"
                  >
                    {persistedFailure}
                  </div>
                ) : d.id === 'avault' && d.authorization_required ? (
                  <div className="border-t border-border pt-3">
                    <AvaultAuthorizationNotice forceVisible />
                  </div>
                ) : engineStripShown ? (
                  <div className="border-t border-border pt-4">{engineStrip}</div>
                ) : undefined}
              />
            );
          })}

          <VoiceHardwareDependencyRow />

          <SettingsResourceRow
            icon={Terminal}
            tileClassName="bg-surface-3"
            iconClassName="text-muted"
            className="opacity-70"
            title={t('settings.dependencies.backendsTitle')}
            detail={t('settings.dependencies.backendsDetail')}
            actions={
              <Button asChild variant="secondary" size="xs">
                <Link to="/settings/backends">
                  {t('settings.dependencies.manageBackends')}
                  <ArrowUpRight className="size-3.5" />
                </Link>
              </Button>
            }
          />
        </div>
        {/* The drawings of others that the page itself carries (src/assets/noto). */}
        <p className="mt-4 px-1 text-[11px] text-muted">
          {`${t('settings.dependencies.emojiCredit')} `}
          <a href="https://googlefonts.github.io/noto-emoji-animation/" target="_blank" rel="noreferrer" className="hover:underline">Noto Emoji</a>
          {' · Google · '}
          <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noreferrer" className="hover:underline">CC BY 4.0</a>
          {` · ${t('settings.dependencies.emojiChanged')}`}
        </p>
    </SettingsPageShell>
  );
};
