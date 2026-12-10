import type { TranslationKey } from '@/i18n/types';
import { Suspense, lazy } from 'react';
import { CodeXml, Cpu, Eye, Folder, LayoutGrid, MonitorPlay, SquareTerminal } from 'lucide-react';
import type { LucideIcon } from 'lucide-react';

import { AppBodyLoading } from './AppBodyLoading';
import { sessionChatPath, showPagePrivatePath } from './showPageAvatar';
import { withCopy } from '@/i18n/surfaceCopy';

// The catalogue of windowed apps. The WindowManager + Dock are headless of any
// specific app; everything app-specific (title, icon, default window size, body)
// lives here so adding an app is one registry entry. App bodies are lazy-loaded
// so opening the workbench doesn't pull file-browser / xterm code into the main
// bundle — each loads only when its window first opens.

export type AppId = 'files' | 'terminal' | 'editor' | 'preview' | 'showpage' | 'library' | 'models';

export interface AppDefinition {
  id: AppId;
  /** i18n key for the window title / Dock label. */
  titleKey: TranslationKey;
  icon: LucideIcon;
  /** Tint for the Dock tile + window title icon — a CSS var token name. */
  accent: string;
  defaultSize: { width: number; height: number };
  /** The window body. Receives the owning window id and its launch params. */
  Component: React.FC<{ windowId: string; params?: Record<string, unknown> }>;
  /**
   * Lock this app's window to a fixed theme regardless of the global light/dark. The Editor and
   * Terminal stay dark (a code editor and a shell are conventionally dark); the File Browser omits
   * this and follows the workbench theme.
   */
  lockTheme?: 'dark';
  /**
   * Whether this built-in app is pinned to the Dock by default on a fresh instance.
   * Defaults to true for entries in APP_LIST; set to false for optional built-ins
   * that live in the App Library until the user chooses to pin them to the Dock.
   */
  defaultDocked?: boolean;
  /** Whether this built-in app requires Instance Owner management capability (`can_manage_instance`). */
  ownerOnly?: boolean;
  /**
   * When set, the window title bar shows an "open in new tab" button that opens this URL — the app
   * has a standalone browser surface (a Show Page's own `/show/<id>/`). Returns undefined when the
   * params can't resolve one. Only `showpage` defines this in v1.
   */
  externalHref?: (params?: Record<string, unknown>) => string | undefined;
  /**
   * When set, the title bar shows a chat-bubble button (left of the external-open button) that
   * navigates the workbench to this in-app route and minimizes the window — the app was built by an
   * agent in a session, and this jumps back to that session's chat. Returns undefined when the params
   * can't resolve one. Only `showpage` defines this in v1; §7.3a later upgrades the click to open a
   * chat window beside the app instead of navigating away.
   */
  chatHref?: (params?: Record<string, unknown>) => string | undefined;
}

const FilesBody = lazy(() =>
  withCopy('apps', () => import('../components/workbench/AppsFileBrowserPage')).then((m) => ({ default: m.AppsFileBrowserPage })),
);
const TerminalBody = lazy(() =>
  withCopy('apps', () => import('../components/workbench/AppsTerminalPage')).then((m) => ({ default: m.AppsTerminalPage })),
);
const EditorBody = lazy(() =>
  withCopy('apps', () => import('../components/workbench/EditorApp')).then((m) => ({ default: m.EditorApp })),
);
const PreviewBody = lazy(() =>
  withCopy('apps', () => import('../components/workbench/AppsPreviewPage')).then((m) => ({ default: m.AppsPreviewPage })),
);
const ShowPageBody = lazy(() => import('./ShowPageApp').then((m) => ({ default: m.ShowPageApp })));
const LibraryBody = lazy(() => withCopy('apps', () => import('./LibraryApp')).then((m) => ({ default: m.LibraryApp })));
const ModelHubBody = lazy(() => import('./ModelHubApp').then((m) => ({ default: m.ModelHubApp })));

export const APP_REGISTRY: Record<AppId, AppDefinition> = {
  files: {
    id: 'files',
    titleKey: 'apps.fileBrowser.label',
    icon: Folder,
    accent: '--cyan',
    defaultSize: { width: 920, height: 600 },
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <FilesBody windowed windowId={windowId} params={params} />
      </Suspense>
    ),
  },
  terminal: {
    id: 'terminal',
    titleKey: 'apps.terminal.label',
    icon: SquareTerminal,
    accent: '--mint',
    defaultSize: { width: 820, height: 540 },
    lockTheme: 'dark',
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        {/* Each windowed terminal takes a bounded, reused session slot internally so
            it gets its own backend session without leaking ids (see AppsTerminalPage).
            windowId + params thread through so the tab layout persists across reloads. */}
        <TerminalBody windowed windowId={windowId} params={params} />
      </Suspense>
    ),
  },
  editor: {
    id: 'editor',
    titleKey: 'apps.editor.label',
    icon: CodeXml,
    accent: '--violet',
    defaultSize: { width: 1000, height: 640 },
    lockTheme: 'dark',
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <EditorBody windowId={windowId} params={params} />
      </Suspense>
    ),
  },
  // On-demand viewer opened by the File Browser (double-click an image/PDF/Office/Markdown file).
  // Deliberately NOT in APP_LIST, so it has no permanent Dock tile — it only appears while a preview
  // window is open (and in the Dock's minimized strip if minimized). No lockTheme: images and docs
  // should render on the workbench's own light/dark, not be forced dark.
  preview: {
    id: 'preview',
    titleKey: 'apps.preview.label',
    icon: Eye,
    accent: '--gold',
    defaultSize: { width: 900, height: 640 },
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <PreviewBody windowId={windowId} params={params} />
      </Suspense>
    ),
  },
  // A pinned session Show Page opened as an app. Like `preview` it is NOT in APP_LIST — it has no
  // permanent launcher tile; a Dock tile appears only while the page is pinned (see DockContext /
  // Dock.tsx), and the window is param-driven by { sessionId, title }. The window body always frames
  // the private /show/<id>/ surface, and the title bar offers an open-in-new-tab to the same url.
  showpage: {
    id: 'showpage',
    titleKey: 'apps.showPage.label',
    icon: MonitorPlay,
    accent: '--mint',
    defaultSize: { width: 1040, height: 720 },
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <ShowPageBody windowId={windowId} params={params} />
      </Suspense>
    ),
    externalHref: (params) => {
      const sessionId = params?.sessionId;
      return typeof sessionId === 'string' && sessionId ? showPagePrivatePath(sessionId) : undefined;
    },
    chatHref: (params) => {
      const sessionId = params?.sessionId;
      // showChat appends ?view=chat so ChatPage leaves Show Page mode even when the
      // target is the session already open in Show Page mode (a same-path no-op nav).
      return typeof sessionId === 'string' && sessionId ? sessionChatPath(sessionId, { showChat: true }) : undefined;
    },
  },
  // The App Library — the app manager, itself a built-in app (§7.1). Two views
  // (Apps + Show Pages) over the Dock + Show Pages data. Opened from its Dock
  // tile on desktop and the /apps/library route (full-screen on mobile).
  library: {
    id: 'library',
    titleKey: 'library.title',
    icon: LayoutGrid,
    accent: '--gold',
    defaultSize: { width: 940, height: 640 },
    Component: ({ windowId, params }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <LibraryBody windowId={windowId} params={params} />
      </Suspense>
    ),
  },
  // Model Hub — standalone built-in app in the App Library, NOT pinned to the
  // Dock by default. Owner-only and gated on backend Model Hub capability; users
  // can optionally pin/unpin it from the App Library.
  models: {
    id: 'models',
    titleKey: 'apps.modelHub.label',
    icon: Cpu,
    accent: '--mint',
    defaultSize: { width: 1040, height: 720 },
    defaultDocked: false,
    ownerOnly: true,
    Component: ({ windowId }) => (
      <Suspense fallback={<AppBodyLoading />}>
        <ModelHubBody windowed windowId={windowId} />
      </Suspense>
    ),
  },
};

// All built-in apps listed in the App Library (and dockable). `preview` and
// `showpage` are intentionally excluded (opened on demand / while pinned).
export const APP_LIST: AppDefinition[] = [
  APP_REGISTRY.files,
  APP_REGISTRY.terminal,
  APP_REGISTRY.editor,
  APP_REGISTRY.library,
  APP_REGISTRY.models,
];

// Built-in apps pinned to the Dock by default on a fresh instance.
// Kept as an explicit array literal (not a CallExpression) so Fast Refresh sees
// this module as pure data rather than a component/HOC module.
export const DEFAULT_DOCK_APP_LIST: AppDefinition[] = [
  APP_REGISTRY.files,
  APP_REGISTRY.terminal,
  APP_REGISTRY.editor,
  APP_REGISTRY.library,
];
