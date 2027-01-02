// First: frames get their own storage before any product module reads it.
import { designStorage } from './shell/storage';

import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';

import i18n from '@/i18n';
import '@/index.css';
// The app build makes every product stylesheet global: one a component imports applies to every
// surface, including ones that use its classes without importing it. A frame document loads only
// its own frame file, so it loads them all here. The pet's sheets ship in its own lazy window.
import.meta.glob(['/src/**/*.css', '!/src/index.css', '!/src/pet/**'], { eager: true });

import { DesignRoot } from './Canvas';
import type { DesignLang, DesignTheme, FrameSafeArea, FrameStep } from './frame';
import { loadAllFrames, loadFrame } from './registry';
import { installFixedClock } from './shell/clock';
import { apiResponses } from './shell/fixtures';
import { designNetwork, installDesignNetwork } from './shell/network';
import { setDeviceChannelRestartHint } from '@/lib/deviceLink';
import { nativeDirectHandoverAvailable } from '@/lib/native';
import { installPageFetchCounting } from '@/lib/pageConnections';
import { keepInboxTab } from '@/lib/inboxFilterMemory';
import { setLocalSnapshotPrincipal } from '@/lib/localSnapshots';
import { loadDeferredParts } from '@/components/deferredParts';
import { LazyAppsLauncher, LazyDesktopAccountRow, LazySidebarResizer, LazyVersionBadge, LazyWorkbenchSidebar } from '@/routePages';

installFixedClock();
installDesignNetwork();

const params = new URLSearchParams(window.location.search);
const lang = (params.get('lang') === 'en' ? 'en' : 'zh') as DesignLang;
void i18n.changeLanguage(lang);

// Linux has no system face like a Mac's or an iPhone's: the hosted renderer installs Inter for it.
if (/^Linux/.test(navigator.platform)) {
  for (const font of ['--font-sans', '--font-display']) {
    const stack = getComputedStyle(document.documentElement).getPropertyValue(font);
    document.documentElement.style.setProperty(font, `Inter, ${stack}`);
  }
}

declare global {
  interface Window {
    __DESIGN__?: {
      frames: { id: string; file: string; title: string; status: string; width: number; height: number; themes: DesignTheme[]; hover?: string; click?: FrameStep[]; wait?: number; press?: string; drag?: { from: string; dx?: number; dy: number }; keyHold?: 'Meta' | 'Control'; reducedMotion?: boolean; browserColorScheme?: boolean; safeArea?: FrameSafeArea }[];
      unfixtured: () => string[];
      quiet: () => Promise<void>;
      t: (key: string) => string;
    };
  }
}
// A key chosen at run time, so outside the typed key union.
const copy = i18n.t.bind(i18n) as unknown as (key: string) => string;

async function boot() {
  // A frame document loads only its own frame file; the canvas and the frame list load them all.
  const id = params.get('frame');
  const shown = id ? await loadFrame(id) : undefined;
  const frames = id ? [] : await loadAllFrames();
  // One document draws one frame (the canvas puts each in its own iframe), so its API
  // fixtures are in place before any provider can fetch.
  designNetwork.setResponses(apiResponses(shown?.fixtures));
  for (const [key, text] of Object.entries(shown?.fixtures?.copy ?? {})) i18n.addResource(lang, 'translation', key, text[lang]);
  designNetwork.setSockets(shown?.fixtures?.sockets);
  designNetwork.setStream(shown?.fixtures?.stream);
  designStorage.seed(shown?.fixtures?.storage);
  // A frame's router starts at the history entry `default`.
  if (shown?.fixtures?.inboxTab) keepInboxTab('default', shown.fixtures.inboxTab);
  // Named before the page renders, as the app's authorization boundary names it before a chat opens.
  if (shown?.fixtures?.localSnapshotReader) setLocalSnapshotPrincipal(shown.fixtures.localSnapshotReader);
  // The desktop app marks its own window before any page script runs (`isDesktopShell()`).
  if (shown?.fixtures?.desktopShell) Object.defineProperty(window, '__AVIBE_DESKTOP_SHELL__', { configurable: true, value: true });
  if (shown?.fixtures?.desktopPlatform) {
    Object.defineProperty(window.navigator, 'platform', {
      configurable: true,
      value: shown.fixtures.desktopPlatform === 'macos' ? 'MacIntel' : 'Win32',
    });
  }
  // The shell's Computer Use markers and IPC, as it injects them; a call never settles.
  if (shown?.fixtures?.desktopComputerUse) {
    Object.defineProperty(window, '__AVIBE_DESKTOP_COMPUTER_USE__', { configurable: true, value: true });
    if (shown.fixtures.desktopComputerUse === 'on-off') {
      Object.defineProperty(window, '__AVIBE_DESKTOP_COMPUTER_USE_DISABLE__', { configurable: true, value: true });
    }
    Object.defineProperty(window, '__TAURI_INTERNALS__', {
      configurable: true,
      value: { invoke: () => new Promise(() => {}) },
    });
  }
  // The desktop app's Show share marker, as the shell injects it. The design browser keeps Tauri's
  // command channel absent, so a share it starts answers that the shell is unavailable.
  if (shown?.fixtures?.desktopShowShare) {
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHOW_SHARE__', { configurable: true, value: 1 });
  }
  // A native Show window: the app-window marker, and the share marker that lets it export.
  if (shown?.fixtures?.nativeShowWindow) {
    Object.defineProperty(window, '__AVIBE_NATIVE_APP_WINDOW__', { configurable: true, value: true });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHOW_SHARE__', { configurable: true, value: 1 });
    Object.defineProperty(window, '__AVIBE_DESKTOP_SHOW_EXPORT__', { configurable: true, value: 1 });
  }
  // Simulate iOS Safari userAgent when a frame exercises mobile-Safari-only surfaces (such as InstallHint).
  if (shown?.fixtures?.mobileSafari) {
    Object.defineProperty(window.navigator, 'userAgent', {
      configurable: true,
      value: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1',
    });
  }
  // Native shells define their bridge at document start, before any page script (`src/lib/native.ts`).
  if (shown?.fixtures?.nativeShell) {
    const capabilities = shown.fixtures.nativeShell;
    const platform = shown.fixtures.desktopShell ? 'desktop' : 'ios';
    const instanceName = shown.fixtures.nativeInstanceName;
    const directStatus = shown.fixtures.nativeDirectStatus;
    // `app.info` and `direct.status` answer as the shell does; every other call answers nothing.
    const call = async (method: string) => {
      if (method === 'app.info') {
        return { contract: 1, platform, shellVersion: 'design', capabilities, ...(instanceName ? { instance: { name: instanceName } } : {}) };
      }
      return method === 'direct.status' ? directStatus ?? null : null;
    };
    const mock = { contract: 1, platform, shellVersion: 'design', capabilities, call, on: () => () => {} };
    const isolation = (window as unknown as {
      __AVIBE_BROWSER_ISOLATION__?: { setNativeMock: (mock: unknown) => void };
    }).__AVIBE_BROWSER_ISOLATION__;
    if (isolation) isolation.setNativeMock(mock);
    else Object.defineProperty(window, 'avibeNative', { configurable: true, value: mock });
  }
  // The App's page reads how each request arrived once its bridge is there at document start
  // (`src/lib/apiClient/directHandover.ts`); a frame's bridge comes after the modules load.
  if (nativeDirectHandoverAvailable()) installPageFetchCounting();
  // The shell's notice bar after the phone link failed through every back-off on a restart-needed home.
  if (shown?.fixtures?.deviceChannelRestartHint) setDeviceChannelRestartHint(shown.fixtures.deviceChannelRestartHint);
  window.__DESIGN__ = {
    frames: frames.map((f) => ({ id: f.id, file: f.file, title: f.title, status: f.status, width: f.width, height: f.height, themes: f.themes ?? ['light', 'dark'], hover: f.hover, hoverWait: f.hoverWait, click: f.click, wait: f.wait, press: f.press, drag: f.drag, keyHold: f.keyHold, reducedMotion: f.reducedMotion, browserColorScheme: f.browserColorScheme, safeArea: f.safeArea })),
    unfixtured: () => designNetwork.unfixtured(),
    quiet: () => designNetwork.quiet(),
    // Click selectors name copy by key (`{t:<key>}`); the page resolves it in the frame's language.
    t: (key: string) => (i18n.exists(key) ? copy(key) : `{missing copy ${key}}`),
  };
  // Frames draw shared components outside the app's routes; the app loads these with the chat page.
  await loadDeferredParts();
  // AppShell loads its desktop column as chunks of their own, which the app starts with its entry. A frame is ready
  // when fonts and reads have settled, and neither waits for a chunk: without this a frame that draws the shell at
  // desktop width was shot now and then before its sidebar was there.
  await Promise.all(
    [LazyWorkbenchSidebar, LazySidebarResizer, LazyAppsLauncher, LazyVersionBadge, LazyDesktopAccountRow].map((part) => part.preload().catch(() => undefined)),
  );
  document.body.dataset.designStage = 'render';
  createRoot(document.getElementById('root')!).render(
    <StrictMode>
      <DesignRoot params={params} frames={frames} frame={shown} />
    </StrictMode>,
  );
}

void boot();
