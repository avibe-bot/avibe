// The routed pages, each loaded on demand so the first screen downloads and
// parses only what it draws (docs/plans/web-ui-first-load.md). The home (`/`)
// stays in the entry, and so does Search (a few kB): opening it focuses its
// field inside the tap, which is what lets a phone's keyboard come up.
//
// The page the app opens on starts loading with the entry (for a conversation,
// index.html already preloads it: scripts/firstScreenPreload.ts), and once the
// shell is up every other page is fetched in idle time, so moving between pages
// later does not wait on the network.
import { routePage } from './lib/lazyPage';
import { whenLineStands } from './lib/unansweredReads';
import { preloadableLazy } from './lib/preloadableLazy';
import { whenIdle } from './lib/chatPrefetch';
import { hasDesktopClient } from './desktop/bridge';
import { isNativeShell } from './lib/native';
import { isIosDevice, isStandalonePwa } from './lib/platform';
import { readLastPwaPath } from './lib/pwaRouteMemory';
import { isDesktopViewport } from './lib/useIsDesktop';
import { DeferredMentionEditor } from './components/workbench/deferredMentionEditor';
import { DeferredMarkdown } from './components/ui/deferredMarkdown';
import { LazyImageViewerLightbox } from './components/ui/image-viewer-lightbox-lazy';
import { LazyNewProjectDialog } from './components/workbench/LazyNewProjectDialog';
import { LazyRestorePointsPanel } from './components/workbench/LazyRestorePointsPanel';
import { LazyHostedToolRow } from './components/workbench/LazyHostedToolRow';
import { LazyKeptList } from './components/workbench/todo/LazyKeptList';
import { LazyAgentRoutePickerMenu } from './components/workbench/lazyAgentRoutePickerMenu';
import { LazySettingsOverlayDialog } from './components/settings/SettingsOverlayRouteSurface';
import { LazyComposerHoldActiveCard, LazyComposerHoldActiveSurface } from './components/voice/ComposerHold';
import { LazyMainBotHoldActiveOverlay } from './components/voice/MainBotVoice';
import { LazyBotHoldActiveLayer } from './components/workbench/bots/BotHold';
import { VoiceRuntimePrefetch } from './lib/voiceRuntimeLoader';
import { withCopy } from './i18n/surfaceCopy';

const VoiceHoldPrefetch = {
  preload: () => Promise.allSettled([
    VoiceRuntimePrefetch.preload(),
    LazyComposerHoldActiveCard.preload(),
    LazyComposerHoldActiveSurface.preload(),
    LazyBotHoldActiveLayer.preload(),
    LazyMainBotHoldActiveOverlay.preload(),
  ]),
};

const DeferredApiDomainsPrefetch = {
  preload: () => Promise.all([
    import('./lib/apiClient/domains/settingsApi'),
    import('./lib/apiClient/domains/systemApi'),
    import('./lib/apiClient/domains/showPagesApi'),
    import('./lib/apiClient/domains/modelsApi'),
    import('./lib/apiClient/domains/botsAgentsApi'),
    import('./lib/apiClient/domains/vaultApi'),
    import('./lib/apiClient/domains/harnessApi'),
  ]),
};

// Desktop-only sidebar shell components and closed-by-default mobile overlays stay off
// the phone's first-load entry (docs/plans/web-ui-first-load.md). On desktop viewports,
// index.html and preloadInitialRoute() start downloading the sidebar alongside the entry.
export const LazyWorkbenchSidebar = preloadableLazy(() =>
  withCopy('sidebar', () => import('./components/workbench/WorkbenchSidebar')).then((m) => m.WorkbenchSidebar),
);
export const LazySidebarResizer = preloadableLazy(() =>
  import('./components/SidebarResizer').then((m) => m.SidebarResizer),
);
export const LazyVersionBadge = preloadableLazy(() =>
  import('./components/VersionBadge').then((m) => m.VersionBadge),
);
export const LazyDesktopAccountRow = preloadableLazy(() =>
  import('./desktop/DesktopAccountRow').then((m) => m.DesktopAccountRow),
);
export const LazyAppsLauncher = preloadableLazy(() =>
  import('./components/AppsLauncher').then((m) => m.AppsLauncher),
);
export const LazySystemScheduleForwarder = preloadableLazy(() =>
  import('./components/workbench/SystemScheduleForwarder').then((m) => m.SystemScheduleForwarder),
);
export const LazyVaultHandoffReturn = preloadableLazy(() =>
  import('./components/VaultHandoffReturn').then((m) => m.VaultHandoffReturn),
);
export const LazyAccessBlocked = preloadableLazy(() =>
  import('./components/AccessBlocked').then((m) => m.AccessBlocked),
);
export const LazyHomeGuide = preloadableLazy(() =>
  import('./components/home/HomeGuide').then((m) => m.HomeGuide),
);
export const LazyMobileDockDrawer = preloadableLazy(() => import('./components/apps/MobileDockDrawer').then((m) => m.MobileDockDrawer));

// The chat composer's editor arrives with the page, so the composer never waits on it.
export const ChatPage = routePage(() => Promise.all([
  import('./components/workbench/ChatPage'),
  DeferredMentionEditor.preload(),
]).then(([m]) => m.ChatPage));
export const InboxPage = routePage(() => withCopy('inbox', () => import('./components/workbench/InboxPage')).then((m) => m.InboxPage));
export const ProjectsPage = routePage(() => withCopy('projects', () => import('./components/workbench/ProjectsPage')).then((m) => m.ProjectsPage));
export const ArchivedChatsPage = routePage(() => withCopy('projects', () => import('./components/workbench/ArchivedChatsPage')).then((m) => m.ArchivedChatsPage));
export const TopicsPlacePage = routePage(() => withCopy('projects', () => import('./components/workbench/topics/TopicsPlacePage')).then((m) => m.TopicsPlacePage));
export const RedirectNewTopic = routePage(() => import('./components/workbench/topics/RedirectNewTopic').then((m) => m.RedirectNewTopic));
// A page whose copy is its own surface's loads with it (src/i18n/surfaceCopy.ts),
// and draws once both are here.
export const IntelligencePage = routePage(() =>
  withCopy('settings', () => import('./components/workbench/intelligence/IntelligencePage')).then((m) => m.IntelligencePage),
);
export const AgentsPage = routePage(() =>
  withCopy('agents', () => import('./components/workbench/AgentsPage')).then((m) => m.AgentsPage),
);
export const PartnerAgentDetail = routePage(() =>
  withCopy('agents', () => import('./components/workbench/AgentsPage')).then((m) => m.PartnerAgentDetail),
);
export const ContactsPage = routePage(() =>
  withCopy('harness', () => import('./components/workbench/contacts/ContactsPage')).then((m) => m.ContactsPage),
);
export const BalancePage = routePage(() => withCopy('settings', () => import('./components/settings/models/BalancePage')).then((m) => m.BalancePage));
export const SkillsPage = routePage(() => withCopy('skills', () => import('./components/workbench/SkillsPage')).then((m) => m.SkillsPage));
export const WaitsPage = routePage(() =>
  withCopy('harness', () => import('./components/workbench/waits/WaitsPage')).then((m) => m.WaitsPage),
);
export const HarnessPage = routePage(() => withCopy('harness', () => import('./components/workbench/HarnessPage')).then((m) => m.HarnessPage));
export const VaultsPage = routePage(() => withCopy('vaults', () => import('./components/workbench/VaultsPage')).then((m) => m.VaultsPage));
export const Wizard = routePage(() => withCopy('setup', () => import('./components/Wizard')).then((m) => m.Wizard));
export const SetupRemoteAccess = routePage(() => withCopy('setup', () => import('./components/onboarding/SetupRemoteAccess')).then((m) => m.SetupRemoteAccess));
// The App routes' host: a native App window's body, or the page's own app route.
export const StandaloneAppRoute = routePage(() => import('./components/apps/StandaloneAppRoute').then((m) => m.StandaloneAppRoute));

// One chunk for all of Settings (settingsRoutePages.ts), with its copy.
// Preload the Settings overlay dialog in parallel so opening Settings over a
// retained Workbench surface never waits on a second sequential chunk round-trip.
const settings = () => {
  void LazySettingsOverlayDialog.preload().catch(ignore);
  return withCopy('settings', () => import('./components/settings/settingsRoutePages'));
};

export const SettingsLayout = routePage(() => settings().then((m) => m.SettingsLayout));
export const SettingsGeneralPage = routePage(() => settings().then((m) => m.SettingsGeneralPage));
export const SettingsNotificationsPage = routePage(() => settings().then((m) => m.SettingsNotificationsPage));
export const SettingsShortcutsPage = routePage(() => settings().then((m) => m.SettingsShortcutsPage));
export const SettingsMicrophonePage = routePage(() => settings().then((m) => m.SettingsMicrophonePage));
export const SettingsComputerUsePage = routePage(() => settings().then((m) => m.SettingsComputerUsePage));
export const SettingsServicePage = routePage(() => settings().then((m) => m.SettingsServicePage));
export const SettingsPlatformsPage = routePage(() => settings().then((m) => m.SettingsPlatformsPage));
export const ChannelList = routePage(() => settings().then((m) => m.ChannelList));
export const UserList = routePage(() => settings().then((m) => m.UserList));
export const DevicesPage = routePage(() => settings().then((m) => m.DevicesPage));
export const ConnectionPage = routePage(() => settings().then((m) => m.ConnectionPage));
export const SettingsBackendsPage = routePage(() => settings().then((m) => m.SettingsBackendsPage));
export const SettingsOpencodeProviderPage = routePage(() => settings().then((m) => m.SettingsOpencodeProviderPage));
export const SettingsClaudeProviderPage = routePage(() => settings().then((m) => m.SettingsClaudeProviderPage));
export const SettingsCodexProviderPage = routePage(() => settings().then((m) => m.SettingsCodexProviderPage));
export const SettingsAntigravityProviderPage = routePage(() => settings().then((m) => m.SettingsAntigravityProviderPage));
export const SettingsBackendPage = routePage(() => settings().then((m) => m.SettingsBackendPage));
export const SettingsDependenciesPage = routePage(() => settings().then((m) => m.SettingsDependenciesPage));
export const SettingsMessagingPage = routePage(() => settings().then((m) => m.SettingsMessagingPage));
export const SettingsDiagnosticsPage = routePage(() => settings().then((m) => m.SettingsDiagnosticsPage));
export const SettingsLogsPage = routePage(() => settings().then((m) => m.SettingsLogsPage));
export const SettingsExperimentalPage = routePage(() => settings().then((m) => m.SettingsExperimentalPage));
export const SettingsSourceFilterPage = routePage(() => settings().then((m) => m.SettingsSourceFilterPage));
export const SettingsSourceFilterLogPage = routePage(() => settings().then((m) => m.SettingsSourceFilterLogPage));
export const ContextRewriteSessionPickerPage = routePage(() => settings().then((m) => m.ContextRewriteSessionPickerPage));
export const ContextRewritePage = routePage(() => settings().then((m) => m.ContextRewritePage));
export const SettingsVoiceboxPage = routePage(() => settings().then((m) => m.SettingsVoiceboxPage));
export const PermissionsPage = routePage(() => settings().then((m) => m.PermissionsPage));

const EXACT_PAGES: Record<string, { preload: () => Promise<unknown> }> = {
  '/inbox': InboxPage,
  '/projects': ProjectsPage,
  '/archived': ArchivedChatsPage,
  '/agents': IntelligencePage,
  '/contacts': ContactsPage,
  '/skills': SkillsPage,
  '/harness': WaitsPage,
  '/vaults': VaultsPage,
  '/setup': Wizard,
  '/setup/remote-access': SetupRemoteAccess,
};

function pageForPath(pathname: string): { preload: () => Promise<unknown> } | null {
  if (pathname === '/topics/new') return ChatPage;
  if (pathname.startsWith('/chat/')) return ChatPage;
  if (pathname.startsWith('/contacts/')) return ContactsPage;
  if (pathname.startsWith('/topics/')) return TopicsPlacePage;
  if (pathname.startsWith('/balance/')) return BalancePage;
  if (pathname === '/settings' || pathname.startsWith('/settings/')) return SettingsLayout;
  if (pathname.startsWith('/apps/')) return StandaloneAppRoute;
  return EXACT_PAGES[pathname] ?? null;
}

const ignore = () => {};

/**
 * Start loading the page the app is opening on, alongside the entry. An
 * installed iOS app launches at `/` and then restores the page it was left on
 * (PwaRouteMemory), so that page is the one to fetch.
 */
export function preloadInitialRoute(): void {
  if (typeof window === 'undefined') return;
  let pathname = window.location.pathname;
  if (pathname === '/' && !isNativeShell() && isIosDevice() && isStandalonePwa()) {
    pathname = readLastPwaPath() ?? pathname;
  }
  pageForPath(pathname)?.preload().catch(ignore);
  if (pathname === '/agents' && window.location.search) {
    const params = new URLSearchParams(window.location.search);
    if (params.get('tab') || params.get('agent')) {
      AgentsPage.preload().catch(ignore);
    }
  }
  if (pathname === '/harness' && window.location.search) {
    const params = new URLSearchParams(window.location.search);
    if (params.get('tab') === 'runs' || params.get('run')) {
      HarnessPage.preload().catch(ignore);
    }
  }
  if (pathname === '/') LazyHomeGuide.preload().catch(ignore);
  if (isDesktopViewport()) {
    LazyWorkbenchSidebar.preload().catch(ignore);
    LazySidebarResizer.preload().catch(ignore);
    LazyAppsLauncher.preload().catch(ignore);
    (hasDesktopClient() ? LazyDesktopAccountRow : LazyVersionBadge).preload().catch(ignore);
  }
}

// The order a reader is likely to need them: a conversation from the home or
// the Inbox first (and the Markdown the sidebar's Inbox peek and an editor's
// preview draw, already downloaded with it), then the tabs, then Settings.
// Before them, the new-project dialog: its button is on the first screen, its
// code is small, and a press that finds it loaded opens at once (its own
// preload, not only the module's arrival with the Projects page, is what
// spares the first open a suspended frame).
const PREFETCH_ORDER = [
  LazyNewProjectDialog,
  ChatPage,
  // Before the card: the App drops what it recorded since touch-down where the recording part is not here yet.
  VoiceHoldPrefetch,
  LazyHostedToolRow,
  LazyHomeGuide,
  LazyAgentRoutePickerMenu,
  LazyImageViewerLightbox,
  DeferredMarkdown,
  LazyRestorePointsPanel,
  LazyKeptList,
  InboxPage,
  ProjectsPage,
  IntelligencePage,
  ContactsPage,
  AgentsPage,
  SkillsPage,
  WaitsPage,
  HarnessPage,
  VaultsPage,
  LazySettingsOverlayDialog,
  SettingsLayout,
  StandaloneAppRoute,
  LazyMobileDockDrawer,
  DeferredApiDomainsPrefetch,
];

// What is left to fetch, kept across starts: a shell that mounts again (React's
// development StrictMode mounts it twice) resumes rather than starting over.
let remaining: { preload: () => Promise<unknown> }[] | null = null;

/**
 * After the shell is up: fetch the other pages in idle time, one at a time,
 * while the page is visible. This is code the app downloaded up front before it
 * was split, and a page that has it can still be opened after the connection
 * drops, as before.
 *
 * Returns the stop, for the shell's unmount: the pending idle step is cancelled
 * and nothing is scheduled after it, so the chain never outlives its owner. A
 * page already on its way finishes loading; the next one waits for a new start.
 */
export function prefetchRoutePages(): () => void {
  return prefetchInTurn(remaining ??= [...PREFETCH_ORDER]);
}

/** `queue` keeps what is still to fetch. */
export function prefetchInTurn(queue: { preload: () => Promise<unknown> }[]): () => void {
  let stopped = false;
  const ends = new AbortController();
  let cancelIdle: (() => void) | null = null;
  const schedule = () => {
    if (stopped) return;
    cancelIdle = whenIdle(next);
  };
  function next() {
    cancelIdle = null;
    if (stopped) return;
    const page = queue[0];
    if (!page) return;
    if (document.visibilityState !== 'visible') {
      document.addEventListener('visibilitychange', schedule, { once: true });
      return;
    }
    queue.shift();
    page.preload().catch(async () => {
      // Cut on its way: it keeps its turn for when the line is back, and the others are not spent on no line.
      // A wait that was ended says nothing about the page: it keeps its turn, too.
      if (await whenLineStands(ends.signal).catch(() => true)) queue.unshift(page);
    }).finally(schedule);
  }
  schedule();
  return () => {
    stopped = true;
    ends.abort();
    cancelIdle?.();
    cancelIdle = null;
    document.removeEventListener('visibilitychange', schedule);
  };
}
