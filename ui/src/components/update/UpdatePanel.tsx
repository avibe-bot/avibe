// The one update panel. The version popover (any Runtime, in a browser or in
// the desktop app) and the desktop app's account footer both render it, so a
// computer's update reads the same on every surface: the same rows, the same
// states, the same words. Containers turn their source into an
// `UpdatePanelModel` (`updatePanelModel.ts`); this view only draws it.
// ui/design: update/panel
//
// While the desktop app shows an instance on another computer, two things update
// separately, so the panel has a section for each (`UpdateSubjectsPanel`): the
// instance under its own name, then this computer's desktop app. No version is
// shown without saying whose it is. ui/design: update/instance-and-app
import { Fragment, useEffect, useRef, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { AlertCircle, ArrowUpCircle, Check, ChevronDown, Copy as CopyIcon, Download, ExternalLink, Info, RefreshCw, TriangleAlert, WifiOff, X } from 'lucide-react';
import { cn } from '@/lib/utils';
import { formatRelativeTime } from '@/lib/relativeTime';
import { Button } from '../ui/button';
import { badgeVariants } from '../ui/badge-variants';
import { ToggleSwitch } from '../settings/SettingsPrimitives';
import type { ProgramLayerTouch } from './types';
import { formatVersion, isLayerVersion, isPrereleaseVersion, OFFICIAL_STABLE_INSTALL_COMMANDS, releaseNotesUrl } from './versions';
import * as panelModels from './updatePanelModel';
import type { UpdatePanelModel, UpdatePanelStatus, UpdateSubject } from './updatePanelModel';

export type PanelModels = typeof panelModels;

/** The panel with its model built inside this chunk, so a surface's first screen carries neither. */
export function UpdatePanelFor({ build, ...props }: Omit<Parameters<typeof UpdatePanel>[0], 'model'> & {
  build: (models: PanelModels) => UpdatePanelModel;
}) {
  return <UpdatePanel model={build(panelModels)} {...props} />;
}

/** The same actions on every surface; each container sends them to that computer's updater. */
export type UpdatePanelActions = {
  /** Make the computer's updater check now. */
  check?: { run: () => void; disabled?: boolean };
  /** Install the offered version (from a browser: ask the host to install it). */
  update?: { run: () => void; disabled?: boolean };
  /** Restart the standalone Runtime when an installed update could not restart automatically. */
  restart?: { run: () => void; disabled?: boolean };
  /** The desktop app's own prompt: skip this version, or ignore a remote request. */
  skip?: { run: () => void; ignoreRequest?: boolean; disabled?: boolean };
  setPrereleases?: (enabled: boolean) => void;
  setAutoUpdate?: (enabled: boolean) => void;
  /** A change to either setting is on its way to the updater. */
  settingsBusy?: boolean;
  close?: () => void;
};

type Tone = 'info' | 'success' | 'warning' | 'danger' | 'neutral';

const TONE_CLASS: Record<Tone, string> = {
  info: 'border-cyan/30 bg-cyan/10 text-cyan-ink',
  success: 'border-mint/25 bg-mint/10 text-mint-ink',
  warning: 'border-gold/40 bg-gold/10 text-foreground',
  danger: 'border-destructive/30 bg-destructive/10 text-destructive-ink',
  neutral: 'border-edge bg-muted/30 text-muted shadow-elevation-0',
};

type Copy = { tone: Tone; title: string; detail?: string; spin?: boolean; offer?: boolean; plain?: boolean };

/** One of the two things a two-section panel updates, and the other one's name. */
type Named = { kind: 'instance' | 'app'; name: string; other: string };

const INSTALLING_SLOW_MS = 5 * 60_000;

function useSlowInstallNotice(enabled: boolean, startedAt?: string | null): boolean {
  const [slow, setSlow] = useState(false);
  const [prevKey, setPrevKey] = useState<string | null>(null);
  const activeKey = enabled ? (startedAt ?? 'local') : null;
  if (activeKey !== prevKey) {
    setPrevKey(activeKey);
    if (slow) setSlow(false);
  }
  useEffect(() => {
    if (!activeKey) return;
    const parsed = startedAt ? Date.parse(startedAt) : Number.NaN;
    // Clamp against a server clock running ahead of the browser clock.
    const remaining = Number.isFinite(parsed)
      ? Math.min(INSTALLING_SLOW_MS, Math.max(0, parsed + INSTALLING_SLOW_MS - Date.now()))
      : INSTALLING_SLOW_MS;
    const timer = window.setTimeout(() => setSlow(true), remaining);
    return () => window.clearTimeout(timer);
  }, [activeKey, startedAt]);
  return enabled && slow;
}

const TOUCH_KEY = {
  vault: 'update.layerTouch.vault',
  'sign-in': 'update.layerTouch.signIn',
  database: 'update.layerTouch.database',
} as const;

function formatTouchesList(
  touches: readonly ProgramLayerTouch[],
  t: (key: typeof TOUCH_KEY[ProgramLayerTouch]) => string,
  language: string,
): string {
  const items: string[] = [];
  for (const touch of touches) {
    if (!Object.prototype.hasOwnProperty.call(TOUCH_KEY, touch)) continue;
    const key = TOUCH_KEY[touch];
    if (key) items.push(t(key));
  }
  const [first, second] = items;
  if (first === undefined) return '';
  if (second === undefined) return first;
  if (language.toLowerCase().startsWith('zh')) {
    if (items.length === 2) return `${first}和${second}`;
    const last = items[items.length - 1] ?? '';
    return `${items.slice(0, -1).join('、')}和${last}`;
  }
  if (items.length === 2) return `${first} and ${second}`;
  const last = items[items.length - 1] ?? '';
  return `${items.slice(0, -1).join(', ')}, and ${last}`;
}

function useStatusCopy(
  status: UpdatePanelStatus | null,
  subject: UpdateSubject,
  named?: Named,
  installStartedAt?: string | null,
  suppressSlowNotice?: boolean,
): Copy | null {
  const { t, i18n } = useTranslation();
  // Show the slow-network line only for a standalone Runtime while it answers
  // (never for Desktop's own post-download installer or an unreachable host).
  const slowInstall = useSlowInstallNotice(
    status?.kind === 'installing' && subject === 'runtime' && !suppressSlowNotice,
    installStartedAt,
  );
  const host = subject === 'host-desktop';
  if (!status) return null;
  switch (status.kind) {
    case 'checking':
      return { tone: 'info', spin: true, title: t('update.status.checking') };
    case 'current':
      // Ahead of the latest stable release on a pre-release: not "up to date", and nothing to downgrade to.
      return { tone: 'success', title: t(status.awaitingStable ? 'dashboard.awaitingStableRelease' : 'update.status.current') };
    case 'available': {
      // Good news, not a warning: orange and red are for failures only.
      if (status.layer) {
        // Changing the database takes longer than a restart does.
        const detail = status.layer.touches.includes('database')
          ? t('update.status.layerAvailableDatabase', { count: status.layer.changes })
          : t('update.status.layerAvailableDetail', { count: status.layer.changes });
        const what = formatTouchesList(status.layer.touches, t, i18n.resolvedLanguage ?? i18n.language ?? 'en');
        return {
          tone: 'info',
          offer: true,
          title: t('update.status.available'),
          detail: what ? t('update.status.layerTouches', { detail, what }) : detail,
        };
      }
      return {
        tone: 'info',
        offer: true,
        title: t('update.status.available'),
        // Beside another subject, each says what installing does to it: the instance restarts, under its own
        // name; this computer's Avibe restarts, and the instance is left alone.
        detail: named?.kind === 'instance' ? t('update.status.availableInstanceDetail', { name: named.name })
          : named ? t('update.status.availableAppDetail', { name: named.other })
            : subject === 'runtime' ? undefined : t('update.status.availableDetail'),
      };
    }
    case 'auto-update-paused':
      // ui/design: update/panel/auto-update-paused
      return { tone: 'neutral', title: t('update.status.autoUpdatePaused'), plain: true };
    case 'not-checked':
      return { tone: 'neutral', title: t('update.status.notChecked') };
    case 'unknown':
      return { tone: 'neutral', title: t('dashboard.desktopManagedUpdate') };
    case 'disabled':
      return { tone: 'neutral', title: t('update.status.disabled'), detail: t('update.status.disabledDetail') };
    case 'check-failed':
      return status.reason === 'reconnecting'
        ? { tone: 'neutral', title: t('common.desktopShellReconnecting'), plain: true }
        : status.reason === 'unreachable'
          ? { tone: 'danger', title: t('update.failure.unreachable.title'), detail: t('update.failure.unreachable.detail') }
          : { tone: 'danger', title: t('update.status.checkFailed'), detail: t('update.status.checkFailedDetail') };
    case 'requesting':
      return { tone: 'info', spin: true, title: t('update.status.requesting') };
    case 'awaiting-host':
      return { tone: 'neutral', title: t('update.status.awaitingHost'), detail: t('update.status.awaitingHostDetail') };
    case 'downloading':
      return {
        tone: 'info',
        spin: true,
        title: status.progress === null
          ? t('update.status.downloading')
          : t('update.status.downloadingProgress', { progress: status.progress }),
      };
    case 'installing':
      return {
        tone: 'info',
        spin: true,
        title: t('update.status.installing'),
        detail: slowInstall ? t('update.status.installingSlow') : undefined,
      };
    case 'restarting':
      return { tone: 'info', spin: true, title: t(host ? 'update.status.restartingHost' : 'update.status.restarting') };
    case 'database-migrating':
      return { tone: 'neutral', spin: true, title: t('common.starting'), detail: t('common.databaseMigrating') };
    case 'restart-blocked':
      return { tone: 'warning', title: t('update.status.restartBlocked') };
    case 'self-update-blocked':
      // ui/design: update/panel/windows-pip-self-update
      return { tone: 'neutral', title: status.message, plain: true };
    case 'python-version-required': {
      // ui/design: update/panel/python-version-required
      const { current, minimum, installer } = status.requirement;
      const key = installer === 'posix'
        ? 'update.failure.pythonVersion.posix'
        : installer === 'powershell'
          ? 'update.failure.pythonVersion.powershell'
          : 'update.failure.pythonVersion.reasonOnly';
      return { tone: 'warning', title: t(key, { current, minimum }), plain: true };
    }
    case 'verifying':
      return { tone: 'info', spin: true, title: t('update.status.verifying') };
    case 'rolled-back':
      return {
        tone: 'warning',
        title: t('update.status.rolledBack', { version: formatVersion(status.version) }),
        plain: true,
      };
    case 'layer-failed':
      return {
        tone: 'warning',
        title: status.version
          ? t('update.status.layerFailed', { version: formatVersion(status.version) })
          : t('update.status.layerFailedNoVersion'),
        plain: true,
      };
    case 'withdrawn':
      return {
        tone: 'warning',
        title: status.version
          ? t('update.status.withdrawn', { version: formatVersion(status.version) })
          : t('update.status.withdrawnNoVersion'),
        plain: true,
      };
    case 'updated': {
      const formatted = status.version ? formatVersion(status.version) : null;
      return {
        tone: 'success',
        // Beside another subject, the result names what was updated.
        title: named
          ? formatted
            ? t('update.status.updatedNamedTo', { name: named.name, version: formatted })
            : t('update.status.updatedNamed', { name: named.name })
          : formatted ? t('update.status.updatedTo', { version: formatted }) : t('update.status.updated'),
        detail: status.restarting ? t('update.status.restarting') : undefined,
      };
    }
    case 'update-failed': {
      const reason = status.reason ?? 'failed';
      if (reason === 'reconnecting') {
        return { tone: 'neutral', title: t('common.desktopShellReconnecting'), plain: true };
      }
      return {
        tone: reason === 'busy' ? 'neutral' : 'danger',
        title: t(`update.failure.${reason}.title`),
        detail: t(`update.failure.${reason}.detail`),
      };
    }
  }
}

function Setting({ label, hint, enabled, onChange, busy }: {
  label: string;
  hint: string;
  enabled: boolean;
  /** Absent where this computer's updater cannot take the change: the switch shows its value, disabled. */
  onChange?: (enabled: boolean) => void;
  busy?: boolean;
}) {
  return (
    <div className="flex items-center justify-between gap-3">
      <div className="min-w-0">
        <div className="text-sm text-foreground">{label}</div>
        <div className="text-xs text-muted">{hint}</div>
      </div>
      <ToggleSwitch enabled={enabled} onClick={() => onChange?.(!enabled)} disabled={!onChange || busy} label={label} />
    </div>
  );
}

function Row({ label, wrap = false, children }: { label: string; wrap?: boolean; children: ReactNode }) {
  return (
    <div className={cn('flex justify-between gap-3 text-sm', wrap ? 'items-start' : 'items-center')}>
      <span className="shrink-0 text-muted">{label}</span>
      <span className={cn('flex min-w-0 items-center justify-end text-right', wrap ? 'flex-wrap gap-x-1.5 gap-y-1' : 'gap-1.5')}>
        {children}
      </span>
    </div>
  );
}

function Offered({ model }: { model: UpdatePanelModel }) {
  const { t } = useTranslation();
  const offered = model.latest;
  if (!offered) return null;
  const layerVersion = isLayerVersion(offered);
  const displayOffered = formatVersion(offered);
  const labelKey = model.latestIsStable
    ? 'update.row.latestStable'
    : model.latestIsBlocked
      ? 'update.row.latest'
      : 'update.row.offered';
  return (
    <Row label={t(labelKey)} wrap={layerVersion}>
      {isPrereleaseVersion(offered) && (
        <span className={badgeVariants({ variant: 'info' })}>{t('dashboard.prereleaseBadge')}</span>
      )}
      <a
        href={model.latestUrl ?? releaseNotesUrl(offered)}
        target="_blank"
        rel="noreferrer"
        className="inline-flex min-w-0 items-center gap-1 rounded-sm font-mono font-medium text-foreground hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        title={t('dashboard.releaseNotes')}
        aria-label={t('dashboard.releaseNotesFor', { version: displayOffered })}
      >
        <span className={layerVersion ? 'whitespace-nowrap' : 'break-all'}>{displayOffered}</span>
        <ExternalLink size={12} className="shrink-0 text-muted" aria-hidden="true" />
      </a>
    </Row>
  );
}

function CheckedAt({ model }: { model: UpdatePanelModel }) {
  const { t } = useTranslation();
  if (!model.checkedAt) return null;
  return (
    <Row label={t('update.row.checkedAt')}>
      <time dateTime={model.checkedAt} className="text-foreground">{formatRelativeTime(model.checkedAt, t)}</time>
    </Row>
  );
}

const ASCII_URL_SPLIT = /(https?:\/\/[A-Za-z0-9\-._~:/?#[\]@!$&'()*+,;=%]+)/g;
const TRAILING_URL_PUNCTUATION = /[.,;)]+$/;
const COPY_CONFIRMATION_MS = 1600;

async function copyTextInContainer(text: string, container: HTMLElement | null): Promise<boolean> {
  if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to the container-scoped legacy copy path so Radix Popover stays open.
    }
  }

  if (typeof document === 'undefined' || !(container instanceof HTMLElement) || !container.isConnected) {
    return false;
  }

  const textarea = document.createElement('textarea');
  textarea.value = text;
  textarea.setAttribute('readonly', '');
  textarea.tabIndex = -1;
  textarea.style.position = 'fixed';
  textarea.style.top = '0';
  textarea.style.left = '0';
  textarea.style.width = '1px';
  textarea.style.height = '1px';
  textarea.style.padding = '0';
  textarea.style.border = '0';
  textarea.style.opacity = '0';
  textarea.style.pointerEvents = 'none';
  textarea.style.userSelect = 'text';
  textarea.style.setProperty('-webkit-user-select', 'text');

  const activeElement = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const selection = document.getSelection();
  const rawRange = selection && selection.rangeCount > 0 ? selection.getRangeAt(0) : null;
  const originalRange = rawRange && typeof rawRange.cloneRange === 'function' ? rawRange.cloneRange() : rawRange;

  container.appendChild(textarea);

  try {
    textarea.focus({ preventScroll: true });
    textarea.select();
    textarea.setSelectionRange(0, textarea.value.length);
    return document.execCommand('copy');
  } catch {
    return false;
  } finally {
    if (activeElement && activeElement.isConnected && activeElement !== document.body && activeElement !== document.documentElement) {
      activeElement.focus({ preventScroll: true });
    }
    textarea.remove();

    if (selection) {
      selection.removeAllRanges();
      if (originalRange) {
        try {
          selection.addRange(originalRange);
        } catch {
          // Ignore if the original range is no longer valid in the document.
        }
      }
    }
  }
}

function InstallCommandBox({ command }: { command: string }) {
  const { t } = useTranslation();
  const [copyState, setCopyState] = useState<'idle' | 'copied' | 'failed'>('idle');
  const containerRef = useRef<HTMLDivElement>(null);
  const mountedRef = useRef(true);
  const timerRef = useRef<number | null>(null);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
    };
  }, []);

  const handleCopy = () => {
    void copyTextInContainer(command, containerRef.current).then((ok) => {
      if (!mountedRef.current) return;
      if (timerRef.current !== null) window.clearTimeout(timerRef.current);
      if (!ok) {
        setCopyState('failed');
        return;
      }
      setCopyState('copied');
      timerRef.current = window.setTimeout(() => {
        if (mountedRef.current) setCopyState('idle');
      }, COPY_CONFIRMATION_MS);
    });
  };

  return (
    <div ref={containerRef} className="space-y-1.5 rounded-md border border-edge bg-background px-2.5 py-2">
      <code className="block select-all break-all font-mono text-xs leading-5 text-foreground">
        {command}
      </code>
      <div className="flex items-center justify-end gap-2">
        {copyState === 'failed' && (
          <span className="min-w-0 flex-1 text-xs text-destructive-ink">{t('common.copyFailed')}</span>
        )}
        <Button
          type="button"
          variant="secondary"
          size="xs"
          className={cn(copyState === 'copied' && 'text-mint-ink')}
          onClick={handleCopy}
        >
          {copyState === 'copied' ? <Check aria-hidden="true" /> : <CopyIcon aria-hidden="true" />}
          {t(copyState === 'copied' ? 'common.copied' : 'common.copy')}
        </Button>
      </div>
    </div>
  );
}

function StatusNote({ status, copy }: { status: UpdatePanelStatus | null; copy: Copy | null }) {
  const { t } = useTranslation();
  const pythonInstaller = status?.kind === 'python-version-required' ? status.requirement.installer : null;
  const pythonCommand = pythonInstaller ? OFFICIAL_STABLE_INSTALL_COMMANDS[pythonInstaller] : null;
  const renderPlainText = (text: string): ReactNode => text.split(ASCII_URL_SPLIT).map((part, index) => {
    if (index % 2 === 0) return part;
    const trailingMatch = TRAILING_URL_PUNCTUATION.exec(part);
    const candidate = trailingMatch ? part.slice(0, -trailingMatch[0].length) : part;
    const trailing = trailingMatch ? trailingMatch[0] : '';
    let trusted = false;
    try {
      trusted = new URL(candidate).origin === 'https://avibe.bot';
    } catch {
      // Invalid URL stays plain text.
    }
    if (!trusted) return part;
    return (
      <Fragment key={`${index}-${candidate}`}>
        <a
          href={candidate}
          target="_blank"
          rel="noreferrer"
          className="inline-block max-w-full break-all font-medium text-foreground underline underline-offset-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {candidate}
        </a>
        {trailing}
      </Fragment>
    );
  });

  return (
    <>
      {copy && <div role={status?.kind === 'check-failed' || status?.kind === 'update-failed' || status?.kind === 'restart-blocked' || status?.kind === 'python-version-required' ? 'alert' : 'status'} className={cn('flex items-start gap-2 rounded-md border px-3 py-2 text-sm', TONE_CLASS[copy.tone], (status?.kind === 'auto-update-paused' || status?.kind === 'database-migrating') && '[[data-theme="light"]_&]:border-border [[data-theme="light"]_&]:bg-wash [[data-theme="light"]_&]:shadow-none [@media(prefers-color-scheme:light)]:[:root:not([data-theme="dark"])_&]:border-border [@media(prefers-color-scheme:light)]:[:root:not([data-theme="dark"])_&]:bg-wash [@media(prefers-color-scheme:light)]:[:root:not([data-theme="dark"])_&]:shadow-none')}>
        {copy.spin ? <RefreshCw size={16} className={cn('mt-0.5 shrink-0 animate-spin', status?.kind === 'database-migrating' && 'text-foreground')} />
          : copy.offer ? <ArrowUpCircle size={16} className="mt-0.5 shrink-0" />
          : copy.tone === 'success' ? <Check size={16} className="mt-0.5 shrink-0" />
            : copy.tone === 'warning' ? <TriangleAlert size={16} className="mt-0.5 shrink-0 text-gold-ink" />
              : copy.tone === 'neutral' ? <Info size={16} className="mt-0.5 shrink-0" />
                : <AlertCircle size={16} className="mt-0.5 shrink-0" />}
        <div className={cn('min-w-0', pythonCommand ? 'flex-1 space-y-2' : 'space-y-0.5')}>
          <p className={copy.plain ? 'select-text break-words font-normal leading-5 text-foreground' : cn('font-medium', status?.kind === 'database-migrating' && 'text-foreground')}>
            {copy.plain ? renderPlainText(copy.title) : copy.title}
          </p>
          {copy.detail && <p className={cn('text-xs', status?.kind === 'database-migrating' ? 'text-foreground/90' : 'opacity-90')}>{copy.detail}</p>}
          {pythonCommand && (
            <>
              <InstallCommandBox key={pythonCommand} command={pythonCommand} />
              {pythonInstaller === 'posix' && (
                <p className="text-xs leading-5 text-foreground">{t('update.failure.pythonVersion.posixRestartWarning')}</p>
              )}
              <p className="text-xs leading-5 text-muted">{t('update.failure.pythonVersion.venvHint')}</p>
            </>
          )}
        </div>
      </div>}
      {status?.kind === 'downloading' && status.progress !== null && (
        <div className="h-1 overflow-hidden rounded-full bg-muted/40" aria-hidden="true">
          <div className="h-full rounded-full bg-cyan transition-[width]" style={{ width: `${status.progress}%` }} />
        </div>
      )}
    </>
  );
}

function Settings({ model, actions }: { model: UpdatePanelModel; actions: UpdatePanelActions }) {
  const { t } = useTranslation();
  return (
    <>
      {model.prereleases && (
        <Setting
          label={t('update.setting.prereleases')}
          hint={t('update.setting.prereleasesHint')}
          enabled={model.prereleases.enabled}
          onChange={actions.setPrereleases}
          busy={actions.settingsBusy}
        />
      )}
      {model.autoUpdate && (
        <Setting
          label={t('update.setting.autoUpdate')}
          hint={t('update.setting.autoUpdateHint')}
          enabled={model.autoUpdate.enabled}
          onChange={actions.setAutoUpdate}
          busy={actions.settingsBusy}
        />
      )}
    </>
  );
}

function Header({ title, check, checking, checkLabel, close }: {
  title: string;
  check?: { run: () => void; disabled?: boolean };
  checking: boolean;
  checkLabel: string;
  close?: () => void;
}) {
  const { t } = useTranslation();
  return (
    <div className="flex items-center justify-between gap-2 border-b border-border px-4 py-3">
      {/* One title on every surface: the panel never describes itself differently by where it is opened. */}
      <p className="min-w-0 text-sm font-medium text-foreground">{title}</p>
      <div className="flex shrink-0 items-center gap-1">
        {check && (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 text-muted hover:text-foreground"
            onClick={check.run}
            disabled={check.disabled || checking}
            aria-label={checkLabel}
            title={checkLabel}
          >
            <RefreshCw size={14} className={checking ? 'animate-spin' : ''} />
          </Button>
        )}
        {close && (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 text-muted hover:text-foreground"
            onClick={close}
            aria-label={t('common.close')}
          >
            <X size={14} />
          </Button>
        )}
      </div>
    </div>
  );
}

/** Something to install, or a failure whose words end in "press Update": the button carries that word. */
function leadsWithUpdate(status: UpdatePanelStatus | null): boolean {
  return status?.kind === 'available' || status?.kind === 'auto-update-paused'
    || (status?.kind === 'update-failed'
      && (status.reason === 'disk-full' || status.reason === 'disk-space' || status.reason === 'process-limit'));
}

function effectiveStatus(model: UpdatePanelModel | null): UpdatePanelStatus | null {
  const status = model?.status ?? null;
  if (status?.kind === 'auto-update-paused' && model?.autoUpdate?.enabled === false) {
    return { kind: 'available', version: status.version };
  }
  return status;
}

export function UpdatePanel({ model, actions, extra, title }: {
  model: UpdatePanelModel;
  actions: UpdatePanelActions;
  /** Rows only one kind of Runtime has: a source revision, the auto-update switch. */
  extra?: ReactNode;
  title?: string;
}) {
  const { t } = useTranslation();
  const { subject } = model;
  const status = effectiveStatus(model);
  const copy = useStatusCopy(status, subject, undefined, model.installStartedAt, model.suppressSlowInstallNotice);
  // A desktop app too old to take these from here gets one line; its container offers only what it accepts.
  const legacy = Boolean(model.legacyHost);
  // A source build has no release to check; the button reads its build again.
  const checkLabel = t(status ? 'update.action.check' : 'update.action.refreshBuild');
  const checking = status?.kind === 'checking';

  // One lead action per state: restart after a blocked restart, install what is offered, or check again after a failure.
  const lead = status?.kind === 'restart-blocked'
    ? actions.restart
      ? { label: t('common.restart'), run: actions.restart.run, disabled: actions.restart.disabled, icon: <RefreshCw /> }
      : null
    : leadsWithUpdate(status) && actions.update
      ? { label: t('update.action.update'), run: actions.update.run, disabled: actions.update.disabled, icon: <Download /> }
    : status?.kind === 'update-failed' && status.retry && actions.update
      ? { label: t('update.action.retry'), run: actions.update.run, disabled: actions.update.disabled, icon: <RefreshCw /> }
      // Without an install action (the desktop app dropped the failed offer), trying again starts with a check.
      : (status?.kind === 'check-failed' || status?.kind === 'not-checked'
        || (status?.kind === 'update-failed' && !status.automatic && !actions.update)) && actions.check
        ? {
          label: status?.kind !== 'not-checked' ? t('update.action.retry') : checkLabel,
          run: actions.check.run,
          disabled: actions.check.disabled,
          icon: <RefreshCw />,
        }
        : null;

  return (
    <div data-update-panel data-update-status={status?.kind ?? 'none'} className="text-popover-foreground">
      <Header title={title ?? t('dashboard.versionAndUpdate')} check={actions.check} checking={checking} checkLabel={checkLabel} close={actions.close} />

      <div className="space-y-3 p-4">
        {model.current && (
          // A source build has no release, only the package version its revision was built as.
          <Row label={t(status ? 'update.row.current' : 'update.row.package')}>
            <span className="break-all font-mono font-medium text-foreground">{formatVersion(model.current)}</span>
          </Row>
        )}
        <Offered model={model} />
        <CheckedAt model={model} />

        {model.rolledBackFrom && status?.kind !== 'rolled-back' && (
          <StatusNote
            status={{ kind: 'rolled-back', version: model.rolledBackFrom }}
            copy={{ tone: 'warning', title: t('update.status.rolledBack', { version: formatVersion(model.rolledBackFrom) }), plain: true }}
          />
        )}
        <StatusNote status={status} copy={copy} />

        {legacy && (
          <p className="rounded-md border border-edge px-3 py-2 text-xs leading-5 text-muted shadow-elevation-0">
            {t('update.legacyHost')}
          </p>
        )}
        {(model.prereleases || model.autoUpdate) && (
          <div className="space-y-3 border-t border-border pt-3">
            <Settings model={model} actions={actions} />
          </div>
        )}
        {extra}
      </div>

      {(lead || actions.skip) && (
        <div className="flex items-center justify-end gap-2 border-t border-border px-4 py-3">
          {actions.skip && (
            <Button variant="ghost" size="xs" onClick={actions.skip.run} disabled={actions.skip.disabled}>
              {t(actions.skip.ignoreRequest ? 'dashboard.desktopRemoteUpdateIgnore' : 'dashboard.skipUpdate')}
            </Button>
          )}
          {lead && (
            <Button variant="brand" size="xs" onClick={lead.run} disabled={lead.disabled}>
              {lead.icon}
              {lead.label}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

/** One of the two subjects of `UpdateSubjectsPanel`. */
export type UpdateSubjectSection = {
  /** What its updater says, through the shared mapping; none while the instance cannot be read. */
  model: UpdatePanelModel | null;
  /** Why there is none: the instance does not answer (the default), or it no longer accepts the app's sign-in. */
  unavailable?: 'unreachable' | 'unauthorized';
  /** Install, the two switches, and a check of this subject alone, each as far as its updater takes it now: a
   *  failed or missing check, or a failed install with no offer left, is tried again through that check. The
   *  header's one check, which asks both, and the close are the panel's. */
  actions: Pick<UpdatePanelActions, 'check' | 'update' | 'restart' | 'setPrereleases' | 'setAutoUpdate' | 'settingsBusy'>;
  /** Shown under the state: a request that could not be sent, a hint for a member who cannot install. */
  extra?: ReactNode;
};

function SubjectSection({ named, section, first }: { named: Named; section: UpdateSubjectSection; first: boolean }) {
  const { t } = useTranslation();
  // Its last check and its switches open from its name; closed, the panel is the two states and their buttons.
  const [open, setOpen] = useState(false);
  const { model, actions } = section;
  const check = actions.check;
  const status = effectiveStatus(model);
  const copy = useStatusCopy(status, model?.subject ?? 'runtime', named, model?.installStartedAt, model?.suppressSlowInstallNotice);
  // Two buttons in one panel each say what they update.
  const updateLabel = named.kind === 'instance' ? t('update.action.updateNamed', { name: named.name }) : t('update.action.updateApp');
  const lead = status?.kind === 'restart-blocked'
    ? actions.restart
      ? { label: t('common.restart'), run: actions.restart.run, disabled: actions.restart.disabled, icon: <RefreshCw /> }
      : null
    : leadsWithUpdate(status) && actions.update
      ? { label: updateLabel, run: actions.update.run, disabled: actions.update.disabled, icon: <Download /> }
    : status?.kind === 'update-failed' && status.retry && actions.update
      ? { label: t('update.action.retry'), run: actions.update.run, disabled: actions.update.disabled, icon: <RefreshCw /> }
      // Without an install action (the desktop app dropped the failed offer), trying again starts with a check,
      // as in the single panel.
      : (status?.kind === 'check-failed' || status?.kind === 'not-checked'
        || (status?.kind === 'update-failed' && !status.automatic && !actions.update)) && check
        ? {
          label: t(status.kind === 'not-checked' ? 'update.action.check' : 'update.action.retry'),
          run: check.run,
          disabled: check.disabled,
          icon: <RefreshCw />,
        }
        : null;
  const details = Boolean(model && (model.checkedAt || model.prereleases || model.autoUpdate));
  return (
    <section
      data-update-subject={named.kind}
      data-update-status={status?.kind ?? 'none'}
      // The single panel keeps 16 px under its body and 12 px under its button; a section ends in one or the other.
      className={cn('space-y-3 px-4 pt-4', lead && !(open && details) ? 'pb-3' : 'pb-4', !first && 'border-t border-border')}
    >
      {/* The subject's name where the single panel says "Current version": every version has its owner beside it. */}
      <div className="flex items-center justify-between gap-3 text-sm">
        <button
          type="button"
          aria-expanded={details ? open : undefined}
          disabled={!details}
          onClick={() => setOpen((value) => !value)}
          title={named.name}
          className="flex min-w-0 items-center gap-1 rounded-sm font-medium text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          <span className="truncate">{named.name}</span>
          {details && <ChevronDown size={14} aria-hidden="true" className={cn('shrink-0 text-muted transition-transform', open && 'rotate-180')} />}
        </button>
        {model?.current && <span className="shrink-0 font-mono font-medium text-foreground">{model.current}</span>}
      </div>
      {model && <Offered model={model} />}

      {/* An instance that cannot be reached shows the bottom row's own words for it, and nothing it cannot know;
          one that no longer accepts the app's sign-in says that, not "disconnected". */}
      {!model && (
        <div role="status" className={cn('flex items-start gap-2 rounded-md border px-3 py-2 text-sm', TONE_CLASS.neutral)}>
          {section.unavailable === 'unauthorized' ? <Info size={16} className="mt-0.5 shrink-0" /> : <WifiOff size={16} className="mt-0.5 shrink-0" />}
          <p className="min-w-0 font-medium">
            {section.unavailable === 'unauthorized' ? t('update.status.instanceUnauthorized', { name: named.name }) : t('desktopClient.disconnected')}
          </p>
        </div>
      )}
      {model?.rolledBackFrom && status?.kind !== 'rolled-back' && (
        <StatusNote
          status={{ kind: 'rolled-back', version: model.rolledBackFrom }}
          copy={{ tone: 'warning', title: t('update.status.rolledBack', { version: model.rolledBackFrom }), plain: true }}
        />
      )}
      <StatusNote status={status} copy={copy} />
      {model?.legacyHost && (
        <p className="rounded-md border border-edge px-3 py-2 text-xs leading-5 text-muted shadow-elevation-0">
          {t('update.legacyHost')}
        </p>
      )}
      {section.extra}

      {/* The button sits under the state it acts on, inside its own subject's section. */}
      {lead && (
        <div className="flex items-center justify-end gap-2">
          <Button variant="brand" size="xs" className="max-w-full min-w-0" onClick={lead.run} disabled={lead.disabled} title={lead.label}>
            {lead.icon}
            <span className="truncate">{lead.label}</span>
          </Button>
        </div>
      )}
      {open && model && details && (
        <div className="space-y-3 border-t border-border pt-3">
          <CheckedAt model={model} />
          <Settings model={model} actions={actions} />
        </div>
      )}
    </section>
  );
}

/** The panel while the desktop app shows an instance on another computer: that instance first, under its own
 *  name, then this computer's desktop app. One check asks both updaters. ui/design: update/instance-and-app */
export function UpdateSubjectsPanel({ instanceName, instance, app, check, close }: {
  instanceName: string;
  instance: UpdateSubjectSection;
  app: UpdateSubjectSection;
  check?: { run: () => void; disabled?: boolean };
  close?: () => void;
}) {
  const { t } = useTranslation();
  const checking = instance.model?.status?.kind === 'checking' || app.model?.status?.kind === 'checking';
  return (
    <div data-update-panel data-update-subjects className="text-popover-foreground">
      <Header title={t('dashboard.versionAndUpdate')} check={check} checking={checking} checkLabel={t('update.action.check')} close={close} />
      <SubjectSection named={{ kind: 'instance', name: instanceName, other: t('update.subject.app') }} section={instance} first />
      <SubjectSection named={{ kind: 'app', name: t('update.subject.app'), other: instanceName }} section={app} first={false} />
    </div>
  );
}
