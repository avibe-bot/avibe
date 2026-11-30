import { createContext, useContext } from 'react';

type DesktopEntryWindow = Window & {
  __AVIBE_DESKTOP_SHOW_ENTRY__?: number;
  __TAURI_INTERNALS__?: {
    invoke?: (command: string, arguments_: Record<string, unknown>) => Promise<unknown>;
  };
};

/** A native-owned capability, absent from browsers, iOS and older Desktop apps. */
export function hasMacShowAppEntry(): boolean {
  if (typeof window === 'undefined' || window.self !== window.top) return false;
  const shell = window as DesktopEntryWindow;
  return shell.__AVIBE_DESKTOP_SHOW_ENTRY__ === 1
    && typeof shell.__TAURI_INTERNALS__?.invoke === 'function';
}

export async function installMacShowApp(sessionId: string, reveal = false): Promise<void> {
  if (!hasMacShowAppEntry()) throw new Error('unsupported');
  const result = await (window as DesktopEntryWindow).__TAURI_INTERNALS__!.invoke!(
    'desktop_show_install', { request: { sessionId, reveal } },
  );
  if (!(result && typeof result === 'object' && 'installed' in result && result.installed === true)) {
    throw new Error('entry_install_failed');
  }
}

export async function readMacShowAppStatus(sessionId: string): Promise<boolean> {
  if (!hasMacShowAppEntry()) throw new Error('unsupported');
  const result = await (window as DesktopEntryWindow).__TAURI_INTERNALS__!.invoke!(
    'desktop_show_status', { request: { sessionId } },
  );
  if (!(result && typeof result === 'object' && 'installed' in result && typeof result.installed === 'boolean')) {
    throw new Error('entry_status_unavailable');
  }
  return result.installed;
}

/** A presentation dependency, also used by isolated design frames. Native
 * installation still validates every request in Rust. */
export const MacShowAppActionsContext = createContext<{
  supported: boolean;
  install: typeof installMacShowApp;
  status: typeof readMacShowAppStatus;
} | undefined>(undefined);

export function useMacShowApp() {
  const actions = useContext(MacShowAppActionsContext);
  return actions ?? { supported: hasMacShowAppEntry(), install: installMacShowApp, status: readMacShowAppStatus };
}
