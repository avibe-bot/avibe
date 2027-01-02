import { AppBodyLoading } from './apps/AppBodyLoading';
import { isStandaloneAppRoutePath, isStandaloneAppTab } from './apps/appLaunch';
import { useStandaloneAppTab } from './context/StandaloneAppTabContext';
import { useAppLaunch } from './apps/useAppLaunch';
import {
  createBrowserRouter,
  createRoutesFromElements,
  Navigate,
  Outlet,
  Route,
  RouterProvider,
  useLocation,
  useNavigate,
} from 'react-router-dom';
import { AppShell } from './components/AppShell';
import { AttachmentDownloads } from './components/ui/attachment-downloads';
import { ErrorBoundary } from './components/ui/error-boundary';
import { PetWindow } from './pet/PetWindow';
import { Workbench } from './components/Workbench';
import { SearchPage } from './components/workbench/SearchPage';
import { AgentsRoute } from './components/workbench/AgentsRoute';
import { HarnessRoute } from './components/workbench/HarnessRoute';
import {
  ArchivedChatsPage,
  BalancePage,
  ChannelList,
  ChatPage,
  ContactsPage,
  InboxPage,
  LazyAccessBlocked,
  RedirectNewTopic,
  PermissionsPage,
  preloadInitialRoute,
  ProjectsPage,
  TopicsPlacePage,
  ConnectionPage,
  DevicesPage,
  SettingsBackendPage,
  SettingsBackendsPage,
  SettingsClaudeProviderPage,
  SettingsCodexProviderPage,
  SettingsAntigravityProviderPage,
  SettingsComputerUsePage,
  SettingsDependenciesPage,
  SettingsExperimentalPage,
  SettingsSourceFilterPage,
  SettingsSourceFilterLogPage,
  ContextRewriteSessionPickerPage,
  ContextRewritePage,
  SettingsVoiceboxPage,
  SettingsDiagnosticsPage,
  SettingsGeneralPage,
  SettingsLayout,
  SettingsLogsPage,
  SettingsMessagingPage,
  SettingsMicrophonePage,
  SettingsNotificationsPage,
  SettingsOpencodeProviderPage,
  SettingsPlatformsPage,
  SettingsServicePage,
  SettingsShortcutsPage,
  SkillsPage,
  UserList,
  VaultsPage,
  SetupRemoteAccess,
  Wizard,
  StandaloneAppRoute,
} from './routePages';
import { SettingsOverlayRouteSurface } from './components/settings/SettingsOverlayRouteSurface';
import { StatusProvider } from './context/StatusProvider';
import { ApiProvider, useApi, ApiError } from './context/ApiContext';
import type { SessionInfo } from './context/ApiContext';
import { InstanceAuthorizationProvider } from './context/InstanceAuthorizationProvider';
import { useInstanceAuthorization } from './context/InstanceAuthorizationContext';
import { BootSkeleton } from './components/BootSkeleton';
import { BotsProvider } from './context/BotsProvider';
import { BotHoldProvider } from './components/workbench/bots/BotHold';
import { TodosProvider } from './components/workbench/todo/TodosProvider';
import { ToastProvider } from './context/ToastProvider';
import { ThemeProvider } from './context/ThemeProvider';
import { VaultSandboxAppearanceBridge } from './components/VaultSandboxAppearanceBridge';
import { WorkbenchInboxProvider } from './context/WorkbenchInboxProvider';
import { NotificationPreferencesProvider } from './context/NotificationPreferencesProvider';
import { BotRosterProvider } from './context/BotRosterProvider';
import { WorkbenchProjectsProvider } from './context/WorkbenchProjectsProvider';
import { ComposerBridgeProvider } from './context/ComposerBridgeProvider';
import { UnsavedChangesProvider } from './context/UnsavedChangesProvider';
import { AgentationToggle } from './components/AgentationToggle';
import { PwaLoopbackLinkGuard } from './components/PwaLoopbackLinkGuard';
import { lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import {
    checkRemoteAuthForPath,
    isSetupCheckBypassed,
    isSetupRedirectExempt,
    pathAfterSession,
    remoteLoginPath,
    REMOTE_AUTH_REQUIRED_EVENT,
    REMOTE_AUTH_STATE_EVENT,
    reportRemoteAuthorizationState,
    type RemoteAuthorizationState,
    shouldDeferRemoteAuthRedirect,
} from './lib/remoteAuth';
import { leadsItself } from './lib/signedOutHere';
import { reportNativePageReloadReason } from './lib/native';
import { EXPERIMENTS_CHANGED_EVENT } from './lib/experimentsChanged';
import { invalidateInFlightGets } from './lib/inFlightGets';
import { useIsDesktop } from './lib/useIsDesktop';
import { onPageReactivated } from './lib/pageActivity';

// Apps layer pages are lazy: they share their chunk with the windowed app bodies
// (registry.tsx) instead of being pulled into the main entry by these routes, so
// the file browser / xterm code loads only when an app actually opens.
const HealthLandingPage = routePage(() => import('./components/health/HealthRequest').then((m) => m.default));
const AppsFileBrowserPage = routePage(() =>
  withCopy('apps', () => import('./components/workbench/AppsFileBrowserPage')).then((m) => m.AppsFileBrowserPage),
);
const AppsTerminalPage = routePage(() =>
  withCopy('apps', () => import('./components/workbench/AppsTerminalPage')).then((m) => m.AppsTerminalPage),
);
const AppsEditorPage = routePage(() =>
  withCopy('apps', () => import('./components/workbench/AppsEditorPage')).then((m) => m.AppsEditorPage),
);
const NewDevicePasskeyPage = routePage(() => withCopy('settings', () => import('./components/devices/NewDevicePasskeyPage')).then((m) => m.NewDevicePasskeyPage));
const NewDeviceWaitPage = routePage(() => withCopy('settings', () => import('./components/devices/NewDeviceWaitPage')).then((m) => m.NewDeviceWaitPage));
const NewDeviceLinkPage = routePage(() => withCopy('settings', () => import('./components/devices/NewDeviceLinkPage')).then((m) => m.NewDeviceLinkPage));
// The desktop pet window's page: its own small surface, outside the Workbench
// shell. It sits behind AuthGuard's login and authorization gates, and is
// exempt only from the setup redirect (docs/plans/2026-10-01-desktop-pet.md).
const PetPage = lazy(() => withCopy('pet', () => import('./pet/PetPage')).then((m) => ({ default: m.PetPage })));
const PhoneAppPage = routePage(() => import('./components/apps/PhoneAppPage').then((m) => m.PhoneAppPage));
const LibraryAppBody = routePage(() => withCopy('apps', () => import('./apps/LibraryApp')).then((m) => m.LibraryApp));
const ModelHubAppBody = routePage(() => import('./apps/ModelHubApp').then((m) => m.ModelHubApp));
// The mobile full-screen Show Page route body. Lazy so the iframe frame + session
// lookup load only when a pinned page is opened, not into the main entry.
const ShowPageRoute = routePage(() =>
  import('./components/apps/ShowPageRoute').then((m) => m.ShowPageRoute),
);
// Settings → Models (Model Hub, L4). Lazy so its code + framer-motion Reorder
// stay out of the main entry. The backend capability gate below must accept the
// route before React renders this lazy component and requests its chunk.
// Its copy is the Settings surface's (src/i18n/surfaceCopy.ts), which loads with it.
const SettingsModelsPage = routePage(() =>
  withCopy('settings', () => import('./components/settings/models/SettingsModelsPage'))
    .then((m) => m.SettingsModelsPage),
);
import { ModelHubCapabilityGate } from './components/settings/models/ModelHubCapabilityGate';
import { MODEL_HUB_SETTINGS_PATH } from './components/settings/models/modelHubRoutes';
import { SETTINGS_LANDING_PATH } from './lib/adminNavigation';
import { settingsOverlayOriginFromState, SETUP_VISIT_SETTINGS_PATHS } from './lib/settingsOverlay';
import { isSetupComplete } from './lib/setupState';
import { routePage } from './lib/lazyPage';
import { isNativeShell, onNativePushOpened } from './lib/native';
import { isIosDevice, isStandalonePwa } from './lib/platform';
import { bootSessionGeneration, forgetBootSession, readBootSession, recordBootSession } from './lib/bootSession';
import {
  readLastPwaPath,
  resolvePwaLaunchPath,
  shouldRestorePwaLaunch,
  writeLastPwaPath,
} from './lib/pwaRouteMemory';
import {
    createWebPushLaunchNavigation,
    takePendingWebPushLaunchPath,
    takeResumedWebPushLaunchPath,
} from './lib/webPushLaunch';
import { applyAppTitle } from './lib/documentTitle';
import { isNativeAppWindow } from './lib/desktopShell';
import { useTranslation } from 'react-i18next';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from './components/ui/card';
import { Button } from './components/ui/button';
import { StatusDot } from './components/SidebarStatusRow';
import {
    MIGRATING_CEILING_MS,
    probeServiceReadiness,
    SERVICE_READINESS_FAST_POLL_MS,
    useServiceReadiness,
} from './lib/useServiceReadiness';

const SERVICE_STARTING_GATE_CEILING_MS = 2 * 60_000;
import { legacySettingsRedirectTarget, LEGACY_SETTINGS_REDIRECTS } from './lib/settingsRoutes';
import { installNavigationMotion } from './lib/navigationMotion';
import { VoiceInputFallbackNotice } from './components/voice/VoiceInputFallbackNotice';
import { withCopy } from './i18n/surfaceCopy';

const LegacySettingsRedirectRoute = ({ to }: { to: string }) => {
  const { hash } = useLocation();
  return <Navigate to={legacySettingsRedirectTarget(to, hash)} replace />;
};

const RemoteLoginGate = ({ target }: { target: string }) => {
    const { t } = useTranslation();
    const requireUserAction = shouldDeferRemoteAuthRedirect();
    const loginPath = remoteLoginPath(target);
    const redirectedRef = useRef(false);

    const navigateToLogin = (path: string) => {
        if (!redirectedRef.current) {
            redirectedRef.current = true;
            reportNativePageReloadReason('login_redirect');
        }
        window.location.assign(path);
    };

    useEffect(() => {
        if (!requireUserAction && !leadsItself()) navigateToLogin(pathAfterSession(target));
    }, [target, requireUserAction]);

    if (requireUserAction) {
        return (
            <main className="min-h-screen flex items-center justify-center bg-bg text-text p-4">
                <Card className="max-w-md w-full">
                    <CardHeader>
                        <CardTitle>{t('remoteLogin.title')}</CardTitle>
                        <CardDescription>{t('remoteLogin.body')}</CardDescription>
                    </CardHeader>
                    <CardContent>
                        <Button onClick={() => navigateToLogin(loginPath)}>{t('remoteLogin.action')}</Button>
                    </CardContent>
                </Card>
            </main>
        );
    }

    return <div className="min-h-screen flex items-center justify-center bg-bg text-text">{t('common.loading')}</div>;
};

const ServiceMigratingGate = () => {
    const { t } = useTranslation();
    return (
        <main
            role="status"
            data-database-migrating=""
            className="min-h-screen flex items-center justify-center bg-bg text-text p-4"
        >
            <Card className="max-w-md w-full">
                <CardHeader>
                    <CardTitle className="flex items-center gap-2">
                        <StatusDot tone="connecting" />
                        <span>{t('common.starting')}</span>
                    </CardTitle>
                    <CardDescription>{t('common.databaseMigrating')}</CardDescription>
                </CardHeader>
            </Card>
        </main>
    );
};

const RemoteAuthorizationGate = ({
    state,
    onRetry,
}: {
    state: 'revoked' | 'unavailable';
    onRetry: () => void;
}) => {
    const { t } = useTranslation();
    return (
        <main className="min-h-screen flex items-center justify-center bg-bg text-text p-4">
            <Card className="max-w-md w-full">
                <CardHeader>
                    <CardTitle>{t(`remoteAuthorization.${state}.title`)}</CardTitle>
                    <CardDescription>{t(`remoteAuthorization.${state}.body`)}</CardDescription>
                </CardHeader>
                {state === 'unavailable' ? (
                    <CardContent>
                        <Button onClick={onRetry}>{t('remoteAuthorization.retry')}</Button>
                    </CardContent>
                ) : null}
            </Card>
        </main>
    );
};

// Server error codes (from the Web UI's enforce_remote_access_cookie guard)
// that mean the control UI is reachable but is refusing THIS request on
// policy grounds — a disallowed entry host, or broken remote-access config —
// NOT that the instance is unconfigured. They must surface as an explicit
// "access blocked" screen; routing them to the setup wizard (the old
// catch-all) is what made a host mismatch look like a fresh install.
//
// Reachability: host_mismatch (the common case — opening a raw LAN/Tailscale
// setup_host while the tunnel is on) makes /api/session report {remote:false},
// so it reaches this catch directly. For a Host that matches the public remote
// URL, an unauthenticated session is classified remote-login-required *before*
// /api/config is fetched, so the disabled / session_secret_missing codes are
// hit mainly when an already-authenticated session loses remote access. Telling
// those host-matching-but-disabled visitors apart from "just log in" would need
// /api/session to carry the block reason — tracked as a follow-up.
const ACCESS_BLOCKED_CODES = new Set<string>([
    'remote_access_host_mismatch',
    'remote_access_config_unavailable',
    'remote_access_public_url_invalid',
    'remote_access_disabled',
    'remote_access_session_secret_missing',
    'remote_access_credentials_corrupt',
]);

// Return the blocking code when a failed config/session fetch is a recognized
// remote-access policy block, else null. A 401/403 also counts: the session
// probe said we were fine, yet the config endpoint still refused us — that is
// "no permission", not "needs setup".
const accessBlockedCode = (error: unknown): string | null => {
    if (error instanceof ApiError) {
        if (error.code && ACCESS_BLOCKED_CODES.has(error.code)) return error.code;
        if (error.status === 401 || error.status === 403) return error.code ?? 'forbidden';
    }
    return null;
};

type GuardStatus =
    | 'loading'
    | 'ready'
    | 'needs-setup'
    | 'remote-login-required'
    | 'authorization-revoked'
    | 'authorization-unavailable'
    | 'access-blocked'
    | 'service-migrating'
    | 'service-starting';

function startupErrorKind(failure: unknown): 'migrating' | 'starting' | null {
    const code = (failure as { code?: unknown } | null)?.code;
    if (code === 'database_migrating') return 'migrating';
    if (code === 'service_starting' || code === 'controller_unavailable') return 'starting';
    return null;
}

const notificationClickPath = (value: unknown): string | null => {
    if (typeof value !== 'string' || !value.startsWith('/')) return null;
    try {
        const parsed = new URL(value, window.location.origin);
        if (parsed.origin !== window.location.origin) return null;
        return parsed.pathname + parsed.search + parsed.hash;
    } catch {
        return null;
    }
};

const WebPushNotificationNavigator = () => {
    const navigate = useNavigate();

    useEffect(() => {
        const launchNavigation = createWebPushLaunchNavigation(takeResumedWebPushLaunchPath, navigate);

        const onMessage = (event: MessageEvent) => {
            const data = event.data;
            if (!data || typeof data !== 'object' || data.type !== 'vibe.notification-click') return;
            const path = notificationClickPath(data.url);
            if (path) {
                launchNavigation.notificationClick(path);
            }
        };

        const unsubscribeResume = onPageReactivated(() => launchNavigation.reactivated());
        const hasServiceWorker = 'serviceWorker' in navigator;
        if (hasServiceWorker) {
            navigator.serviceWorker.addEventListener('message', onMessage);
        }
        const unsubscribeNative = onNativePushOpened((path) => {
            launchNavigation.notificationClick(path);
        });
        return () => {
            launchNavigation.dispose();
            unsubscribeResume();
            unsubscribeNative();
            if (hasServiceWorker) {
                navigator.serviceWorker.removeEventListener('message', onMessage);
            }
        };
    }, [navigate]);

    return null;
};

/** The App's first recheck after an unreachable instance, doubling up to
 * the last value: each failed read can put up an error toast. */
const UNREACHABLE_RECHECK_MS = [15_000, 30_000, 60_000, 120_000];

// A signal (an authority change, the end of an outage) asks the guard to check
// again. That check runs behind the mounted shell, and no more than this many
// start in the window: a signal that keeps coming must not become a recheck, or
// a remount, per signal. One past the limit is held, said as the unavailable
// state, and followed once when the window frees.
const SIGNAL_RECHECK_LIMIT = 3;
const SIGNAL_RECHECK_WINDOW_MS = 60_000;

/** What a session answer grants, without the expiry that slides on every read. */
function authorityOf(session: SessionInfo | null): string {
    if (!session) return '';
    return JSON.stringify(session, (key, value: unknown) => {
        // Experimental UI switches turn over in the mounted shell, with what stands in an input.
        if (key === 'session_expires_at' || key === 'topic_list' || key === 'revise_latest') return undefined;
        // Grants nothing: whose language the page shows (AppShell). A session kept by an earlier version lacks it.
        if (key === 'owns_instance') return undefined;
        // On a local owner session, clearing or changing a binding only updates instance_kind
        // while local owner capabilities stay unchanged; update context in place without remounting open dialogs.
        if (key === 'instance_kind' && !session.remote) return undefined;
        if (!value || typeof value !== 'object' || Array.isArray(value)) return value;
        return Object.fromEntries(Object.entries(value).sort(([a], [b]) => (a < b ? -1 : 1)));
    });
}

/** A session read that could not reach the instance, as opposed to an
 * answer from it: a network failure, a timeout, or a 5xx (a down tunnel
 * answers 530). */
function isUnreachable(failure: unknown): boolean {
    if (failure instanceof TypeError) return true;
    if (failure instanceof Error && (failure.name === 'AbortError' || failure.name === 'TimeoutError')) {
        return true;
    }
    const status = (failure as { status?: unknown } | null)?.status;
    return typeof status === 'number' && status >= 500;
}

// Wrapper to check if setup is needed.
//
// Validation is global (auth session + setup state), so we only run it
// once per mount (plus when ``bypassSetupGuard`` flips for the logs /
// diagnostics escape hatches). Earlier versions re-ran on every URL
// change and reset the layout to a "Loading..." div while the two API
// calls round-tripped — that made every sidebar click feel like a full
// page reload because ``<AppShell>`` got unmounted and re-mounted.
/** Whether a live `/api/session` answer names the same reader as a replayed
 *  boot page. When one side carries no `home_mark` (for example an older local
 *  record replayed on this computer before a marked answer), compare only the
 *  person so the same reader's page is not remounted once after an update. */
function sameReplayedReader(previous: SessionInfo | null, next: SessionInfo): boolean {
    if (!previous) return true;
    if (previous.remote !== next.remote) return false;
    if (!previous.remote && !next.remote) {
        const prevMark = previous.home_mark?.trim() || null;
        const nextMark = next.home_mark?.trim() || null;
        if (prevMark && nextMark && prevMark !== nextMark) return false;
        return (previous.author_id ?? '') === (next.author_id ?? '');
    }
    if (!previous.remote || !next.remote) return false;
    if (!previous.authenticated || !next.authenticated) return previous.authenticated === next.authenticated;
    const prevMark = previous.authorization_state === 'current' ? (previous.home_mark?.trim() || null) : null;
    const nextMark = next.authorization_state === 'current' ? (next.home_mark?.trim() || null) : null;
    if (prevMark && nextMark && prevMark !== nextMark) return false;
    const prevId = (previous.authorization_state === 'current' ? previous.author_id : null)
        ?? (previous.sub ? `remote:${previous.sub}` : null);
    const nextId = (next.authorization_state === 'current' ? next.author_id : null)
        ?? (next.sub ? `remote:${next.sub}` : null);
    if (prevId && nextId) return prevId === nextId;
    return previous.email === next.email;
}

export const AuthGuard = ({ children }: { children: ReactNode }) => {
    const { getConfig, getAuthSession } = useApi();
    const { t } = useTranslation();
    const observedReadiness = useServiceReadiness();
    const observedReadinessRef = useRef(observedReadiness);
    const prevObservedStateRef = useRef(observedReadiness.state);
    // Set when a startup/migration gate reaches its wall-clock ceiling so the
    // follow-up auth check falls back to normal AuthGuard behaviour instead of
    // re-entering the gate indefinitely.
    const startupGateTimedOutRef = useRef(false);
    const location = useLocation();
    const guardTarget = location.pathname + location.search;
    const [standaloneAppTab] = useState(() => isNativeAppWindow() || isStandaloneAppTab(location.search));
    // A cold start with a recent confirmed outcome renders the shell from it
    // right away and lets the first check below confirm or tear it down
    // (docs/plans/web-ui-local-cache.md section 4.5). Without one, the guard
    // waits for the server as it always has.
    const [bootSession] = useState(() => readBootSession());
    const provisionalRef = useRef(bootSession !== null);
    // The App's session check could not reach the instance: it runs again
    // when the network or the page comes back.
    const [awaitingReconnect, setAwaitingReconnect] = useState(false);
    // Consecutive unreachable checks, for the recheck's backoff.
    const unreachableChecksRef = useRef(0);
    const [provisional, setProvisional] = useState(bootSession !== null);
    // Bumped by every terminal authorization signal (revoked, login required).
    // A check that started before one can still answer ``ready``; it must not
    // replace the gate the signal put up, nor record the reader again.
    const terminalSignalRef = useRef(0);
    const [guardStatus, setGuardStatus] = useState<GuardStatus>(() => (bootSession ? 'ready' : 'loading'));
    const [blockedCode, setBlockedCode] = useState<string | null>(null);
    const [authCheckVersion, setAuthCheckVersion] = useState(0);
    const [authorizationSession, setAuthorizationSession] = useState<SessionInfo | null>(bootSession);
    const [authorizationUnavailable, setAuthorizationUnavailable] = useState(false);
    const [setupModelHubAllowed, setSetupModelHubAllowed] = useState(false);
    const authorizationUnavailableRef = useRef(false);
    // The next check was asked for by a signal; when such checks started.
    const signalRecheckRef = useRef(false);
    const signalRechecksRef = useRef<number[]>([]);
    const heldSignalTimerRef = useRef<number | null>(null);
    // What is on screen, for a check that runs behind it: the guard's status
    // and the authority the shell was mounted under.
    const guardStatusRef = useRef(guardStatus);
    const mountedAuthorityRef = useRef(authorityOf(bootSession));
    const mountedSessionRef = useRef<SessionInfo | null>(bootSession);
    // An outage ended: reads that failed in it are owed one fresh mount.
    const remountOwedRef = useRef(false);
    // Bumped to mount the shell again, once.
    const [shellEpoch, setShellEpoch] = useState(0);
    const bypassSetupGuard = isSetupCheckBypassed(location.pathname);
    const setupRedirectExempt = isSetupRedirectExempt(location.pathname);
    // Re-validate only when crossing the setup boundary, not on every
    // route change. The wizard completes by saving config and navigating
    // off /setup; that pathname flip re-runs the effect so the stale
    // `needs-setup` status refreshes to `ready` instead of bouncing the
    // user straight back to /setup.
    // A setup-visit Settings section opened over the wizard is still the same
    // setup visit. Keep the wizard mounted so closing Settings returns to its
    // current step.
    const settingsOverSetup = SETUP_VISIT_SETTINGS_PATHS.has(location.pathname)
        && settingsOverlayOriginFromState(location.state)?.location.pathname === '/setup';
    const isSetupRoute = location.pathname === '/setup' || settingsOverSetup;
    const previousIsSetupRouteRef = useRef(isSetupRoute);

    useEffect(() => {
        previousIsSetupRouteRef.current = isSetupRoute;
    }, [isSetupRoute]);

    // Declared before the check below, so that check reads what this render shows.
    // Layout effect: an experiment event firing right after commit must see `'ready'`.
    useLayoutEffect(() => {
        guardStatusRef.current = guardStatus;
    }, [guardStatus]);

    useEffect(() => () => {
        if (heldSignalTimerRef.current !== null) window.clearTimeout(heldSignalTimerRef.current);
    }, []);

    const retryNow = () => {
        // Asked for by the reader: never held.
        signalRechecksRef.current = [];
        if (heldSignalTimerRef.current !== null) window.clearTimeout(heldSignalTimerRef.current);
        heldSignalTimerRef.current = null;
        reportRemoteAuthorizationState('changed');
    };

    useEffect(() => {
        // A terminal signal settles the guard as surely as a check does.
        const settleOnTerminalSignal = () => {
            setAwaitingReconnect(false);
            terminalSignalRef.current += 1;
            provisionalRef.current = false;
            setProvisional(false);
        };
        const onRemoteAuthRequired = () => {
            settleOnTerminalSignal();
            setGuardStatus('remote-login-required');
        };
        const onRemoteAuthorizationState = (event: Event) => {
            const state = (event as CustomEvent<{ state?: RemoteAuthorizationState }>).detail?.state;
            if (state === 'revoked') {
                settleOnTerminalSignal();
                authorizationUnavailableRef.current = false;
                setAuthorizationUnavailable(false);
                setGuardStatus('authorization-revoked');
            } else if (state === 'unavailable') {
                // This listener can still hold the previous guardStatus until its
                // dependency effect re-runs, so track recovery independently.
                authorizationUnavailableRef.current = true;
                if (guardStatus === 'ready') {
                    setAuthorizationUnavailable(true);
                } else {
                    setGuardStatus('authorization-unavailable');
                }
            } else if (state === 'current') {
                if (authorizationUnavailableRef.current || guardStatus === 'authorization-unavailable') {
                    recheckOnSignal('recovered');
                } else if (heldSignalTimerRef.current === null) {
                    setAuthorizationUnavailable(false);
                }
            } else if (state === 'changed') {
                // A change that arrives during an outage ends it, if the check answers.
                recheckOnSignal(authorizationUnavailableRef.current ? 'recovered' : 'changed');
            }
        };
        const recheckOnSignal = (cause: 'changed' | 'recovered') => {
            // Not the wall clock: one that steps back would stretch the hold by the step.
            const now = performance.now();
            const recent = signalRechecksRef.current.filter((at) => now - at < SIGNAL_RECHECK_WINDOW_MS);
            signalRechecksRef.current = recent;
            if (recent.length >= SIGNAL_RECHECK_LIMIT) {
                if (heldSignalTimerRef.current === null) {
                    console.warn('[AuthGuard] authorization signals held', { cause, started: recent.length, windowMs: SIGNAL_RECHECK_WINDOW_MS });
                    heldSignalTimerRef.current = window.setTimeout(() => {
                        heldSignalTimerRef.current = null;
                        window.dispatchEvent(new CustomEvent(REMOTE_AUTH_STATE_EVENT, { detail: { state: 'changed' } }));
                    }, recent[0] + SIGNAL_RECHECK_WINDOW_MS - now);
                }
                // Said over a mounted shell; a gate or the first load stays as it
                // is. Held is not an outage: no read failed, so no remount is owed.
                if (guardStatus === 'ready') setAuthorizationUnavailable(true);
                return;
            }
            recent.push(now);
            authorizationUnavailableRef.current = false;
            setAuthorizationUnavailable(false);
            if (cause === 'recovered') remountOwedRef.current = true;
            signalRecheckRef.current = true;
            setAuthCheckVersion((version) => version + 1);
        };
        window.addEventListener(REMOTE_AUTH_REQUIRED_EVENT, onRemoteAuthRequired);
        window.addEventListener(REMOTE_AUTH_STATE_EVENT, onRemoteAuthorizationState);
        return () => {
            window.removeEventListener(REMOTE_AUTH_REQUIRED_EVENT, onRemoteAuthRequired);
            window.removeEventListener(REMOTE_AUTH_STATE_EVENT, onRemoteAuthorizationState);
        };
    }, [guardStatus]);

    // Which experiments are on is part of the session: read it again, behind the
    // shell. Two changes in a row are two checks, and only the last one counts.
    useEffect(() => {
        const onExperimentsChanged = () => {
            if (guardStatusRef.current !== 'ready') return;
            signalRecheckRef.current = true;
            setAuthCheckVersion((version) => version + 1);
        };
        window.addEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);
        return () => window.removeEventListener(EXPERIMENTS_CHANGED_EVENT, onExperimentsChanged);
    }, []);

    useEffect(() => {
        if (guardStatus !== 'remote-login-required' || !shouldDeferRemoteAuthRedirect()) return;

        let recheckStarted = false;
        return onPageReactivated(() => {
            if (recheckStarted) return;
            recheckStarted = true;
            setAuthCheckVersion((version) => version + 1);
        });
    }, [guardStatus]);

    useEffect(() => {
        let cancelled = false;
        const signalAtStart = terminalSignalRef.current;
        // A sign-out in any tab while this check is out voids what it answers.
        const bootGeneration = bootSessionGeneration();
        const superseded = () => cancelled || terminalSignalRef.current !== signalAtStart;

        // Reset to loading while (re)validating. On the setup-boundary
        // re-run this prevents a one-frame bounce: a stale `needs-setup`
        // on a non-/setup route would otherwise redirect to /setup before
        // the fresh config resolves. Showing Loading for that single
        // transition is fine — it's the setup boundary, not every nav.
        // The one exception is the first check behind a provisional shell:
        // that check is what confirms the shell, so it runs behind it.
        // So does a check a signal asked for while the shell is up: the shell
        // stays through it, and is replaced only by what the check answers.
        const signalAsked = signalRecheckRef.current;
        signalRecheckRef.current = false;
        const startupGateTimedOut = startupGateTimedOutRef.current;
        startupGateTimedOutRef.current = false;
        // What a signal asks about is the state after it. A read already on its
        // way may carry the answer from before, so this check never joins one.
        if (signalAsked) invalidateInFlightGets();
        // A replayed shell is not a confirmed one: its first check keeps the replay's own rules.
        const behindShell = signalAsked && guardStatusRef.current === 'ready' && !provisionalRef.current;
        const behindReplay = provisionalRef.current;
        let remountedForReplay = false;
        const settleReady = (session: SessionInfo) => {
            // Mounted again only where what it rendered may no longer hold: the
            // authority differs, or an outage its reads failed in has ended.
            const authority = authorityOf(session);
            const otherReaderThanReplayed =
                behindReplay && !remountedForReplay && !sameReplayedReader(mountedSessionRef.current, session);
            if (otherReaderThanReplayed || (behindShell && (remountOwedRef.current || authority !== mountedAuthorityRef.current))) {
                setShellEpoch((epoch) => epoch + 1);
            }
            remountOwedRef.current = false;
            mountedAuthorityRef.current = authority;
            mountedSessionRef.current = session;
            setGuardStatus('ready');
        };
        if (!provisionalRef.current && !behindShell) setGuardStatus('loading');
        setSetupModelHubAllowed(false);
        setAwaitingReconnect(false);
        // Whether this check runs behind the replayed shell (it clears the
        // flag as soon as the session answers, before the setup check).

        const commitAuthorizationSession = (session: SessionInfo): void => {
            if (
                behindReplay
                && !remountedForReplay
                && (!session.remote || (session.authenticated && session.authorization_state === 'current'))
                && !sameReplayedReader(mountedSessionRef.current, session)
            ) {
                remountedForReplay = true;
                setShellEpoch((epoch) => epoch + 1);
            }
            provisionalRef.current = false;
            setProvisional(false);
            setAuthorizationSession(session);
        };

        checkRemoteAuthForPath(location.pathname, getAuthSession).then(async ({ session, loginRequired, checkSetup }) => {
            if (superseded()) return;
            const unavailable = session.remote && session.authenticated && session.authorization_state === 'unavailable';
            // Behind a mounted shell, no verdict is not a new session: the shell keeps its own.
            if (!(behindShell && unavailable)) {
                commitAuthorizationSession(session);
            } else {
                provisionalRef.current = false;
                setProvisional(false);
            }
            if (loginRequired) {
                forgetBootSession();
                setGuardStatus('remote-login-required');
                return null;
            }
            if (
                session.remote
                && session.authenticated
                && session.authorization_state === 'revoked'
            ) {
                forgetBootSession();
                setGuardStatus('authorization-revoked');
                return null;
            }
            if (unavailable) {
                if (!behindShell && !startupGateTimedOut && observedReadinessRef.current.migrating) {
                    setGuardStatus('service-migrating');
                    return null;
                }
                forgetBootSession();
                if (!behindShell) setGuardStatus('authorization-unavailable');
                reportRemoteAuthorizationState('unavailable');
                return null;
            }
            if (
                session.remote
                && session.authenticated
                && session.authorization_state === 'current'
                && !session.capabilities.can_manage_instance
            ) {
                recordBootSession(session, Date.now(), bootGeneration);
                unreachableChecksRef.current = 0;
                settleReady(session);
                return null;
            }
            if (!checkSetup) {
                settleReady(session);
                return null;
            }
            return getConfig().then(config => {
                if (superseded()) return;
                // Only successful config/session reads can grant this narrow
                // setup repair route. Unlike Diagnostics it is not a bypass.
                setSetupModelHubAllowed(Boolean(config?.mode
                    && 'capabilities' in session && session.capabilities?.can_manage_instance));
                if (!isSetupComplete(config)) {
                    forgetBootSession();
                    setGuardStatus('needs-setup');
                    return;
                }
                recordBootSession(session, Date.now(), bootGeneration);
                unreachableChecksRef.current = 0;
                settleReady(session);
            });
        }).catch(async (error) => {
            if (superseded()) return;
            // 503 remote_access_credentials_corrupt from /api/session is a
            // definitive answer that the saved binding cannot be read, not an
            // unreachable server or an unconfigured install.
            if (error instanceof ApiError && error.code === 'remote_access_credentials_corrupt') {
                provisionalRef.current = false;
                setProvisional(false);
                forgetBootSession();
                console.warn('[AuthGuard] access blocked', error);
                setBlockedCode(error.code);
                setGuardStatus('access-blocked');
                return;
            }
            // In the App the shell may be the instance's last page from the
            // App's cache. While it is the replayed (provisional) shell, a
            // check that could not reach the instance (no network, a timeout,
            // a 5xx such as a down tunnel's 530) is no answer: the shell stays
            // and the check runs again (see `awaitingReconnect`). Setup and
            // every gate follow only from an answer.
            const keepsReplayWhenUnreachable = behindReplay && isNativeShell();
            // The replay stays provisional through the retry: until it answers,
            // nothing has confirmed or replaced the replayed capabilities.
            let retryFailure: unknown = null;
            const authCheck = await checkRemoteAuthForPath(location.pathname, getAuthSession)
                .catch((failure: unknown) => { retryFailure = failure; return null; });
            if (superseded()) return;
            if (
                !authCheck
                && keepsReplayWhenUnreachable
                // Both the first failure and the retry: an answer already
                // received (a refusal, a missing config) is never overridden.
                && isUnreachable(error)
                && isUnreachable(retryFailure)
            ) {
                // The session-success path may have settled it already.
                provisionalRef.current = true;
                setProvisional(true);
                setAwaitingReconnect(true);
                return;
            }
            const retryUnavailable = Boolean(authCheck?.session.remote && authCheck.session.authenticated
                && authCheck.session.authorization_state === 'unavailable');
            if (authCheck?.session && !(behindShell && retryUnavailable)) {
                commitAuthorizationSession(authCheck.session);
            } else {
                provisionalRef.current = false;
                setProvisional(false);
            }
            if (authCheck?.loginRequired) {
                forgetBootSession();
                setGuardStatus('remote-login-required');
                return;
            }
            if (
                authCheck?.session.remote
                && authCheck.session.authenticated
                && authCheck.session.authorization_state === 'revoked'
            ) {
                forgetBootSession();
                setGuardStatus('authorization-revoked');
                return;
            }
            if (retryUnavailable) {
                if (!behindShell && !startupGateTimedOut && observedReadinessRef.current.migrating) {
                    setGuardStatus('service-migrating');
                    return;
                }
                forgetBootSession();
                if (!behindShell) setGuardStatus('authorization-unavailable');
                reportRemoteAuthorizationState('unavailable');
                return;
            }
            if (authCheck && !authCheck.checkSetup) {
                settleReady(authCheck.session);
                return;
            }
            if (behindShell && isUnreachable(error) && (authCheck || isUnreachable(retryFailure))) {
                // The shell was confirmed before the signal, and a check that
                // did not reach the instance has not said otherwise: it stays,
                // with the unavailable notice, and is checked again from there.
                reportRemoteAuthorizationState('unavailable');
                return;
            }
            if (keepsReplayWhenUnreachable && authCheck?.checkSetup && isUnreachable(error)) {
                // The session answered on the retry, but the setup check
                // that failed (its session or config read) never reached the
                // instance: still no setup answer.
                provisionalRef.current = true;
                setProvisional(true);
                setAwaitingReconnect(true);
                return;
            }
            // A 5xx or network error while the service is starting or migrating
            // its database is not an unconfigured instance: stay out of /setup
            // and re-run the auth/setup check once startup settles (bounded by
            // the gate ceiling so a hung startup eventually falls back).
            const directStartup = startupGateTimedOut
                ? null
                : (startupErrorKind(error) ?? startupErrorKind(retryFailure));
            if (!startupGateTimedOut && (directStartup || isUnreachable(error))) {
                const currentReadiness = observedReadinessRef.current;
                let startupKind: 'migrating' | 'starting' | null = directStartup
                    ?? (currentReadiness.migrating
                        ? 'migrating'
                        : currentReadiness.state === 'restarting'
                            ? 'starting'
                            : null);
                if (!startupKind && isUnreachable(error)) {
                    const probed = await probeServiceReadiness();
                    if (superseded()) return;
                    if (probed.migrating) startupKind = 'migrating';
                    else if (probed.state === 'restarting') startupKind = 'starting';
                }
                if (startupKind) {
                    setGuardStatus(startupKind === 'migrating' ? 'service-migrating' : 'service-starting');
                    return;
                }
            }
            // Blocked or needs setup: a gate either way.
            forgetBootSession();
            const retryCorrupt = retryFailure instanceof ApiError && retryFailure.code === 'remote_access_credentials_corrupt'
                ? retryFailure.code
                : null;
            const blocked = accessBlockedCode(error) ?? retryCorrupt;
            if (blocked) {
                // Server is up and the session probe was fine, but it refused
                // the config read on policy grounds (e.g. the entry host isn't
                // allowed while remote access is on). Say so explicitly instead
                // of bouncing the visitor to /setup as if nothing is configured.
                console.warn('[AuthGuard] config access blocked', error);
                setBlockedCode(blocked);
                setGuardStatus('access-blocked');
                return;
            }
            console.error('[AuthGuard] setup check failed', error);
            // If fetch fails for local/non-remote use (e.g. config doesn't exist),
            // setup is needed. Remote 401s are handled by the session branch above.
            setGuardStatus('needs-setup');
        });

        return () => {
            cancelled = true;
        };
        // ``isSetupRoute`` (not ``guardTarget``) is the only route signal
        // in deps: re-validate when entering/leaving /setup so wizard
        // completion clears the stale needs-setup status, while ordinary
        // sidebar navigation never re-runs (which would re-mount the
        // shell behind the Loading state).
    }, [authCheckVersion, bypassSetupGuard, setupRedirectExempt, isSetupRoute, getConfig, getAuthSession]);

    // In the App, a check that could not reach the instance runs again when
    // the network or the page comes back (see the check above).
    useEffect(() => {
        if (!awaitingReconnect) return undefined;
        const recheck = () => {
            setAwaitingReconnect(false);
            setAuthCheckVersion((version) => version + 1);
        };
        window.addEventListener('online', recheck);
        const stopReactivation = onPageReactivated(recheck);
        // A down tunnel never fires `online`: also once more after a while.
        const delay = UNREACHABLE_RECHECK_MS[
            Math.min(unreachableChecksRef.current, UNREACHABLE_RECHECK_MS.length - 1)
        ];
        unreachableChecksRef.current += 1;
        const timer = window.setTimeout(recheck, delay);
        return () => {
            window.removeEventListener('online', recheck);
            stopReactivation();
            window.clearTimeout(timer);
        };
    }, [awaitingReconnect]);

    // A route exempt from the setup redirect still needs a session: without one
    // its capabilities would read as denied. When the first probe found none
    // (the Runtime was unreachable), check again each time the page comes back.
    const awaitingExemptSession = setupRedirectExempt && guardStatus === 'needs-setup' && !authorizationSession;
    useEffect(() => {
        if (!awaitingExemptSession) return undefined;
        return onPageReactivated(() => setAuthCheckVersion((version) => version + 1));
    }, [awaitingExemptSession]);

    // Keep observedReadinessRef fresh for async handlers and re-run AuthGuard
    // automatically once a service start or database migration settles.
    useEffect(() => {
        observedReadinessRef.current = observedReadiness;
        const prev = prevObservedStateRef.current;
        prevObservedStateRef.current = observedReadiness.state;
        if (guardStatus !== 'service-migrating' && guardStatus !== 'service-starting') return undefined;
        if ((prev === 'migrating' || prev === 'restarting') && (observedReadiness.state === 'ready' || observedReadiness.state === 'stopped')) {
            const timer = window.setTimeout(() => {
                setAuthCheckVersion((version) => version + 1);
            }, 0);
            return () => window.clearTimeout(timer);
        }
        return undefined;
    }, [guardStatus, observedReadiness]);

    useEffect(() => {
        if (guardStatus !== 'service-migrating' && guardStatus !== 'service-starting') return undefined;
        let cancelled = false;
        let timer: number | undefined;
        const startedAt = Date.now();
        const ceilingMs = guardStatus === 'service-migrating'
            ? MIGRATING_CEILING_MS
            : SERVICE_STARTING_GATE_CEILING_MS;
        const poll = async () => {
            if (cancelled) return;
            if (Date.now() - startedAt >= ceilingMs) {
                startupGateTimedOutRef.current = true;
                setAuthCheckVersion((version) => version + 1);
                return;
            }
            const probed = await probeServiceReadiness();
            if (cancelled) return;
            if (probed.migrating) {
                if (guardStatus !== 'service-migrating') setGuardStatus('service-migrating');
            } else if (probed.state === 'restarting') {
                // Controller is still coming up right after migration; keep polling fast.
            } else if (probed.state === 'ready' || probed.state === 'stopped' || probed.healthOk) {
                setAuthCheckVersion((version) => version + 1);
                return;
            }
            const remainingMs = ceilingMs - (Date.now() - startedAt);
            if (remainingMs <= 0) {
                startupGateTimedOutRef.current = true;
                setAuthCheckVersion((version) => version + 1);
                return;
            }
            timer = window.setTimeout(() => void poll(), Math.min(SERVICE_READINESS_FAST_POLL_MS, remainingMs));
        };
        timer = window.setTimeout(() => void poll(), SERVICE_READINESS_FAST_POLL_MS);
        const onWake = () => {
            window.clearTimeout(timer);
            void poll();
        };
        window.addEventListener('online', onWake);
        const stopReactivation = onPageReactivated(onWake);
        return () => {
            cancelled = true;
            window.clearTimeout(timer);
            window.removeEventListener('online', onWake);
            stopReactivation();
        };
    }, [guardStatus]);

    // `/pet` is a transparent native window. An opaque loading surface would
    // show as a solid square for the whole recheck; leave the frame empty.
    const guardLoading = setupRedirectExempt
        ? null
        : standaloneAppTab && isStandaloneAppRoutePath(location.pathname)
            ? <div className="h-[var(--app-shell-h)]"><AppBodyLoading /></div>
            : <BootSkeleton />;

    const effectiveGuardStatus: GuardStatus =
        guardStatus === 'service-starting' && observedReadiness.migrating
            ? 'service-migrating'
            : guardStatus;

    if (effectiveGuardStatus === 'loading' || effectiveGuardStatus === 'service-starting') {
        return guardLoading;
    }
    if (effectiveGuardStatus === 'service-migrating') {
        return setupRedirectExempt ? null : <ServiceMigratingGate />;
    }
    if (guardStatus === 'remote-login-required') {
        return <RemoteLoginGate target={guardTarget} />;
    }
    if (guardStatus === 'authorization-revoked') {
        return (
            <RemoteAuthorizationGate
                state="revoked"
                onRetry={() => undefined}
            />
        );
    }
    if (guardStatus === 'authorization-unavailable') {
        return (
            <RemoteAuthorizationGate
                state="unavailable"
                onRetry={retryNow}
            />
        );
    }
    if (guardStatus === 'access-blocked') {
        return (
            <ErrorBoundary variant="page" onError={LazyAccessBlocked.reset}>
                <Suspense fallback={guardLoading}>
                    <LazyAccessBlocked code={blockedCode} />
                </Suspense>
            </ErrorBoundary>
        );
    }
    if (guardStatus === 'needs-setup' && !bypassSetupGuard && !setupRedirectExempt) {
        // Model Hub keeps its own grant; General needs only the wizard beneath it.
        if (authorizationSession && (location.pathname === '/setup'
            || (settingsOverSetup && location.pathname !== MODEL_HUB_SETTINGS_PATH)
            || (location.pathname === MODEL_HUB_SETTINGS_PATH && setupModelHubAllowed))) {
            return <InstanceAuthorizationProvider session={authorizationSession}>{children}</InstanceAuthorizationProvider>;
        }
        // A wizard finish navigates from /setup to / before the re-validation
        // effect can flip `guardStatus` to loading. Without this render-time
        // bridge, the stale setup-required state immediately redirects back to
        // /setup, so the first finish appears to "not take" even though the
        // config was already saved with setup_completed=true.
        //
        // Reading a ref during render is normally wrong because the component
        // will not re-render when it changes. Here that is the intent: this
        // branch only bridges the single frame before the re-validation effect
        // (which owns the re-render) flips `guardStatus` to loading.
        // eslint-disable-next-line react-hooks-js/refs -- Deliberate one-frame bridge; see above.
        if (previousIsSetupRouteRef.current) {
            return guardLoading;
        }
        return <Navigate to="/setup" replace />;
    }
    if (!authorizationSession) {
        // Diagnostics / Logs remain reachable before a session exists so an
        // unfinished install can still inspect doctor output. Once the session
        // lands, wrap it so AppShell does not treat the owner as denied.
        if (bypassSetupGuard) return children;
        return guardLoading;
    }
    return (
        <>
            <InstanceAuthorizationProvider key={shellEpoch} session={authorizationSession} provisional={provisional}>
                {children}
            </InstanceAuthorizationProvider>
            {authorizationUnavailable ? (
                <div
                    role="status"
                    className="fixed inset-x-3 bottom-3 z-[100] mx-auto flex max-w-xl items-center justify-between gap-3 border border-edge bg-popover px-3 py-2 text-sm text-text shadow-elevation-2"
                >
                    <span>{t('remoteAuthorization.unavailable.body')}</span>
                    <Button
                        size="sm"
                        variant="secondary"
                        onClick={retryNow}
                    >
                        {t('remoteAuthorization.retry')}
                    </Button>
                </div>
            ) : null}
        </>
    );
};

// Brief fallback while a lazy Apps route chunk loads (the pages render their own
// loading state once mounted).
const AppsRouteFallback = () => {
  const { t } = useTranslation();
  if (useStandaloneAppTab()) return <AppBodyLoading />;
  return <div className="grid min-h-[40vh] place-items-center text-[12px] text-muted">{t('common.loading')}</div>;
};

// /apps/library — the App Library route and the redirect target for the retired
// /admin/show-pages page. On desktop the Library is a workbench window, so open
// (or focus) it and hand back to the canvas; on mobile there are no windows, so
// render the Library body full-screen (the same component, on a phone app's page).
const LibraryRoute = () => {
  const isDesktop = useIsDesktop();
  const launchApp = useAppLaunch('library');
  const navigate = useNavigate();
  const location = useLocation();
  const handledRef = useRef(false);
  // The retired /admin/show-pages redirect carries ?view=pages so the Library
  // opens on the Show Pages inventory the bookmark asked for, not the Apps tab.
  const initialTab = new URLSearchParams(location.search).get('view') === 'pages' ? ('showpages' as const) : undefined;

  // Runs whether or not this surface is the live one — same handoff, and the same
  // reason, as ShowPageRoute: a command route runs when it is asked, not when it
  // is convenient. The manager withholds the foreground announcement from a
  // retired surface and the boundary diverts the redirect to it, so nothing here
  // reaches over the top of what the user is looking at.
  useEffect(() => {
    if (!isDesktop || handledRef.current) return;
    handledRef.current = true;
    void launchApp({ appId: 'library', params: { initialTab } }).then((outcome) => { if (outcome !== 'stale' && outcome !== 'unknown') navigate('/', { replace: true }); });
  }, [isDesktop, launchApp, navigate, initialTab, location.key]);

  if (isDesktop) return null; // transient: the effect hands back to the workbench canvas
  return (
    <PhoneAppPage appId="library">
      <Suspense fallback={<AppsRouteFallback />}>
        <LibraryAppBody initialTab={initialTab} />
      </Suspense>
    </PhoneAppPage>
  );
};

// Sets the browser tab title to "Avibe - <name>" from config (configured
// instance name, else system hostname). Config is cached in ApiContext, so this
// mount-time fetch is deduplicated with the AuthGuard's own config read.
const DocumentTitle = () => {
  const { getConfig } = useApi();
  useEffect(() => {
    // A native App window's title is the shell's window title; its page names it.
    if (isNativeAppWindow()) return;
    let cancelled = false;
    getConfig()
      .then((config) => {
        if (!cancelled) applyAppTitle(config);
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [getConfig]);
  return null;
};

// Installed iOS PWAs launch at the manifest's `/` start URL after iOS has
// evicted the process. Restore the last canonical app route only for that cold
// launch; later in-app navigation to `/` must still reach the workbench canvas.
const PwaRouteMemory = () => {
  const location = useLocation();
  const navigate = useNavigate();
  const restoreStartedRef = useRef(false);
  const [launch] = useState(() => {
    const iosStandalone = !isNativeShell() && isIosDevice() && isStandalonePwa();
    return {
      iosStandalone,
      locationKey: location.key,
      location,
      // Consume a launch handoff even when the browser honored openWindow's
      // exact route, so it cannot redirect a later resume.
      pendingNotificationPath: takePendingWebPushLaunchPath(),
    };
  });
  const [launchRestorePath, setLaunchRestorePath] = useState<string | null | undefined>(
    launch.iosStandalone ? undefined : null,
  );
  const restoringLaunch =
    launchRestorePath !== undefined &&
    shouldRestorePwaLaunch(launchRestorePath, launch.locationKey, location);
  const restorePath = restoringLaunch ? launchRestorePath : null;

  useEffect(() => {
    if (!launch.iosStandalone) return;
    let active = true;
    launch.pendingNotificationPath.then((pendingPath) => {
      if (!active) return;
      setLaunchRestorePath(
        resolvePwaLaunchPath(true, launch.location, pendingPath ?? readLastPwaPath()),
      );
    });
    return () => {
      active = false;
    };
  }, [launch]);

  useEffect(() => {
    if (!launch.iosStandalone || launchRestorePath === undefined) return;
    // Do not overwrite the remembered destination before the one-shot restore
    // starts. Once it has, returning to this root is real user navigation and
    // must remember `/` instead of immediately restoring the old page again.
    if (restoringLaunch && !restoreStartedRef.current) return;

    writeLastPwaPath(location.pathname);
  }, [launch.iosStandalone, launchRestorePath, location.pathname, restoringLaunch]);

  // Keep the manifest root underneath the restored page. Replacing that first
  // entry strands a cold-launched PWA on the restored route: neither the chat
  // back button nor iOS's edge-swipe has an in-app history entry to return to.
  // The ref makes this one-shot even when the user later returns to the launch
  // entry and while React StrictMode replays effects in development.
  useEffect(() => {
    if (!restorePath || restoreStartedRef.current) return;
    restoreStartedRef.current = true;
    // A relaunch lands where the reader left, as iOS restores an app: no push.
    navigate(restorePath, { viewTransition: false });
  }, [navigate, restorePath]);

  return null;
};

const InstanceManageGate = ({ children }: { children: React.ReactNode }) => {
  const { capabilities, provisional } = useInstanceAuthorization();
  if (provisional) return null;
  if (!capabilities.can_manage_instance) return <Navigate to={SETTINGS_LANDING_PATH} replace />;
  return <>{children}</>;
};

const InstanceOwnerGate = ({ children }: { children: React.ReactNode }) => {
  const { capabilities, provisional } = useInstanceAuthorization();
  if (provisional) return null;
  if (!capabilities.is_instance_owner) return <Navigate to={SETTINGS_LANDING_PATH} replace />;
  return <>{children}</>;
};

const settingsRoute = () => (
  <Route path="/settings" element={<SettingsLayout />}>
    <Route index element={null} />
    <Route path="general" element={<SettingsGeneralPage />} />
    {/* Appearance was the theme page; General now owns the theme controls, so the
        alias follows them. Account keeps pointing at Messages, which still owns it. */}
    <Route path="appearance" element={<Navigate to="/settings/general" replace />} />
    <Route path="account" element={<Navigate to="/settings/messages" replace />} />
    <Route path="notifications" element={<SettingsNotificationsPage />} />
    <Route path="shortcuts" element={<SettingsShortcutsPage />} />
    <Route path="microphone" element={<SettingsMicrophonePage />} />
    <Route
      path="computer-use"
      element={<InstanceManageGate><SettingsComputerUsePage /></InstanceManageGate>}
    />
    <Route path="service" element={<SettingsServicePage />} />
    <Route path="platforms" element={<SettingsPlatformsPage />} />
    <Route path="platforms/groups" element={<ChannelList isPage />} />
    <Route path="platforms/users" element={<UserList />} />
    {/* 「设备」 keeps the old path: the claim's return and saved links point here. */}
    <Route path="remote-access" element={<DevicesPage />} />
    <Route path="remote-access/activity" element={<DevicesPage />} />
    <Route path="remote-access/connection" element={<ConnectionPage />} />
    <Route path="remote-access/connection/address" element={<ConnectionPage />} />
    <Route path="backends" element={<SettingsBackendsPage />} />
    <Route path="backends/opencode" element={<SettingsOpencodeProviderPage />} />
    <Route path="backends/claude" element={<SettingsClaudeProviderPage />} />
    <Route path="backends/codex" element={<SettingsCodexProviderPage />} />
    <Route path="backends/antigravity" element={<SettingsAntigravityProviderPage />} />
    <Route path="backends/vibey" element={<SettingsBackendPage backend="vibey" />} />
    <Route
      path="models"
      element={
        <ModelHubCapabilityGate>
          <Suspense fallback={<AppsRouteFallback />}>
            <SettingsModelsPage />
          </Suspense>
        </ModelHubCapabilityGate>
      }
    />
    <Route path="dependencies" element={<SettingsDependenciesPage />} />
    <Route path="messages" element={<SettingsMessagingPage />} />
    <Route path="diagnostics" element={<SettingsDiagnosticsPage />} />
    <Route path="diagnostics/logs" element={<SettingsLogsPage />} />
    <Route path="access" element={<PermissionsPage />} />
    <Route
      path="experimental"
      element={<InstanceManageGate><SettingsExperimentalPage /></InstanceManageGate>}
    />
    <Route
      path="experimental/source-filter"
      element={<InstanceManageGate><SettingsSourceFilterPage /></InstanceManageGate>}
    />
    <Route
      path="experimental/source-filter/log"
      element={<InstanceManageGate><SettingsSourceFilterLogPage /></InstanceManageGate>}
    />
    <Route
      path="experimental/source-filter/log/:entryId"
      element={<InstanceManageGate><SettingsSourceFilterLogPage /></InstanceManageGate>}
    />
    <Route
      path="experimental/source-filter/context"
      element={<InstanceManageGate><ContextRewriteSessionPickerPage /></InstanceManageGate>}
    />
    <Route
      path="experimental/source-filter/context/:sessionId"
      element={<InstanceManageGate><ContextRewritePage /></InstanceManageGate>}
    />
    <Route
      path="experimental/voicebox"
      element={<InstanceOwnerGate><SettingsVoiceboxPage /></InstanceOwnerGate>}
    />
    <Route
      path="experimental/topics"
      element={<Navigate to="/settings/experimental" replace />}
    />
  </Route>
);

const WorkbenchRouteSurface = () => {
  const navigate = useNavigate();
  const { readerPrincipal } = useInstanceAuthorization();
  // Keep mounting/focusing Search inside the tap so mobile keyboards can open.
  // This must use the data-route navigate: descendant <Routes> drop flushSync.
  const openSearch = () => { void navigate('/search', { flushSync: true }); };
  // Routed pages load on demand (routePages.ts). A navigation is a transition,
  // so while a page's code is still on its way this boundary keeps the current
  // screen up instead of a fallback; only the very first render, before any
  // page has drawn, shows the empty fallback.
  // Inside AuthGuard's instance/authorization lifetime, but above both routed
  // roots and the chat bootstrap: changing the visible chat is not signing out.
  return <AttachmentDownloads key={readerPrincipal} chatOnly><Suspense fallback={null}><SettingsOverlayRouteSurface
    fallbackElement={<Navigate to="/" replace />}
  >
    <Route path="/setup" element={<Wizard />} />
    <Route path="/setup/remote-access" element={<SetupRemoteAccess />} />

    {/* Workbench mode — `/` is the canvas root, the four Abilities entries
        (智能 `/agents`, 通讯录 `/contacts`, 技能 `/skills`, 保险库 `/vaults`)
        plus 定时和等待 (`/harness`) live alongside Inbox and Projects. */}
    <Route path="/" element={<Workbench />} />
    <Route path="/inbox" element={<InboxPage onOpenSearch={openSearch} />} />
    <Route path="/search" element={<SearchPage />} />
    <Route path="/agents" element={<AgentsRoute />} />
    <Route path="/contacts" element={<ContactsPage />} />
    <Route path="/contacts/:handle" element={<ContactsPage />} />
    <Route path="/balance/:id" element={<InstanceManageGate><ModelHubCapabilityGate><BalancePage /></ModelHubCapabilityGate></InstanceManageGate>} />
    <Route path="/skills" element={<SkillsPage />} />
    <Route path="/harness" element={<HarnessRoute />} />
    <Route path="/vaults" element={<VaultsPage />} />
    <Route path="/projects" element={<ProjectsPage />} />
    <Route path="/archived" element={<ArchivedChatsPage />} />
    <Route path="/topics/new" element={<RedirectNewTopic />} />
    <Route path="/topics/:place" element={<TopicsPlacePage />} />
    <Route path="/more" element={<Navigate to="/" replace />} />

    <Route path="/apps" element={<Navigate to="/apps/files" replace />} />
    <Route
      path="/apps/files"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="files"><AppsFileBrowserPage /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route
      path="/apps/terminal"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="terminal"><AppsTerminalPage /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route
      path="/apps/editor"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="editor"><AppsEditorPage /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route
      path="/apps/library"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="library"><LibraryRoute /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route
      path="/apps/models"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="models"><ModelHubAppBody /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route
      path="/apps/preview"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="preview" />
        </Suspense>
      }
    />
    <Route
      path="/apps/show/:sessionId"
      element={
        <Suspense fallback={<AppsRouteFallback />}>
          <StandaloneAppRoute appId="showpage"><ShowPageRoute /></StandaloneAppRoute>
        </Suspense>
      }
    />
    <Route path="/chat/:sessionId" element={<ChatPage />} />
    <Route path="/mobile/health/:requestId" element={<HealthLandingPage />} />

    {settingsRoute()}

    {LEGACY_SETTINGS_REDIRECTS.map(({ from, to }) => (
      <Route key={from} path={from} element={<LegacySettingsRedirectRoute to={to} />} />
    ))}
  </SettingsOverlayRouteSurface></Suspense></AttachmentDownloads>;
};

function RouterRoot() {
  return (
    <UnsavedChangesProvider>
      <DocumentTitle />
      <WebPushNotificationNavigator />
      <PwaRouteMemory />
      <PwaLoopbackLinkGuard />
      <Outlet />
    </UnsavedChangesProvider>
  );
}

const router = createBrowserRouter(
  createRoutesFromElements(
    <>
    <Route
      path="/pet"
      element={(
        <ErrorBoundary variant="page">
          <PetWindow>
            <AuthGuard>
              <BotsProvider>
                <Suspense fallback={null}><PetPage /></Suspense>
              </BotsProvider>
            </AuthGuard>
          </PetWindow>
        </ErrorBoundary>
      )}
    />
    <Route element={<ErrorBoundary variant="page"><RouterRoot /></ErrorBoundary>}>
      <Route
        element={(
          <AuthGuard>
            <BotsProvider>
              <BotHoldProvider>
                <TodosProvider>
                  <AppShell />
                </TodosProvider>
              </BotHoldProvider>
            </BotsProvider>
          </AuthGuard>
        )}
      >
        <Route path="*" element={<WorkbenchRouteSurface />} />
      </Route>
    </Route>
    </>,
  ),
);
// Phone push and pop, and the conversation cross-fade (docs/plans/web-ui-motion.md M5).
installNavigationMotion(router);
// The page the app opens on loads alongside the session check.
preloadInitialRoute();

// What the link in the mail about a new device opens, and what such a device shows while it waits. Neither has a sign-in, so
// they stand outside every provider below: those ask for what only a signed-in person gets, and the refusal would send him to sign in.
const OUTSIDE_PAGES = { '/new-device': NewDeviceLinkPage, '/new-device/wait': NewDeviceWaitPage, '/new-device/passkey': NewDevicePasskeyPage } as const;

function App() {
  const OutsidePage = OUTSIDE_PAGES[window.location.pathname.replace(/\/+$/, '') as keyof typeof OUTSIDE_PAGES];
  if (OutsidePage) {
    return (
      <ErrorBoundary variant="page">
        <ThemeProvider>
          <Suspense fallback={null}><OutsidePage /></Suspense>
        </ThemeProvider>
      </ErrorBoundary>
    );
  }
  return (
    // Outermost backstop — OUTSIDE every provider, so a crash in a provider itself is contained too
    // (the per-page and per-window boundaries handle granular containment inside). ThemeProvider sets
    // data-theme on <html>, so the fallback still picks up the theme even from out here.
    <ErrorBoundary variant="page">
    <ThemeProvider>
      <VaultSandboxAppearanceBridge />
      <StatusProvider>
        <ToastProvider>
          <VoiceInputFallbackNotice />
          <ApiProvider>
            <NotificationPreferencesProvider>
            <BotRosterProvider>
            <WorkbenchInboxProvider>
              <WorkbenchProjectsProvider>
                <ComposerBridgeProvider>
                  <RouterProvider router={router} />
                  <AgentationToggle />
                </ComposerBridgeProvider>
              </WorkbenchProjectsProvider>
            </WorkbenchInboxProvider>
            </BotRosterProvider>
            </NotificationPreferencesProvider>
          </ApiProvider>
        </ToastProvider>
      </StatusProvider>
    </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
