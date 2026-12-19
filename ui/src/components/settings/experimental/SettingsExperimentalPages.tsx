// Settings › Experimental: a list of experiments, each with its own page (ui/design:
// settings/source-filter/*, settings/source-filter-whitelist/*). A row only opens its page and never carries the switch, so a tap cannot turn an experiment on by mistake. Source filter
// is the first experiment (`docs/plans/vibey-source-filter-hooks.md`): the owner's tool hooks,
// scoped to selected Vibey sessions or all Vibey sessions. Script names open the existing Editor
// app; this page never uploads, creates or runs code. Details live in the guide.
import React, { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import { useTranslation } from 'react-i18next';
import { ArrowLeft, BookOpen, Check, ChevronRight, Copy, FilePenLine, Filter, History, Monitor, TriangleAlert } from 'lucide-react';
import clsx from 'clsx';

import type { TranslationKey } from '@/i18n/types';
import { useAppLaunch } from '@/apps/useAppLaunch';
import { FilesApiError, fileBrowserErrorMessage, fileMeta, joinPath } from '@/lib/filesApi';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { copyTextToClipboard } from '@/lib/utils';
import { useIsDesktop } from '@/lib/useIsDesktop';
import { apiFetch } from '@/lib/apiFetch';
import { formatDayTime } from '../models/format';
import { SettingsPanel, ToggleSwitch } from '../SettingsPrimitives';
import { SettingsPageShell } from '../SettingsPageShell';
import { useInstanceAuthorization } from '@/context/InstanceAuthorizationContext';
import { restorePointsSettingApi } from '@/components/workbench/restorePointsApi';
import {
  contextRewriteSettingApi,
  getCachedContextRewriteEnabled,
  onContextRewriteSettingChanged,
} from './contextRewriteApi';
import { VoiceboxExperimentRow } from './SettingsVoiceboxPage';
import {
  SOURCE_FILTER_HOOKS,
  SourceFilterApiError,
  sourceFilterApi,
  sourceFilterGuideUrl,
  sourceFilterLogApi,
  type SourceFilterHook,
  type SourceFilterMode,
  type SourceFilterScope,
  type SourceFilterSimpleConfig,
  type SourceFilterStatus,
} from './sourceFilterApi';
import {
  ExperimentalScopeBadge,
  RememberedSelectionNote,
  SourceFilterScopePanel,
} from './SourceFilterScopePanel';
import { SessionWhitelistPickerDialog } from './SessionWhitelistPickerDialog';
import {
  SourceFilterControlBand,
  SourceFilterDesktopScriptsCard,
  SourceFilterHeaderActions,
} from './SourceFilterDesktopPrimitives';
import {
  SourceFilterSimpleDesktopSheet,
  SourceFilterSimplePanel,
} from './SourceFilterSimplePanel';
import { useSourceFilterSimpleDraft } from './useSourceFilterSimpleDraft';

export const SOURCE_FILTER_PATH = '/settings/experimental/source-filter';

function useSourceFilter() {
  const [status, setStatus] = useState<SourceFilterStatus | null>(null);
  const [errorKind, setErrorKind] = useState<'load' | 'save' | null>(null);
  const [errorCode, setErrorCode] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);
  const statusRef = useRef<SourceFilterStatus | null>(null);
  const liveRef = useRef(true);
  const mutationChain = useRef<Promise<void>>(Promise.resolve());
  const pendingMutations = useRef(0);
  const mutated = useRef(false);

  useEffect(() => {
    liveRef.current = true;
    sourceFilterApi.get().then(
      (next) => {
        if (!liveRef.current || mutated.current) return;
        statusRef.current = next;
        setStatus(next);
        setErrorKind(null);
      },
      () => {
        if (liveRef.current && !mutated.current) setErrorKind('load');
      },
    );
    return () => { liveRef.current = false; };
  }, []);

  // Serialize PUT mutations so consecutive toggles/removals execute in order and each
  // response commits canonical server state without stale-response races.
  const enqueueMutation = useCallback((
    run: () => Promise<SourceFilterStatus>,
    options?: { suppressPageError?: boolean },
  ): Promise<SourceFilterStatus> => {
    mutated.current = true;
    pendingMutations.current += 1;
    setSaving(true);
    const task = mutationChain.current.then(async () => {
      try {
        const next = await run();
        if (liveRef.current) {
          statusRef.current = next;
          setStatus(next);
          setErrorKind(null);
          setErrorCode(null);
        }
        return next;
      } catch (cause) {
        if (liveRef.current && !options?.suppressPageError) {
          setErrorKind('save');
          setErrorCode(cause instanceof SourceFilterApiError ? cause.code : null);
        }
        throw cause;
      } finally {
        pendingMutations.current -= 1;
        if (liveRef.current && pendingMutations.current === 0) setSaving(false);
      }
    });
    mutationChain.current = task.then(() => undefined, () => undefined);
    return task;
  }, []);

  const setEnabled = useCallback((enabled: boolean, mode?: SourceFilterMode) => (
    enqueueMutation(() => sourceFilterApi.setEnabled(enabled, mode))
  ), [enqueueMutation]);

  const setMode = useCallback((mode: SourceFilterMode) => (
    enqueueMutation(() => sourceFilterApi.setMode(mode))
  ), [enqueueMutation]);

  const setSimple = useCallback((simple: SourceFilterSimpleConfig, options?: { suppressPageError?: boolean }) => (
    enqueueMutation(() => sourceFilterApi.setSimple(simple), options)
  ), [enqueueMutation]);

  const setScope = useCallback((scope: SourceFilterScope) => (
    enqueueMutation(() => sourceFilterApi.setScope(scope))
  ), [enqueueMutation]);

  const setSessionIds = useCallback((sessionIds: string[], options?: { suppressPageError?: boolean }) => (
    enqueueMutation(() => sourceFilterApi.setSessionIds(sessionIds), options)
  ), [enqueueMutation]);

  // Read the latest committed `session_ids` when this queued removal actually runs,
  // so rapid back-to-back × clicks never resurrect an earlier removal.
  const removeSessionId = useCallback((sessionId: string) => (
    enqueueMutation(() => {
      const current = statusRef.current?.session_ids ?? [];
      return sourceFilterApi.setSessionIds(current.filter((id) => id !== sessionId));
    })
  ), [enqueueMutation]);

  return {
    status,
    errorKind,
    errorCode,
    saving,
    setEnabled,
    setMode,
    setSimple,
    setScope,
    setSessionIds,
    removeSessionId,
  };
}

function useRestorePointsSetting(owner: boolean) {
  const [enabled, setEnabledState] = useState<boolean | null>(null);
  const [errorKind, setErrorKind] = useState<'load' | 'save' | null>(null);
  const [saving, setSaving] = useState(false);
  const liveRef = useRef(true);
  const mutationChain = useRef<Promise<void>>(Promise.resolve());
  const pendingMutations = useRef(0);
  const mutated = useRef(false);

  useEffect(() => {
    if (!owner) return;
    liveRef.current = true;
    const controller = new AbortController();
    restorePointsSettingApi.get(controller.signal).then(
      (next) => {
        if (!liveRef.current || mutated.current || controller.signal.aborted) return;
        setEnabledState(next.enabled);
        setErrorKind(null);
      },
      () => {
        if (liveRef.current && !mutated.current && !controller.signal.aborted) setErrorKind('load');
      },
    );
    return () => {
      liveRef.current = false;
      controller.abort();
    };
  }, [owner]);

  const setEnabled = useCallback((nextEnabled: boolean): Promise<boolean> => {
    mutated.current = true;
    pendingMutations.current += 1;
    setSaving(true);
    const task = mutationChain.current.then(async () => {
      try {
        const next = await restorePointsSettingApi.setEnabled(nextEnabled);
        if (liveRef.current) {
          setEnabledState(next.enabled);
          setErrorKind(null);
        }
        return next.enabled;
      } catch (cause) {
        if (liveRef.current) setErrorKind('save');
        throw cause;
      } finally {
        pendingMutations.current -= 1;
        if (liveRef.current && pendingMutations.current === 0) setSaving(false);
      }
    });
    mutationChain.current = task.then(() => undefined, () => undefined);
    return task;
  }, []);

  return { enabled, errorKind, saving, setEnabled };
}

function useContextRewriteSetting(owner: boolean) {
  const [enabled, setEnabledState] = useState<boolean | null>(() =>
    getCachedContextRewriteEnabled() ? true : null,
  );
  const [errorKind, setErrorKind] = useState<'load' | 'save' | null>(null);
  const [saving, setSaving] = useState(false);
  const liveRef = useRef(true);
  const mutationChain = useRef<Promise<void>>(Promise.resolve());
  const pendingMutations = useRef(0);
  const mutated = useRef(false);

  useEffect(
    () => onContextRewriteSettingChanged((next) => {
      if (liveRef.current) setEnabledState(next.enabled);
    }),
    [],
  );

  useEffect(() => {
    if (!owner) return;
    liveRef.current = true;
    const controller = new AbortController();
    contextRewriteSettingApi.get(controller.signal).then(
      (next) => {
        if (!liveRef.current || mutated.current || controller.signal.aborted) return;
        setEnabledState(next.enabled);
        setErrorKind(null);
      },
      () => {
        if (liveRef.current && !mutated.current && !controller.signal.aborted) setErrorKind('load');
      },
    );
    return () => {
      liveRef.current = false;
      controller.abort();
    };
  }, [owner]);

  const setEnabled = useCallback((nextEnabled: boolean): Promise<boolean> => {
    mutated.current = true;
    pendingMutations.current += 1;
    setSaving(true);
    const task = mutationChain.current.then(async () => {
      try {
        const next = await contextRewriteSettingApi.setEnabled(nextEnabled);
        if (liveRef.current) {
          setEnabledState(next.enabled);
          setErrorKind(null);
        }
        return next.enabled;
      } catch (cause) {
        if (liveRef.current) setErrorKind('save');
        throw cause;
      } finally {
        pendingMutations.current -= 1;
        if (liveRef.current && pendingMutations.current === 0) setSaving(false);
      }
    });
    mutationChain.current = task.then(() => undefined, () => undefined);
    return task;
  }, []);

  return { enabled, errorKind, saving, setEnabled };
}

const DESKTOP_CONTROL_SETTING = '/api/settings/experimental/computer-use-desktop';

type DesktopControlSetting = {
  supported: boolean;
  available: boolean;
  enabled: boolean | null;
  reason: string | null;
};

const DESKTOP_CONTROL_AVAILABILITY_KEYS: Record<string, TranslationKey> = {
  local_only: 'settings.experimental.desktopControl.localOnly',
  owner_only: 'settings.experimental.desktopControl.ownerOnly',
  desktop_runtime_unavailable: 'settings.experimental.desktopControl.availability.desktopRuntimeUnavailable',
  desktop_profile_unavailable: 'settings.experimental.desktopControl.availability.desktopProfileUnavailable',
  controller_unavailable: 'settings.experimental.desktopControl.availability.controllerUnavailable',
  computer_use_off: 'settings.experimental.desktopControl.availability.computerUseOff',
  computer_use_state_unverified: 'settings.experimental.desktopControl.availability.computerUseStateUnverified',
  shell_not_running: 'settings.experimental.desktopControl.availability.desktopRuntimeUnavailable',
  daemon_unreachable: 'settings.experimental.desktopControl.availability.desktopRuntimeUnavailable',
  accessibility: 'settings.experimental.desktopControl.availability.accessibility',
  screen_recording: 'settings.experimental.desktopControl.availability.screenRecording',
  permission_required: 'settings.experimental.desktopControl.availability.permissionRequired',
};

function desktopControlAvailabilityKey(reason: unknown): TranslationKey | null {
  return typeof reason === 'string'
    ? DESKTOP_CONTROL_AVAILABILITY_KEYS[reason]
      ?? 'settings.experimental.desktopControl.availability.unavailable'
    : null;
}

function parseDesktopControlSetting(payload: unknown): DesktopControlSetting {
  const value = payload as Partial<DesktopControlSetting> | null;
  return {
    supported: value?.supported === true,
    available: value?.available === true,
    enabled: typeof value?.enabled === 'boolean' ? value.enabled : null,
    reason: typeof value?.reason === 'string' ? value.reason : null,
  };
}

function DesktopControlExperimentRow() {
  const { t } = useTranslation();
  const [setting, setSetting] = useState<DesktopControlSetting | null>(null);
  const [saving, setSaving] = useState(false);
  const [failed, setFailed] = useState(false);
  const [errorKey, setErrorKey] = useState<TranslationKey | null>(null);
  const [loadFailed, setLoadFailed] = useState(false);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const savingRef = useRef(false);

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const response = await apiFetch(DESKTOP_CONTROL_SETTING, { signal: controller.signal });
        if (!response.ok) {
          let payload: { error?: unknown; code?: unknown; reason?: unknown } | null = null;
          try {
            payload = await response.json();
          } catch {
            // Keep the generic load failure for responses without a JSON body.
          }
          if (response.status === 403 && payload?.error === 'direct_loopback_required') {
            setSetting({
              supported: true,
              available: false,
              enabled: null,
              reason: 'local_only',
            });
            setLoadFailed(false);
            setFailed(false);
            setErrorKey(null);
            return;
          }
          if (response.status === 403 && payload?.error === 'not_owner') {
            setSetting({
              supported: true,
              available: false,
              enabled: null,
              reason: 'owner_only',
            });
            setLoadFailed(false);
            setFailed(false);
            setErrorKey(null);
            return;
          }
          throw new Error('Desktop control settings could not be loaded');
        }
        if (!controller.signal.aborted) {
          setSetting(parseDesktopControlSetting(await response.json()));
          setLoadFailed(false);
          setFailed(false);
          setErrorKey(null);
        }
      } catch {
        if (!controller.signal.aborted) setLoadFailed(true);
      }
    })();
    return () => controller.abort();
  }, []);

  async function save(nextEnabled: boolean): Promise<boolean> {
    if (!setting || savingRef.current) return false;
    savingRef.current = true;
    setSaving(true);
    setFailed(false);
    setErrorKey(null);
    try {
      const response = await apiFetch(DESKTOP_CONTROL_SETTING, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: nextEnabled }),
      });
      if (!response.ok) {
        let payload: { error?: unknown; code?: unknown; reason?: unknown } | null = null;
        try {
          payload = await response.json();
        } catch {
          // Use the generic save error for responses without a JSON body.
        }
        const code = typeof payload?.code === 'string' ? payload.code : null;
        const error = typeof payload?.error === 'string' ? payload.error : null;
        const reason = typeof payload?.reason === 'string' ? payload.reason : null;
        if (
          response.status === 409
          && code === 'desktop_control_unavailable'
          && reason !== null
        ) {
          setSetting((current) => current
            ? { ...current, available: false, reason }
            : current);
          setErrorKey(desktopControlAvailabilityKey(reason));
        } else if (response.status === 403 && payload?.error === 'direct_loopback_required') {
          setSetting((current) => current
            ? { ...current, available: false, reason: 'local_only' }
            : current);
          setErrorKey('settings.experimental.desktopControl.localOnly');
        } else if (response.status === 403 && (error === 'not_owner' || code === 'not_owner')) {
          setSetting((current) => current
            ? { ...current, available: false, reason: 'owner_only' }
            : current);
          setErrorKey('settings.experimental.desktopControl.ownerOnly');
        } else if (response.status === 400 && code === 'invalid_payload') {
          setErrorKey('settings.experimental.desktopControl.invalidPayload');
        } else if (response.status === 409 && code === 'desktop_control_save_failed') {
          setErrorKey('settings.experimental.desktopControl.saveFailed');
        } else if (reason !== null) {
          setErrorKey(desktopControlAvailabilityKey(reason));
        }
        throw new Error('Desktop control settings update rejected');
      }
      setSetting(parseDesktopControlSetting(await response.json()));
      return true;
    } catch {
      setFailed(true);
      return false;
    } finally {
      savingRef.current = false;
      setSaving(false);
    }
  }

  if (setting && !setting.supported) return null;
  if (!setting && !loadFailed) return null;
  const enabled = setting?.enabled === true;
  const availabilityKey: TranslationKey | null = setting?.reason === 'local_only'
    ? 'settings.experimental.desktopControl.localOnly'
    : setting?.enabled === null
    ? 'settings.experimental.desktopControl.availability.computerUseStateUnverified'
    : desktopControlAvailabilityKey(setting?.reason);
  const saveMessageKey = errorKey
    ?? 'settings.experimental.desktopControl.saveFailed';
  const unavailable = !setting || !setting.available;
  const needsAvailabilityMessage = unavailable || setting?.enabled === null;
  const toggleDisabled = saving || !setting || setting.enabled === null || (unavailable && !enabled);
  return (
    <>
      <div
        data-experiment="computer-use-desktop"
        className="flex min-h-16 items-center gap-3 border-t border-border px-4 py-3.5 md:px-5"
      >
        <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
          <Monitor className="size-4 text-mint-ink" />
        </span>
        <span className="flex min-w-0 flex-1 flex-col gap-1">
          <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.desktopControl.title')}</span>
          <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.desktopControl.description')}</span>
          {availabilityKey && needsAvailabilityMessage && (
            <span role="status" className="text-[12px] leading-relaxed text-muted">{t(availabilityKey)}</span>
          )}
          {loadFailed && <span role="alert" className="text-[12px] text-destructive">{t('settings.experimental.desktopControl.loadFailed')}</span>}
          {failed && <span role="alert" className="text-[12px] text-destructive">{t(saveMessageKey)}</span>}
        </span>
        <ToggleSwitch
          enabled={enabled}
          disabled={toggleDisabled}
          label={t('settings.experimental.desktopControl.title')}
          onClick={() => {
            const nextEnabled = !enabled;
            if (nextEnabled) setConfirmOpen(true);
            else void save(false);
          }}
        />
      </div>
      <ConfirmDialog
        open={confirmOpen}
        onOpenChange={setConfirmOpen}
        title={t('settings.experimental.desktopControl.confirmTitle')}
        description={t('settings.experimental.desktopControl.confirmDescription')}
        confirmLabel={t('settings.experimental.desktopControl.confirmAction')}
        children={failed ? (
          <p role="alert" className="text-[12px] text-destructive">
            {t(saveMessageKey)}
          </p>
        ) : null}
        onConfirm={async () => {
          if (await save(true)) setConfirmOpen(false);
        }}
      />
    </>
  );
}

export const SettingsExperimentalPage: React.FC = () => {
  const { t } = useTranslation();
  const { status } = useSourceFilter();
  // Voice hardware, Restore points, and Context rewrite are the instance Owner's alone; gate on capability, never role name.
  const { capabilities, provisional } = useInstanceAuthorization();
  const owner = capabilities.is_instance_owner && !provisional;
  const restorePoints = useRestorePointsSetting(owner);
  const contextRewrite = useContextRewriteSetting(owner);
  return (
    <SettingsPageShell
      activeTab="experimental"
      title={t('settings.sections.experimental')}
      subtitle={t('settings.experimental.subtitle')}
    >
      <div className="overflow-hidden rounded-lg border border-border bg-surface shadow-elevation-0">
        <Link
          to={SOURCE_FILTER_PATH}
          data-experiment="source-filter"
          className="flex min-h-16 items-center gap-3 px-4 py-3.5 hover:bg-surface-wash md:px-5"
        >
          <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
            <Filter className="size-4 text-mint-ink" />
          </span>
          <span className={clsx('flex min-w-0 flex-1 flex-col gap-1', status && 'md:grid md:grid-cols-[minmax(0,1fr)_auto] md:gap-x-3')}>
            <span className="flex flex-wrap items-center justify-between gap-2 md:contents">
              <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.sourceFilter.title')}</span>
              {status && (
                <span className="inline-flex shrink-0 whitespace-nowrap md:col-start-2 md:row-span-2 md:row-start-1 md:self-center">
                  <ExperimentalScopeBadge
                    enabled={status.enabled}
                    scope={status.scope}
                    selectedCount={status.selected_count}
                    eligibleCount={status.eligible_count}
                  />
                </span>
              )}
            </span>
            <span className="text-[12px] leading-relaxed text-muted md:col-start-1 md:row-start-2">{t('settings.experimental.sourceFilter.summary')}</span>
          </span>
          <ChevronRight className="size-4 shrink-0 text-muted" />
        </Link>
        {owner && <DesktopControlExperimentRow />}
        {owner && (
          <div
            data-experiment="restore-points"
            className="flex min-h-16 items-center gap-3 border-t border-border px-4 py-3.5 md:px-5"
          >
            <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
              <History className="size-4 text-mint-ink" />
            </span>
            <span className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.restorePoints.title')}</span>
              <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.restorePoints.description')}</span>
            </span>
            <ToggleSwitch
              enabled={restorePoints.enabled ?? false}
              disabled={restorePoints.enabled === null || restorePoints.saving}
              onClick={() => {
                if (restorePoints.enabled !== null) void restorePoints.setEnabled(!restorePoints.enabled).catch(() => undefined);
              }}
              label={t('settings.experimental.restorePoints.title')}
            />
          </div>
        )}
        {owner && (
          <div
            data-experiment="context-rewrite"
            className="flex min-h-16 items-center gap-3 border-t border-border px-4 py-3.5 md:px-5"
          >
            <span className="grid size-9 shrink-0 place-items-center rounded-lg border border-edge bg-field">
              <FilePenLine className="size-4 text-mint-ink" />
            </span>
            <span className="flex min-w-0 flex-1 flex-col gap-1">
              <span className="text-[14px] font-semibold text-foreground">{t('settings.experimental.contextRewrite.title')}</span>
              <span className="text-[12px] leading-relaxed text-muted">{t('settings.experimental.contextRewrite.description')}</span>
              {contextRewrite.enabled && (
                <Link
                  to="/settings/experimental/source-filter/context"
                  data-experiment-context-rewrite-link=""
                  className="mt-0.5 inline-flex w-fit items-center gap-1 text-[12px] font-medium text-cyan-ink hover:underline"
                >
                  <span>{t('settings.experimental.contextRewrite.sourceFilterEntryTitle')}</span>
                  <ChevronRight className="size-3.5" aria-hidden="true" />
                </Link>
              )}
            </span>
            <ToggleSwitch
              enabled={contextRewrite.enabled ?? false}
              disabled={contextRewrite.enabled === null || contextRewrite.saving}
              onClick={() => {
                if (contextRewrite.enabled !== null) void contextRewrite.setEnabled(!contextRewrite.enabled).catch(() => undefined);
              }}
              label={t('settings.experimental.contextRewrite.title')}
            />
          </div>
        )}
        {owner && <VoiceboxExperimentRow />}
      </div>
      {owner && restorePoints.errorKind && (
        <p role="alert" className="text-[12px] text-destructive">
          {t(
            restorePoints.errorKind === 'save'
              ? 'settings.experimental.restorePoints.saveFailed'
              : 'settings.experimental.restorePoints.loadFailed',
          )}
        </p>
      )}
      {owner && contextRewrite.errorKind && (
        <p role="alert" className="text-[12px] text-destructive">
          {t(
            contextRewrite.errorKind === 'save'
              ? 'settings.experimental.contextRewrite.saveFailed'
              : 'settings.experimental.contextRewrite.loadFailed',
          )}
        </p>
      )}
    </SettingsPageShell>
  );
};

// HookRow renders each script card in Settings › Experimental › Information cocoon › Advanced scripts
// (ui/design: settings/source-filter/desktop-blocks, settings/source-filter/phone-blocks).
export const HookRow: React.FC<{ file: string; hook: SourceFilterHook; onOpen: () => void }> = ({ file, hook, onOpen }) => {
  const { t, i18n } = useTranslation();
  const failed = hook.found && hook.last_failure !== null;
  const lastBlock = hook.found ? (hook.last_block ?? null) : null;
  const blockReason = lastBlock ? lastBlock.reason.replace(/\s+/g, ' ').trim() : '';
  const blockText = lastBlock
    ? (blockReason
      ? t('settings.experimental.sourceFilter.latestBlockWithReason', {
        time: formatDayTime(lastBlock.at, i18n.language),
        tool: lastBlock.tool,
        reason: blockReason,
      })
      : t('settings.experimental.sourceFilter.latestBlock', {
        time: formatDayTime(lastBlock.at, i18n.language),
        tool: lastBlock.tool,
      }))
    : null;
  return (
    <div
      data-hook={file}
      className={clsx('flex flex-col gap-1 border-b border-border px-5 py-3 last:border-b-0', failed && 'bg-destructive/[0.04]')}
    >
      <div className="flex items-center justify-between gap-3">
        <Button
          type="button"
          variant="link"
          className="h-auto min-w-0 justify-start p-0 font-mono text-[13px] font-medium"
          onClick={onOpen}
        >
          <span className="truncate">{file}</span>
        </Button>
        {failed ? (
          <Badge variant="destructive"><TriangleAlert className="size-3" />{t('settings.experimental.sourceFilter.lastFailed')}</Badge>
        ) : hook.found ? (
          <Badge variant="success"><Check className="size-3" />{t('common.found')}</Badge>
        ) : (
          <Badge variant="secondary">{t('common.notFound')}</Badge>
        )}
      </div>
      {failed && hook.last_failure && (
        // The reason is the runtime's own wording; the page stays short and keeps it for a hover.
        <span className="text-[11.5px] leading-relaxed text-muted" title={hook.last_failure.reason}>
          {t('settings.experimental.sourceFilter.failure', { time: formatDayTime(hook.last_failure.at, i18n.language) })}
        </span>
      )}
      {blockText && (
        <span className="line-clamp-3 min-w-0 break-words text-[11.5px] leading-relaxed text-muted" title={blockText}>
          {blockText}
        </span>
      )}
    </div>
  );
};

export const SourceFilterScriptsPanel: React.FC<{
  dir: string;
  hooks: SourceFilterStatus['hooks'];
  copied: boolean;
  onCopy: () => void;
  onOpenScript: (file: string) => void;
}> = ({ dir, hooks, copied, onCopy, onOpenScript }) => {
  const { t, i18n } = useTranslation();
  return (
    <SettingsPanel
      title={t('settings.experimental.sourceFilter.scripts')}
      description={(
        <>
          <span className="mb-1.5 block">{t('settings.experimental.sourceFilter.scriptsHint')}</span>
          <a
            href={sourceFilterGuideUrl(i18n.language)}
            target="_blank"
            rel="noreferrer"
            className="inline-flex items-center gap-1 font-medium text-cyan-ink hover:underline"
          >
            <BookOpen className="size-3.5" />
            {t('settings.experimental.sourceFilter.guide')}
          </a>
        </>
      )}
    >
      <div className="flex items-center justify-between gap-2 border-b border-border px-5 py-2.5">
        <span className="min-w-0 break-all font-mono text-[12px] text-foreground">{dir}</span>
        <Button
          variant="ghost"
          size="icon"
          aria-label={t('settings.experimental.sourceFilter.copyFolder')}
          className="size-8 shrink-0 text-muted"
          onClick={onCopy}
        >
          {copied ? <Check className="size-3.5 text-mint-ink" /> : <Copy className="size-3.5" />}
        </Button>
      </div>
      {SOURCE_FILTER_HOOKS.map((name) => (
        <HookRow key={name} file={`${name}.py`} hook={hooks[name]} onOpen={() => onOpenScript(`${name}.py`)} />
      ))}
    </SettingsPanel>
  );
};

const SourceFilterModeSwitch: React.FC<{
  mode: SourceFilterMode;
  disabled: boolean;
  onChange: (next: SourceFilterMode) => void;
}> = ({ mode, disabled, onChange }) => {
  const { t } = useTranslation();
  return (
    <SettingsPanel
      title={t('settings.experimental.sourceFilter.mode.title')}
      description={t('settings.experimental.sourceFilter.mode.hint')}
    >
      <div className="px-5 py-3.5">
        <div
          role="radiogroup"
          aria-label={t('settings.experimental.sourceFilter.mode.ariaLabel')}
          className="inline-grid w-full max-w-md grid-cols-2 rounded-xl border border-border bg-wash/60 p-1"
        >
          {(['simple', 'scripts'] as readonly SourceFilterMode[]).map((option) => {
            const active = mode === option;
            return (
              <button
                key={option}
                type="button"
                role="radio"
                aria-checked={active}
                disabled={disabled}
                data-source-filter-mode={option}
                onClick={() => {
                  if (!active) onChange(option);
                }}
                className={clsx(
                  'min-h-10 rounded-lg px-3 text-[13px] font-medium transition',
                  active
                    ? 'bg-surface text-foreground shadow-sm'
                    : 'text-muted hover:text-foreground',
                  disabled && 'cursor-not-allowed opacity-60',
                )}
              >
                {t(`settings.experimental.sourceFilter.mode.${option}`)}
              </button>
            );
          })}
        </div>
      </div>
    </SettingsPanel>
  );
};

export interface SettingsSourceFilterPageProps {
  /** Design-frame helper: open the model picker initially (always false in app routes). */
  defaultModelPickerOpen?: boolean;
  /** Design-frame helper: expand the fixed rules block initially (always false in app routes). */
  defaultRulesExpanded?: boolean;
}

export const SettingsSourceFilterPage: React.FC<SettingsSourceFilterPageProps> = ({
  defaultModelPickerOpen = false,
  defaultRulesExpanded = false,
}) => {
  const { t } = useTranslation();
  const { capabilities, provisional } = useInstanceAuthorization();
  const owner = capabilities.is_instance_owner && !provisional;
  const contextRewrite = useContextRewriteSetting(owner);
  const contextRewriteEnabled = contextRewrite.enabled === true;
  const {
    status,
    errorKind,
    saving,
    setEnabled,
    setMode,
    setSimple,
    setScope,
    setSessionIds,
    removeSessionId,
  } = useSourceFilter();
  const [copied, setCopied] = useState(false);
  const [openError, setOpenError] = useState<string | null>(null);
  const [simpleErrorCode, setSimpleErrorCode] = useState<string | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [pickerSaveError, setPickerSaveError] = useState<string | null>(null);
  const [pickerReloadNonce, setPickerReloadNonce] = useState(0);
  const [logSummary, setLogSummary] = useState<{ count: number; bytes: number; maxDays: number } | null>(null);
  const [logUnavailable, setLogUnavailable] = useState(false);
  const [headerOutOfView, setHeaderOutOfView] = useState(false);
  const headerSentinelRef = useRef<HTMLDivElement | null>(null);
  const isDesktop = useIsDesktop();
  const launchApp = useAppLaunch('deep-link');
  const openRequest = useRef(0);
  // Retire the previous panel's requests during commit, before its replacement can be clicked.
  // Passive cleanup can run after that click and otherwise discard the new request too.
  useLayoutEffect(() => () => { openRequest.current += 1; }, [status?.dir, status?.enabled]);

  const showSimple = Boolean(status?.enabled && status.mode === 'simple');
  const showScripts = Boolean(status?.enabled && status.mode === 'scripts');
  const useDesktopLayout = isDesktop && status !== null;
  const useDesktopSimpleLayout = useDesktopLayout && showSimple;

  // Keep the header log link + Save actions pinned when a long instruction scrolls the page header out of view.
  useEffect(() => {
    if (!useDesktopSimpleLayout || typeof IntersectionObserver === 'undefined') {
      return;
    }
    const sentinel = headerSentinelRef.current;
    if (!sentinel) return;
    const observer = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (!entry) return;
        setHeaderOutOfView(!entry.isIntersecting && entry.boundingClientRect.top < 0);
      },
      { threshold: 0 },
    );
    observer.observe(sentinel);
    return () => observer.disconnect();
  }, [useDesktopSimpleLayout]);

  // Load rewrite log count + size ONLY when simple mode is active on the settings page.
  useEffect(() => {
    if (!showSimple) return;
    const controller = new AbortController();
    void sourceFilterLogApi
      .list({ limit: 1, signal: controller.signal })
      .then((page) => {
        if (controller.signal.aborted) return;
        setLogSummary({ count: page.count, bytes: page.bytes, maxDays: page.max_days });
        setLogUnavailable(false);
      })
      .catch((cause) => {
        if (controller.signal.aborted) return;
        if (cause instanceof SourceFilterApiError && cause.status === 503) {
          setLogUnavailable(true);
        }
      });
    return () => controller.abort();
  }, [showSimple]);

  const openScript = async (file: string) => {
    if (!status?.enabled) return;
    const request = ++openRequest.current;
    const path = joinPath(status.dir, file);
    setOpenError(null);
    try {
      // Carry the save-conflict baseline, just like opening a file from the File Browser.
      let mtime: number | null = null;
      try {
        mtime = (await fileMeta(path)).mtime;
      } catch (cause) {
        // Missing scripts stay clickable, but opening one must not create an executable hook.
        // Let the existing Editor display its ordinary file-not-found state.
        if (!(cause instanceof FilesApiError) || cause.code !== 'not_found') throw cause;
      }
      if (request !== openRequest.current) return;
      await launchApp({ appId: 'editor', title: file, params: { path, filename: file, rootDir: status.dir, mtime } });
    } catch (cause) {
      if (request === openRequest.current) {
        setOpenError(fileBrowserErrorMessage(cause, t, t('apps.fileBrowser.errors.loadFailed')));
      }
    }
  };
  const copy = async () => {
    if (status && await copyTextToClipboard(status.dir)) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    }
  };

  const handleToggleEnabled = () => {
    if (!status) return;
    const nextEnabled = !status.enabled;
    // Enabling sends mode "simple" explicitly when not already set to scripts
    // (never relies solely on the backend's fresh-enable default).
    const explicitMode = nextEnabled && status.mode !== 'scripts' ? 'simple' : undefined;
    void setEnabled(nextEnabled, explicitMode).catch(() => undefined);
  };

  const handleSaveSimple = async (nextSimple: SourceFilterSimpleConfig): Promise<boolean> => {
    setSimpleErrorCode(null);
    try {
      await setSimple(nextSimple, { suppressPageError: true });
      return true;
    } catch (cause) {
      setSimpleErrorCode(cause instanceof SourceFilterApiError ? cause.code : 'save_failed');
      return false;
    }
  };

  const draftState = useSourceFilterSimpleDraft(status, saving, handleSaveSimple);

  const handleSavePicker = async (sessionIds: string[]) => {
    setPickerSaveError(null);
    try {
      await setSessionIds(sessionIds, { suppressPageError: true });
      setPickerOpen(false);
    } catch (cause) {
      if (cause instanceof SourceFilterApiError && cause.code === 'invalid_parameter') {
        setPickerSaveError(t('settings.experimental.sourceFilter.picker.selectionStale'));
        setPickerReloadNonce((nonce) => nonce + 1);
      } else {
        setPickerSaveError(t('settings.experimental.sourceFilter.picker.saveFailed'));
      }
    }
  };

  const masterAndScope = (
    <div className="space-y-4">
      <SettingsPanel
        variant="preference"
        title={t('settings.experimental.sourceFilter.use')}
        description={t('settings.experimental.sourceFilter.usageNote')}
        actions={(
          <ToggleSwitch
            enabled={status?.enabled ?? false}
            disabled={status === null || saving}
            onClick={handleToggleEnabled}
            label={t('settings.experimental.sourceFilter.title')}
          />
        )}
      >
        {status && !status.enabled && status.scope === 'selected' && status.selected_count > 0 && (
          <RememberedSelectionNote
            selectedCount={status.selected_count}
            eligibleCount={status.eligible_count}
          />
        )}
      </SettingsPanel>
      {errorKind && (
        <p role="alert" className="text-[12px] text-destructive">
          {t(errorKind === 'save' ? 'settings.experimental.sourceFilter.saveFailed' : 'settings.experimental.loadFailed')}
        </p>
      )}
      {openError && <p role="alert" className="text-[12px] text-destructive">{openError}</p>}

      {status?.enabled && (
        <SourceFilterScopePanel
          scope={status.scope}
          selectedSessions={status.selected_sessions}
          selectedCount={status.selected_count}
          eligibleCount={status.eligible_count}
          saving={saving}
          onScopeChange={(nextScope) => { void setScope(nextScope).catch(() => undefined); }}
          onOpenPicker={() => {
            setPickerSaveError(null);
            setPickerOpen(true);
          }}
          onRemoveSession={(sessionId) => { void removeSessionId(sessionId).catch(() => undefined); }}
        />
      )}

      {status?.enabled && (
        <SourceFilterModeSwitch
          mode={status.mode}
          disabled={saving}
          onChange={(nextMode) => {
            setSimpleErrorCode(null);
            void setMode(nextMode).catch(() => undefined);
          }}
        />
      )}
    </div>
  );

  const desktopHeaderActions = useDesktopSimpleLayout ? (
    <SourceFilterHeaderActions
      logSummary={logSummary}
      logUnavailable={logUnavailable}
      dirty={draftState.dirty}
      ready={draftState.ready}
      canSave={draftState.canSave}
      saving={saving}
      onSave={() => void draftState.handleSave()}
    />
  ) : undefined;

  return (
    <div className="flex flex-col gap-4">
      <Link
        to="/settings/experimental"
        className="inline-flex w-fit items-center gap-1.5 text-[12px] font-medium text-muted hover:text-foreground"
      >
        <ArrowLeft className="size-3.5" />
        {t('settings.sections.experimental')}
      </Link>
      <SettingsPageShell
        activeTab="experimental"
        title={t('settings.experimental.sourceFilter.title')}
        subtitle={t('settings.experimental.sourceFilter.summary')}
        actions={desktopHeaderActions}
      >
        {useDesktopLayout && status ? (
          <>
            {useDesktopSimpleLayout && (
              <div ref={headerSentinelRef} aria-hidden="true" className="-mt-4 h-px w-full" />
            )}
            <SourceFilterControlBand
              enabled={status.enabled}
              mode={status.mode}
              scope={status.scope}
              selectedSessions={status.selected_sessions}
              selectedCount={status.selected_count}
              eligibleCount={status.eligible_count}
              saving={saving}
              onToggleEnabled={handleToggleEnabled}
              onModeChange={(nextMode) => {
                setSimpleErrorCode(null);
                void setMode(nextMode).catch(() => undefined);
              }}
              onScopeChange={(nextScope) => { void setScope(nextScope).catch(() => undefined); }}
              onOpenPicker={() => {
                setPickerSaveError(null);
                setPickerOpen(true);
              }}
              onRemoveSession={(sessionId) => { void removeSessionId(sessionId).catch(() => undefined); }}
            />
            {errorKind && (
              <p role="alert" className="text-[12px] text-destructive">
                {t(errorKind === 'save' ? 'settings.experimental.sourceFilter.saveFailed' : 'settings.experimental.loadFailed')}
              </p>
            )}
            {openError && <p role="alert" className="text-[12px] text-destructive">{openError}</p>}
            {showSimple && (
              <SourceFilterSimpleDesktopSheet
                status={status}
                draftState={draftState}
                saving={saving}
                errorCode={simpleErrorCode}
                defaultModelPickerOpen={defaultModelPickerOpen}
              />
            )}
            {showScripts && (
              <SourceFilterDesktopScriptsCard
                dir={status.dir}
                copied={copied}
                onCopy={() => void copy()}
                renderHookRow={(name) => (
                  <HookRow
                    file={`${name}.py`}
                    hook={status.hooks[name]}
                    onOpen={() => void openScript(`${name}.py`)}
                  />
                )}
              />
            )}
            {useDesktopSimpleLayout && headerOutOfView && (
              <div className="sticky bottom-4 z-20 ml-auto w-fit rounded-xl border border-edge bg-surface/95 px-3 py-2 shadow-elevation-2 backdrop-blur-xl">
                {desktopHeaderActions}
              </div>
            )}
            {contextRewriteEnabled && (
              <Link
                to="/settings/experimental/source-filter/context"
                data-source-filter-context-link=""
                className="flex items-center justify-between gap-3 rounded-xl border border-edge bg-surface/75 px-4 py-3 text-[13px] transition hover:bg-surface-wash"
              >
                <span className="flex min-w-0 items-center gap-2.5">
                  <FilePenLine className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />
                  <span className="flex min-w-0 flex-col">
                    <span className="font-semibold text-foreground">
                      {t('settings.experimental.contextRewrite.sourceFilterEntryTitle')}
                    </span>
                    <span className="text-[12px] text-muted">
                      {t('settings.experimental.contextRewrite.sourceFilterEntryHint')}
                    </span>
                  </span>
                </span>
                <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />
              </Link>
            )}
          </>
        ) : (
          <>
            {masterAndScope}
            {showSimple && status && (
              <SourceFilterSimplePanel
                status={status}
                draftState={draftState}
                saving={saving}
                errorCode={simpleErrorCode}
                logSummary={logSummary}
                logUnavailable={logUnavailable}
                defaultModelPickerOpen={defaultModelPickerOpen}
                defaultRulesExpanded={defaultRulesExpanded}
              />
            )}
            {status?.enabled && status.mode === 'scripts' && (
              <SourceFilterScriptsPanel
                dir={status.dir}
                hooks={status.hooks}
                copied={copied}
                onCopy={() => void copy()}
                onOpenScript={(file) => void openScript(file)}
              />
            )}
            {contextRewriteEnabled && (
              <Link
                to="/settings/experimental/source-filter/context"
                data-source-filter-context-link=""
                className="flex items-center justify-between gap-3 rounded-xl border border-edge bg-surface px-4 py-3 text-[13px] transition hover:bg-surface-wash"
              >
                <span className="flex min-w-0 items-center gap-2.5">
                  <FilePenLine className="size-4 shrink-0 text-mint-ink" aria-hidden="true" />
                  <span className="flex min-w-0 flex-col">
                    <span className="font-semibold text-foreground">
                      {t('settings.experimental.contextRewrite.sourceFilterEntryTitle')}
                    </span>
                    <span className="text-[12px] text-muted">
                      {t('settings.experimental.contextRewrite.sourceFilterEntryHint')}
                    </span>
                  </span>
                </span>
                <ChevronRight className="size-4 shrink-0 text-muted" aria-hidden="true" />
              </Link>
            )}
          </>
        )}
      </SettingsPageShell>

      <SessionWhitelistPickerDialog
        open={pickerOpen}
        initialSelected={status?.selected_sessions ?? []}
        saving={saving}
        saveError={pickerSaveError}
        reloadNonce={pickerReloadNonce}
        onCancel={() => {
          setPickerSaveError(null);
          setPickerOpen(false);
        }}
        onSave={handleSavePicker}
      />
    </div>
  );
};
