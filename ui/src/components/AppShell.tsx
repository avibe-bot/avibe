import { DesktopCompose } from '../desktop/DesktopCompose';
import { NativeAppLaunchFallback } from './apps/NativeAppLaunchFallback';
import { DesktopClientPresentation } from '../desktop/useDesktopClient';
import { hasDesktopClient } from '../desktop/bridge';
import { DesktopDragRegion } from './DesktopDragRegion';
import { DesktopWindowChrome } from './DesktopWindowChrome';
import { canBringDesktopAppForward, desktopDragRegion, isDesktopShell, isNativeAppWindow } from '../lib/desktopShell';
import React, { Suspense, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { Link, Navigate, Outlet, useLocation, useNavigate } from 'react-router-dom';
import { AlertTriangle, FolderTree, Grid2x2, Inbox, KeyRound, LayoutGrid, LoaderCircle, RotateCcw, RotateCw, Settings } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import clsx from 'clsx';

import { APP_TAB_PARAM, isStandaloneAppRoutePath, isStandaloneAppTab } from '../apps/appLaunch';
import { dockIndexFromShortcut } from '../apps/dockShortcuts';
import { APP_REGISTRY, type AppId } from '../apps/registry';
import { useAppLaunch } from '../apps/useAppLaunch';
import { isAppAllowedForCapabilities } from '../apps/useVisibleBuiltinApps';
import { ShellSidebarContext } from '../context/ShellSidebarContext';
import { NewSessionSheetContext, type OpenNewSessionSheet } from '../context/NewSessionSheetContext';
import { StandaloneAppTabContext } from '../context/StandaloneAppTabContext';
import { useApi, type MacOSLoginSessionStatus, type RuntimeManager } from '../context/ApiContext';
import { WorkbenchInboxActionsContext } from '../context/WorkbenchInboxContext';
import { useStatus } from '../context/StatusContext';
import { PendingVaultRequestsProvider } from '../context/PendingVaultRequestsProvider';
import { PendingDeviceRequestsProvider } from '../context/PendingDeviceRequestsProvider';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { useOptionalDock } from '../context/DockContext';
import { dockIdToSession } from '../context/dockDoc';
import { useHasOpenWindows } from '../context/WindowManagerContext';
import { RunningStatus, SidebarStatusNotice, SidebarStatusRow } from './SidebarStatusRow';
import { ServiceStartButton } from './ServiceStartButton';
import { formatStartupRefusalMessage } from '../lib/startupRefusal';
import { deriveReadinessFromStatus, resolveServiceDisplayState } from '../lib/useServiceReadiness';
import { lazyPage } from '../lib/lazyPage';
import { withCopy } from '../i18n/surfaceCopy';
import { useBots } from '../context/BotsContext';
import { closeVoiceConsent, useVoiceConsentAsking } from '../lib/voiceConsent';
import { LazyDialog } from './ui/lazy-dialog';
import { Button } from './ui/button';
import { ErrorBoundary } from './ui/error-boundary';
import { isChunkLoadError } from '../lib/chunkLoadError';
import { reportNativePageReloadReason } from '../lib/native';
import { WindowManagerProvider } from '../context/WindowManagerProvider';
import { DockProvider } from '../context/DockProvider';
import { ShowPageDragProvider } from '../context/ShowPageDragProvider';
import { inTextEntrySurface } from './apps/windowChords';
import { RouteSurfaceActivityBoundary } from './RouteSurfaceActivityBoundary';
import { MobileBrandHeader, type ShellNavItem } from './MobileChrome';
import { WorkbenchMobileTabBar } from './WorkbenchMobileTabBar';
import { useViewportHeightVar } from '../lib/useViewportHeightVar';
import {
  APP_SHELL_SCROLL_ID,
  appShellScrollElement,
  forgetMobileProjectsListUnlessPreserved,
  holdMobileProjectsListForChatReturn,
  isProjectsRoutePath,
  isWorkbenchTabPath,
  readAppShellScrollTop,
  readMobileProjectsListSnapshot,
} from '../lib/mobileProjectsListMemory';
import { useTopicListEnabled } from '../lib/topicList/useTopicListEnabled';
import { isDesktopViewport, useIsDesktop } from '../lib/useIsDesktop';
import { useLatestRef } from '../lib/useLatestRef';
import { useNativeOuterScrollLock } from '../lib/useNativeOuterScrollLock';
import { useNativeAccountActionRegistration } from '../lib/useNativeAccountActionRegistration';
import { useNativeKeyboardOpen } from '../lib/nativeKeyboard';
import { hasNativeCapability } from '../lib/native';
import { onPageReactivated } from '../lib/pageActivity';
import { adoptPersistedLanguage } from '../lib/useLanguageSelection';
import { isInstanceOwnerOnlyPath, isOwnerOnlyPath } from '../lib/adminNavigation';
import { firstAbilityPath, isAbilityPath, isAbilityRouteDenied } from '../lib/abilityEntries';
import { useSettingsResumePath } from '../lib/settingsSectionMemory';
import {
  closeSettingsOverlay,
  isChromelessShellPath,
  isSettingsEntryPath,
  SettingsFocusHandoffContext,
  useSettingsOverlayOrigin,
} from '../lib/settingsOverlay';
import { isStandaloneSettingsMenu, useSettingsMenuPlacement } from '../lib/settingsMenuPlacement';
import { SettingsOverlayNavigationBoundary } from './settings/SettingsOverlayNavigationBoundary';
import { DesktopShowChatCommand } from './DesktopShowChatCommand';
import { DesktopSettingsCommand } from './DesktopSettingsCommand';
import {
  LazyAppsLauncher,
  LazyDesktopAccountRow,
  LazyMobileDockDrawer,
  LazySidebarResizer,
  LazySystemScheduleForwarder,
  LazyVaultHandoffReturn,
  LazyVersionBadge,
  LazyWorkbenchSidebar,
  prefetchRoutePages,
} from '../routePages';
import { NewTopicPicker, type NewTopicPickerHandle } from './workbench/topics/NewTopicPicker';
import { WebPushReconciler } from './workbench/WebPushReconciler';
import { NativeDeviceReporter } from './workbench/NativeDeviceReporter';
import { appLanguageFor } from '../i18n/options';
import { useDeviceChannelRestartHint } from '../lib/useDeviceChannelVersion';
import { useSystemCredentialsHealth } from '../lib/useSystemCredentialsHealth';
import type { ReachUnlockFailure } from './devices/types';

const MACOS_SESSION_NOTICE_REFRESH_MS = 30_000;
const MACOS_SESSION_NOTICE_HEIGHT_VAR = '--macos-stale-login-session-notice-h';

const isDevicesSettingsPath = (pathname: string) =>
  pathname === '/settings/remote-access'
  || pathname.startsWith('/settings/remote-access/')
  || pathname === '/settings/devices'
  || pathname.startsWith('/settings/devices/');

const BANNER_UNLOCK_FAILURES = new Set<ReachUnlockFailure>([
  'not_completed',
  'timed_out',
  'avault_missing',
  'avault_upgrade_required',
  'failed',
]);

function normalizeBannerFailure(reason: string | null | undefined): ReachUnlockFailure {
  return reason && BANNER_UNLOCK_FAILURES.has(reason as ReachUnlockFailure)
    ? (reason as ReachUnlockFailure)
    : 'failed';
}

// ui/design: remote-access/avault-recovery/banner, banner-unlocking, banner-phone.
export const RemoteAccessPausedNotice: React.FC<{
  unlocking?: boolean;
  failure?: ReachUnlockFailure;
  overlay?: boolean;
  titlebarInset?: boolean;
  noticeRef?: React.Ref<HTMLDivElement>;
  onUnlock?: () => void;
}> = ({ unlocking = false, failure, overlay = false, titlebarInset = false, noticeRef, onUnlock }) => {
  const { t } = useTranslation();
  const body = unlocking
    ? t('devices.reach.held.bannerUnlockingBody')
    : failure
      ? t(`devices.reach.held.failureReason.${failure}`)
      : t('devices.reach.held.bannerBody');
  return (
    <div
      ref={noticeRef}
      role="alert"
      className={clsx(
        'flex shrink-0 flex-col gap-3 rounded-xl border border-gold/40 bg-gold/10 px-4 py-3 text-[13px] leading-snug text-foreground md:flex-row md:items-center md:gap-4',
        overlay
          ? 'fixed inset-x-0 top-0 z-50 m-0 rounded-none border-x-0 border-t-0 px-4 pb-3 pt-[calc(0.75rem+env(safe-area-inset-top))] md:hidden'
          : clsx(
            'mx-4 mb-4 mt-3 md:mx-10',
            titlebarInset ? 'md:mt-[calc(var(--shell-titlebar-inset)+0.75rem)]' : 'md:mt-4',
          ),
      )}
    >
      <div className="flex min-w-0 flex-1 items-start gap-3">
        <KeyRound className="mt-0.5 size-4 shrink-0 text-gold-ink" />
        <div className="min-w-0 flex-1">
          <div className="font-semibold">
            {t(!unlocking && failure ? 'devices.reach.held.failedLead' : 'devices.reach.held.bannerTitle')}
          </div>
          <p className="mt-0.5 text-pretty text-[12px] leading-relaxed text-muted">{body}</p>
        </div>
      </div>
      <Button
        type="button"
        size="sm"
        disabled={unlocking}
        onClick={onUnlock}
        className="shrink-0 self-start max-md:ml-7 md:self-auto"
      >
        {unlocking ? <LoaderCircle className="motion-safe:animate-spin" /> : <KeyRound />}
        {t(!unlocking && failure ? 'devices.reach.held.tryAgain' : 'devices.reach.held.unlockAction')}
      </Button>
    </div>
  );
};

// `overlay`: a full-screen page on a phone lies under the notice. `above`: a page as tall as the
// window stands below it. Both pages give up what the notice takes (`MACOS_SESSION_NOTICE_HEIGHT_VAR`).
// `toolbar`: the Desktop app's fixed chat toolbar covers the top of the page; the notice stands below it.
const MacOSLoginSessionNotice: React.FC<{
  overlay?: boolean;
  above?: boolean;
  toolbar?: boolean;
  hideRemotePausedBanner?: boolean;
  titlebarInset?: boolean;
}> = ({
  overlay = false,
  above = false,
  toolbar = false,
  hideRemotePausedBanner = false,
  titlebarInset = false,
}) => {
  const { t, i18n } = useTranslation();
  const api = useApi();
  const { remote } = useInstanceAuthorization();
  const [state, setState] = useState<MacOSLoginSessionStatus['state'] | null>(null);
  const [runtimeManager, setRuntimeManager] = useState<RuntimeManager | undefined>(undefined);
  // Localhost-only: a browser elsewhere that can open the Workbench is proof
  // that remote access works, so it never reads or shows a remote-paused notice.
  const {
    health: credentialHealth,
    approvalRunning,
    approvalFailure,
    approveMacPermission,
  } = useSystemCredentialsHealth({ enabled: !remote });

  const readLoginSession = useCallback(() => {
    if (document.visibilityState !== 'visible') return;
    void api.getMacOSLoginSessionStatus().then((result) => {
      setState(result.state);
      setRuntimeManager(result.runtime_manager);
    }).catch(() => {
      // A diagnostic notice must not make the Workbench unavailable.
    });
  }, [api]);

  useEffect(() => {
    readLoginSession();
    const interval = window.setInterval(readLoginSession, MACOS_SESSION_NOTICE_REFRESH_MS);
    const stopReactivation = onPageReactivated(readLoginSession);
    return () => {
      window.clearInterval(interval);
      stopReactivation();
    };
  }, [readLoginSession]);

  // If an unlock attempt discovers the service is in a stale/headless session, refresh the
  // login-session notice immediately so it takes over cleanly.
  useEffect(() => {
    if (approvalFailure?.reason === 'no_gui_session' || approvalFailure?.reason === 'stale_login_session') {
      readLoginSession();
    }
  }, [approvalFailure?.reason, readLoginSession]);

  // Inside the iPhone App, the device-link probe lights this after its three back-offs; in a
  // computer browser tab or Desktop app, the page's existing `/api/version` read lights it directly.
  const restartHint = useDeviceChannelRestartHint();
  // An ended session breaks everything the service starts; outside the desktop session only the
  // Keychain is out of reach, so that one is a warning. The restart sentence is a warning too.
  // Any other state shows nothing.
  const stale = state === 'stale_login_session';
  const outside = state === 'outside_gui_session';
  const desktopManaged = runtimeManager === 'desktop' || (runtimeManager === undefined && credentialHealth?.desktop_managed === true);
  const sessionBaseMessage = stale
    ? t(desktopManaged ? 'errors.stale_login_session_desktop' : 'errors.stale_login_session')
    : outside
      ? t(desktopManaged ? 'errors.outside_gui_session_desktop' : 'errors.outside_gui_session')
      : null;
  const appendRemotePaused = (stale || outside) && credentialHealth?.remote_access === 'outside_gui_session';
  const sessionMessage = sessionBaseMessage
    ? appendRemotePaused
      ? t('errors.with_remote_access_paused', { message: sessionBaseMessage })
      : sessionBaseMessage
    : null;
  // Unrelated restartHint must NOT suppress the remote-access paused banner; only stale/outside
  // session notices outrank it.
  const showRemotePausedBanner = !remote
    && !sessionMessage
    && credentialHealth?.remote_access === 'needs_mac_approval'
    && !hideRemotePausedBanner;
  const message = sessionMessage
    ?? (!showRemotePausedBanner && restartHint
      ? restartHint[appLanguageFor(i18n.resolvedLanguage ?? i18n.language)]
      : null);
  const bannerFailure = approvalFailure
    ? normalizeBannerFailure(approvalFailure.reason)
    : undefined;
  const noticeVisible = showRemotePausedBanner || Boolean(message);
  const noticeRef = useRef<HTMLDivElement>(null);

  useLayoutEffect(() => {
    const notice = noticeRef.current;
    const main = notice?.closest('main');
    if (!(overlay || above) || !noticeVisible || !notice || !main) return undefined;

    const updateHeight = () => {
      const box = notice.getBoundingClientRect();
      // In the flow, the page begins below the notice's gap; laid over a phone's page, right at its edge.
      const taken = above
        ? box.bottom - main.getBoundingClientRect().top + (Number.parseFloat(getComputedStyle(notice).marginBottom) || 0)
        : box.height;
      main.style.setProperty(MACOS_SESSION_NOTICE_HEIGHT_VAR, `${taken}px`);
    };
    updateHeight();
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(updateHeight);
    observer?.observe(notice);
    return () => {
      observer?.disconnect();
      main.style.removeProperty(MACOS_SESSION_NOTICE_HEIGHT_VAR);
    };
  }, [overlay, above, toolbar, noticeVisible, showRemotePausedBanner]);

  if (showRemotePausedBanner) {
    const banner = (
      <RemoteAccessPausedNotice
        noticeRef={noticeRef}
        overlay={overlay}
        titlebarInset={!toolbar && titlebarInset}
        unlocking={approvalRunning}
        failure={bannerFailure}
        onUnlock={() => void approveMacPermission()}
      />
    );
    // Keep the banner's top/bottom margins inside a BFC (`flow-root`) so they never collapse
    // through `<main>` on desktop pages without `toolbar` and push full-height chat layouts down.
    return overlay
      ? banner
      : <div className={clsx('flow-root shrink-0', toolbar && 'pt-[var(--desktop-chat-toolbar-h)]')}>{banner}</div>;
  }
  if (!message) return null;
  const line = (
    <div
      ref={noticeRef}
      role="alert"
      className={clsx(
        'shrink-0 mx-4 mb-4 flex items-start gap-3 rounded-xl border px-4 py-3 text-[13px] leading-snug md:mx-10',
        stale ? 'border-destructive/35 bg-destructive/8 text-destructive-ink' : 'border-gold/40 bg-gold/10 text-foreground',
        overlay && 'fixed inset-x-0 top-0 z-50 m-0 rounded-none border-x-0 border-t-0 px-4 pb-3 pt-[calc(0.75rem+env(safe-area-inset-top))] md:hidden',
      )}
    >
      <AlertTriangle className={clsx('mt-0.5 size-4 shrink-0', !stale && 'text-gold-ink')} />
      <span>{message}</span>
    </div>
  );
  return toolbar ? <div className="pt-[var(--desktop-chat-toolbar-h)]">{line}</div> : line;
};

type ConfigRecoveryProjection = {
  config_recovery?: {
    required?: boolean;
    warnings?: unknown[];
  };
};

const ConfigRecoveryNotice: React.FC<{ config: ConfigRecoveryProjection | null }> = ({ config }) => {
  const { t } = useTranslation();
  if (!config?.config_recovery?.required) return null;

  return (
    <div className="fixed inset-x-2 top-[calc(0.5rem+var(--shell-titlebar-inset)+env(safe-area-inset-top))] z-[70] mx-auto flex max-w-3xl items-start gap-3 rounded-lg border border-gold/45 bg-popover px-3 py-2.5 shadow-elevation-2" role="alert">
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
      <div className="min-w-0 flex-1">
        <p className="text-[13px] font-semibold text-foreground">{t('configRecovery.title')}</p>
        <p className="mt-0.5 break-words text-[12px] text-muted">
          {t('configRecovery.body')}
        </p>
      </div>
      <Link
        to="/settings/diagnostics"
        className="shrink-0 text-[12px] font-semibold text-gold-ink hover:underline"
      >
        {t('configRecovery.action')}
      </Link>
    </div>
  );
};

/** The real sidebar footer layout, shared with design consumers. `divided`: the desktop app's line between
 *  the tools and the bottom row, across the whole sidebar, from its left edge to its right one, through the
 *  sidebar's `px-4` (Max, 2026-11-22 13:00). It has twice the space above it that it has below, the room
 *  the 28 px bottom row's 32 px slot leaves around its buttons, so the text sits as far below the line as
 *  the Apps button sits above it. */
export function AppShellFooter({ tools, divided = false, children }: { tools: React.ReactNode; divided?: boolean; children: React.ReactNode }) {
  return <div data-sidebar-footer className="relative flex shrink-0 flex-col gap-2">
    <div className="flex h-[39px] items-stretch gap-2">{tools}</div>
    {divided && <div data-sidebar-footer-divider aria-hidden className="-mx-4 mt-2 border-t border-border" />}
    {children}
  </div>;
}

export type AppShellProps = {
  /** Replace the footer view while retaining the real Apps/Settings controls. */
  footer?: (slots: { tools: React.ReactNode; defaultView: React.ReactNode }) => React.ReactNode;
};

// The Bots add/edit dialog's code loads with the first request to open it; after that it stays
// mounted, so its close animation and the next opening behave as before.
const BotProfileDialogHost = lazyPage(() => withCopy('agents', () => import('./workbench/bots/BotProfileDialog')).then((module) => module.BotProfileDialogHost));

function BotProfileDialogSlot() {
  const { profileRequest, closeProfile } = useBots();
  const [requested, setRequested] = useState(false);
  if (profileRequest && !requested) setRequested(true);
  if (!requested) return null;
  return (
    <LazyDialog onFailed={() => { setRequested(false); closeProfile(); }}>
      <BotProfileDialogHost />
    </LazyDialog>
  );
}

// Isolates non-critical lazy desktop chrome widgets so a transient chunk failure
// resets the lazy loader and degrades locally instead of tearing down AppShell.
function OptionalChromeSlot({
  onReset,
  fallback = null,
  errorFallback = null,
  children,
}: {
  onReset: () => void;
  fallback?: React.ReactNode;
  errorFallback?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <ErrorBoundary
      variant="inline"
      onError={onReset}
      fallback={() => errorFallback}
    >
      <Suspense fallback={fallback}>{children}</Suspense>
    </ErrorBoundary>
  );
}

// Isolated leaf subscriber for 30s service status polls so updates never re-render
// the entire AppShell tree.
const SidebarStatusFooter: React.FC<{
  canReadInstance: boolean;
  canManageInstance: boolean;
}> = ({ canReadInstance, canManageInstance }) => {
  const { t } = useTranslation();
  const { status, readiness: contextReadiness } = useStatus();
  const readiness = contextReadiness ?? deriveReadinessFromStatus(status);
  const { isRunning, isMigrating, isStarting } = resolveServiceDisplayState(status, readiness);
  const startupRefusalNotice = !isMigrating ? formatStartupRefusalMessage(status, t) : null;
  return (
    <SidebarStatusRow
      status={<RunningStatus running={isRunning} starting={isStarting} />}
      version={canReadInstance ? (
        <OptionalChromeSlot onReset={LazyVersionBadge.reset}>
          <LazyVersionBadge openUpward />
        </OptionalChromeSlot>
      ) : null}
      notice={
        isMigrating ? (
          <SidebarStatusNotice tone="neutral" message={t('common.databaseMigrating')} />
        ) : startupRefusalNotice ? (
          <SidebarStatusNotice
            message={startupRefusalNotice}
            action={canManageInstance ? <ServiceStartButton /> : undefined}
          />
        ) : undefined
      }
    />
  );
};

// Closed-by-default shell overlays load on first open and stay mounted afterward so
// close animations and sibling-dialog handoffs (e.g. NewSessionSheet -> NewProjectDialog)
// behave identically without paying their parse/hook cost on the first screen.
const LazyNewSessionSheet = lazyPage(() => import('./workbench/NewSessionSheet').then((module) => module.NewSessionSheet));

function NewSessionSheetSlot({
  open,
  initialDraft,
  onClose,
  onOpen,
}: {
  open: boolean;
  initialDraft?: string;
  onClose: () => void;
  onOpen: () => void;
}) {
  const [requested, setRequested] = useState(false);
  if (open && !requested) setRequested(true);
  if (!requested) return null;
  return (
    <LazyDialog onFailed={() => { setRequested(false); onClose(); }}>
      <LazyNewSessionSheet open={open} initialDraft={initialDraft} onClose={onClose} onOpen={onOpen} />
    </LazyDialog>
  );
}

const LazySearchPalette = lazyPage(() => import('./workbench/search/SearchPalette').then((module) => module.SearchPalette));

function SearchPaletteSlot({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [requested, setRequested] = useState(false);
  if (open && !requested) setRequested(true);
  if (!requested) return null;
  return (
    <LazyDialog onFailed={() => { setRequested(false); onClose(); }}>
      <LazySearchPalette open={open} onClose={onClose} />
    </LazyDialog>
  );
}

function MobileDockDrawerSlot({ open, onClose }: { open: boolean; onClose: () => void }) {
  const [requested, setRequested] = useState(false);
  if (open && !requested) setRequested(true);
  if (!requested) return null;
  return (
    <LazyDialog onFailed={() => { LazyMobileDockDrawer.reset(); setRequested(false); onClose(); }}>
      <LazyMobileDockDrawer open={open} onClose={onClose} />
    </LazyDialog>
  );
}

const LazyWindowLayer = lazyPage(() => import('./apps/WindowLayer').then((module) => module.WindowLayer));

function EmptyWindowLayerShortcuts() {
  const { t } = useTranslation();
  const dock = useOptionalDock();
  const launchApp = useAppLaunch('dock-shortcut');
  const dockRef = useLatestRef(dock);

  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || !isDesktopViewport()) return;
      const index = dockIndexFromShortcut(e);
      const target = e.target instanceof Element ? e.target : document.activeElement;
      if (index === null || inTextEntrySurface(target)) return;
      const currentDock = dockRef.current;
      const dockId = currentDock?.order[index];
      if (!dockId) return;
      const sessionId = dockIdToSession(dockId);
      const appId: AppId = sessionId === null ? (dockId as AppId) : 'showpage';
      if (sessionId === null && !APP_REGISTRY[appId]) return;
      e.preventDefault();
      const snapshot = currentDock.pins.find((pin) => pin.session_id === sessionId)?.title_snapshot?.trim();
      const title = snapshot || t('chat.untitled');
      void launchApp({ appId, ...(sessionId ? { sessionId, title } : {}) });
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [dockRef, launchApp, t]);

  return null;
}

function WindowLayerLoadFailed({
  error,
  onRetry,
}: {
  error: unknown;
  onRetry: () => void;
}) {
  const { t } = useTranslation();
  const chunkLoadFailed = isChunkLoadError(error);
  const handleReload = () => {
    reportNativePageReloadReason('error_reload');
    window.location.reload();
  };
  return (
    <div
      role="alert"
      className="fixed bottom-4 right-4 z-50 flex w-80 max-w-[calc(100vw-2rem)] items-start gap-2.5 rounded-xl border border-gold/45 bg-popover p-3 shadow-elevation-2"
    >
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-gold-ink" />
      <div className="min-w-0 flex-1">
        <p className="text-[13px] font-semibold text-foreground">
          {t(chunkLoadFailed ? 'errorBoundary.chunkLoadTitle' : 'errorBoundary.title')}
        </p>
        <p className="mt-0.5 text-[12px] text-muted">
          {t(chunkLoadFailed ? 'errorBoundary.chunkLoadBody' : 'errorBoundary.body')}
        </p>
        <div className="mt-2 flex items-center gap-2">
          <Button type="button" size="sm" variant="brand" className="gap-1.5" onClick={onRetry}>
            <RotateCcw className="size-3.5" />
            {t('errorBoundary.retry')}
          </Button>
          <Button type="button" size="sm" variant="outline" className="gap-1.5" onClick={handleReload}>
            <RotateCw className="size-3.5" />
            {t('errorBoundary.reload')}
          </Button>
        </div>
      </div>
    </div>
  );
}

function WindowLayerSlot({ active, desktop }: { active: boolean; desktop: boolean }) {
  const hasWindows = useHasOpenWindows();
  const [mounted, setMounted] = useState(false);
  const [failed, setFailed] = useState(false);
  if (failed && hasWindows === false) {
    setMounted(false);
    setFailed(false);
  } else if (desktop && hasWindows === true && !mounted) {
    setMounted(true);
  }

  // Keep Alt/Option+1..9 Dock shortcuts live before the first window opens without
  // mounting WindowLayer on mobile or empty-window desktop sessions. Once mounted,
  // WindowLayer owns the shortcut directly.
  if (!mounted) {
    return desktop && active ? <EmptyWindowLayerShortcuts /> : null;
  }
  return (
    <div
      hidden={!active}
      inert={!active || undefined}
      aria-hidden={!active || undefined}
    >
      <ErrorBoundary
        variant="inline"
        onError={() => {
          LazyWindowLayer.reset();
          setFailed(true);
        }}
        fallback={({ error, reset }) => (
          <>
            {desktop && active && <EmptyWindowLayerShortcuts />}
            <WindowLayerLoadFailed
              error={error}
              onRetry={() => {
                LazyWindowLayer.reset();
                setFailed(false);
                reset();
              }}
            />
          </>
        )}
      >
        <Suspense fallback={null}>
          <LazyWindowLayer active={active} />
        </Suspense>
      </ErrorBoundary>
    </div>
  );
}

// The question's code loads when it is first put up; nothing on the first screen draws it.
const VoiceConsentHost = lazyPage(() => import('./voice/VoiceConsent').then((module) => module.VoiceConsentHost));
// CLI-to-Desktop take-over prompt, completion toast, and restored-failure dialog
// (ui/design: desktop/takeover/*). Loaded only inside the local Desktop shell.
const DesktopTakeoverHost = lazyPage(() =>
  import('./desktop/DesktopTakeoverHost').then((module) => module.DesktopTakeoverHost),
);

function VoiceConsentSlot() {
  const asking = useVoiceConsentAsking();
  if (!asking) return null;
  return <LazyDialog onFailed={closeVoiceConsent}><VoiceConsentHost /></LazyDialog>;
}

function DesktopTakeoverSlot() {
  const { remote } = useInstanceAuthorization();
  if (remote || !isDesktopShell()) return null;
  return (
    <OptionalChromeSlot onReset={DesktopTakeoverHost.reset}>
      <DesktopTakeoverHost />
    </OptionalChromeSlot>
  );
}

export const AppShell: React.FC<AppShellProps> = ({ footer }) => {
  useNativeOuterScrollLock();
  const { t, i18n } = useTranslation();
  // The sidebar's own <aside> is hidden below md by CSS, which hides it without
  // unmounting it — so its inbox-feed and project-tree consumers would still
  // fetch on a phone. A demand gate keyed on mounting is only honest if mounting
  // implies visible, so the mount site has to carry the viewport too.
  const isDesktop = useIsDesktop();
  const { capabilities, provisional } = useInstanceAuthorization();
  const topicListEnabled = useTopicListEnabled();
  const newTopicPickerRef = useRef<NewTopicPickerHandle>(null);
  const isWindowAppAllowed = useCallback(
    (appId: AppId) => isAppAllowedForCapabilities(appId, capabilities),
    [capabilities],
  );
  // Where the sidebar's Settings control points: the section this device was
  // left on, or General when there is none to resume. Subscribed, because the
  // rail that moves it can be in another tab of the same origin.
  const settingsEntryPath = useSettingsResumePath(
    capabilities.can_manage_instance,
    capabilities.is_instance_owner,
  );
  const api = useApi();
  const inboxActions = useContext(WorkbenchInboxActionsContext);
  const location = useLocation();
  const navigate = useNavigate();
  const lastPathnameRef = useRef(location.pathname);
  useEffect(() => {
    if (lastPathnameRef.current === location.pathname) return;
    lastPathnameRef.current = location.pathname;
    inboxActions?.commitMarkAllRead();
  }, [inboxActions, location.pathname]);
  const settingsOverlayOrigin = useSettingsOverlayOrigin(location);
  // Settings owns the foreground surface, even while a retained Workbench
  // origin stays mounted behind it. Keep this distinction at the shell boundary
  // so the origin cannot bring back Workbench chrome or its desktop offset.
  const settingsOpen = isSettingsEntryPath(location.pathname);
  // An origin can now exist on a phone too (the Workbench home retains its
  // composer behind Settings), but only the desktop overlay is a layer *over*
  // this shell. Below md the Settings surface covers the shell outright, so the
  // chrome keeps reading the foreground route and stays full-screen — the
  // retained origin changes what survives behind it, not what is drawn.
  const settingsOverlayOpen = isDesktop
    && isSettingsEntryPath(location.pathname)
    && settingsOverlayOrigin !== null;
  const surfaceLocation = settingsOverlayOpen ? settingsOverlayOrigin.location : location;
  const errorBoundaryResetKeys = useMemo(() => [surfaceLocation.key], [surfaceLocation.key]);
  // Whether THIS document was opened as a single-app tab (⌘/Ctrl-click on an app icon,
  // §7.1m). Frozen at mount from the landing URL rather than tracked off `location`, so
  // navigating deeper inside the tab can't suddenly restore the workbench window layout
  // this tab exists to stay out of — nor re-enable the save that would clobber it.
  // Native identity also covers a hard navigation from a Show Page without query flags.
  const [standaloneAppTab] = useState(() =>
    typeof window === 'undefined' ? false : isNativeAppWindow() || isStandaloneAppTab(window.location.search),
  );
  // A single-app tab sitting on the app's own route (⌘/Ctrl-clicked Terminal / Files /
  // Editor, or that URL bookmarked): the tab exists to show ONE app, so it drops EVERY
  // piece of shell chrome — sidebar, mobile brand header, bottom tab bar, page padding —
  // and hands the whole viewport to the app. Both halves matter: the flag alone would
  // strip the chrome off any page such a tab later navigates to, and the route alone
  // would strip it inside the normal workbench.
  //
  // Route-scoped, and therefore LOCAL to the layout: what `StandaloneAppTabContext`
  // publishes is the mount-frozen document flag instead, because the window controls
  // that read it must stay decided for the tab's whole life (see the context doc). The
  // app pages read the same context and mount only on these routes, so for them the two
  // agree anyway.
  const chromeless = standaloneAppTab && isStandaloneAppRoutePath(surfaceLocation.pathname);
  // The setup wizard owns the whole window — the shell hands it the outlet and
  // draws nothing else. True for a retained setup origin too, so that Settings
  // opened from the wizard is measured against the wizard, not the route the
  // overlay happens to be on.
  const setupShell = isChromelessShellPath(location.pathname)
    || (settingsOverlayOrigin !== null && isChromelessShellPath(settingsOverlayOrigin.location.pathname));
  // The one fact the Settings surfaces cannot work out for themselves, so the
  // shell states it here, next to the two conditions that actually decide
  // whether an `<aside>` is rendered at all, and publishes it below.
  const shellDrawsSidebar = !chromeless && !setupShell;
  // Registration and the visible account avatar share one fact. Pushed
  // surfaces keep it registered because Back returns to this tabbed shell.
  const nativeHeaderAccountAvailable =
    shellDrawsSidebar
    && hasNativeCapability('accountPresentation', 2);
  useNativeAccountActionRegistration(nativeHeaderAccountAvailable);
  // Two different questions wear the same name if you let them. `settingsOpen`
  // asks whether Settings is the foreground route — that is what the toggle in
  // the sidebar reads, so it stays on that. This asks whether Settings has TAKEN
  // OVER the shell, and it is the one everything BEHIND Settings must read:
  // standalone Settings stands in for the sidebar, so the shell retires; inline
  // Settings opens beside a live sidebar, so that column stays awake and
  // navigable, and so do the palettes, which float above the surface.
  //
  // "Beside", not "behind": inline's surface is opaque from the sidebar's
  // trailing edge rightwards, so anything it covers is live-but-invisible,
  // which is worse than retired. The window layer is the one such thing, and
  // it reads `settingsOpen` instead. Its launcher does NOT go with it — it is
  // a sidebar control, and a live sidebar keeps its controls; bringing a window
  // forward is simply a way out of Settings, exactly like the links above it.
  //
  // The rule, not the hook: the shell is what publishes `ShellSidebarContext`,
  // so it cannot read its own broadcast and feeds the same function directly.
  const standaloneSettingsMenu = isStandaloneSettingsMenu(
    useSettingsMenuPlacement(),
    isDesktop,
    shellDrawsSidebar,
  );
  const settingsCoversSidebar = settingsOpen && standaloneSettingsMenu;
  useEffect(() => {
    forgetMobileProjectsListUnlessPreserved(location.pathname);
  }, [location.pathname]);
  // The bar's ＋ leaves the list as the list's own ＋ does: Back from the topic finds it where it was.
  const leaveListForNewTopic = useCallback(() => {
    if (!isProjectsRoutePath(location.pathname)) return;
    holdMobileProjectsListForChatReturn({
      visibleCounts: readMobileProjectsListSnapshot().visibleCounts,
      scrollTop: readAppShellScrollTop(appShellScrollElement()),
    });
  }, [location.pathname]);
  // The shell is up: fetch the other routed pages in idle time, and stop when
  // it goes, so nothing it scheduled runs after it.
  useEffect(() => prefetchRoutePages(), []);
  const [config, setConfig] = useState<any>(null);
  const [newSessionOpen, setNewSessionOpen] = useState(false);
  const [newSessionDraft, setNewSessionDraft] = useState('');
  const openNewSessionSheet = useCallback<OpenNewSessionSheet>((options) => {
    setNewSessionDraft(options?.draft ?? '');
    setNewSessionOpen(true);
  }, []);
  const [searchOpen, setSearchOpen] = useState(false);
  const handleOpenSearch = useCallback(() => setSearchOpen(true), []);
  // The mobile Dock drawer (opened from the workbench Apps tab). Like the admin
  // sheet it closes on any route change — tapping a tile navigates + dismisses.
  const [appsDrawerOpen, setAppsDrawerOpen] = useState(false);
  // Mirror the iOS visual-viewport height into --app-vvh. The MOBILE shell is a
  // static locked column that does NOT read it (resizing the shell mid-focus
  // fought iOS's scroll-into-view and flung the input off-screen); only the md+
  // chat (iPad / phone-landscape — desktop layout, so it can't use the mobile
  // body-lock) sizes to it, keeping its composer above the soft keyboard.
  useViewportHeightVar();
  const nativeKeyboardOpen = useNativeKeyboardOpen();

  useEffect(() => {
    if (!capabilities.can_manage_instance) return;
    api.getConfig().then((c: any) => {
      setConfig(c);
      // Through the language operation, not straight at i18n: a language change
      // gives this effect a new `api` and so a second read, which must not undo
      // the pick that caused it — nor may a first read that answers late.
      // A fresh instance stores a default language nobody chose. While setup is
      // still pending the page keeps its reader's language; finishing setup
      // saves that language as the instance's own (Wizard), and from then on
      // the saved one wins.
      if (c?.setup_state?.needs_setup !== true) {
        adoptPersistedLanguage(i18n, c.language);
      }
    }).catch(() => {});
  }, [api, capabilities.can_manage_instance, i18n]);

  // Global ⌘K / Ctrl+K toggles the message-search palette. A closer surface may
  // consume the same user-configured chord first; otherwise search owns it.
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.defaultPrevented || settingsCoversSidebar) return;
      if ((e.metaKey || e.ctrlKey) && (e.key === 'k' || e.key === 'K')) {
        e.preventDefault();
        setSearchOpen((prev) => !prev);
      }
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [settingsCoversSidebar]);

  // Close the mobile Dock drawer on navigation.
  useEffect(() => {
    setAppsDrawerOpen(false);
  }, [location.pathname]);

  // Keep the visible URL honest about standalone mode. An in-tab app-to-app navigation
  // (Files → "Open in Editor" / "Open Terminal Here") lands on `/apps/editor` WITHOUT the
  // marker, while the document is still the single-app tab — `standaloneAppTab` is frozen
  // at mount by design. Reloading, bookmarking, or copying that URL would otherwise bring
  // back the full workbench chrome and the restored window layout the tab exists to avoid.
  //
  // `history.replaceState` rather than a router navigate: this only corrects what the
  // address bar shows, and leaving the router's own location (and `location.key`) untouched
  // keeps launch effects keyed on it — the Terminal's "open one tab per launch" — from
  // firing a second time for the same navigation.
  useEffect(() => {
    if (!chromeless) return;
    const url = new URL(window.location.href);
    if (url.searchParams.get(APP_TAB_PARAM) === '1') return;
    url.searchParams.set(APP_TAB_PARAM, '1');
    window.history.replaceState(window.history.state, '', `${url.pathname}${url.search}${url.hash}`);
  }, [chromeless, location.pathname, location.search]);

  // One gesture, one exit. Announcements are per window: the Dock's "Show all
  // windows" restores every minimized window in a single loop and each restore
  // comes forward, so N of them arrive before React can re-render with Settings
  // closed. Answering each would run `closeSettingsOverlay`'s history delta N
  // times over and land well past the origin. Cleared after every commit, so
  // the latch covers exactly the synchronous batch it is for and cannot outlive
  // a navigation that never happened.
  const leavingSettingsRef = useRef(false);
  useEffect(() => { leavingSettingsRef.current = false; });
  // Read by the Settings surface below the outlet, on the close this exit
  // causes. See `SettingsFocusHandoffContext`.
  //
  // Cleared on any commit that still shows Settings, which is every commit
  // except the one this exit produces: a flag raised for a close that then did
  // not happen — or one the surface never came back to spend — would otherwise
  // sit here and eat the return focus of the next, ordinary close. Radix defers
  // its close callback past this effect, so the successful exit still finds it.
  const settingsFocusHandoffRef = useRef(false);
  useEffect(() => {
    if (settingsOpen) settingsFocusHandoffRef.current = false;
  });

  // A window coming forward is a way out of Settings, and has to be: the window
  // layer is hidden for as long as Settings is open, so a window opened or
  // focused from behind it would arrive invisible. The sidebar's links already
  // work this way -- clicking Inbox leaves Settings by going to Inbox -- and the
  // Apps launcher is one more sidebar control, so it leaves the same way instead
  // of being taken away. Same exit the Settings toggle beside it uses.
  //
  // Above the access redirects below, because it is a hook and they are returns.
  const leaveSettingsForWindow = useCallback(() => {
    if (!settingsOpen || leavingSettingsRef.current) return;
    leavingSettingsRef.current = true;
    // The window that caused this exit owns the focus that comes with it.
    settingsFocusHandoffRef.current = true;
    if (settingsOverlayOrigin) closeSettingsOverlay(navigate, settingsOverlayOrigin);
    else navigate('/');
  }, [navigate, settingsOpen, settingsOverlayOrigin]);

  const canUseDock = capabilities.can_chat;
  const canUseAppsSurface = capabilities.can_chat || capabilities.can_use_show_pages;
  const isLibraryAppPath =
    location.pathname === '/apps/library' || location.pathname.startsWith('/apps/library/');
  const canUseShowPageApp =
    (location.pathname.startsWith('/apps/show/') || isLibraryAppPath)
    && capabilities.can_use_show_pages;
  const localSystemPath = isOwnerOnlyPath(location.pathname);
  const instanceOwnerPath = isInstanceOwnerOnlyPath(location.pathname);
  const resourceUseDenied = isAbilityRouteDenied(location.pathname, capabilities);
  const appAccessDenied = location.pathname.startsWith('/apps/') && !canUseDock && !canUseShowPageApp;
  if (
    (localSystemPath && !capabilities.can_manage_instance) ||
    (instanceOwnerPath && !capabilities.is_instance_owner) ||
    resourceUseDenied ||
    appAccessDenied
  ) {
    // Capabilities replayed from the last session may predate a grant. Leaving
    // the route on them would lose the URL the reader opened, so wait for the
    // guard's check to confirm the denial first.
    if (provisional) return null;
    return <Navigate to="/" replace />;
  }

  const systemScheduleActive = capabilities.can_chat && hasNativeCapability('systemSchedule');

  if (setupShell) {
    return (
      <ShellSidebarContext.Provider value={shellDrawsSidebar}>
        <WebPushReconciler />
        {systemScheduleActive && (
          <OptionalChromeSlot onReset={LazySystemScheduleForwarder.reset}>
            <LazySystemScheduleForwarder />
          </OptionalChromeSlot>
        )}
        <NativeDeviceReporter />
        <ConfigRecoveryNotice config={config} />
        <SettingsOverlayNavigationBoundary desktop={isDesktop}>
          <DesktopSettingsCommand />
          <DesktopShowChatCommand />
          <DesktopClientPresentation />
          <Outlet />
        </SettingsOverlayNavigationBoundary>
        {/* Settings › General is reachable over setup too, and its Voice input switch asks. */}
        <VoiceConsentSlot />
      </ShellSidebarContext.Provider>
    );
  }

  // Workbench mobile tabs flatten the (desktop-only) WorkbenchSidebar into a
  // bottom tab bar: Inbox / Workbench / Capabilities / Apps, around a center that
  // is the main Bot for the Owner and the new-session ＋ for everyone else
  // (WorkbenchMobileTabBar). Capabilities routes to Agents and stays active
  // across the four capability pages.
  const abilityTabTo = firstAbilityPath(capabilities);
  const workbenchTabs: ShellNavItem[] = [
    { to: '/inbox', label: t('nav.inbox'), icon: Inbox },
    {
      to: '/projects',
      label: t('nav.workbench'),
      icon: FolderTree,
      match: (p: string) => isWorkbenchTabPath(p, topicListEnabled),
    },
    ...(abilityTabTo ? [{
      to: abilityTabTo,
      label: t('nav.capabilities'),
      icon: LayoutGrid,
      match: isAbilityPath,
    }] : []),
    // Apps (§7.1b): replaces the old 更多 route tab. Tapping toggles the Dock
    // drawer (the mobile Dock) rather than navigating; `grid-2x2` distinguishes
    // it from Capabilities' `layout-grid`.
    ...(canUseAppsSurface
      ? [{ label: t('nav.apps'), icon: Grid2x2, onClick: () => setAppsDrawerOpen((v) => !v), match: () => appsDrawerOpen }]
      : []),
  ];

  // Chat is a full-screen detail (own composer), Search is a full-screen focused
  // surface (own header + back button), and built-in apps own their toolbars.
  // These mobile surfaces render their own top chrome, so the shell's mobile
  // brand header AND the bottom tab bar are hidden on them.
  const isChat = surfaceLocation.pathname.startsWith('/chat/');
  const isNewTopic = surfaceLocation.pathname === '/topics/new';
  const windowChrome = isDesktop && isChat && !chromeless && desktopDragRegion() !== undefined;
  const isSearch = surfaceLocation.pathname === '/search';
  const isSettings = settingsOpen;
  const isShowPageApp = surfaceLocation.pathname.startsWith('/apps/show/');
  const isBuiltinApp = isStandaloneAppRoutePath(surfaceLocation.pathname);
  const isFullHeightApp = chromeless || isBuiltinApp || isShowPageApp;
  const isFullScreenMobile = isChat || isNewTopic || isSearch || isSettings || isShowPageApp || isBuiltinApp;
  // `/` is the Workbench canvas root (ui/design: workbench/home/desktop). It reads
  // the surface location, so Settings opened over the home keeps the home's own
  // background behind the overlay.
  const isWorkbenchHome = surfaceLocation.pathname === '/';
  // Single source of truth for the shell (< md) and <main> (md+) page glow so
  // Settings always takes precedence over Home at every viewport width.
  const pageGlow = chromeless
    ? null
    : isSettings
      ? 'settings'
      : isWorkbenchHome
        ? 'flat'
        : 'console';

  const showBottomNav = !isFullScreenMobile && !chromeless && location.pathname !== '/setup';
  const bottomNavVisible = showBottomNav && !nativeKeyboardOpen;
  // The open tab names the page for assistive tech in the phone's brand header.
  const activeTab = workbenchTabs.find((item) => item.to
    && (item.match ? item.match(location.pathname) : location.pathname === item.to));

  return (
    // Mobile: a LOCKED, full-viewport flex column (overflow-hidden) so the
    // document never scrolls — iOS can't then fling a focused input off the top —
    // and <main> scrolls internally. The height is the STATIC --app-shell-h (dvh,
    // with a 100vh fallback for older iOS): we deliberately do NOT resize the shell
    // to the visual viewport in JS, because mutating the shell height mid-focus
    // fought iOS's own scroll-into-view and threw the input off-screen. iOS instead
    // pans the locked page to lift the focused composer above the keyboard.
    // Desktop: normal document flow.
    <PendingVaultRequestsProvider>
    <PendingDeviceRequestsProvider>
    <ShellSidebarContext.Provider value={shellDrawsSidebar}>
    <NewSessionSheetContext.Provider value={capabilities.can_chat ? openNewSessionSheet : null}>
    <WebPushReconciler />
    {systemScheduleActive && (
      <OptionalChromeSlot onReset={LazySystemScheduleForwarder.reset}>
        <LazySystemScheduleForwarder />
      </OptionalChromeSlot>
    )}
    <NativeDeviceReporter />
    <SettingsOverlayNavigationBoundary desktop={isDesktop}>
    <DesktopSettingsCommand />
    <DesktopShowChatCommand />
    <DesktopClientPresentation />
    {canBringDesktopAppForward() && (
      <OptionalChromeSlot onReset={LazyVaultHandoffReturn.reset}>
        <LazyVaultHandoffReturn />
      </OptionalChromeSlot>
    )}
    <SettingsFocusHandoffContext.Provider value={settingsFocusHandoffRef}>
    <WindowManagerProvider standalone={standaloneAppTab} onWindowForeground={leaveSettingsForWindow} isAppAllowed={isWindowAppAllowed}>
    <StandaloneAppTabContext.Provider value={standaloneAppTab}>
    {!standaloneAppTab && <DesktopCompose />}
    <DockProvider enabled={canUseDock}>
    <ShowPageDragProvider>
    {canUseAppsSurface && <RouteSurfaceActivityBoundary active={!settingsOpen}><NativeAppLaunchFallback /></RouteSurfaceActivityBoundary>}
    <DesktopWindowChrome enabled={windowChrome} hidden={settingsOpen}>
    {/* Chromeless (single-app tab): the locked full-viewport column applies on DESKTOP too —
        the app fills the browser area exactly, with nothing to scroll around it.
        On phones (< md), the page glow lives on this non-scrolling viewport shell rather
        than on the overflow-y-auto <main>: iOS WebKit repaints fixed backgrounds on an
        accelerated overflow scroller into its scrolled-contents layer sized to scrollHeight
        and cropped to the padded content bounds, creating visible side seams.
        On desktop (md+), console/settings glows render on a dedicated `-z-10` fixed
        viewport backdrop below so `<main>` stays free of `background-attachment: fixed`;
        keeping this outer shell transparent on `md+` when glowing lets that backdrop
        shine through without creating a new stacking context. */}
    <div
      className={clsx(
        'flex h-[var(--app-shell-h)] flex-col overflow-hidden text-foreground',
        pageGlow === 'settings'
          ? 'max-md:page-glow-settings'
          : pageGlow === 'console'
            ? 'max-md:page-glow-console'
            : 'bg-background',
        !chromeless && 'md:block md:h-auto md:min-h-screen md:overflow-visible'
      )}
    >
      {(pageGlow === 'console' || pageGlow === 'settings') && (
        <div
          aria-hidden="true"
          data-app-shell-glow={pageGlow}
          className={clsx(
            'pointer-events-none fixed inset-0 -z-10 hidden md:block',
            pageGlow === 'settings' ? 'page-glow-settings' : 'page-glow-console',
          )}
        />
      )}
      <ConfigRecoveryNotice config={config} />
      {/* Windows cover the sidebar (z-10 < z-20). AppsLauncher portals its button and Dock
          above the window layer so app switching remains reachable even when maximized. */}
      {/* Sidebar (ui/design: workbench/home/desktop) — 248 wide by default, 16px horizontal and 8px bottom padding,
          a 16px native brand inset and the original 10px web inset. The top group and bottom
          cluster pushed apart. The brand row, navigation and projects are one unit
          inside WorkbenchSidebar; this frame owns only the column and the bottom.
          The width is SidebarResizer's --app-sidebar-w, shared with Workbench
          content — and, when Settings stands in for this column, with the
          Settings rail, so the two never swap at different widths. Standalone
          Settings retires this whole aside; inline Settings leaves it live. */}
      {!chromeless && (
      <aside
        aria-hidden={settingsCoversSidebar || undefined}
        inert={settingsCoversSidebar || undefined}
        className={clsx(
          'fixed inset-y-0 left-0 z-10 hidden w-[var(--app-sidebar-w)] flex-col justify-between gap-6 bg-[var(--sidebar-background)] px-4 pb-2 md:flex',
          desktopDragRegion() === undefined && 'border-r border-border',
          desktopDragRegion() !== undefined
            ? 'pt-[calc(1rem+var(--shell-titlebar-inset))]'
            : 'pt-[calc(0.625rem+var(--shell-titlebar-inset))]',
          settingsCoversSidebar && 'invisible pointer-events-none',
        )}
      >
        <DesktopDragRegion className="absolute inset-x-0 top-0 bg-[var(--sidebar-background)]" />
        <div className="flex min-h-0 flex-1 flex-col">
          {isDesktop && (
            <RouteSurfaceActivityBoundary active={!settingsCoversSidebar}>
              <ErrorBoundary
                variant="inline"
                onError={() => LazyWorkbenchSidebar.reset()}
                fallback={({ error, reset }) => (
                  <div role="alert" className="flex flex-col items-start gap-2 rounded-lg border border-gold/45 bg-popover p-3 text-[12px] text-muted">
                    <span className="font-medium text-foreground">
                      {t(isChunkLoadError(error) ? 'errorBoundary.chunkLoadTitle' : 'errorBoundary.title')}
                    </span>
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="gap-1.5"
                      onClick={() => {
                        LazyWorkbenchSidebar.reset();
                        reset();
                      }}
                    >
                      <RotateCcw className="size-3.5" />
                      {t('errorBoundary.retry')}
                    </Button>
                  </div>
                )}
              >
                <Suspense fallback={null}>
                  <LazyWorkbenchSidebar onOpenSearch={handleOpenSearch} />
                </Suspense>
              </ErrorBoundary>
            </RouteSurfaceActivityBoundary>
          )}
        </div>

        {/* Bottom cluster: Apps fills the row beside the compact Settings icon,
            then the shared bottom row: status on the left, version on the right.
            AppsLauncher keeps its layout slot here while its interactive surface
            floats above app windows. */}
        {(() => {
          const tools = <>
            {/* Retires with the column it sits in, like every other control here:
                a live sidebar keeps its controls. The window layer it opens into
                IS hidden under inline Settings (see below), but that makes
                bringing a window forward a way OUT of Settings, not a reason to
                take the control away — `onWindowForeground` below leaves first so
                the window arrives visible, exactly as clicking Inbox leaves for
                Inbox. Its Dock goes with it — same component. */}
            {isDesktop && canUseAppsSurface && (
              <RouteSurfaceActivityBoundary active={!settingsCoversSidebar}>
                <OptionalChromeSlot
                  onReset={LazyAppsLauncher.reset}
                  fallback={<div className="flex-1" aria-hidden />}
                  errorFallback={<div className="flex-1" aria-hidden />}
                >
                  <LazyAppsLauncher />
                </OptionalChromeSlot>
              </RouteSurfaceActivityBoundary>
            )}
            {settingsOpen ? (
              <button
                type="button"
                data-settings-toggle="true"
                onClick={() => {
                  if (settingsOverlayOrigin) closeSettingsOverlay(navigate, settingsOverlayOrigin);
                  else navigate('/');
                }}
                title={t('appShell.openControlPanel')}
                aria-label={t('appShell.openControlPanel')}
                className="group flex w-11 shrink-0 items-center justify-center rounded-lg border border-mint/40 bg-mint/[0.08] text-foreground transition-colors"
              >
                <Settings className="size-[18px] text-mint-ink" />
              </button>
            ) : (
              <Link
                data-settings-toggle="true"
                // Resolved on the link rather than left to the Settings root
                // to redirect, so the click paints the section in one frame and
                // the href names where it goes.
                to={settingsEntryPath}
                title={t('appShell.openControlPanel')}
                aria-label={t('appShell.openControlPanel')}
                className="group flex w-11 shrink-0 items-center justify-center rounded-lg border border-edge text-foreground transition-colors bg-field hover:bg-field-hover active:bg-field-hover"
              >
                <Settings className="size-[18px] text-muted group-hover:text-foreground" />
              </Link>
            )}</>;
          // One bottom row on every surface (ui/design: chrome/bottom-row).
          // Desktop-only like the sidebar above it: below md the `<aside>` is hidden,
          // so gating the lazy footer row keeps desktop-only status/version code off phones.
          // Reserve the exact 32px (`h-8`, matching SidebarStatusRow) slot while the
          // desktop account row suspends so the sidebar footer never shifts vertically.
          const defaultView = !isDesktop ? null : hasDesktopClient() ? (
            <OptionalChromeSlot
              onReset={LazyDesktopAccountRow.reset}
              fallback={<div className="h-8" aria-hidden />}
              errorFallback={<div className="h-8" aria-hidden />}
            >
              <LazyDesktopAccountRow />
            </OptionalChromeSlot>
          ) : (
            <SidebarStatusFooter
              canReadInstance={capabilities.can_read_instance}
              canManageInstance={capabilities.can_manage_instance}
            />
          );
          return footer ? footer({ tools, defaultView }) : <AppShellFooter tools={tools} divided={hasDesktopClient()}>{defaultView}</AppShellFooter>;
        })()}

        {/* Out of flow, so it neither joins the column nor takes any of its gap.
            Desktop-only like the tree above it: below md the shell has no sidebar
            edge to drag, and unmounting here is what ends a gesture that was live
            when the viewport crossed the breakpoint. */}
        {isDesktop && desktopDragRegion() === undefined && (
          <OptionalChromeSlot onReset={LazySidebarResizer.reset}>
            <LazySidebarResizer />
          </OptionalChromeSlot>
        )}
      </aside>
      )}
      {/* One native resize edge owns both neutral and active paint above chrome.
          Keep it mounted while Settings hides the sidebar to retain its width. */}
      {!chromeless && isDesktop && desktopDragRegion() !== undefined && (
        <OptionalChromeSlot onReset={LazySidebarResizer.reset}>
          <LazySidebarResizer nativeChrome hidden={settingsCoversSidebar} elevated={settingsOpen} />
        </OptionalChromeSlot>
      )}

      {/* Chat and Search are fixed full-screen surfaces with their own header
          bars, so the brand header is hidden there (otherwise it would sit
          behind them). A chromeless single-app tab hides it for the same
          reason: the app owns the viewport. */}
      {!isFullScreenMobile && !chromeless && (
        <MobileBrandHeader
          title={activeTab?.label ?? null}
          nativeAccountAction={nativeHeaderAccountAvailable}
        />
      )}

      {!chromeless && !isFullScreenMobile && !isSettings && (
        <DesktopDragRegion className="fixed left-[var(--app-sidebar-w)] right-0 top-0 z-10" />
      )}
      <main
        id={APP_SHELL_SCROLL_ID}
        className={clsx(
          // Mobile: the internal scroll area of the locked flex-column shell, so
          // the document itself never scrolls. Desktop: normal flow (min-h-screen
          // + sidebar offset).
          isFullHeightApp
            ? clsx(
              'min-h-0 flex flex-1 flex-col overflow-hidden',
              !chromeless && 'md:ml-[var(--app-sidebar-w)] md:min-h-screen md:flex-none md:overflow-visible md:pb-0',
            )
            : settingsCoversSidebar
              ? 'min-h-0 flex-1 overflow-hidden md:min-h-screen md:flex-none md:overflow-visible md:pb-0'
            : isFullScreenMobile
              ? 'min-h-0 flex-1 overflow-hidden md:ml-[var(--app-sidebar-w)] md:min-h-screen md:flex-none md:overflow-visible md:pb-0'
            : 'flex-1 min-h-0 overflow-y-auto md:ml-[var(--app-sidebar-w)] md:min-h-screen md:flex-none md:overflow-visible md:pb-0',
          !chromeless && (bottomNavVisible ? 'pb-[var(--mobile-nav-clearance)]' : 'pb-0'),
          // The Workbench home draws on flat $--background. The console
          // aurora stays with the rest of its page family (Agents, Skills,
          // Harness, Vaults, Inbox, chat) via the fixed viewport backdrop above
          // on desktop and the non-scrolling shell below md, so `<main>` stays
          // transparent while scrolling and never uses `background-attachment: fixed`.
          // `bg-background` on flat `/` rather than no class at all: the flatness
          // is the decision, and a computed `background-image: none` is what a
          // test can hold it to.
          pageGlow === 'flat' ? 'bg-background' : undefined
        )}
      >
        <MacOSLoginSessionNotice
          overlay={(isChat || isNewTopic || isSearch) && !isDesktop}
          above={(isChat || isNewTopic) && isDesktop}
          toolbar={windowChrome}
          hideRemotePausedBanner={isDevicesSettingsPath(location.pathname) || isDevicesSettingsPath(surfaceLocation.pathname)}
          titlebarInset={!chromeless && desktopDragRegion() !== undefined}
        />
        <div className={clsx(
          'w-full',
          isFullHeightApp
            ? clsx('min-h-0 flex-1 p-0', !chromeless && 'md:mx-auto md:h-auto md:px-10 md:py-8')
            : isSettings
              ? 'h-full p-0 md:h-auto md:min-h-screen'
              : isFullScreenMobile
                ? 'h-full p-0 md:mx-auto md:h-auto md:px-10 md:py-8'
              // The home lays its one group out in a column that fills the page: the
              // scroll area on a phone, the window on a desktop (ui/design: home/home/*; the rules are in HomeLayout).
              : isWorkbenchHome
                ? 'flex min-h-full flex-col px-4 md:min-h-screen md:px-10 md:py-8'
            : 'mx-auto px-4 pt-4 pb-5 md:px-10 md:py-8',
          !chromeless && !isSettings && !isFullScreenMobile && desktopDragRegion() !== undefined
            && 'md:pt-[calc(var(--shell-titlebar-inset)+0.25rem)]',
        )}>
          {/* A crashing page only replaces the content area — the sidebar + chrome stay usable, and
              navigating elsewhere clears the error without a manual retry. Key on location.key (not
              just pathname) so a query-only navigation (e.g. /search?q=…) also resets. */}
          <ErrorBoundary variant="page" resetKeys={errorBoundaryResetKeys}>
            <Outlet />
          </ErrorBoundary>
        </div>
      </main>

      {showBottomNav && (
        <WorkbenchMobileTabBar
          items={workbenchTabs}
          barHidden={!bottomNavVisible}
          onNewSession={
            capabilities.can_chat
              ? () => (topicListEnabled ? newTopicPickerRef.current?.open({ project: null }) : openNewSessionSheet())
              : undefined
          }
        />
      )}

      {/* The bar's ＋ is the list's own ＋: with whom, then the topic. */}
      {showBottomNav && topicListEnabled && capabilities.can_chat && (
        <NewTopicPicker ref={newTopicPickerRef} presentation="sheet" offerNewProject onLeave={leaveListForNewTopic} />
      )}

      {/* Mobile Dock drawer — the workbench Apps tab summons it (§7.1b). Mobile-only
          (md:hidden internally); mounted on first open inside DockProvider so it reads
          the same docked tiles + order as the desktop Dock without weighing down first load. */}
      {!settingsCoversSidebar && canUseAppsSurface && (
        <MobileDockDrawerSlot open={appsDrawerOpen} onClose={() => setAppsDrawerOpen(false)} />
      )}

      {capabilities.can_chat && (
        <RouteSurfaceActivityBoundary active={!settingsCoversSidebar}>
          <NewSessionSheetSlot
            open={newSessionOpen}
            initialDraft={newSessionDraft}
            onClose={() => { setNewSessionOpen(false); setNewSessionDraft(''); }}
            onOpen={() => setNewSessionOpen(true)}
          />
        </RouteSurfaceActivityBoundary>
      )}

      {/* The Bots add/edit dialog (docs/plans/bots.md D5), opened from the strip,
          a Bot's conversation, or the Agents page. It is modal over the whole
          shell, so any Settings placement suspends it with its form intact (the
          model picker's Add model exit opens Settings over it). */}
      <RouteSurfaceActivityBoundary active={!settingsOpen}>
        <BotProfileDialogSlot />
      </RouteSurfaceActivityBoundary>

      {/* Voice input's question (ui/design: composer/voice-consent/*): put up by any voice
          control, and by Settings › General, so it stays live over Settings too. */}
      <VoiceConsentSlot />

      {/* One-time CLI-to-Desktop Runtime take-over offer, completion toast, and
          restored-failure dialog (ui/design: desktop/takeover/*). */}
      <DesktopTakeoverSlot />

      {/* ⌘K message-search palette. Mounted shell-wide; the sidebar field is the
          Workbench entry point. */}
      <RouteSurfaceActivityBoundary active={!settingsCoversSidebar}>
        <SearchPaletteSlot open={searchOpen} onClose={() => setSearchOpen(false)} />
      </RouteSurfaceActivityBoundary>

      {/* App windows float over the workbench main area (desktop). The Dock (P2)
          and the AppsLauncher bridge open windows via the WindowManager.

          `settingsOpen`, not `settingsCoversSidebar` — the one thing behind
          Settings that retires in BOTH placements. This layer deliberately
          spans the whole viewport at z-20, above the sidebar's z-10, so a
          window can be dragged over the sidebar and maximize can fill the
          screen. Inline Settings is opaque from the sidebar's trailing edge
          rightwards at z-30, so leaving the layer live there shows a window as
          a strip over the sidebar with its title bar, controls and content all
          hidden behind Settings: visible, unusable, and covering the one column
          inline exists to keep. Inline keeps the sidebar column live, not
          everything its surface covers.

          The launcher that opens into this layer does NOT retire with it:
          `onWindowForeground` leaves Settings first, so by the time a window is
          on top this layer is back. That holds for every way a window can come
          forward, not just the launcher — the manager announces it, rather than
          each caller checking what happens to be covering the layer. */}
      {canUseAppsSurface && (
        <WindowLayerSlot active={!settingsOpen} desktop={isDesktop || standaloneAppTab} />
      )}
    </div>
    </DesktopWindowChrome>
    </ShowPageDragProvider>
    </DockProvider>
    </StandaloneAppTabContext.Provider>
    </WindowManagerProvider>
    </SettingsFocusHandoffContext.Provider>
    </SettingsOverlayNavigationBoundary>
    </NewSessionSheetContext.Provider>
    </ShellSidebarContext.Provider>
    </PendingDeviceRequestsProvider>
    </PendingVaultRequestsProvider>
  );
};
