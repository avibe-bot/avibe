import { platformText } from '@/lib/platforms';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import React, { useEffect, useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';
import { AlertCircle, Check, ChevronUp, KeyRound, Loader2, Pencil } from 'lucide-react';

import { useApi } from '@/context/ApiContext';
import { useToast } from '@/context/ToastContext';
import { usePlatformConnectedAccounts } from '@/lib/usePlatformConnectedAccounts';
import { useSystemCredentialsHealth } from '@/lib/useSystemCredentialsHealth';
import {
  configChanges,
  updateEnabledPlatforms,
  type ConfigMutation,
} from '@/lib/configMutations';
import {
  getEnabledPlatforms,
  getImPlatforms,
  getPlatformCatalog,
  platformHasRunnableConfig,
} from '@/lib/platforms';
import { PlatformIcon } from '@/components/visual';
import { formatPlatformIdentity, type PlatformIdentitySegments } from '@/lib/platformIdentity';
import { PlatformConfigEmbed } from './PlatformConfigEmbed';
import { PlatformIdentityLine } from './PlatformIdentityLine';
import { savePlatformSettings } from './shared/savePlatformSettings';
import { SettingsPageShell } from './SettingsPageShell';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';

const PLATFORM_TILE_STYLES: Record<string, { bg: string; border: string }> = {
  slack: { bg: 'bg-[#4A154B26]', border: 'border-[#4A154B66]' },
  discord: { bg: 'bg-[#5865F226]', border: 'border-[#5865F255]' },
  telegram: { bg: 'bg-[#0088CC26]', border: 'border-[#0088CC55]' },
  lark: { bg: 'bg-[#06A0FB1F]', border: 'border-[#06A0FB55]' },
  feishu: { bg: 'bg-[#06A0FB1F]', border: 'border-[#06A0FB55]' },
  wechat: { bg: 'bg-[#07C16026]', border: 'border-[#07C16055]' },
};

const tileStyle = (id: string) =>
  PLATFORM_TILE_STYLES[id] || { bg: 'bg-foreground/[0.04]', border: 'border-foreground/[0.10]' };

// The platforms settings page is a SINGLE linear flow (no two-step staging):
//  - the "Enabled platforms" grid is always open and is the master control;
//  - checking a tile reveals that platform's config below (frontend-only) when
//    it still needs credentials, or enables it immediately when it is already
//    configured; unchecking disables (if enabled) or just hides the draft card;
//  - nothing is persisted / restarts until a platform's credentials validate
//    and save. There is no user-facing "primary platform" — the backend derives
//    an internal default from the enabled set, so this page never sends one.
export const SettingsPlatformsPage: React.FC = () => {
  const { capabilities } = useInstanceAuthorization();
  const canManageAccessMembers = capabilities.can_manage_access_members;
  const canManageInstance = capabilities.can_manage_instance;
  const { t } = useTranslation();
  const api = useApi();
  const { showToast } = useToast();
  const {
    health: credentialHealth,
    refresh: refreshCredentialHealth,
    approvalRunning,
    approvalFailure,
    approveMacPermission,
  } = useSystemCredentialsHealth();
  const { accounts: connectedAccounts, refresh: refreshConnectedAccounts } =
    usePlatformConnectedAccounts();
  const [config, setConfig] = useState<any>(null);
  // Platforms the user revealed to configure but has NOT enabled yet (no creds
  // saved). Frontend-only: these show a config card below but persist nothing
  // until their save validates. Enabled platforms always show a card too.
  const [revealed, setRevealed] = useState<string[]>([]);
  // Which platform's credential form is expanded (the "Configure" toggle).
  const [openConfig, setOpenConfig] = useState<string | null>(null);
  const [busyPlatform, setBusyPlatform] = useState<string | null>(null);
  // The platform pending a disable confirmation (null = no dialog open).
  const [confirmDisableId, setConfirmDisableId] = useState<string | null>(null);
  const [restartPhase, setRestartPhase] = useState<'idle' | 'saving'>('idle');

  useEffect(() => {
    api.getConfig().then(setConfig).catch(() => {});
  }, [api]);

  const platformCatalog = useMemo(() => (config ? getPlatformCatalog(config) : []), [config]);
  // The in-process workbench is always-on and not a togglable IM transport.
  const togglablePlatforms = useMemo(() => (config ? getImPlatforms(config) : []), [config]);
  const enabledPlatforms = useMemo(() => (config ? getEnabledPlatforms(config) : []), [config]);

  // Cards appear for every enabled platform plus any the user revealed to set
  // up, in stable catalog order so the list never reshuffles on toggle.
  const cardPlatforms = useMemo(() => {
    const shown = new Set([...enabledPlatforms, ...revealed]);
    return togglablePlatforms.filter((p) => shown.has(p.id)).map((p) => p.id);
  }, [togglablePlatforms, enabledPlatforms, revealed]);

  const saveMutations = async (mutations: readonly ConfigMutation[]) => {
    if (mutations.length === 0) return config;
    const savedConfig = await api.mutateConfig(mutations);
    setConfig(savedConfig);
    return savedConfig;
  };

  // Persist the enabled set. ``primary`` is intentionally omitted:
  // the backend normalizes it from ``enabled`` (first enabled, or the workbench
  // when empty), so the UI never chooses or sends one.
  const showApplyResult = (savedConfig: any) => {
    const runtime = savedConfig?.platform_runtime;
    if (runtime?.hot_reconciled) {
      showToast(t('platform.appliedSuccess'), 'success');
      return true;
    }
    if (runtime?.restart_scheduled) {
      showToast(t('platform.restartedSuccess'), 'success');
      return true;
    }
    if (runtime?.restart_code === 'restart_refused') {
      showToast(t('settings.configRestartRefused'), 'error');
      return false;
    }
    if (runtime && runtime.hot_reconciled === false) {
      showToast(t('platform.restartFailed'), 'error');
      return false;
    }
    showToast(t('common.saved'), 'success');
    return true;
  };

  // Patch-write shape with list OPERATIONS: sending the whole enabled
  // list (even as a section patch) replaces it wholesale in the merge —
  // a stale browser snapshot would drop platforms another process
  // enabled (e.g. WeChat QR confirmation). The backend verb applies
  // add/remove against the lock-fresh persisted list instead.
  const persistEnabledChange = async (
    op: 'add' | 'remove',
    platform: string
  ): Promise<boolean> => {
    setRestartPhase('saving');
    try {
      try {
        const savedConfig = await saveMutations([
          updateEnabledPlatforms({ [op]: [platform] }),
        ]);
        showApplyResult(savedConfig);
        void refreshConnectedAccounts();
      } catch {
        showToast(t('common.saveFailed'), 'error');
        return false;
      }
      return true;
    } finally {
      setRestartPhase('idle');
    }
  };

  // Disabling a live platform stops it receiving messages, so confirm first
  // (a misclick on an enabled platform shouldn't silently take it offline).
  const doDisable = async (id: string) => {
    setBusyPlatform(id);
    try {
      await persistEnabledChange('remove', id);
      setRevealed((prev) => prev.filter((p) => p !== id));
      setOpenConfig((prev) => (prev === id ? null : prev));
    } finally {
      setBusyPlatform(null);
    }
  };

  const toggleTile = async (id: string) => {
    if (busyPlatform) return;
    const enabled = enabledPlatforms.includes(id);
    if (enabled) {
      // Uncheck an enabled platform → confirm before disabling.
      setConfirmDisableId(id);
      return;
    }
    if (revealed.includes(id)) {
      // Uncheck a still-unsaved draft → just hide its card, persist nothing.
      setRevealed((prev) => prev.filter((p) => p !== id));
      setOpenConfig((prev) => (prev === id ? null : prev));
      return;
    }
    if (platformHasRunnableConfig(config, id)) {
      // Already configured → checking enables it immediately.
      setBusyPlatform(id);
      try {
        await persistEnabledChange('add', id);
      } finally {
        setBusyPlatform(null);
      }
      return;
    }
    // Not configured yet → reveal its config card to enter credentials.
    setRevealed((prev) => (prev.includes(id) ? prev : [...prev, id]));
    setOpenConfig(id);
  };

  // A platform's credential form was saved. Validate-then-enable: persist the
  // credentials, and if they make the platform runnable, add it to the enabled
  // set and restart. An already-enabled platform just re-saves + restarts.
  const handleApplyPlatform = async (platform: string, nextData: any) => {
    const wasEnabled = enabledPlatforms.includes(platform);
    setBusyPlatform(platform);
    setRestartPhase('saving');
    try {
      let savedConfig: any;
      try {
        // Patch-write shape: ONLY the platform section this card owns.
        // The enabled list must never ride along as a stale snapshot —
        // replacing it wholesale would drop platforms another process
        // enabled (e.g. WeChat QR confirmation). Enablement changes go
        // through the list-operation verb below, which mutates the
        // lock-fresh persisted list.
        savedConfig = await saveMutations(
          configChanges(config?.[platform], nextData?.[platform], [platform]),
        );
      } catch {
        showToast(t('common.saveFailed'), 'error');
        return;
      }
      await savePlatformSettings(api, platform, nextData, canManageAccessMembers);
      const runnable = platformHasRunnableConfig(savedConfig, platform);
      if (!wasEnabled && !runnable) {
        // Saved credentials but they are incomplete — keep the card open so the
        // user can finish; nothing is enabled, no restart.
        showToast(t('common.saved'), 'success');
        return;
      }
      if (wasEnabled) {
        if (showApplyResult(savedConfig)) {
          setRevealed((prev) => prev.filter((p) => p !== platform));
          setOpenConfig((prev) => (prev === platform ? null : prev));
          void refreshCredentialHealth();
          void refreshConnectedAccounts();
        }
        return;
      }
      try {
        savedConfig = await saveMutations([
          updateEnabledPlatforms({ add: [platform] }),
        ]);
      } catch {
        showToast(t('platform.restartFailed'), 'error');
        return;
      }
      if (showApplyResult(savedConfig)) {
        setRevealed((prev) => prev.filter((p) => p !== platform));
        setOpenConfig((prev) => (prev === platform ? null : prev));
        void refreshCredentialHealth();
        void refreshConnectedAccounts();
      }
    } finally {
      setRestartPhase('idle');
      setBusyPlatform(null);
    }
  };

  if (!config) {
    return (
      <SettingsPageShell
        activeTab="platforms"
        title={t('settings.platformsTitle')}
        subtitle={t('settings.platformsSubtitle')}
      >
        <div className="text-sm text-muted">{t('common.loading')}</div>
      </SettingsPageShell>
    );
  }

  return (
    <SettingsPageShell
      activeTab="platforms"
      title={t('settings.platformsTitle')}
      subtitle={t('settings.platformsSubtitle')}
    >
      <div className="mx-auto flex w-full max-w-[920px] flex-col gap-3">
        {restartPhase !== 'idle' && (
          <div
            role="status"
            aria-live="polite"
            className="sticky top-2 z-10 flex items-center gap-3 rounded-xl border border-cyan/35 bg-cyan/[0.08] px-4 py-3"
          >
            <Loader2 size={16} className="shrink-0 animate-spin text-cyan-ink" />
            <div className="min-w-0 flex-1">
              <div className="text-[13px] font-semibold text-foreground">
                {t('platform.applyingConfig')}
              </div>
              <div className="mt-0.5 text-[11px] text-muted">{t('common.saving')}</div>
            </div>
          </div>
        )}

        {/* Enabled platforms — always open, the master control. Check a tile to
            reveal its setup below; nothing persists until credentials save. */}
        <section className="overflow-hidden rounded-xl border border-edge bg-surface-2 shadow-elevation-0">
          <div className="border-b border-border px-5 py-4">
            <div className="text-[14px] font-semibold text-foreground">{t('platform.enabledPlatforms')}</div>
            <p className="mt-1 text-[12px] leading-relaxed text-muted">{t('platform.subtitle')}</p>
          </div>
          <div className="grid grid-cols-2 gap-2.5 px-5 py-4 md:grid-cols-3 lg:grid-cols-5">
            {togglablePlatforms.map((platform) => {
              const id = platform.id;
              const active = enabledPlatforms.includes(id) || revealed.includes(id);
              const tile = tileStyle(id);
              const busy = busyPlatform === id;
              const otherBusy = !!busyPlatform && !busy;
              return (
                <button
                  key={id}
                  type="button"
                  onClick={() => void toggleTile(id)}
                  disabled={busy || otherBusy}
                  aria-pressed={active}
                  className={clsx(
                    'relative flex flex-col items-center gap-2 rounded-xl px-3 py-3.5 transition-colors',
                    active
                      ? 'border-2 border-mint bg-mint/[0.16]'
                      : 'border border-foreground/[0.08] bg-background hover:border-foreground/[0.16] hover:bg-foreground/[0.02]',
                    otherBusy && 'opacity-50'
                  )}
                >
                  {active && (
                    <span className="absolute right-1.5 top-1.5 inline-flex size-4 items-center justify-center rounded-full bg-mint text-primary-foreground">
                      {busy ? <Loader2 size={10} className="animate-spin" /> : <Check size={11} strokeWidth={3} />}
                    </span>
                  )}
                  <span
                    className={clsx(
                      'inline-flex size-9 items-center justify-center rounded-[10px] border',
                      tile.bg,
                      tile.border
                    )}
                  >
                    <PlatformIcon platform={id as any} size={18} />
                  </span>
                  <span
                    className={clsx(
                      'text-[12px] leading-tight transition-colors',
                      active ? 'font-bold text-foreground' : 'font-medium text-muted'
                    )}
                  >
                    {platformText(t, id, 'title', platform.title_key)}
                  </span>
                </button>
              );
            })}
          </div>
        </section>

        {/* One config card per enabled-or-revealed platform. Disabled platforms
            with no credentials only appear here after the user checks them. */}
        {cardPlatforms.map((id) => {
          const descriptor = platformCatalog.find((p) => p.id === id);
          const label = platformText(t, id, 'title', descriptor?.title_key);
          const description = platformText(t, id, 'desc', descriptor?.description_key);
          const runnable = platformHasRunnableConfig(config, id);
          const enabled = enabledPlatforms.includes(id);
          const platformCredentialState = credentialHealth?.platform_state ?? credentialHealth?.state;
          const platformAffected = credentialHealth?.platform_affected ?? credentialHealth?.affected_platforms ?? [];
          const pausedState =
            // ui/design: settings/platforms/credential-needs-approval,
            // settings/platforms/credential-needs-approval-member,
            // settings/platforms/credential-needs-reentry
            enabled &&
            (platformCredentialState === 'needs_mac_approval' || platformCredentialState === 'needs_reentry') &&
            platformAffected.includes(id)
              ? platformCredentialState
              : null;
          // ui/design: settings/platform-identity/connected-all,
          // settings/platform-identity/no-name-yet, settings/platform-identity/disconnected,
          // settings/platform-identity/member
          const identity =
            enabled && runnable && !pausedState
              ? formatPlatformIdentity(id, connectedAccounts[id])
              : null;
          // ``toggleTile`` opens a freshly-revealed platform's form (so settings
          // appear right when you check it); from then on the Configure/Close
          // toggle owns the state, so Close actually collapses the card.
          const open = openConfig === id;
          return (
            <PlatformCard
              key={id}
              expanded={open}
              onToggle={() => setOpenConfig((prev) => (prev === id ? null : id))}
              notice={
                pausedState === 'needs_mac_approval' ? (
                  <div
                    role="alert"
                    className="flex flex-col gap-2.5 border-t border-gold/25 bg-gold/[0.08] px-5 py-3 text-[12.5px]"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-3">
                      <div className="flex min-w-0 flex-1 items-start gap-2 text-foreground">
                        <KeyRound size={15} className="mt-0.5 shrink-0 text-gold-ink" />
                        <span className="leading-snug">{t('platform.credentialHealth.needsApprovalBody')}</span>
                      </div>
                      {canManageInstance ? (
                        <Button
                          type="button"
                          size="sm"
                          variant="brand"
                          disabled={approvalRunning}
                          onClick={() => void approveMacPermission()}
                        >
                          {approvalRunning ? <Loader2 size={13} className="animate-spin" /> : <KeyRound size={13} />}
                          {t('platform.credentialHealth.approveAction')}
                        </Button>
                      ) : (
                        <span className="text-[11.5px] text-muted">
                          {t('platform.credentialHealth.askAdminApproval')}
                        </span>
                      )}
                    </div>
                    {approvalFailure ? (
                      <div className="rounded-lg border border-destructive/30 bg-destructive/[0.06] px-3 py-2 text-[12px] leading-snug text-destructive-ink">
                        {t(`platform.credentialHealth.approvalFailed.${approvalFailure.reason}`, {
                          defaultValue: t('platform.credentialHealth.approvalFailed.failed'),
                        })}
                      </div>
                    ) : null}
                  </div>
                ) : pausedState === 'needs_reentry' ? (
                  <div
                    role="alert"
                    className="flex flex-wrap items-center justify-between gap-3 border-t border-destructive/25 bg-destructive/[0.07] px-5 py-3 text-[12.5px]"
                  >
                    <div className="flex min-w-0 flex-1 items-start gap-2 text-destructive-ink">
                      <AlertCircle size={15} className="mt-0.5 shrink-0" />
                      <span className="leading-snug">{t('platform.credentialHealth.needsReentryBody')}</span>
                    </div>
                    {!open && (
                      <Button
                        type="button"
                        size="sm"
                        variant="secondary"
                        onClick={() => setOpenConfig(id)}
                      >
                        {t('platform.credentialHealth.reenterAction')}
                      </Button>
                    )}
                  </div>
                ) : null
              }
              header={
                <PlatformCardHeader
                  platform={id}
                  label={label}
                  description={description}
                  identity={identity}
                  runnable={runnable}
                  enabled={enabled}
                  pausedState={pausedState}
                />
              }
            >
              <div className="px-5 py-4">
                <PlatformConfigEmbed
                  platform={id}
                  config={config}
                  onApply={(data) => handleApplyPlatform(id, data)}
                  onCancel={() => setOpenConfig((prev) => (prev === id ? null : prev))}
                />
              </div>
            </PlatformCard>
          );
        })}
      </div>

      <Dialog open={confirmDisableId !== null} onOpenChange={(open) => !open && setConfirmDisableId(null)}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('platform.disableConfirmTitle')}</DialogTitle>
            <DialogDescription>
              {t('platform.disableConfirmBody', {
                name: confirmDisableId
                  ? platformText(t, confirmDisableId, 'title', platformCatalog.find((p) => p.id === confirmDisableId)?.title_key)
                  : '',
              })}
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="secondary" size="sm" onClick={() => setConfirmDisableId(null)}>
              {t('common.cancel')}
            </Button>
            <Button
              variant="destructive-soft"
              size="sm"
              onClick={() => {
                const id = confirmDisableId;
                setConfirmDisableId(null);
                if (id) void doDisable(id);
              }}
            >
              {t('platform.disableConfirmCta')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </SettingsPageShell>
  );
};

export const PlatformCardHeader: React.FC<{
  platform: string;
  label: string;
  description: string;
  identity?: PlatformIdentitySegments | null;
  runnable: boolean;
  enabled: boolean;
  pausedState?: 'needs_mac_approval' | 'needs_reentry' | null;
}> = ({ platform, label, description, identity, runnable, enabled, pausedState = null }) => {
  const { t } = useTranslation();
  const tile = tileStyle(platform);
  return (
    <div className="flex min-w-0 flex-1 items-center gap-3">
      <span
        className={clsx(
          'inline-flex size-9 shrink-0 items-center justify-center rounded-[10px] border',
          tile.bg,
          tile.border
        )}
      >
        <PlatformIcon platform={platform as any} size={18} />
      </span>
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span className="whitespace-nowrap text-[14px] font-semibold text-foreground">{label}</span>
          {pausedState === 'needs_mac_approval' ? (
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded border border-gold/35 bg-gold/10 px-1.5 py-0.5 text-[10px] font-medium text-gold-ink">
              <KeyRound size={10} className="shrink-0" />
              {t('platform.credentialHealth.needsApprovalBadge')}
            </span>
          ) : pausedState === 'needs_reentry' ? (
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded border border-destructive/35 bg-destructive/8 px-1.5 py-0.5 text-[10px] font-medium text-destructive-ink">
              <AlertCircle size={10} className="shrink-0" />
              {t('platform.credentialHealth.needsReentryBadge')}
            </span>
          ) : runnable ? (
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded border border-mint/30 bg-mint/[0.08] px-1.5 py-0.5 text-[10px] font-medium text-mint-ink">
              <Check size={10} className="shrink-0" />
              {t('platform.validationSuccess')}
            </span>
          ) : (
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded border border-gold/30 bg-gold/10 px-1.5 py-0.5 text-[10px] font-medium text-gold-ink">
              {t('platform.stepAddBotToken')}
            </span>
          )}
          {enabled && (
            <Badge variant="success" className="whitespace-nowrap px-1.5 py-0 text-[10px]">
              {t('common.enabled')}
            </Badge>
          )}
        </div>
        {identity ? (
          <PlatformIdentityLine first={identity.first} second={identity.second} />
        ) : (
          <p className="mt-0.5 truncate text-scope-meta text-muted">{description}</p>
        )}
      </div>
    </div>
  );
};

export const PlatformCard: React.FC<{
  expanded: boolean;
  onToggle: () => void;
  header: React.ReactNode;
  notice?: React.ReactNode;
  children?: React.ReactNode;
}> = ({ expanded, onToggle, header, notice, children }) => {
  const { t } = useTranslation();
  return (
    <section
      className={clsx(
        'overflow-hidden rounded-xl border bg-surface-2 transition-colors',
        expanded ? 'border-mint/35' : 'border-edge shadow-elevation-0'
      )}
    >
      <div className="flex items-center gap-3 px-5 py-4">
        {header}
        <button
          type="button"
          onClick={onToggle}
          className={clsx(
            'inline-flex min-h-9 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-lg border px-3 py-1.5 text-[12px] font-medium transition',
            expanded
              ? 'border-mint/35 bg-mint/[0.08] text-mint-ink'
              : 'border-edge text-foreground bg-field hover:bg-field-hover'
          )}
        >
          {expanded ? (
            <>
              <ChevronUp size={14} />
              {t('common.close')}
            </>
          ) : (
            <>
              <Pencil size={12} />
              {t('common.configure')}
            </>
          )}
        </button>
      </div>
      {notice}
      {expanded && <div className="border-t border-border bg-background/40">{children}</div>}
    </section>
  );
};
